"""PDF Credit Underwriting & Forensic Report Generator (ReportLab)."""

from __future__ import annotations

import os
from io import BytesIO
from typing import Any, Dict, Optional

from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import (
    HRFlowable,
    Image as RLImage,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)


def generate_sanction_report(data: Dict[str, Any], storefront_image_path: Optional[str] = None) -> BytesIO:
    """Generate a factual, provenance-accurate PDF underwriting memo."""
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=letter,
        rightMargin=inch,
        leftMargin=inch,
        topMargin=inch,
        bottomMargin=inch,
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "TitleStyle",
        parent=styles["Heading1"],
        fontName="Helvetica-Bold",
        fontSize=20,
        textColor=colors.HexColor("#1e293b"),
        spaceAfter=10,
    )
    h2_style = ParagraphStyle(
        "H2Style",
        parent=styles["Heading2"],
        fontName="Helvetica-Bold",
        fontSize=13,
        textColor=colors.HexColor("#0f172a"),
        spaceBefore=14,
        spaceAfter=6,
    )
    normal_style = ParagraphStyle(
        "NormalStyle",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=10,
        textColor=colors.HexColor("#334155"),
        spaceAfter=4,
        leading=14,
    )

    saffron = colors.HexColor("#f54e00")
    navy = colors.HexColor("#1e293b")
    emerald = colors.HexColor("#10b981")
    red = colors.HexColor("#ef4444")

    elements = []

    elements.append(Paragraph("<b>KiranaFlow AI</b>: Credit Underwriting &amp; Forensic Report", title_style))
    elements.append(HRFlowable(width="100%", color=navy, thickness=2, spaceAfter=14))

    decision_status = str(data.get("decision_status") or "")
    route = str(data.get("review_route") or "Manual Review")
    if decision_status.startswith("REJECTED") or route in ("Rejected", "Flagged"):
        status_color = red
        display_status = decision_status or route.upper()
    elif route == "Auto Approved" or decision_status == "AUTO_APPROVE":
        status_color = emerald
        display_status = "AUTO APPROVED"
    else:
        status_color = navy
        display_status = "MANUAL REVIEW"

    band = str(data.get("safe_loan_band", "INELIGIBLE"))
    conf = f"{float(data.get('confidence_score', 0.0)) * 100:.0f}%"
    trust = f"{float(data.get('trust_score', 1.0)) * 100:.0f}%"

    header_data = [
        [
            Paragraph(f"<font color='white'><b>STATUS: {display_status}</b></font>", normal_style),
            Paragraph(f"<b>Loan Eligibility:</b><br/><font size=13><b>{band}</b></font>", normal_style),
            Paragraph(f"<b>Confidence / Trust:</b><br/><font size=13><b>{conf} / {trust}</b></font>", normal_style),
        ]
    ]

    header_table = Table(header_data, colWidths=[2.3 * inch, 2.1 * inch, 2.1 * inch])
    header_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (0, 0), status_color),
                ("TEXTCOLOR", (0, 0), (0, 0), colors.white),
                ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
                ("TOPPADDING", (0, 0), (-1, -1), 10),
                ("BOX", (0, 0), (-1, -1), 1, colors.lightgrey),
                ("GRID", (0, 0), (-1, -1), 1, colors.lightgrey),
            ]
        )
    )
    elements.append(header_table)
    elements.append(Spacer(1, 16))

    # ── Section 1: Assessment & Location Provenance ───────────────────────────
    elements.append(Paragraph("Section 1: Assessment &amp; Location Context", h2_style))
    elements.append(HRFlowable(width="100%", color=saffron, thickness=1, spaceAfter=8))

    geo = data.get("geo_features", {})
    provenance = data.get("data_provenance", {})
    lat = geo.get("latitude")
    lon = geo.get("longitude")
    coords = f"{lat:.4f}, {lon:.4f}" if lat is not None and lon is not None else "Not Provided"

    identity_info = [
        ["Session / Ref ID:", str(data.get("session_id") or "N/A")],
        ["Declared GPS:", coords],
        ["Location Tier:", str(geo.get("location_tier", "Unknown")).upper()],
        ["Geo Source:", str(provenance.get("geo_source", "unknown")).upper()],
        ["Calibration Status:", str(provenance.get("calibration_status", "uncalibrated_proxy"))],
    ]

    if storefront_image_path and os.path.exists(storefront_image_path):
        try:
            img = RLImage(storefront_image_path, width=2.2 * inch, height=2.2 * inch)
            img.hAlign = "RIGHT"
            id_main_table = Table(
                [
                    [
                        Table(
                            identity_info,
                            colWidths=[1.5 * inch, 2.5 * inch],
                            style=[
                                ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
                                ("TEXTCOLOR", (0, 0), (-1, -1), colors.HexColor("#334155")),
                                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                            ],
                        ),
                        img,
                    ]
                ],
                colWidths=[4.1 * inch, 2.4 * inch],
            )
            elements.append(id_main_table)
        except Exception:
            elements.append(Table(identity_info, colWidths=[2.0 * inch, 4.5 * inch]))
    else:
        elements.append(Table(identity_info, colWidths=[2.0 * inch, 4.5 * inch]))

    elements.append(Spacer(1, 14))

    # ── Section 2: Quantitative Signals ───────────────────────────────────────
    elements.append(Paragraph("Section 2: Multi-Modal Underwriting Signals", h2_style))
    elements.append(HRFlowable(width="100%", color=saffron, thickness=1, spaceAfter=8))

    vis = data.get("vision_features", {})
    daily_sales = data.get("daily_sales_range", [0, 0])
    sales_str = f"Rs {daily_sales[0]:,} - Rs {daily_sales[1]:,}" if len(daily_sales) == 2 else "N/A"

    deep_dive_data = [
        ["1. Visual Audit (YOLOv8)", ""],
        ["Total Detections:", str(vis.get("total_product_detections", 0))],
        ["Shelf Density Index:", f"{float(vis.get('shelf_density_index', 0.0)) * 100:.1f}%"],
        ["SKU Diversity Proxy:", str(vis.get("sku_diversity_proxy", 0))],
        ["Inventory Proxy (Uncalibrated):", f"Rs {int(vis.get('inventory_value_proxy', 0)):,}"],
        ["Refill Signal:", str(vis.get("refill_signal_proxy", "Unknown"))],
        ["2. Geo-Spatial Intel", ""],
        ["Location Multiplier:", f"{float(geo.get('geo_multiplier', 1.0)):.2f}x"],
        ["Nearby Competitors:", str(geo.get("competition_density", 0))],
        ["3. Revenue & Cash Flow", ""],
        ["Estimated Daily Sales:", sales_str],
        ["Estimated Monthly Revenue:", f"Rs {int(data.get('monthly_revenue', 0)):,}"],
        ["Net Cash Flow:", f"Rs {int(data.get('net_cash_flow', 0)):,}"],
        ["CCC Tier / Value:", f"{str(data.get('ccc_tier', 'N/A')).upper()} ({float(data.get('ccc_value', 0.0)):.1f} days)"],
    ]

    dd_table = Table(deep_dive_data, colWidths=[2.6 * inch, 3.9 * inch])
    dd_table.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f8fafc")),
                ("BACKGROUND", (0, 6), (-1, 6), colors.HexColor("#f8fafc")),
                ("BACKGROUND", (0, 9), (-1, 9), colors.HexColor("#f8fafc")),
                ("TEXTCOLOR", (0, 0), (-1, -1), colors.HexColor("#334155")),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    elements.append(dd_table)
    elements.append(Spacer(1, 14))

    # ── Section 3: Truth-Layer & Fraud Audit ──────────────────────────────────
    elements.append(Paragraph("Section 3: Forensic Fraud &amp; Truth-Layer Audit", h2_style))
    elements.append(HRFlowable(width="100%", color=saffron, thickness=1, spaceAfter=8))

    fraud_flags = [f for f in (data.get("fraud_flags") or []) if "no fraud" not in f.lower()]
    reason_codes = data.get("reason_codes") or []

    if not fraud_flags and not reason_codes:
        elements.append(Paragraph("<font color='green'><b>Primary Flags:</b> None detected. Signals nominal.</font>", normal_style))
    else:
        elements.append(Paragraph("<font color='red'><b>Detected Risk Flags &amp; Reason Codes:</b></font>", normal_style))
        for flag in fraud_flags:
            elements.append(Paragraph(f"• {flag}", normal_style))
        for code in reason_codes:
            if code not in fraud_flags:
                elements.append(Paragraph(f"• [{code}]", normal_style))

    elements.append(Spacer(1, 8))

    ocr_status = str(provenance.get("ocr_status") or "not_provided")
    bank_status = str(provenance.get("bank_parser_status") or "not_provided")
    video_status = str(provenance.get("video_status") or "not_provided")

    truth_layer = [
        ["Document & Media Provenance", "Status"],
        ["Supplier Bill OCR:", ocr_status],
        ["Bank Statement Parser:", bank_status],
        ["Shop Video Audit:", video_status],
        ["Evidence Duplication:", "FAILED (Duplicate detected)" if data.get("duplicate_detected") else "Passed (Unique)"],
        ["EXIF Provenance Flags:", ", ".join(data.get("exif_flags") or []) or "Passed"],
    ]
    tl_table = Table(truth_layer, colWidths=[2.5 * inch, 4.0 * inch])
    tl_table.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f8fafc")),
                ("TEXTCOLOR", (0, 0), (-1, -1), colors.HexColor("#334155")),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    elements.append(tl_table)
    elements.append(Spacer(1, 14))

    # ── Section 4: Final Decision Summary ─────────────────────────────────────
    elements.append(Paragraph("Section 4: Underwriting Recommendation", h2_style))
    elements.append(HRFlowable(width="100%", color=saffron, thickness=1, spaceAfter=8))

    if decision_status == "REJECTED_INVALID_EVIDENCE":
        exec_summary = (
            "Application rejected due to invalid or insufficient physical store supply evidence. "
            "No revenue or credit exposure has been modeled."
        )
    elif decision_status == "REJECTED_FRAUD" or route == "Rejected":
        exec_summary = (
            "Application blocked due to critical forensic fraud flags (such as duplicate evidence, "
            "location spoofing, internet-scraped images, or video context mismatch). Recommended loan is gated to Rs 0."
        )
    elif route == "Auto Approved" or decision_status == "AUTO_APPROVE":
        exec_summary = (
            "Automated pre-approval generated based on consistent store visual evidence, verified metadata provenance, "
            "and supportive cash conversion cycle. Subject to lender policy calibration notice."
        )
    else:
        exec_summary = (
            "Manual credit review recommended. Supporting evidence requires analyst verification of flagged metadata, "
            "document provenance, or working-capital discrepancies before sanctioning."
        )

    elements.append(Paragraph(f"<b>Executive Summary:</b> {exec_summary}", normal_style))
    elements.append(Spacer(1, 20))
    elements.append(
        Paragraph(
            "<font size=8 color='grey'><i>Generated by KiranaFlow AI Underwriting Engine. "
            "Proxy valuations and baseline ML scores are decision-support signals until calibrated on portfolio repayment outcomes.</i></font>",
            normal_style,
        )
    )

    doc.build(elements)
    buffer.seek(0)
    return buffer
