#!/usr/bin/env python3
"""Run a full poster round: new OMDB key -> .env -> restart -> fill -> cache.

Default flow:
  1. create and activate a new free OMDB key (mail.tm), update .env
  2. restart filmoteka.service and wait for /health/live
  3. start fill-missing and wait for completion (quota-aware)
  4. start cache-local and wait for completion (local poster files)
  5. print poster stats

Flags allow skipping phases:
  --skip-new-key, --no-restart, --skip-fill, --skip-cache-local
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import omdb_new_key  # noqa: E402
import poster_job  # noqa: E402


def wait_health(base_url: str, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    last: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(
                base_url.rstrip("/") + "/health/live", timeout=3
            ) as response:
                if response.status == 200:
                    return
        except Exception as exc:
            last = exc
        time.sleep(1)
    raise RuntimeError(f"service did not become healthy within {timeout:.0f}s: {last}")


def print_stats(project_dir: Path) -> None:
    posters_dir = project_dir / "media" / "posters"
    local_count = len(list(posters_dir.glob("*"))) if posters_dir.is_dir() else -1
    with_poster = "?"
    try:
        result = subprocess.run(
            [
                "docker",
                "compose",
                "exec",
                "-T",
                "db",
                "psql",
                "-U",
                "filmoteka",
                "-d",
                "filmoteka",
                "-tAc",
                "select count(*) from films where poster_url is not null;",
            ],
            cwd=project_dir,
            capture_output=True,
            text=True,
            timeout=20,
        )
        if result.returncode == 0 and result.stdout.strip():
            with_poster = result.stdout.strip().splitlines()[-1].strip()
    except Exception:
        pass
    print(f"stats: films_with_poster_url={with_poster} local_poster_files={local_count}")


def main() -> int:
    project_dir = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description="Run a full Filmoteka poster round.")
    parser.add_argument("--base-url", default=poster_job.DEFAULT_BASE_URL)
    parser.add_argument("--username", default=None)
    parser.add_argument("--password", default=None)
    parser.add_argument("--env-file", default=str(project_dir / ".env"))
    parser.add_argument("--poll-interval", type=float, default=5.0)
    parser.add_argument("--timeout", type=float, default=0.0)
    parser.add_argument(
        "--skip-new-key", action="store_true", help="use current OMDB key from .env"
    )
    parser.add_argument(
        "--no-restart", action="store_true", help="do not restart filmoteka.service"
    )
    parser.add_argument("--skip-fill", action="store_true", help="skip fill-missing")
    parser.add_argument("--skip-cache-local", action="store_true", help="skip cache-local")
    args = parser.parse_args()

    try:
        if not args.skip_new_key:
            result = omdb_new_key.create_key()
            omdb_new_key.update_env_key(Path(args.env_file), result["key"])
            print(f"new OMDB key: {result['key']} (mailbox {result['address']})")
            print(f"updated: {args.env_file}")
            if args.no_restart:
                print(
                    "WARNING: --no-restart with a new key: service will keep the old key",
                    file=sys.stderr,
                )
        if not args.no_restart:
            subprocess.run(["systemctl", "--user", "restart", "filmoteka.service"], check=True)
            wait_health(args.base_url)
            print("service restarted and healthy")

        token = poster_job.login(args.base_url, args.username, args.password)
        if not args.skip_fill:
            started = poster_job.start_job(args.base_url, "fill-missing", token)
            job_id = int(started["job_id"])
            print(f"started fill-missing: job_id={job_id}")
            poster_job.wait_for_job(
                args.base_url,
                job_id,
                token,
                poll_interval=args.poll_interval,
                timeout=args.timeout,
            )
        if not args.skip_cache_local:
            started = poster_job.start_job(args.base_url, "cache-local", token)
            job_id = int(started["job_id"])
            print(f"started cache-local: job_id={job_id}")
            poster_job.wait_for_job(
                args.base_url,
                job_id,
                token,
                poll_interval=args.poll_interval,
                timeout=args.timeout,
            )
        print_stats(project_dir)
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
