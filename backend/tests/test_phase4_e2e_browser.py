"""Phase 4 E2E Browser Verification Suite: Live Next.js UI + FastAPI Backend + SQLite DB."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from PIL import Image
from playwright.sync_api import sync_playwright

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
FRONTEND_DIR = ROOT_DIR / "frontend"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


def _wait_http(url: str, proc: subprocess.Popen, timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    last_err = None
    while time.time() < deadline:
        if proc.poll() is not None:
            out = proc.stdout.read().decode("utf-8", errors="ignore") if proc.stdout else ""
            raise RuntimeError(f"Process for {url} exited early ({proc.returncode}): {out}")
        try:
            r = httpx.get(url, timeout=2.0, trust_env=False)
            if r.status_code == 200:
                return
            last_err = f"status={r.status_code}"
        except Exception as e:
            last_err = e
        time.sleep(0.4)
    out = ""
    if proc.poll() is not None and proc.stdout:
        out = proc.stdout.read().decode("utf-8", errors="ignore")
    raise RuntimeError(f"Service at {url} did not become ready in {timeout}s (last={last_err}) {out}")


def test_phase4_full_b2b_portal_e2e_browser(tmp_path: Path):
    """Spins up real FastAPI + Next.js production servers and drives Chromium across all Phase 4 pages."""
    assert (FRONTEND_DIR / ".next").exists(), "Run npm run build before browser E2E test"

    if _port_in_use(8000):
        pytest.skip("Port 8000 already bound on host; skipping conflicting E2E server test")

    fe_port = _free_port()
    db_file = tmp_path / "e2e_kiranaflow.db"
    env_be = os.environ.copy()
    env_be["DATABASE_URL"] = f"sqlite:///{db_file.as_posix()}"
    env_be["PYTHONUNBUFFERED"] = "1"
    env_be["CORS_ALLOWED_ORIGINS"] = f"http://127.0.0.1:{fe_port}"

    be_proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "api:app", "--host", "127.0.0.1", "--port", "8000"],
        cwd=str(BACKEND_DIR),
        env=env_be,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    next_bin = FRONTEND_DIR / "node_modules" / "next" / "dist" / "bin" / "next"
    fe_proc = subprocess.Popen(
        ["node", str(next_bin), "start", "-H", "127.0.0.1", "-p", str(fe_port)],
        cwd=str(FRONTEND_DIR),
        env=os.environ.copy(),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )

    try:
        _wait_http("http://127.0.0.1:8000/health", be_proc, timeout=45.0)
        _wait_http(f"http://127.0.0.1:{fe_port}/", fe_proc, timeout=30.0)

        # Create 3 blank images that deterministically trigger Stage-1 Integrity HTTP 422
        blank_imgs = []
        for i in range(3):
            p = tmp_path / f"blank_{i}.jpg"
            Image.new("RGB", (640, 480), color=(255, 255, 255)).save(p, format="JPEG")
            blank_imgs.append(str(p))

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()

            page_errors = []
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            # 1. Landing -> B2B API Console
            page.goto(f"http://127.0.0.1:{fe_port}/", wait_until="networkidle")
            page.get_by_role("link", name="B2B API Console").click()
            page.wait_for_url(f"http://127.0.0.1:{fe_port}/console")

            # Verify no demo lies in header health check
            page.wait_for_timeout(800)
            body_txt = page.inner_text("body")
            assert "Demo Mode Active" not in body_txt

            # Fill admin token, create tenant & mint sandbox key, activate in workstation
            page.get_by_role("button", name="Fill Local Dev Token").click()
            page.get_by_placeholder("Organization Name (e.g. FinBridge NBFC)").fill("E2E Retail NBFC")
            page.get_by_role("button", name="Create Tenant").click()
            page.get_by_text("Created tenant E2E Retail NBFC").wait_for(timeout=10000)

            page.locator("select").nth(3).select_option("test")
            page.get_by_role("button", name="Generate API Key").click()
            page.get_by_text("Copy Secret Now").wait_for(timeout=10000)
            page.get_by_role("button", name="Activate in Workstation").click()
            page.get_by_text("Usage & Billing Meter").wait_for()
            page.get_by_text("Monthly Billable Quota").wait_for(timeout=10000)

            # 2. Underwrite page: check preview pin -> lock Pune GPS -> 422 Gatekeeper card
            page.goto(f"http://127.0.0.1:{fe_port}/underwrite", wait_until="networkidle")
            assert "/v1/assessments (Persisted DB)" in page.inner_text("body")
            page.get_by_text("PREVIEW ONLY (CLICK MAP)").wait_for(timeout=10000)
            assert "1.45x" not in page.inner_text("body")

            page.get_by_role("button", name="Use Pune").click()
            page.get_by_text("GPS LOCKED").wait_for(timeout=5000)
            page.get_by_text("GPS attached: 18.5204, 73.8567").wait_for()

            # Upload 3 blank images and submit
            file_inputs = page.locator("input[type='file']")
            file_inputs.nth(0).set_input_files(blank_imgs)
            page.get_by_role("button", name="Run Assessment").click()

            page.get_by_text("Stage-1 Gatekeeper Rejected Upload (HTTP 422)").wait_for(timeout=15000)
            assert "BLANK_OR_SOLID_IMAGE" in page.inner_text("body")

            # 3. Portfolio & Dashboard & Audit live DB pages
            page.goto(f"http://127.0.0.1:{fe_port}/dashboard", wait_until="networkidle")
            page.get_by_text("Connected · B2B DB").wait_for(timeout=10000)
            page.get_by_text("Live System Health").wait_for()
            assert "NO BINARY" in page.inner_text("body") or "OK" in page.inner_text("body")

            page.goto(f"http://127.0.0.1:{fe_port}/portfolio", wait_until="networkidle")
            page.get_by_text("live B2B database").wait_for(timeout=10000)
            page.get_by_text("INELIGIBLE").wait_for()

            page.goto(f"http://127.0.0.1:{fe_port}/audit", wait_until="networkidle")
            page.get_by_text("live B2B audit_logs table").wait_for(timeout=10000)
            page.get_by_text("assessment.rejected_invalid_evidence").wait_for()

            assert page_errors == [], f"Uncaught browser errors: {page_errors}"
            browser.close()
    finally:
        for proc in (fe_proc, be_proc):
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
