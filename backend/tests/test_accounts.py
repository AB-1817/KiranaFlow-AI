"""Second factor, password reset, key and secret rotation, and migration rollback."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import accounts  # noqa: E402
import api  # noqa: E402
import security  # noqa: E402
from db import configure_database, init_db  # noqa: E402
from security import rate_limiter  # noqa: E402

ADMIN = {"X-Admin-Token": "kf_admin_dev_token"}
PASSWORD = "StrongPassword!123"
NEW_PASSWORD = "AnotherPassword!456"


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for name in ("DATABASE_URL", "KIRANAFLOW_ADMIN_TOKEN", "ENVIRONMENT", "REQUIRE_MFA"):
        monkeypatch.delenv(name, raising=False)
    url = f"sqlite:///{(tmp_path / 'accounts.db').as_posix()}"
    configure_database(url)
    init_db(url)
    rate_limiter.reset()
    yield TestClient(api.app)
    rate_limiter.reset()


def _operator(client: TestClient, role: str = "senior_underwriter") -> dict:
    tenant = client.post(
        "/v1/tenants",
        headers=ADMIN,
        json={"name": f"Lender {role}", "business_type": "nbfc", "plan_tier": "growth", "monthly_quota": 50},
    ).json()["id"]
    email = f"{role}@lender.test"
    user = client.post(
        "/v1/auth/users",
        headers=ADMIN,
        json={"email": email, "full_name": "Test User", "password": PASSWORD, "role": role, "tenant_id": tenant},
    ).json()
    return {"tenant": tenant, "email": email, "id": user["user_id"]}


def _login(client: TestClient, email: str, password: str = PASSWORD, code: str | None = None):
    body = {"email": email, "password": password}
    if code:
        body["mfa_code"] = code
    return client.post("/v1/auth/login", json=body)


def _bearer(resp) -> dict:
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def test_totp_matches_the_rfc_vector():
    # RFC 6238 appendix B, SHA-1, T = 59 s (last 6 digits of 94287082).
    assert accounts.totp_code("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", 59 // 30) == "287082"


def test_mfa_is_required_at_login_once_enabled_and_codes_work_once(client: TestClient):
    op = _operator(client)
    session = _bearer(_login(client, op["email"]))
    secret = client.post("/v1/auth/mfa/setup", headers=session).json()["secret"]
    step = int(time.time() // 30)
    assert client.post("/v1/auth/mfa/enable", headers=session, json={"code": accounts.totp_code(secret, step - 1)}).status_code == 200

    assert _login(client, op["email"]).json()["detail"]["error"] == "MFA_REQUIRED"
    code = accounts.totp_code(secret, step)
    assert _login(client, op["email"], code=code).status_code == 200
    assert _login(client, op["email"], code=code).json()["detail"]["error"] == "INVALID_MFA_CODE"


def test_approval_needs_a_second_factor_outside_local_development(client: TestClient, monkeypatch):
    op = _operator(client)
    session = _bearer(_login(client, op["email"]))
    monkeypatch.setenv("REQUIRE_MFA", "1")
    resp = client.post(
        "/v1/override-requests/kf_ovr_x/review", headers=session, json={"action": "approve", "review_notes": "checked"}
    )
    assert resp.status_code == 403 and resp.json()["detail"]["error"] == "MFA_ENROLLMENT_REQUIRED"


def test_reset_token_works_once_and_ends_old_sessions(client: TestClient):
    op = _operator(client)
    old_session = _bearer(_login(client, op["email"]))
    token = client.post(f"/v1/auth/users/{op['id']}/password-reset", headers=ADMIN, json={}).json()["reset_token"]
    time.sleep(1.1)  # session times are whole seconds
    body = {"token": token, "new_password": NEW_PASSWORD}
    assert client.post("/v1/auth/password-reset", json=body).status_code == 200
    assert client.post("/v1/auth/password-reset", json=body).status_code == 400
    assert client.get("/v1/auth/me", headers=old_session).status_code == 401
    assert _login(client, op["email"]).status_code == 401
    assert _login(client, op["email"], NEW_PASSWORD).status_code == 200


def test_api_key_cannot_reset_an_approver(client: TestClient):
    op = _operator(client)
    key = client.post(
        "/v1/keys",
        headers=ADMIN,
        json={"tenant_id": op["tenant"], "name": "k", "environment": "live", "scopes": ["admin"], "rate_limit_rpm": 60},
    ).json()["api_key"]
    resp = client.post(f"/v1/auth/users/{op['id']}/password-reset", headers={"X-API-Key": key}, json={})
    assert resp.status_code == 403


def test_rotated_key_replaces_the_old_one_after_the_overlap(client: TestClient):
    op = _operator(client, "viewer")
    made = client.post(
        "/v1/keys",
        headers=ADMIN,
        json={"tenant_id": op["tenant"], "name": "k", "environment": "live", "scopes": ["usage:read"], "rate_limit_rpm": 60},
    ).json()
    rotated = client.post(f"/v1/keys/{made['key_id']}/rotate", headers=ADMIN, json={"overlap_hours": 0}).json()
    assert client.get("/v1/usage", headers={"X-API-Key": rotated["api_key"]}).status_code == 200
    assert client.get("/v1/usage", headers={"X-API-Key": made["api_key"]}).status_code == 403


def test_old_master_and_session_secrets_still_read_during_rotation(monkeypatch):
    monkeypatch.setenv("KIRANAFLOW_MASTER_KEY", "old-master-key")
    monkeypatch.setenv("KIRANAFLOW_JWT_SECRET", "old-jwt-secret")
    ciphertext = security.encrypt_webhook_secret("hook-secret")
    user = security.OperatorUser(id="u1", email="a@b.test", role="viewer", tenant_id=None)
    token = security.create_operator_jwt(user)

    monkeypatch.setenv("KIRANAFLOW_MASTER_KEY", "new-master-key")
    monkeypatch.setenv("KIRANAFLOW_JWT_SECRET", "new-jwt-secret")
    monkeypatch.setenv("KIRANAFLOW_MASTER_KEY_PREVIOUS", "old-master-key")
    monkeypatch.setenv("KIRANAFLOW_JWT_SECRET_PREVIOUS", "old-jwt-secret")
    assert security.decrypt_webhook_secret(ciphertext) == "hook-secret"
    assert security.decode_operator_jwt(token)["sub"] == "u1"


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_no_default_admin_token_outside_local_development(monkeypatch, environment):
    monkeypatch.delenv("KIRANAFLOW_ADMIN_TOKEN", raising=False)
    monkeypatch.setenv("ENVIRONMENT", environment)
    assert security.verify_admin_token("kf_admin_dev_token") is False


def test_migrations_upgrade_roll_back_and_upgrade_again(tmp_path: Path):
    db = tmp_path / "migrate.db"
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{db.as_posix()}"}

    def alembic(*args: str) -> None:
        done = subprocess.run(
            [sys.executable, "-m", "alembic", *args], cwd=BACKEND_DIR, env=env, capture_output=True, text=True, timeout=120
        )
        assert done.returncode == 0, done.stderr

    def columns() -> set:
        with sqlite3.connect(db) as conn:
            return {row[1] for row in conn.execute("PRAGMA table_info(operator_users)")}

    alembic("upgrade", "head")
    assert "mfa_enabled" in columns()
    alembic("downgrade", "0005_capture_tokens")
    assert "mfa_enabled" not in columns() and "password_hash" in columns()
    alembic("upgrade", "head")
    alembic("downgrade", "base")
    alembic("upgrade", "head")
    assert "mfa_enabled" in columns()
