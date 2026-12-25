"""Plain-language reasons an applicant can act on, one per machine reason code."""

from __future__ import annotations

from typing import Iterable, List

_PHOTOS = "Please send new, clear photos taken inside the shop with the in-app camera."

REASONS = {
    "BLANK_OR_SOLID_IMAGE": f"A photo was blank. {_PHOTOS}",
    "SEVERE_BLUR_OR_EMPTY_FRAME": f"A photo was too blurred to read. {_PHOTOS}",
    "IMAGE_RESOLUTION_TOO_LOW": f"A photo was too small. {_PHOTOS}",
    "CORRUPT_OR_UNREADABLE_IMAGE": f"A photo file could not be opened. {_PHOTOS}",
    "EXTREME_ASPECT_RATIO_SCREENSHOT": f"A photo looked like a screenshot. {_PHOTOS}",
    "POSSIBLE_SCREENSHOT_OR_REENCODED": f"A photo may be a screenshot or a forwarded copy. {_PHOTOS}",
    "NON_STORE_IMAGE_DETECTED": f"A photo did not show a shop. {_PHOTOS}",
    "NON_STORE_DRAWN_OR_RENDERED": f"A picture looked drawn or computer-made rather than photographed. {_PHOTOS}",
    "NON_STORE_SCREEN_PHOTO": f"A photo appeared to be of a screen. {_PHOTOS}",
    "NON_STORE_SCREENSHOT": f"A photo looked like a screenshot. {_PHOTOS}",
    "NON_STORE_DOCUMENT_IMAGE": f"A photo showed a document instead of the shop. {_PHOTOS}",
    "NON_STORE_SELFIE_OR_PORTRAIT": f"A photo mainly showed a person. {_PHOTOS}",
    "NON_STORE_ANIMAL_DETECTED": f"A photo mainly showed an animal. {_PHOTOS}",
    "NON_STORE_OUTDOOR_OR_VEHICLE": f"A photo showed the street or a vehicle instead of the shop. {_PHOTOS}",
    "NON_STORE_EMPTY_OR_SURFACE": f"A photo showed an empty surface. {_PHOTOS}",
    "INSUFFICIENT_RETAIL_OBJECTS": "Too few goods were visible. Photograph the stocked shelves.",
    "INSUFFICIENT_SUPPLY_EVIDENCE": "Too few goods were visible. Photograph the stocked shelves.",
    "INSUFFICIENT_VALID_STORE_IMAGES": "Fewer than three usable shop photos were received.",
    "INVALID_STORE_EVIDENCE": f"The photos could not be accepted as evidence of the shop. {_PHOTOS}",
    "STORE_VERIFICATION_FAILED": "The shop could not be verified from the evidence sent.",
    "INTRA_BATCH_DUPLICATE_PHOTOS": "The same photo was sent more than once. Send different views of the shop.",
    "CROSS_BROKER_DUPLICATE_EVIDENCE": "These photos were already used in another application.",
    "INTERNET_SCRAPED_EVIDENCE": "A photo appears to come from the internet rather than your camera.",
    "SUSPICIOUS_SOURCE": "A photo appears to come from somewhere other than your camera.",
    "EDITED_IMAGE_SOFTWARE": "A photo was changed with editing software. Send the original.",
    "CAMERA_FINGERPRINT_MISMATCH": "The photos seem to come from different devices. Take them all on one phone.",
    "BATCH_TIMESTAMP_INCONSISTENCY": "The photos were taken at very different times. Take them in one visit.",
    "STALE_EVIDENCE": "The photos are old. Take new ones.",
    "FUTURE_EXIF_TIMESTAMP": "A photo carries a date in the future. Check your phone's date and take it again.",
    "LOCATION_MISMATCH_FRAUD": "The place where the photos were taken does not match the shop location given.",
    "STOCK_STAGING_MISMATCH": "The stock shown did not match the rest of the information.",
    "BANK_STATEMENT_TAMPER_SUSPECTED": "The bank statement may have been altered. Send the original from your bank.",
    "SUSPICIOUS_PDF_PRODUCER": "The bank statement was saved by editing software. Send the original from your bank.",
    "BANK_VS_VISION_REVENUE_DIVERGENCE": "The bank inflow and the stock seen do not agree. An officer will check this.",
    "PAYMENT_BILL_AMOUNT_MISMATCH": "The payment amount does not match the supplier bill.",
    "PAYMENT_BILL_DATE_MISMATCH": "The payment date does not fit the supplier bill.",
    "CRITICAL_FRAUD_TRUST_VETO": "The evidence did not pass verification.",
    "CRITICAL_FRAUD_TRUST_SCORE_ZERO": "The evidence did not pass verification.",
}

GENERIC = "Some of the evidence needs checking by a credit officer."


def explain(reason_codes: Iterable[str]) -> List[str]:
    """Sentences for the applicant, without repeats. Unknown codes get a general line."""
    lines = [REASONS.get(str(code).split(":")[0].strip().upper(), GENERIC) for code in reason_codes]
    return list(dict.fromkeys(lines))
