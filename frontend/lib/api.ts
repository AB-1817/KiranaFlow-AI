/**
 * KiranaFlow AI — Frontend API client (/predict, /health & /v1 B2B endpoints)
 */

import {
  ApiKeyInfo,
  B2BAuditLogEntry,
  GatekeeperRejectionDetail,
  HealthStatus,
  PredictionResponse,
  TenantInfo,
  UsageMetricsResponse,
  WebhookInfo,
} from '@/types'

export const API_BASE_URL = process.env.NEXT_PUBLIC_API_URL || 'http://localhost:8000'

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

  const useB2B = Boolean(options?.apiKey && options.apiKey.trim())
  const url = useB2B ? `${API_BASE_URL}/v1/assessments` : `${API_BASE_URL}/predict`
  const headers: Record<string, string> = {}
  if (useB2B && options?.apiKey) {
    headers['X-API-Key'] = options.apiKey.trim()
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

export async function checkHealth(): Promise<HealthStatus> {
  const response = await fetch(`${API_BASE_URL}/health`, { cache: 'no-store' })
  if (!response.ok) throw new Error('Health check failed')
  return response.json()
}

export async function downloadReport(predictionData: PredictionResponse, apiKey?: string | null): Promise<void> {
  let response: Response
  if (apiKey && predictionData.assessment_id) {
    response = await fetch(`${API_BASE_URL}/v1/assessments/${predictionData.assessment_id}/report.pdf`, {
      headers: { 'X-API-Key': apiKey.trim() },
    })
  } else {
    response = await fetch(`${API_BASE_URL}/generate_report`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(predictionData),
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
    headers: { 'X-API-Key': apiKey.trim() },
    cache: 'no-store',
  })
  if (!res.ok) throw await parseErrorResponse(res)
  const data = await res.json()
  return data.assessments ?? []
}

export async function getV1Usage(apiKey: string): Promise<UsageMetricsResponse> {
  const res = await fetch(`${API_BASE_URL}/v1/usage`, {
    headers: { 'X-API-Key': apiKey.trim() },
    cache: 'no-store',
  })
  if (!res.ok) throw await parseErrorResponse(res)
  return res.json()
}

export async function downloadUsageCsv(apiKey: string): Promise<void> {
  const res = await fetch(`${API_BASE_URL}/v1/usage?format=csv`, {
    headers: { 'X-API-Key': apiKey.trim() },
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

export async function getV1AuditLogs(apiKey: string, limit = 100): Promise<B2BAuditLogEntry[]> {
  const res = await fetch(`${API_BASE_URL}/v1/audit-logs?limit=${limit}`, {
    headers: { 'X-API-Key': apiKey.trim() },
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
    headers: { 'Content-Type': 'application/json', 'X-API-Key': apiKey.trim() },
    body: JSON.stringify(payload),
  })
  if (!res.ok) throw await parseErrorResponse(res)
  return res.json()
}

export async function listWebhooks(apiKey: string): Promise<WebhookInfo[]> {
  const res = await fetch(`${API_BASE_URL}/v1/webhooks`, {
    headers: { 'X-API-Key': apiKey.trim() },
    cache: 'no-store',
  })
  if (!res.ok) throw await parseErrorResponse(res)
  const data = await res.json()
  return data.webhooks ?? []
}

export async function deleteWebhook(apiKey: string, webhookId: string): Promise<void> {
  const res = await fetch(`${API_BASE_URL}/v1/webhooks/${encodeURIComponent(webhookId)}`, {
    method: 'DELETE',
    headers: { 'X-API-Key': apiKey.trim() },
  })
  if (!res.ok) throw await parseErrorResponse(res)
}

export async function overrideV1Assessment(
  apiKey: string,
  assessmentId: string,
  decisionStatus: 'AUTO_APPROVE' | 'MANUAL_REVIEW' | 'REJECTED_FRAUD',
  notes: string
): Promise<any> {
  const res = await fetch(`${API_BASE_URL}/v1/assessments/${encodeURIComponent(assessmentId)}/override`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-API-Key': apiKey.trim() },
    body: JSON.stringify({ decision_status: decisionStatus, notes }),
  })
  if (!res.ok) throw await parseErrorResponse(res)
  return res.json()
}
