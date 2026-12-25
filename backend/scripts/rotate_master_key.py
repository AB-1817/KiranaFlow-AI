"""Re-encrypt stored secrets with the current KIRANAFLOW_MASTER_KEY.

Set the new key as KIRANAFLOW_MASTER_KEY and the old one as
KIRANAFLOW_MASTER_KEY_PREVIOUS, run this once, then remove the old variable.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from db import get_session_factory  # noqa: E402
from models_db import OperatorUser, ReviewRequest, Webhook  # noqa: E402
from security import decrypt_webhook_secret, encrypt_webhook_secret  # noqa: E402


def rotate(db) -> int:
    count = 0
    for model, column in ((Webhook, "secret_encrypted"), (OperatorUser, "totp_secret_enc"), (ReviewRequest, "contact_encrypted")):
        for row in db.query(model).all():
            value = getattr(row, column)
            if value:
                setattr(row, column, encrypt_webhook_secret(decrypt_webhook_secret(value)))
                count += 1
    db.commit()
    return count


if __name__ == "__main__":
    session = get_session_factory()()
    try:
        print(f"Re-encrypted {rotate(session)} secrets.")
    finally:
        session.close()
