"""Dump one PostgreSQL database, restore it into another, compare row counts and time it.

  SOURCE_DATABASE_URL=postgresql://... RESTORE_DATABASE_URL=postgresql://... python scripts/backup_restore_check.py

The restore target is overwritten. Use staging, never production. Needs pg_dump, pg_restore and psql.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TABLES = ("tenants", "api_keys", "operator_users", "assessments", "audit_logs", "loan_outcomes")


def run(*command: str) -> str:
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout


def counts(url: str) -> dict:
    return {t: int(run("psql", url, "-tAc", f"SELECT count(*) FROM {t}").strip()) for t in TABLES}


def main() -> int:
    source = os.environ["SOURCE_DATABASE_URL"].replace("+psycopg2", "")
    target = os.environ["RESTORE_DATABASE_URL"].replace("+psycopg2", "")
    if source == target:
        sys.exit("The restore target must not be the source database.")
    with tempfile.TemporaryDirectory() as tmp:
        dump = str(Path(tmp) / "backup.dump")
        started = time.monotonic()
        run("pg_dump", "--format=custom", "--no-owner", "--file", dump, source)
        dumped = time.monotonic()
        run("pg_restore", "--clean", "--if-exists", "--no-owner", "--dbname", target, dump)
        restored = time.monotonic()
    before, after = counts(source), counts(target)
    print(f"Dump {dumped - started:.0f}s, restore {restored - dumped:.0f}s")
    for table in TABLES:
        print(f"{table:16} source={before[table]:<8} restored={after[table]}")
    # Rows written during the dump can make the source larger; fewer is the only acceptable difference.
    return 0 if all(after[t] <= before[t] for t in TABLES) and any(after.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
