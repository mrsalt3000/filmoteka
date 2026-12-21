#!/usr/bin/env python3
"""Start and monitor Filmoteka admin poster jobs via HTTP API.

Commands:
    poster_job.py fill-missing [--no-wait]
    poster_job.py refresh-all [--no-wait]
    poster_job.py cache-local [--no-wait]
    poster_job.py wait <job_id>
    poster_job.py status [--limit N]

Auth defaults: FILMOTEKA_ADMIN_USER / FILMOTEKA_ADMIN_PASSWORD env vars or
dev admin mrsalt3000 / dev. API base: FILMOTEKA_URL or http://127.0.0.1:8030.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from collections import Counter

DEFAULT_BASE_URL = os.environ.get("FILMOTEKA_URL", "http://127.0.0.1:8030")
DEFAULT_USERNAME = os.environ.get("FILMOTEKA_ADMIN_USER", "mrsalt3000")
DEFAULT_PASSWORD = os.environ.get("FILMOTEKA_ADMIN_PASSWORD", "dev")
JOB_PATHS = {
    "fill-missing": "/admin/posters/fill-missing",
    "refresh-all": "/admin/posters/refresh-all",
    "cache-local": "/admin/posters/cache-local",
}
TERMINAL = {"completed", "failed", "cancelled"}


class ApiError(RuntimeError):
    pass


def api_request(
    base_url: str,
    method: str,
    path: str,
    payload: dict | None = None,
    token: str | None = None,
    timeout: float = 25.0,
) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        base_url.rstrip("/") + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode()
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:300]
        raise ApiError(f"{method} {path} -> HTTP {exc.code}: {body}") from exc
    except urllib.error.URLError as exc:
        raise ApiError(f"{method} {path} -> {exc.reason}") from exc


def login(base_url: str, username: str | None = None, password: str | None = None) -> str:
    payload = api_request(
        base_url,
        "POST",
        "/auth/login",
        {"username": username or DEFAULT_USERNAME, "password": password or DEFAULT_PASSWORD},
    )
    token = payload.get("access_token")
    if not token:
        raise ApiError("login response has no access_token")
    return token


def get_job(base_url: str, job_id: int, token: str) -> dict:
    return api_request(base_url, "GET", f"/admin/jobs/{job_id}", token=token)


def get_poster_progress(base_url: str, job_id: int, token: str) -> dict | None:
    try:
        data = api_request(base_url, "GET", f"/admin/poster-progress/{job_id}", token=token)
        return data if isinstance(data, dict) and "entries" in data else None
    except ApiError:
        return None


def _progress_summary(progress: dict | None) -> str:
    if not progress:
        return ""
    counts = Counter(entry.get("status") for entry in progress.get("entries", []))
    parts = [f"{status}={count}" for status, count in counts.items() if count]
    return " ".join(parts)


def wait_for_job(
    base_url: str,
    job_id: int,
    token: str,
    poll_interval: float = 5.0,
    timeout: float = 0.0,
) -> dict:
    started = time.monotonic()
    last_summary = ""
    last_print = 0.0
    while True:
        job = get_job(base_url, job_id, token)
        status = job.get("status")
        if status in TERMINAL:
            summary = _progress_summary(get_poster_progress(base_url, job_id, token))
            if summary:
                print(f"[job {job_id}] {summary}")
            print(f"[job {job_id}] {status}: {json.dumps(job.get('result'), ensure_ascii=False)}")
            return job
        elapsed = time.monotonic() - started
        if timeout and elapsed > timeout:
            raise TimeoutError(f"job {job_id} still {status} after {timeout:.0f}s")
        now = time.monotonic()
        if now - last_print >= 10:
            summary = _progress_summary(get_poster_progress(base_url, job_id, token))
            if summary != last_summary or now - last_print >= 30:
                print(f"[job {job_id}] {status} {elapsed:.0f}s {summary}".rstrip(), flush=True)
                last_summary = summary
            last_print = now
        time.sleep(poll_interval)


def start_job(base_url: str, command: str, token: str) -> dict:
    path = JOB_PATHS[command]
    return api_request(base_url, "POST", path, {}, token=token)


def print_status(base_url: str, token: str, limit: int = 10) -> None:
    data = api_request(base_url, "GET", f"/admin/jobs?limit={limit}", token=token)
    for job in data.get("items", []):
        result = job.get("result") or {}
        preview = json.dumps(result, ensure_ascii=False) if result else ""
        print(f"{job['id']:>4}  {job['type']:<22} {job['status']:<10} {preview[:140]}")
    print(f"total jobs: {data.get('total')}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run and monitor Filmoteka poster jobs.")
    parser.add_argument(
        "command",
        choices=["fill-missing", "refresh-all", "cache-local", "wait", "status"],
    )
    parser.add_argument("job_id", nargs="?", type=int, help="job id for 'wait'")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--username", default=None)
    parser.add_argument("--password", default=None)
    parser.add_argument("--no-wait", action="store_true", help="start job and exit without waiting")
    parser.add_argument(
        "--timeout", type=float, default=0.0, help="wait timeout in seconds (0 = unlimited)"
    )
    parser.add_argument("--poll-interval", type=float, default=5.0)
    parser.add_argument("--limit", type=int, default=10, help="rows for 'status'")
    args = parser.parse_args()

    try:
        token = login(args.base_url, args.username, args.password)
        if args.command == "status":
            print_status(args.base_url, token, limit=args.limit)
            return 0
        if args.command == "wait":
            if args.job_id is None:
                parser.error("'wait' requires job_id")
            job = wait_for_job(
                args.base_url,
                args.job_id,
                token,
                poll_interval=args.poll_interval,
                timeout=args.timeout,
            )
            return 0 if job.get("status") == "completed" else 1
        started = start_job(args.base_url, args.command, token)
        job_id = started.get("job_id")
        print(f"started {args.command}: job_id={job_id} status={started.get('status')}")
        if args.no_wait:
            return 0
        job = wait_for_job(
            args.base_url,
            int(job_id),
            token,
            poll_interval=args.poll_interval,
            timeout=args.timeout,
        )
        return 0 if job.get("status") == "completed" else 1
    except (ApiError, TimeoutError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
