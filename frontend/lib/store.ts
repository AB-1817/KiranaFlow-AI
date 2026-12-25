/**
 * KiranaFlow AI — browser-tab workspace store.
 * Credentials and keyless demo history live in sessionStorage, so closing the tab clears them.
 * The platform admin token is never stored.
 */

import { PredictionResponse } from '@/types'

export interface StoredAssessment {
  id: string
  timestamp: string
  result: PredictionResponse
}

export interface AuditEvent {
  timestamp: string
  caseId: string
  event: string
  details: string
  status: 'completed' | 'flagged'
}

export interface B2BCredentials {
  apiKey: string
  tenantId: string
  operatorToken?: string
  operatorEmail?: string
  operatorRole?: string
}

const ASSESSMENTS_KEY = 'kf_assessments'
const AUDIT_KEY = 'kf_audit'
const B2B_CREDS_KEY = 'kf_b2b_creds'

const EMPTY_CREDS: B2BCredentials = {
  apiKey: '',
  tenantId: '',
  operatorToken: '',
  operatorEmail: '',
  operatorRole: '',
}

// Older versions kept tokens and borrower results in localStorage.
function removeLegacyStorage() {
  for (const key of [B2B_CREDS_KEY, ASSESSMENTS_KEY, AUDIT_KEY]) localStorage.removeItem(key)
}

function isExpired(jwt: string): boolean {
  try {
    const payload = jwt.split('.')[1].replace(/-/g, '+').replace(/_/g, '/')
    return Number(JSON.parse(atob(payload)).exp) * 1000 <= Date.now()
  } catch {
    return true
  }
}

export function loadB2BCredentials(): B2BCredentials {
  if (typeof window === 'undefined') return { ...EMPTY_CREDS }
  removeLegacyStorage()
  let creds = { ...EMPTY_CREDS }
  try {
    const parsed = JSON.parse(sessionStorage.getItem(B2B_CREDS_KEY) || '{}')
    for (const key of Object.keys(EMPTY_CREDS) as (keyof B2BCredentials)[]) {
      if (typeof parsed[key] === 'string') creds[key] = parsed[key]
    }
  } catch {
    return creds
  }
  if (creds.operatorToken && isExpired(creds.operatorToken)) {
    creds = { ...creds, operatorToken: '', operatorEmail: '', operatorRole: '' }
  }
  return creds
}

export function saveB2BCredentials(creds: Partial<B2BCredentials>): B2BCredentials {
  const next = { ...loadB2BCredentials(), ...creds }
  if (typeof window !== 'undefined') {
    sessionStorage.setItem(B2B_CREDS_KEY, JSON.stringify(next))
  }
  return next
}

function nextCaseId(existing: StoredAssessment[], result: PredictionResponse): string {
  if (result.assessment_id) return result.assessment_id
  const year = new Date().getFullYear()
  const next = (existing.length + 1).toString().padStart(4, '0')
  return `KF-${year}-${next}`
}

export function normalizeV1AssessmentToStored(item: any): StoredAssessment {
  const estBand: [number, number] = item.estimated_revenue_band ?? [0, 0]
  const incBand: [number, number] = item.net_income_band ?? [0, 0]
  const res: PredictionResponse = {
    assessment_id: item.assessment_id,
    session_id: item.assessment_id,
    external_ref_id: item.external_ref_id,
    is_sandbox: item.is_sandbox,
    monthly_revenue: Number(item.monthly_revenue ?? 0),
    net_cash_flow: Number(item.net_cash_flow ?? 0),
    daily_sales_range: [Math.floor(estBand[0] / 30), Math.floor(estBand[1] / 30)],
    monthly_revenue_range: estBand,
    monthly_income_range: incBand,
    safe_loan_band: item.recommended_loan_band ?? 'INELIGIBLE',
    recommended_loan_amount: Number(item.recommended_loan_amount ?? 0),
    confidence_score: Number(item.confidence_score ?? 0),
    trust_score: Number(item.trust_score ?? 0),
    ccc_tier: item.ccc_tier ?? 'N/A',
    ccc_value: Number(item.ccc_days ?? 0),
    location_tier: item.location_tier ?? 'unknown',
    geo_multiplier: Number(item.geo_multiplier ?? 1),
    decision_status: item.decision_status,
    reason_codes: item.reason_codes ?? [],
    fraud_status: item.fraud_status ?? 'Manual Review',
    review_route:
      item.review_route ??
      (item.decision_status === 'AUTO_APPROVE'
        ? 'Auto Approved'
        : item.decision_status?.startsWith('REJECTED_')
          ? 'Rejected'
          : 'Manual Review'),
    fraud_flags: item.fraud_flags ?? [],
    exif_flags: item.exif_flags ?? [],
    duplicate_detected: Boolean(item.duplicate_detected),
    vision_features: item.vision_features ?? {
      total_product_detections: 0,
      shelf_density_index: 0,
      inventory_value_proxy: 0,
      sku_diversity_proxy: 0,
      refill_signal_proxy: 'unknown',
      images_analyzed: 0,
      per_image: [],
      total_products_detected: 0,
      total_bbox_area: 0,
      total_image_area: 0,
      overall_shelf_density_index: 0,
      avg_detections_per_image: 0,
      image_count: 0,
    },
    geo_features: item.geo_features ?? {
      location_tier: item.location_tier ?? 'unknown',
      geo_multiplier: Number(item.geo_multiplier ?? 1),
      area_type: 'unknown',
      competition_density: 0,
      latitude: null,
      longitude: null,
    },
    shap_contributions: item.shap_contributions ?? [],
    risk_flags: item.risk_flags ?? [],
    data_provenance: item.data_provenance ?? {},
    bank_analysis: item.bank_analysis ?? null,
    payment_reconciliation: item.payment_reconciliation ?? null,
    video_analysis: item.video_analysis ?? null,
  }
  return {
    id: item.assessment_id,
    timestamp: item.created_at || new Date().toISOString(),
    result: res,
  }
}

export function loadAssessments(): StoredAssessment[] {
  if (typeof window === 'undefined') return []
  try {
    return JSON.parse(sessionStorage.getItem(ASSESSMENTS_KEY) || '[]')
  } catch {
    return []
  }
}

export function saveAssessment(result: PredictionResponse): StoredAssessment {
  const existing = loadAssessments()
  const entry: StoredAssessment = {
    id: nextCaseId(existing, result),
    timestamp: new Date().toISOString(),
    result,
  }
  sessionStorage.setItem(ASSESSMENTS_KEY, JSON.stringify([entry, ...existing].slice(0, 100)))

  const auditEvents = buildAuditEvents(entry.id, result)
  const existingAudit = loadAuditEvents()
  sessionStorage.setItem(AUDIT_KEY, JSON.stringify([...auditEvents, ...existingAudit].slice(0, 500)))

  return entry
}

export function loadAuditEvents(): AuditEvent[] {
  if (typeof window === 'undefined') return []
  try {
    return JSON.parse(sessionStorage.getItem(AUDIT_KEY) || '[]')
  } catch {
    return []
  }
}

export function clearStore() {
  if (typeof window === 'undefined') return
  sessionStorage.removeItem(ASSESSMENTS_KEY)
  sessionStorage.removeItem(AUDIT_KEY)
}

function ts(offsetSeconds = 0): string {
  const d = new Date(Date.now() - offsetSeconds * 1000)
  return d.toISOString().replace('T', ' ').slice(0, 19)
}

function buildAuditEvents(caseId: string, r: PredictionResponse): AuditEvent[] {
  const vf = r.vision_features
  const prov = r.data_provenance ?? {}
  const evidenceParts = [`${vf.images_analyzed ?? vf.image_count} store photos`]
  if (r.bank_analysis?.parsed) {
    evidenceParts.push(`Bank PDF (${r.bank_analysis.transaction_count ?? 0} txns)`)
  } else if (prov.bank_parser_status && prov.bank_parser_status !== 'not_provided') {
    evidenceParts.push(`Bank PDF (${prov.bank_parser_status})`)
  }
  if (prov.ocr_status && prov.ocr_status !== 'not_provided') {
    evidenceParts.push(`Supplier Bill OCR (${prov.ocr_status})`)
  }
  if (r.payment_reconciliation?.status && r.payment_reconciliation.status !== 'not_provided') {
    evidenceParts.push(`Receipt recon (${r.payment_reconciliation.status})`)
  }

  const hasRiskFlag = r.fraud_flags.some(
    (f) => !f.toLowerCase().includes('no fraud') && !f.toLowerCase().includes('incomplete') && !f.toLowerCase().includes('unverified')
  )

  return [
    {
      timestamp: ts(0),
      caseId,
      event: 'Assessment Complete',
      details: `Decision: ${r.decision_status ?? r.review_route} · Trust: ${((r.trust_score ?? 1) * 100).toFixed(0)}% · Confidence: ${(r.confidence_score * 100).toFixed(0)}% · Loan: ${r.safe_loan_band}`,
      status: r.review_route === 'Flagged' || r.review_route === 'Rejected' ? 'flagged' : 'completed',
    },
    {
      timestamp: ts(5),
      caseId,
      event: 'Fraud & Metadata Audit',
      details: r.fraud_flags[0] ?? 'No fraud indicators detected',
      status: hasRiskFlag || r.duplicate_detected ? 'flagged' : 'completed',
    },
    {
      timestamp: ts(10),
      caseId,
      event: 'Geo Intelligence Resolved',
      details: `Source: ${r.geo_features.geo_source ?? prov.geo_source ?? 'fallback'} · City: ${r.geo_features.city_name ?? 'auto'} · Tier: ${r.geo_features.location_tier} (${r.geo_features.geo_multiplier.toFixed(2)}×)`,
      status: 'completed',
    },
    {
      timestamp: ts(18),
      caseId,
      event: 'ML Scoring & SHAP Completed',
      details: `Mode: ${prov.attribution_mode ?? 'tree_shap'} · Revenue: ₹${(r.monthly_revenue / 1000).toFixed(0)}K · Cash flow: ₹${(r.net_cash_flow / 1000).toFixed(0)}K`,
      status: 'completed',
    },
    {
      timestamp: ts(25),
      caseId,
      event: 'YOLO Inference Completed',
      details: `${vf.total_product_detections} products detected across ${vf.images_analyzed ?? vf.image_count} images · Shelf density: ${(vf.shelf_density_index * 100).toFixed(1)}%`,
      status: 'completed',
    },
    {
      timestamp: ts(30),
      caseId,
      event: 'Evidence Uploaded',
      details: evidenceParts.join(' · '),
      status: 'completed',
    },
  ]
}
