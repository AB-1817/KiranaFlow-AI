/**
 * KiranaFlow AI — Frontend API client (/predict, /health & /v1 B2B endpoints)
 */

import {
  ApiKeyInfo,
  B2BAuditLogEntry,
  GatekeeperRejectionDetail,
  HealthStatus,
  LoanSizing,
  OperatorUserInfo,
  OverrideRequestInfo,
  PredictionResponse,
  TenantInfo,
  UsageMetricsResponse,
  WebhookInfo,
} from '@/types'

export const API_BASE_URL = process.env.NEXT_PUBLIC_API_URL || 'http://localhost:8000'

function buildCredentialHeaders(tokenOrKey: string): Record<string, string> {
  const clean = tokenOrKey.trim()
  if (!clean) return {}
  if (clean.startsWith('kf_live_') || clean.startsWith('kf_test_')) {
    return { 'X-API-Key': clean }
  }
  return { Authorization: `Bearer ${clean}` }
}

export class ApiRequestError extends Error {
  status: number
  detail: GatekeeperRejectionDetail | null
  reasonCodes: string[]

  constructor(message: string, status: number, detail: GatekeeperRejectionDetail | null = null) {
    super(message)
    this.name = 'ApiRequestError'
    this.status = status
    this.detail = detail
    this.reasonCodes = detail?.reason_codes ?? []
  }
}

async function parseErrorResponse(response: Response): Promise<ApiRequestError> {
  const raw = await response.json().catch(() => null)
  if (!raw) {
    return new ApiRequestError(`HTTP ${response.status}: ${response.statusText}`, response.status)
  }
  const candidate = raw.detail ?? raw
  if (typeof candidate === 'string') {
    return new ApiRequestError(candidate, response.status)
  }
  if (Array.isArray(candidate)) {
    const msg = candidate.map((e: any) => `${e.loc?.join('.')}: ${e.msg}`).join(', ')
    return new ApiRequestError(msg || `HTTP ${response.status}`, response.status)
  }
  if (typeof candidate === 'object') {
    const detail: GatekeeperRejectionDetail = {
      error: candidate.error || candidate.decision_status,
      message: candidate.message || candidate.error || `HTTP ${response.status} validation rejection`,
      reason_codes: Array.isArray(candidate.reason_codes) ? candidate.reason_codes : [],
      per_image: Array.isArray(candidate.per_image) ? candidate.per_image : undefined,
    }
    return new ApiRequestError(detail.message || `HTTP ${response.status}`, response.status, detail)
  }
  return new ApiRequestError(`HTTP ${response.status}: ${response.statusText}`, response.status)
}

export async function submitPrediction(
  storePhotos: File[],
  bankStatement: File | null,
  supplierBill: File | null,
  shopVideo?: File | null,
  lat?: number,
  lon?: number,
  inventoryDays?: number,
  receivableDays?: number,
  payableDays?: number,
  options?: {
    paymentReceipt?: File | null
    apiKey?: string | null
    externalRefId?: string
    idempotencyKey?: string
    consentGranted?: boolean
    consentId?: string
    captureToken?: string
    storeCategory?: string
  }
): Promise<PredictionResponse> {
  const formData = new FormData()
  storePhotos.forEach((photo) => formData.append('store_photos', photo))

  if (bankStatement) formData.append('bank_statement', bankStatement)
  if (supplierBill) formData.append('supplier_bill', supplierBill)
  if (options?.paymentReceipt) formData.append('payment_receipt', options.paymentReceipt)
  if (shopVideo) formData.append('shop_video', shopVideo)

  if (lat !== undefined && lat !== null && !Number.isNaN(lat)) formData.append('lat', lat.toString())
  if (lon !== undefined && lon !== null && !Number.isNaN(lon)) formData.append('lon', lon.toString())
  if (inventoryDays !== undefined && !Number.isNaN(inventoryDays)) formData.append('inventory_days', inventoryDays.toString())
  if (receivableDays !== undefined && !Number.isNaN(receivableDays)) formData.append('receivable_days', receivableDays.toString())
  if (payableDays !== undefined && !Number.isNaN(payableDays)) formData.append('payable_days', payableDays.toString())
  if (options?.externalRefId) formData.append('external_ref_id', options.externalRefId)
  if (options?.consentGranted !== undefined) formData.append('consent_granted', String(options.consentGranted))
  if (options?.consentId) formData.append('consent_id', options.consentId)
  if (options?.captureToken) formData.append('capture_token', options.captureToken)
  if (options?.storeCategory) formData.append('store_category', options.storeCategory)

  const useB2B = Boolean(options?.apiKey && options.apiKey.trim())
  const url = useB2B ? `${API_BASE_URL}/v1/assessments` : `${API_BASE_URL}/predict`
  const headers: Record<string, string> = {}
  if (useB2B && options?.apiKey) {
    Object.assign(headers, buildCredentialHeaders(options.apiKey))
    if (options.idempotencyKey) {
      headers['Idempotency-Key'] = options.idempotencyKey
    }
  }

  const response = await fetch(url, { method: 'POST', body: formData, headers })
  if (!response.ok) {
    throw await parseErrorResponse(response)
  }

  const data = await response.json()
  // Normalize /v1/assessments contract onto PredictionResponse seamlessly
  if (data.assessment_id && !data.monthly_revenue_range && data.estimated_revenue_band) {
    return {
      ...data,
      session_id: data.assessment_id,
      monthly_revenue_range: data.estimated_revenue_band,
      monthly_income_range: data.net_income_band ?? [0, 0],
      daily_sales_range: [
        Math.floor((data.estimated_revenue_band?.[0] ?? 0) / 30),
        Math.floor((data.estimated_revenue_band?.[1] ?? 0) / 30),
      ],
      safe_loan_band: data.recommended_loan_band ?? 'INELIGIBLE',
      ccc_value: data.ccc_days ?? 0,
      raw_metadata: data.raw_metadata ?? {
        mode: 'yolo',
        processed_images: data.vision_features?.images_analyzed ?? storePhotos.length,
        yolo_model: 'best.pt',
        lat: data.geo_features?.latitude ?? null,
        lon: data.geo_features?.longitude ?? null,
      },
    } as PredictionResponse
  }
  return data as PredictionResponse
}

export async function getCaptureToken(): Promise<string> {
  const response = await fetch(`${API_BASE_URL}/capture-token`, { method: 'POST' })
  if (!response.ok) throw await parseErrorResponse(response)
  return (await response.json()).capture_token
}

export async function checkHealth(): Promise<HealthStatus> {
  const response = await fetch(`${API_BASE_URL}/health`, { cache: 'no-store' })
  if (!response.ok) throw new Error('Health check failed')
  return response.json()
}

export async function downloadReport(predictionData: PredictionResponse, apiKey?: string | null): Promise<void> {
  let response: Response
  if (apiKey && predictionData.assessment_id) {
    response = await fetch(`${API_BASE_URL}/v1/assessments/${predictionData.assessment_id}/report.pdf`, {
      headers: buildCredentialHeaders(apiKey),
    })
  } else {
    response = await fetch(`${API_BASE_URL}/generate_report`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      // Only the id is sent: the server prints its own copy of the result.
      body: JSON.stringify({ session_id: predictionData.session_id }),
    })
  }

  if (!response.ok) {
    throw new Error(`Failed to generate report: ${response.statusText}`)
  }

  const blob = await response.blob()
  const url = window.URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = predictionData.assessment_id
    ? `KiranaFlow_${predictionData.assessment_id}.pdf`
    : 'KiranaFlow_Report.pdf'
  document.body.appendChild(a)
  a.click()
  document.body.removeChild(a)
  window.URL.revokeObjectURL(url)
}

// ── B2B Platform /v1/ API Client Functions ────────────────────────────────────

export async function listTenants(adminToken: string, apiKey?: string): Promise<TenantInfo[]> {
  const headers: Record<string, string> = {}
  if (adminToken) headers['X-Admin-Token'] = adminToken
  if (apiKey) headers['X-API-Key'] = apiKey
  const res = await fetch(`${API_BASE_URL}/v1/tenants`, { headers, cache: 'no-store' })
  if (!res.ok) throw await parseErrorResponse(res)
  const data = await res.json()
  return data.tenants ?? []
}

export async function createTenant(
  adminToken: string,
  payload: { name: string; business_type: string; plan_tier: string; monthly_quota: number }
): Promise<TenantInfo> {
  const res = await fetch(`${API_BASE_URL}/v1/tenants`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Admin-Token': adminToken },
    body: JSON.stringify(payload),
  })
  if (!res.ok) throw await parseErrorResponse(res)
  return res.json()
}

export async function listApiKeys(adminToken: string, tenantId?: string, apiKey?: string): Promise<ApiKeyInfo[]> {
  const headers: Record<string, string> = {}
  if (adminToken) headers['X-Admin-Token'] = adminToken
  if (apiKey) headers['X-API-Key'] = apiKey
  const q = tenantId ? `?tenant_id=${encodeURIComponent(tenantId)}` : ''
  const res = await fetch(`${API_BASE_URL}/v1/keys${q}`, { headers, cache: 'no-store' })
  if (!res.ok) throw await parseErrorResponse(res)
  const data = await res.json()
  return data.keys ?? []
}

export async function createApiKey(
  adminToken: string,
  payload: {
    tenant_id: string
    name: string
    environment: 'live' | 'test'
    scopes: string[]
    rate_limit_rpm: number
  },
  apiKey?: string
): Promise<ApiKeyInfo> {
  const headers: Record<string, string> = { 'Content-Type': 'application/json' }
  if (adminToken) headers['X-Admin-Token'] = adminToken
  if (apiKey) headers['X-API-Key'] = apiKey
  const res = await fetch(`${API_BASE_URL}/v1/keys`, {
    method: 'POST',
    headers,
    body: JSON.stringify(payload),
  })
  if (!res.ok) throw await parseErrorResponse(res)
  return res.json()
}

export async function revokeApiKey(adminToken: string, keyId: string, apiKey?: string): Promise<void> {
  const headers: Record<string, string> = {}
  if (adminToken) headers['X-Admin-Token'] = adminToken
  if (apiKey) headers['X-API-Key'] = apiKey
  const res = await fetch(`${API_BASE_URL}/v1/keys/${encodeURIComponent(keyId)}`, {
    method: 'DELETE',
    headers,
  })
  if (!res.ok) throw await parseErrorResponse(res)
}

export async function listV1Assessments(apiKey: string, limit = 50): Promise<any[]> {
  const res = await fetch(`${API_BASE_URL}/v1/assessments?limit=${limit}`, {
    headers: buildCredentialHeaders(apiKey),
    cache: 'no-store',
  })
  if (!res.ok) throw await parseErrorResponse(res)
  const data = await res.json()
  return data.assessments ?? []
}

export async function getV1Usage(apiKey: string): Promise<UsageMetricsResponse> {
  const res = await fetch(`${API_BASE_URL}/v1/usage`, {
    headers: buildCredentialHeaders(apiKey),
    cache: 'no-store',
  })
  if (!res.ok) throw await parseErrorResponse(res)
  return res.json()
}

export async function downloadUsageCsv(apiKey: string): Promise<void> {
  const res = await fetch(`${API_BASE_URL}/v1/usage?format=csv`, {
    headers: buildCredentialHeaders(apiKey),
  })
  if (!res.ok) throw await parseErrorResponse(res)
  const blob = await res.blob()
  const url = window.URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = 'kiranaflow_usage.csv'
  document.body.appendChild(a)
  a.click()
  document.body.removeChild(a)
  window.URL.revokeObjectURL(url)
}

export async function getV1AuditLogs(apiKeyOrJwt: string, limit = 100): Promise<B2BAuditLogEntry[]> {
  const res = await fetch(`${API_BASE_URL}/v1/audit-logs?limit=${limit}`, {
    headers: buildCredentialHeaders(apiKeyOrJwt),
    cache: 'no-store',
  })
  if (!res.ok) throw await parseErrorResponse(res)
  const data = await res.json()
  return data.audit_logs ?? []
}

export async function registerWebhook(
  apiKey: string,
  payload: { url: string; events: string[] }
): Promise<WebhookInfo> {
  const res = await fetch(`${API_BASE_URL}/v1/webhooks`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...buildCredentialHeaders(apiKey) },
    body: JSON.stringify(payload),
  })
  if (!res.ok) throw await parseErrorResponse(res)
  return res.json()
}

export async function listWebhooks(apiKey: string): Promise<WebhookInfo[]> {
  const res = await fetch(`${API_BASE_URL}/v1/webhooks`, {
    headers: buildCredentialHeaders(apiKey),
    cache: 'no-store',
  })
  if (!res.ok) throw await parseErrorResponse(res)
  const data = await res.json()
  return data.webhooks ?? []
}

export async function deleteWebhook(apiKey: string, webhookId: string): Promise<void> {
  const res = await fetch(`${API_BASE_URL}/v1/webhooks/${encodeURIComponent(webhookId)}`, {
    method: 'DELETE',
    headers: buildCredentialHeaders(apiKey),
  })
  if (!res.ok) throw await parseErrorResponse(res)
}

export async function correctSizing(
  authToken: string,
  assessmentId: string,
  corrections: { stock_value?: number; turnover_days?: number; bank_monthly_inflow?: number; notes: string }
): Promise<LoanSizing> {
  const res = await fetch(`${API_BASE_URL}/v1/assessments/${encodeURIComponent(assessmentId)}/sizing`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...buildCredentialHeaders(authToken) },
    body: JSON.stringify(corrections),
  })
  if (!res.ok) throw await parseErrorResponse(res)
  return res.json()
}

export async function loginOperator(
  email: string,
  password: string,
  mfaCode?: string
): Promise<{ access_token: string; token_type: string; user: OperatorUserInfo }> {
  const res = await fetch(`${API_BASE_URL}/v1/auth/login`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email, password, mfa_code: mfaCode || undefined }),
  })
  if (!res.ok) throw await parseErrorResponse(res)
  return res.json()
}

async function postAuth(path: string, body: unknown, sessionToken?: string): Promise<any> {
  const headers: Record<string, string> = { 'Content-Type': 'application/json' }
  if (sessionToken) Object.assign(headers, buildCredentialHeaders(sessionToken))
  const res = await fetch(`${API_BASE_URL}/v1/auth/${path}`, {
    method: 'POST',
    headers,
    body: JSON.stringify(body),
  })
  if (!res.ok) throw await parseErrorResponse(res)
  return res.json()
}

export const setupMfa = (sessionToken: string): Promise<{ secret: string }> =>
  postAuth('mfa/setup', {}, sessionToken)

export const enableMfa = (sessionToken: string, code: string) => postAuth('mfa/enable', { code }, sessionToken)

export const resetPassword = (token: string, newPassword: string) =>
  postAuth('password-reset', { token, new_password: newPassword })

export async function createOperatorUser(
  adminToken: string,
  payload: { email: string; full_name: string; password: string; role: string; tenant_id?: string },
  bearerOrKey?: string
): Promise<OperatorUserInfo> {
  const headers: Record<string, string> = { 'Content-Type': 'application/json' }
  if (adminToken) headers['X-Admin-Token'] = adminToken
  if (bearerOrKey) Object.assign(headers, buildCredentialHeaders(bearerOrKey))
  const res = await fetch(`${API_BASE_URL}/v1/auth/users`, {
    method: 'POST',
    headers,
    body: JSON.stringify(payload),
  })
  if (!res.ok) throw await parseErrorResponse(res)
  return res.json()
}

export async function listOperatorUsers(
  adminToken: string,
  tenantId?: string,
  bearerOrKey?: string
): Promise<OperatorUserInfo[]> {
  const headers: Record<string, string> = {}
  if (adminToken) headers['X-Admin-Token'] = adminToken
  if (bearerOrKey) Object.assign(headers, buildCredentialHeaders(bearerOrKey))
  const q = tenantId ? `?tenant_id=${encodeURIComponent(tenantId)}` : ''
  const res = await fetch(`${API_BASE_URL}/v1/auth/users${q}`, { headers, cache: 'no-store' })
  if (!res.ok) throw await parseErrorResponse(res)
  const data = await res.json()
  return data.users ?? []
}

export async function proposeV1Override(
  authToken: string,
  assessmentId: string,
  decisionStatus: 'AUTO_APPROVE' | 'MANUAL_REVIEW' | 'REJECTED_FRAUD',
  notes: string
): Promise<OverrideRequestInfo> {
  const res = await fetch(`${API_BASE_URL}/v1/assessments/${encodeURIComponent(assessmentId)}/override-requests`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...buildCredentialHeaders(authToken) },
    body: JSON.stringify({ decision_status: decisionStatus, notes }),
  })
  if (!res.ok) throw await parseErrorResponse(res)
  return res.json()
}

export async function listV1OverrideRequests(
  authToken: string,
  status?: 'pending' | 'approved' | 'rejected'
): Promise<OverrideRequestInfo[]> {
  const q = status ? `?status=${encodeURIComponent(status)}` : ''
  const res = await fetch(`${API_BASE_URL}/v1/override-requests${q}`, {
    headers: buildCredentialHeaders(authToken),
    cache: 'no-store',
  })
  if (!res.ok) throw await parseErrorResponse(res)
  const data = await res.json()
  return data.override_requests ?? []
}

export async function reviewV1OverrideRequest(
  authToken: string,
  requestId: string,
  action: 'approve' | 'reject',
  reviewNotes: string,
  checklist: string[] = []
): Promise<any> {
  const res = await fetch(`${API_BASE_URL}/v1/override-requests/${encodeURIComponent(requestId)}/review`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...buildCredentialHeaders(authToken) },
    body: JSON.stringify({ action, review_notes: reviewNotes, checklist }),
  })
  if (!res.ok) throw await parseErrorResponse(res)
  return res.json()
}

export async function deleteAssessmentMedia(
  authToken: string,
  assessmentId: string,
  purgeFingerprints = false
): Promise<any> {
  const q = purgeFingerprints ? '?purge_fingerprints=true' : ''
  const res = await fetch(`${API_BASE_URL}/v1/assessments/${encodeURIComponent(assessmentId)}/media${q}`, {
    method: 'DELETE',
    headers: buildCredentialHeaders(authToken),
  })
  if (!res.ok) throw await parseErrorResponse(res)
  return res.json()
}

export async function requestReview(assessmentId: string, contact: string, message: string): Promise<{ message: string }> {
  const res = await fetch(`${API_BASE_URL}/v1/review-requests`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ assessment_id: assessmentId, contact, message }),
  })
  if (!res.ok) throw await parseErrorResponse(res)
  return res.json()
}

export async function createFieldRecord(token: string, fields: Record<string, string>, photos: File[]): Promise<void> {
  const body = new FormData()
  Object.entries(fields).forEach(([name, value]) => body.append(name, value))
  photos.forEach((photo) => body.append('photos', photo))
  const res = await fetch(`${API_BASE_URL}/v1/field-records`, {
    method: 'POST',
    body,
    headers: buildCredentialHeaders(token),
  })
  if (!res.ok) throw await parseErrorResponse(res)
}
