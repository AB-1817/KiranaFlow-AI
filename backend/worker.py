"""Background worker: runs queued assessments and webhook retries.

    python worker.py
"""

from __future__ import annotations

import logging
import signal
import threading
import time

from observability import configure_error_alerts, configure_logging
from underwriting import paths

configure_logging()

import v1  # noqa: E402,F401  (registers the assessment job handler)
from assessment_service import process_pending_jobs, purge_expired_media_artifacts  # noqa: E402
from db import get_session_factory, init_db  # noqa: E402
from retention import apply_retention

logger = logging.getLogger("kiranaflow.worker")
PURGE_EVERY_SECONDS = 300


def main() -> None:
    configure_error_alerts()
    init_db()
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())

    logger.info("Worker started")
    last_purge = 0.0
    while not stop.is_set():
        processed = 0
        db = get_session_factory()()
        try:
            if time.time() - last_purge >= PURGE_EVERY_SECONDS:
                purge_expired_media_artifacts(paths.TEMP_UPLOADS_DIR, paths.REPORT_THUMBS_DIR, db=db)
                apply_retention(db)
                last_purge = time.time()
            processed = process_pending_jobs(db, max_jobs=1)["processed"]
        except Exception:
            logger.exception("Worker loop failed")
        finally:
            db.close()
        if not processed:
            stop.wait(2)
    logger.info("Worker stopped")


if __name__ == "__main__":
    main()
