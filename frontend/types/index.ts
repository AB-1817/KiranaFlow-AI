/**
 * KiranaFlow AI — TypeScript interfaces matching the real backend /predict, /health & /v1 schemas.
 */

export interface PerImageResult {
  file: string
  detections: number
  shelf_density: number
  confidence_mean: number
  image_width: number
  image_height: number
  class_ids?: number[]
}

export interface VisionFeatures {
  total_product_detections: number
  shelf_density_index: number
  inventory_value_proxy: number
  sku_diversity_proxy: number
  refill_signal_proxy: string
  images_analyzed: number
  calibration_note?: string
  category_value_breakdown?: Record<string, any>
  per_image: PerImageResult[]
  total_products_detected: number
  total_bbox_area: number
  total_image_area: number
  overall_shelf_density_index: number
  avg_detections_per_image: number
  image_count: number
}

export interface GeoFeatures {
  location_tier: string
  geo_multiplier: number
  area_type: string
  competition_density: number
  latitude: number | null
  longitude: number | null
  geo_source?: 'live' | 'cached' | 'fallback' | string
  demand_score?: number
  population_density?: number
  node_density?: number
  poi_count?: number
  data_confidence?: string
  city_name?: string | null
}

export interface ShapContribution {
  feature: string
  value: number
  raw_feature?: string | null
  shap_inr?: number | null
}

export interface RiskFlag {
  flag: string
  severity: 'low' | 'medium' | 'high' | 'cleared'
  source: string
}

export interface RawMetadata {
  mode: string
  processed_images: number
  yolo_model: string
  lat: number | null
  lon: number | null
}

export interface BankAnalysis {
  pages: number
  transaction_count?: number
  estimated_transactions?: number
  upi_transaction_count?: number
  credit_count?: number
  debit_count?: number
  total_credits?: number
  total_debits?: number
  estimated_monthly_inflow?: number
  date_span_days?: number
  text_length?: number
  parsed: boolean
  status: string
}

export interface PaymentReconciliation {
  status: 'not_provided' | 'matched' | 'mismatch' | 'insufficient_data' | 'ocr_binary_missing' | string
  bill_date?: string | null
  payment_date?: string | null
}

export interface DataProvenance {
  geo_source?: string
  ocr_status?: string
  bank_parser_status?: string
  payment_reconciliation?: string
  video_status?: string
  vision_model?: string
  gatekeeper_backends?: Record<string, any>
  attribution_mode?: 'tree_shap' | 'heuristic_proxy' | 'none_rejected' | string
  shap_base_value?: number | null
  calibration_status?: string
  calibration_multiplier?: number
  calibration_samples?: number
  vision_valuation_mode?: string
  bank_tamper_suspected?: boolean
  bank_balance_continuity_ok?: boolean | null
  faces_blurred?: number
  consent_granted?: boolean
  consent_id?: string | null
}

export interface LoanSizing {
  label: string
  monthly_revenue: number
  net_monthly_income: number
  monthly_instalment: number
  recommended_loan_amount: number
  revenue_basis: string
  assumptions: {
    stock_value: number
    turnover_days: number
    bank_monthly_inflow: number | null
    store_category: string
    margin: number
    annual_interest_rate: number
    tenure_months: number
    trust_score: number
    location_cap_applied: boolean
  }
}

export interface PredictionResponse {
  recommended_action?: string
  estimate_label?: string
  site_visit?: { verified: boolean; problems: string[]; officer_name?: string; captured_at?: string } | null
  site_visit_required?: boolean
  loan_sizing?: LoanSizing | null
  // Core financials
  monthly_revenue: number
  net_cash_flow: number
  daily_sales_range: [number, number]
  monthly_revenue_range: [number, number]
  monthly_income_range: [number, number]
  safe_loan_band: string
  recommended_loan_amount?: number
  confidence_score: number
  trust_score?: number
  ccc_tier: string
  ccc_value?: number
  session_id?: string
  assessment_id?: string
  external_ref_id?: string | null
  is_sandbox?: boolean
  inventory_days?: number
  receivable_days?: number
  payable_days?: number
  // Geo
  location_tier: string
  geo_multiplier: number
  // Decisioning & status
  decision_status?: 'AUTO_APPROVE' | 'MANUAL_REVIEW' | 'REJECTED_FRAUD' | 'REJECTED_INVALID_EVIDENCE' | string
  reason_codes?: string[]
  borrower_explanation?: string[]
  fraud_status: string
  review_route: string
  fraud_flags: string[]
  exif_flags?: string[]
  duplicate_detected?: boolean
  // Structured data
  vision_features: VisionFeatures
  geo_features: GeoFeatures
  shap_contributions: ShapContribution[]
  risk_flags: RiskFlag[]
  raw_metadata?: RawMetadata
  video_analysis?: Record<string, any> | null
  bank_analysis?: BankAnalysis | null
  payment_reconciliation?: PaymentReconciliation | null
  data_provenance?: DataProvenance
}

export interface HealthStatus {
  status: string
  yolo_available: boolean
  model_loaded: boolean
  model_file_present?: boolean
  model_path: string | null
  pkl_model_loaded: boolean
  geo_available: boolean
  fraud_available: boolean
  ocr_available: boolean
  ocr_module_loaded?: boolean
  auditor_available: boolean
  fusion_available: boolean
  bank_parser_available?: boolean
  pdf_available: boolean
  gatekeeper?: {
    siglip_loaded?: boolean
    siglip_cached?: boolean
    coco_loaded?: boolean
    coco_weights_present?: boolean
  }
}

export interface GatekeeperRejectionDetail {
  error?: string
  message?: string
  reason_codes?: string[]
  borrower_explanation?: string[]
  per_image?: Array<{
    file?: string
    passed?: boolean
    reason_codes?: string[]
    borrower_explanation?: string[]
  }>
}

export interface UploadedFile {
  file: File
  preview?: string
  /** Set only on photos taken with the in-app camera. */
  captureToken?: string
}

export interface FlashcardData {
  id: string
  title: string
  category: string
  severity: 'high' | 'medium' | 'low'
  detectedSignal: {
    label: string
    value: string
    imageSrc?: string
  }
  conflictingReality: {
    label: string
    value: string
    imageSrc?: string
  }
  logicBreakdown: string
  proTip: string[]
}

export interface TenantInfo {
  id: string
  name: string
  business_type: string
  plan_tier: string
  monthly_quota: number
  status: string
  created_at: string
}

export interface ApiKeyInfo {
  key_id: string
  tenant_id: string
  name: string
  key_prefix: string
  environment: 'live' | 'test' | string
  scopes: string[]
  rate_limit_rpm: number
  is_active: boolean
  expires_at: string | null
  last_used_at: string | null
  created_at: string
  api_key?: string // Returned ONCE on creation
}

export interface WebhookInfo {
  webhook_id: string
  tenant_id?: string
  url: string
  events: string[]
  is_active: boolean
  signing_secret?: string // Returned ONCE on creation
  created_at: string
}

export interface UsageMetricsResponse {
  tenant_id: string
  plan_tier: string
  monthly_quota: number
  used_this_month: number
  remaining_quota: number
  sandbox_calls: number
  total_recorded_events: number
  avg_latency_ms: number
  by_decision_status: Record<string, number>
  recent_events: Array<{
    id: number
    endpoint: string
    assessment_id: string | null
    status_code: number
    billable_units: number
    is_sandbox: boolean
    latency_ms: number
    created_at: string | null
  }>
}

export interface B2BAuditLogEntry {
  id: number
  actor_type: string
  actor_id: string
  action: string
  resource_type: string
  resource_id: string
  details: Record<string, any>
  created_at: string | null
}

export interface OperatorUserInfo {
  user_id: string
  tenant_id: string | null
  email: string
  full_name: string
  role: 'viewer' | 'credit_analyst' | 'senior_underwriter' | 'tenant_admin' | 'platform_admin' | string
  is_active?: boolean
  scopes?: string[]
  last_login_at?: string | null
  created_at?: string
}

export interface OverrideRequestInfo {
  request_id: string
  assessment_id: string
  proposed_status: 'AUTO_APPROVE' | 'MANUAL_REVIEW' | 'REJECTED_FRAUD' | string
  notes: string
  status: 'pending' | 'approved' | 'rejected' | string
  requested_by_actor_id: string
  requested_by_role: string
  reviewed_by_actor_id: string | null
  review_notes: string | null
  created_at: string
  reviewed_at: string | null
}
