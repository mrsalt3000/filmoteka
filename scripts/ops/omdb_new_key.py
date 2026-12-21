#!/usr/bin/env python3
"""Create and activate a free OMDB API key via a disposable mail.tm mailbox.

Usage:
    python3 scripts/ops/omdb_new_key.py
    python3 scripts/ops/omdb_new_key.py --env-file .env
    python3 scripts/ops/omdb_new_key.py --no-update-env

The script registers a free key on https://www.omdbapi.com/apikey.aspx using a
temporary mailbox from https://api.mail.tm, follows the activation link from
the email and (by default) replaces OMDB_API_KEY in .env, preserving all other
lines. After changing .env, restart filmoteka.service so the app picks it up.
"""

from __future__ import annotations

import argparse
import html
import http.cookiejar
import json
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

MAIL_API = "https://api.mail.tm"
OMDB_FORM = "https://www.omdbapi.com/apikey.aspx"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126 Safari/537.36"
)


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _mail_request(
    url: str,
    data: dict | None = None,
    token: str | None = None,
    method: str | None = None,
    tries: int = 6,
    timeout: float = 25.0,
) -> object:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = json.dumps(data).encode() if data is not None else None
    last: Exception | None = None
    for _ in range(tries):
        try:
            request = urllib.request.Request(url, data=body, headers=headers, method=method)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read().decode()
                return json.loads(raw) if raw.strip() else None
        except Exception as exc:  # network flaps are expected on this host
            last = exc
            _sleep(2)
    raise RuntimeError(f"request failed: {url}: {last}") from last


def _form_get(opener: urllib.request.OpenerDirector, url: str, tries: int = 5) -> str:
    last: Exception | None = None
    for _ in range(tries):
        try:
            with opener.open(url, timeout=25) as response:
                return response.read().decode("utf-8", "replace")
        except Exception as exc:
            last = exc
            _sleep(2)
    raise RuntimeError(f"OMDB form request failed: {last}") from last


def _hidden_fields(page: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for match in re.finditer(r'<input[^>]*type="hidden"[^>]*>', page):
        tag = match.group(0)
        name = re.search(r'name="([^"]+)"', tag)
        value = re.search(r'value="([^"]*)"', tag)
        if name:
            fields[name.group(1)] = html.unescape(value.group(1)) if value else ""
    return fields


def _visible_text(page: str) -> str:
    stripped = re.sub(r"<script.*?</script>|<style.*?</style>", "", page, flags=re.S)
    text = re.sub(r"<[^>]+>", " ", stripped)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _create_mailbox() -> tuple[str, str]:
    domains = _mail_request(f"{MAIL_API}/domains")
    domain_list = domains if isinstance(domains, list) else domains["hydra:member"]  # type: ignore[index]
    domain = domain_list[0]["domain"]
    address = f"filmoteka{secrets.token_hex(4)}@{domain}"
    password = secrets.token_urlsafe(18)
    _mail_request(f"{MAIL_API}/accounts", {"address": address, "password": password}, method="POST")
    token_payload = _mail_request(
        f"{MAIL_API}/token", {"address": address, "password": password}, method="POST"
    )
    return address, token_payload["token"]  # type: ignore[index]


def _submit_form(email: str) -> None:
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    opener.addheaders = [
        ("User-Agent", USER_AGENT),
        ("Accept", "text/html,application/xhtml+xml"),
        ("Accept-Language", "en-US,en;q=0.9"),
    ]
    page1 = _form_get(opener, OMDB_FORM)
    fields1 = _hidden_fields(page1)
    page2 = _form_get(
        opener,
        OMDB_FORM
        + "?"
        + urllib.parse.urlencode(
            {**fields1, "__EVENTTARGET": "freeAcct", "__EVENTARGUMENT": "", "at": "freeAcct"}
        ),
    )
    fields2 = _hidden_fields(page2)
    params = {
        **fields2,
        "__EVENTTARGET": "",
        "__EVENTARGUMENT": "",
        "at": "freeAcct",
        "Email2": email,
        "FirstName": "Filmoteka",
        "LastName": "User",
        "TextArea1": "Personal home movie library catalog, non-commercial use.",
        "Button1": "Submit",
    }
    page3 = _form_get(opener, OMDB_FORM + "?" + urllib.parse.urlencode(params))
    text = _visible_text(page3).lower()
    if "verification link" not in text and "sent" not in text:
        raise RuntimeError(
            "OMDB did not confirm sending the key email: " + _visible_text(page3)[-200:]
        )


def _wait_for_key_email(token: str, timeout: float = 120.0) -> tuple[str, str]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        data = _mail_request(f"{MAIL_API}/messages", token=token)
        messages = data.get("hydra:member", data) if isinstance(data, dict) else data
        if messages:
            detail = _mail_request(f"{MAIL_API}/messages/{messages[0]['id']}", token=token)
            text = detail.get("text") or ""
            html_part = detail.get("html")
            if isinstance(html_part, list):
                html_part = " ".join(str(part) for part in html_part)
            body = f"{text}\n{html_part or ''}"
            key_match = re.search(r"Here is your key:\s*([A-Za-z0-9]+)", body)
            verify_match = re.search(r"VERIFYKEY=([0-9a-fA-F-]+)", body)
            if key_match and verify_match:
                verify_url = f"http://www.omdbapi.com/apikey.aspx?VERIFYKEY={verify_match.group(1)}"
                return key_match.group(1), verify_url
        _sleep(5)
    raise RuntimeError(f"OMDB key email did not arrive within {timeout:.0f}s")


def _activate(verify_url: str) -> None:
    request = urllib.request.Request(verify_url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=25) as response:
        text = _visible_text(response.read().decode("utf-8", "replace")).lower()
    if "activated" not in text:
        raise RuntimeError(f"OMDB key activation did not confirm: {text[:200]}")


def verify_key(key: str) -> bool:
    url = f"https://www.omdbapi.com/?apikey={key}&t=Brother&y=1997"
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            payload = json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        raise RuntimeError(f"OMDB key check failed: HTTP {exc.code} {body[:160]}") from exc
    if payload.get("Response") != "True":
        raise RuntimeError(f"OMDB key check failed: {payload}")
    return True


def update_env_key(env_file: Path, key: str) -> None:
    lines = env_file.read_text(encoding="utf-8").splitlines() if env_file.exists() else []
    updated = False
    result: list[str] = []
    for line in lines:
        if line.startswith("OMDB_API_KEY="):
            result.append(f"OMDB_API_KEY={key}")
            updated = True
        else:
            result.append(line)
    if not updated:
        if result and result[-1].strip():
            result.append("")
        result.append(f"OMDB_API_KEY={key}")
    text = "\n".join(result).rstrip("\n") + "\n"
    tmp = env_file.with_name(env_file.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    if env_file.exists():
        os.chmod(tmp, env_file.stat().st_mode)
    os.replace(tmp, env_file)


def create_key() -> dict[str, str]:
    address, token = _create_mailbox()
    _submit_form(address)
    key, verify_url = _wait_for_key_email(token)
    _activate(verify_url)
    verify_key(key)
    return {"key": key, "address": address, "verify_url": verify_url}


def main() -> int:
    project_root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(
        description="Create and activate a free OMDB API key via mail.tm."
    )
    parser.add_argument(
        "--env-file",
        default=str(project_root / ".env"),
        help="path to .env (default: <project>/.env)",
    )
    parser.add_argument(
        "--no-update-env", action="store_true", help="do not write OMDB_API_KEY to .env"
    )
    args = parser.parse_args()
    try:
        result = create_key()
        print(f"mailbox: {result['address']}")
        print(f"key: {result['key']}")
        if not args.no_update_env:
            env_file = Path(args.env_file)
            update_env_key(env_file, result["key"])
            print(f"updated: {env_file} (OMDB_API_KEY)")
            print("next: systemctl --user restart filmoteka.service")
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
