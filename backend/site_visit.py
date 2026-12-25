"""Officer site visits.

No image check can tell whether a real shop photo is the applicant's shop. So a loan can
be approved only on photos a logged-in officer took with the in-app camera, at a
recorded place. This says who vouches for the photos; it cannot prove they are honest.
A browser can be scripted, which is why the officer's name is kept and a different
person has to approve.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from accounts import mfa_required
from metadata_auditor import verify_location
from security import AuthContext, utcnow

# The approver confirms each of these after looking at the visit.
CHECKLIST = ("sign_matches_applicant", "stock_looks_real", "photos_show_one_shop")


def record(
    auth: AuthContext,
    *,
    capture_id: Optional[str],
    lat: Optional[float],
    lon: Optional[float],
    image_paths: List[str],
    filenames: List[str],
) -> Optional[Dict[str, Any]]:
    """Describe the visit behind an upload, or None when no officer claims one."""
    officer = auth.operator_user
    if officer is None or capture_id is None:
        return None
    problems = []
    if mfa_required() and not officer.mfa_enabled:
        problems.append("officer_has_no_second_factor")
    if lat is None or lon is None:
        problems.append("location_missing")
    elif not all(
        # Camera frames carry no EXIF, so a file with EXIF came from somewhere else.
        "live_capture_unverified" in verify_location(path, lat, lon, original_filename=name, live_capture=True)["flags"]
        for path, name in zip(image_paths, filenames)
    ):
        problems.append("photos_not_from_in_app_camera")
    return {
        "verified": not problems,
        "problems": problems,
        "officer_id": officer.id,
        "officer_name": officer.full_name,
        "latitude": lat,
        "longitude": lon,
        "captured_at": utcnow().isoformat(),
    }


def void(visit: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Photos that failed the checks prove nothing, so no later override can lean on them."""
    if not visit:
        return visit
    return {**visit, "verified": False, "problems": [*visit.get("problems", []), "photos_did_not_pass"]}


def is_verified(visit: Optional[Dict[str, Any]]) -> bool:
    return bool(visit and visit.get("verified"))
