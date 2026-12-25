"""Response models for an underwriting result."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, model_validator

from borrower import explain

from sizing import (
    ESTIMATE_LABEL,
)


# ── Pydantic response models ──────────────────────────────────────────────────
class PerImageResult(BaseModel):
    file: str
    detections: int
    shelf_density: float
    confidence_mean: float
    image_width: int
    image_height: int
    class_ids: List[int] = Field(default_factory=list)


class VisionFeatures(BaseModel):
    total_product_detections: int
    shelf_density_index: float
    inventory_value_proxy: int
    sku_diversity_proxy: int
    refill_signal_proxy: str
    images_analyzed: int
    calibration_note: str = "uncalibrated_unit_proxy_120_inr"
    category_value_breakdown: Dict[str, Any] = Field(default_factory=dict)
    per_image: List[PerImageResult]
    # Legacy-compatible fields
    total_products_detected: int
    total_bbox_area: int
    total_image_area: int
    overall_shelf_density_index: float
    avg_detections_per_image: float
    image_count: int


class ShapContribution(BaseModel):
    feature: str
    value: float
    raw_feature: Optional[str] = None
    shap_inr: Optional[float] = None


class GeoFeatures(BaseModel):
    location_tier: str
    geo_multiplier: float
    area_type: str
    competition_density: float
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    geo_source: str = "fallback"
    demand_score: float = 0.0
    population_density: float = 0.0
    node_density: float = 0.0
    poi_count: float = 0.0
    data_confidence: str = "low"
    city_name: Optional[str] = None


class RiskFlag(BaseModel):
    flag: str
    severity: str     # "low" | "medium" | "high" | "cleared"
    source: str       # e.g. "vision", "geo", "document", "system"


class RawMetadata(BaseModel):
    mode: str
    processed_images: int
    yolo_model: str
    lat: Optional[float] = None
    lon: Optional[float] = None


class PredictionResponse(BaseModel):
    # Core financials
    monthly_revenue: int
    net_cash_flow: int
    daily_sales_range: List[int]
    monthly_revenue_range: List[int]
    monthly_income_range: List[int]
    safe_loan_band: str
    recommended_loan_amount: int = 0
    confidence_score: float
    trust_score: float = 1.0
    ccc_tier: str
    ccc_value: float

    session_id: Optional[str] = None
    inventory_days: Optional[float] = None
    receivable_days: Optional[float] = None
    payable_days: Optional[float] = None

    # Geo
    location_tier: str
    geo_multiplier: float

    # Status & decisioning
    decision_status: str = "MANUAL_REVIEW"
    reason_codes: List[str] = Field(default_factory=list)
    # The same reasons in words an applicant can act on.
    borrower_explanation: List[str] = Field(default_factory=list)
    fraud_status: str
    review_route: str
    fraud_flags: List[str]
    exif_flags: List[str]
    duplicate_detected: bool

    # Structured data
    vision_features: VisionFeatures
    geo_features: GeoFeatures
    shap_contributions: List[ShapContribution]
    risk_flags: List[RiskFlag]
    raw_metadata: RawMetadata
    video_analysis: Optional[Dict[str, Any]] = None
    bank_analysis: Optional[Dict[str, Any]] = None
    payment_reconciliation: Optional[Dict[str, Any]] = None
    data_provenance: Dict[str, Any] = Field(default_factory=dict)

    # Credit sizing
    recommended_action: str = "MANUAL_REVIEW"
    estimate_label: str = ESTIMATE_LABEL
    loan_sizing: Optional[Dict[str, Any]] = None
    model_estimate: Optional[Dict[str, Any]] = None

    @model_validator(mode="after")
    def _explain_reasons(self) -> "PredictionResponse":
        if not self.borrower_explanation:
            self.borrower_explanation = explain(self.reason_codes)
        return self
