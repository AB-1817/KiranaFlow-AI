'use client'

import { useEffect, useState } from 'react'
import {
  API_BASE_URL,
  createApiKey,
  createOperatorUser,
  createTenant,
  deleteWebhook,
  downloadUsageCsv,
  getV1Usage,
  listApiKeys,
  listOperatorUsers,
  listTenants,
  listWebhooks,
  loginOperator,
  registerWebhook,
  revokeApiKey,
} from '@/lib/api'
import { loadB2BCredentials, saveB2BCredentials } from '@/lib/store'
import OperatorSecurity from '@/components/OperatorSecurity'
import { ApiKeyInfo, OperatorUserInfo, TenantInfo, UsageMetricsResponse, WebhookInfo } from '@/types'

const ALL_SCOPES = [
  'assessments:write',
  'assessments:read',
  'reports:read',
  'webhooks:write',
  'usage:read',
  'admin',
] as const

const SNIPPETS = {
  curl: `curl -X POST "${API_BASE_URL}/v1/assessments" \\
  -H "X-API-Key: kf_live_YOUR_API_KEY" \\
  -H "Idempotency-Key: los-app-2026-0042" \\
  -F "store_photos=@shelf1.jpg" \\
  -F "store_photos=@shelf2.jpg" \\
  -F "store_photos=@shelf3.jpg" \\
  -F "bank_statement=@statement.pdf" \\
  -F "supplier_bill=@bill.jpg" \\
  -F "lat=18.5204" -F "lon=73.8567"`,
  python: `import requests

resp = requests.post(
    "${API_BASE_URL}/v1/assessments",
    headers={
        "X-API-Key": "kf_live_YOUR_API_KEY",
        "Idempotency-Key": "los-app-2026-0042",
    },
    files=[
        ("store_photos", open("shelf1.jpg", "rb")),
        ("store_photos", open("shelf2.jpg", "rb")),
        ("store_photos", open("shelf3.jpg", "rb")),
    ],
    data={"lat": 18.5204, "lon": 73.8567, "external_ref_id": "LOS-0042"},
    timeout=60,
)
print(resp.status_code, resp.json())`,
  node: `const form = new FormData();
form.append("lat", "18.5204");
form.append("lon", "73.8567");
// Append store_photos Blobs/Files via fetch:
const res = await fetch("${API_BASE_URL}/v1/assessments", {
  method: "POST",
  headers: {
    "X-API-Key": "kf_live_YOUR_API_KEY",
    "Idempotency-Key": "los-app-2026-0042",
  },
  body: form,
});
const data = await res.json();
console.log(data.decision_status, data.recommended_loan_band);`,
}

export default function ConsolePage() {
  const [adminToken, setAdminToken] = useState('')
  const [apiKey, setApiKey] = useState('')
  const [tenants, setTenants] = useState<TenantInfo[]>([])
  const [selectedTenantId, setSelectedTenantId] = useState('')
  const [keys, setKeys] = useState<ApiKeyInfo[]>([])
  const [usage, setUsage] = useState<UsageMetricsResponse | null>(null)
  const [webhooks, setWebhooks] = useState<WebhookInfo[]>([])

  // Creation state
  const [tenantName, setTenantName] = useState('')
  const [bizType, setBizType] = useState('nbfc')
  const [planTier, setPlanTier] = useState('growth')
  const [quota, setQuota] = useState(500)

  const [keyName, setKeyName] = useState('Production LOS Key')
  const [keyEnv, setKeyEnv] = useState<'live' | 'test'>('live')
  const [keyRpm, setKeyRpm] = useState(60)
  const [keyScopes, setKeyScopes] = useState<string[]>([...ALL_SCOPES])
  const [mintedSecret, setMintedSecret] = useState<string | null>(null)

  const [whUrl, setWhUrl] = useState('')
  const [mintedWhSecret, setMintedWhSecret] = useState<string | null>(null)
  const [docTab, setDocTab] = useState<'curl' | 'python' | 'node'>('curl')
  const [operators, setOperators] = useState<OperatorUserInfo[]>([])
  const [opEmail, setOpEmail] = useState('')
  const [opName, setOpName] = useState('')
  const [opPassword, setOpPassword] = useState('')
  const [opRole, setOpRole] = useState('credit_analyst')
  const [loginEmail, setLoginEmail] = useState('')
  const [loginPassword, setLoginPassword] = useState('')
  const [loginCode, setLoginCode] = useState('')
  const [activeOperatorEmail, setActiveOperatorEmail] = useState('')
  const [activeOperatorRole, setActiveOperatorRole] = useState('')
  const [statusMsg, setStatusMsg] = useState<string | null>(null)
  const [errMsg, setErrMsg] = useState<string | null>(null)
  const [mounted, setMounted] = useState(false)

  const refreshPortalData = async (tok: string, k: string, tid?: string) => {
    setErrMsg(null)
    if (tok || k) {
      try {
        const ts = await listTenants(tok, k || undefined)
        setTenants(ts)
        const targetTid = tid || selectedTenantId || ts[0]?.id || ''
        if (targetTid) setSelectedTenantId(targetTid)
        const ks = await listApiKeys(tok, targetTid || undefined, k || undefined)
        setKeys(ks)
        const usrs = await listOperatorUsers(tok, targetTid || undefined, k || undefined).catch(() => [])
        setOperators(usrs)
      } catch (err: any) {
        setTenants([])
        setKeys([])
        setOperators([])
        setErrMsg(err.message || 'Could not load tenants and keys')
      }
    }
    if (k) {
      try {
        const [u, ws] = await Promise.all([
          getV1Usage(k).catch(() => null),
          listWebhooks(k).catch(() => []),
        ])
        setUsage(u)
        setWebhooks(ws)
      } catch {
        // Optional scopes
      }
    } else {
      setUsage(null)
      setWebhooks([])
    }
  }

  useEffect(() => {
    const creds = loadB2BCredentials()
    setApiKey(creds.apiKey)
    setSelectedTenantId(creds.tenantId)
    setActiveOperatorEmail(creds.operatorEmail || '')
    setActiveOperatorRole(creds.operatorRole || '')
    refreshPortalData('', creds.apiKey, creds.tenantId).finally(() => setMounted(true))
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  if (!mounted) return null

  const saveCredentials = async (tok: string, k: string, tid = selectedTenantId) => {
    saveB2BCredentials({ apiKey: k, tenantId: tid })
    setStatusMsg('API key kept for this browser tab only. The admin token is not stored.')
    await refreshPortalData(tok, k, tid)
  }

  const handleCreateTenant = async (e: React.FormEvent) => {
    e.preventDefault()
    setErrMsg(null)
    setStatusMsg(null)
    try {
      const created = await createTenant(adminToken, {
        name: tenantName.trim(),
        business_type: bizType,
        plan_tier: planTier,
        monthly_quota: quota,
      })
      setTenantName('')
      setSelectedTenantId(created.id)
      saveB2BCredentials({ tenantId: created.id })
      setStatusMsg(`Created tenant ${created.name} (${created.id})`)
      await refreshPortalData(adminToken, apiKey, created.id)
    } catch (err: any) {
      setErrMsg(err.message || 'Failed creating tenant')
    }
  }

  const handleMintKey = async (e: React.FormEvent) => {
    e.preventDefault()
    setErrMsg(null)
    setStatusMsg(null)
    setMintedSecret(null)
    if (!selectedTenantId) {
      setErrMsg('Create or select a tenant first.')
      return
    }
    try {
      const created = await createApiKey(
        adminToken,
        {
          tenant_id: selectedTenantId,
          name: keyName.trim() || 'API Key',
          environment: keyEnv,
          scopes: keyScopes,
          rate_limit_rpm: keyRpm,
        },
        apiKey || undefined
      )
      if (created.api_key) {
        setMintedSecret(created.api_key)
      }
      setStatusMsg(`Minted key ${created.key_prefix}…`)
      await refreshPortalData(adminToken, apiKey, selectedTenantId)
    } catch (err: any) {
      setErrMsg(err.message || 'Failed creating API key')
    }
  }

  const handleRevoke = async (keyId: string) => {
    setErrMsg(null)
    try {
      await revokeApiKey(adminToken, keyId, apiKey || undefined)
      setStatusMsg(`Revoked key ${keyId}`)
      await refreshPortalData(adminToken, apiKey, selectedTenantId)
    } catch (err: any) {
      setErrMsg(err.message || 'Revoke failed')
    }
  }

  const handleRegisterWebhook = async (e: React.FormEvent) => {
    e.preventDefault()
    setErrMsg(null)
    setMintedWhSecret(null)
    if (!apiKey || !whUrl.trim()) {
      setErrMsg('Active API key and webhook URL are required.')
      return
    }
    try {
      const hook = await registerWebhook(apiKey, {
        url: whUrl.trim(),
        events: ['assessment.completed', 'assessment.rejected'],
      })
      setMintedWhSecret(hook.signing_secret || null)
      setWhUrl('')
      await refreshPortalData(adminToken, apiKey, selectedTenantId)
    } catch (err: any) {
      setErrMsg(err.message || 'Webhook registration failed')
    }
  }

  const handleCreateOperator = async (e: React.FormEvent) => {
    e.preventDefault()
    setErrMsg(null)
    setStatusMsg(null)
    try {
      const created = await createOperatorUser(
        adminToken,
        {
          email: opEmail.trim(),
          full_name: opName.trim(),
          password: opPassword,
          role: opRole,
          tenant_id: selectedTenantId || undefined,
        },
        apiKey || undefined
      )
      setOpEmail('')
      setOpName('')
      setOpPassword('')
      setStatusMsg(`Provisioned ${created.role} account for ${created.email}`)
      await refreshPortalData(adminToken, apiKey, selectedTenantId)
    } catch (err: any) {
      setErrMsg(err.message || 'Failed creating operator user')
    }
  }

  const handleOperatorLogin = async (e: React.FormEvent) => {
    e.preventDefault()
    setErrMsg(null)
    setStatusMsg(null)
    try {
      const res = await loginOperator(loginEmail.trim(), loginPassword, loginCode.trim())
      saveB2BCredentials({
        operatorToken: res.access_token,
        operatorEmail: res.user.email,
        operatorRole: res.user.role,
        tenantId: res.user.tenant_id || selectedTenantId,
      })
      setActiveOperatorEmail(res.user.email)
      setActiveOperatorRole(res.user.role)
      setLoginPassword('')
      setLoginCode('')
      setStatusMsg(`Signed in as ${res.user.email} (${res.user.role})`)
    } catch (err: any) {
      setErrMsg(err.message || 'Operator login failed')
    }
  }

  const handleOperatorLogout = () => {
    saveB2BCredentials({ operatorToken: '', operatorEmail: '', operatorRole: '' })
    setActiveOperatorEmail('')
    setActiveOperatorRole('')
    setStatusMsg('Signed out operator JWT session.')
  }

  const quotaPct = usage ? Math.min(100, Math.round((usage.used_this_month / Math.max(usage.monthly_quota, 1)) * 100)) : 0

  return (
    <div className="max-w-[1800px] mx-auto px-4 sm:px-6 py-6 space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-bold text-slate-100 tracking-tight">B2B Developer &amp; Lender Console</h1>
          <p className="text-sm text-slate-500 mt-0.5">
            Provision tenants, mint SHA-256 API keys (<code className="mono">kf_live_</code> / <code className="mono">kf_test_</code>), monitor metered quota &amp; webhooks
          </p>
        </div>
        <a href="/collect" className="btn-secondary text-xs">Field collection</a>
        <a
          href={`${API_BASE_URL}/docs`}
          target="_blank"
          rel="noreferrer"
          className="btn-secondary text-xs"
        >
          OpenAPI 3.1 Docs (/docs) ↗
        </a>
      </div>

      {errMsg && (
        <div className="rounded-xl border border-red-500/35 bg-red-500/[0.08] px-4 py-3 text-xs text-red-300 font-medium">
          {errMsg}
        </div>
      )}
      {statusMsg && (
        <div className="rounded-xl border border-teal-500/30 bg-teal-500/[0.08] px-4 py-3 text-xs text-teal-300 font-medium">
          {statusMsg}
        </div>
      )}

      {/* ── Credentials Bar ── */}
      <div className="card p-5 grid grid-cols-1 lg:grid-cols-2 gap-4">
        <div>
          <div className="flex items-center justify-between mb-1.5">
            <label className="label">Platform Admin Token (X-Admin-Token)</label>
            <button
              type="button"
              onClick={() => setAdminToken('kf_admin_dev_token')}
              className="text-[10px] font-bold text-teal-400 hover:underline"
            >
              Fill Local Dev Token
            </button>
          </div>
          <input
            type="password"
            aria-label="Platform admin token"
            value={adminToken}
            onChange={e => setAdminToken(e.target.value)}
            placeholder="kf_admin_..."
            className="input text-xs py-2 mono"
          />
        </div>
        <div>
          <label className="label block mb-1.5">Active Workstation API Key (X-API-Key)</label>
          <div className="flex gap-2">
            <input
              type="password"
              aria-label="API key"
              value={apiKey}
              onChange={e => setApiKey(e.target.value)}
              placeholder="kf_live_... or kf_test_..."
              className="input text-xs py-2 mono flex-1"
            />
            <button
              type="button"
              onClick={() => saveCredentials(adminToken, apiKey)}
              className="btn-primary text-xs px-4"
            >
              Save &amp; Connect
            </button>
          </div>
        </div>
      </div>

      {/* ── Tenant & Key Provisioning ── */}
      <div className="grid grid-cols-1 xl:grid-cols-3 gap-5">
        <form onSubmit={handleCreateTenant} className="card p-5 space-y-3">
          <p className="title">1. Create Tenant (Broker / NBFC)</p>
          <input
            type="text"
            required
            aria-label="Organization name"
            placeholder="Organization Name (e.g. FinBridge NBFC)"
            value={tenantName}
            onChange={e => setTenantName(e.target.value)}
            className="input text-xs py-2"
          />
          <div className="grid grid-cols-3 gap-2">
            <select aria-label="Business type" value={bizType} onChange={e => setBizType(e.target.value)} className="input text-xs py-2">
              <option value="broker">broker</option>
              <option value="dsa">dsa</option>
              <option value="nbfc">nbfc</option>
              <option value="fintech">fintech</option>
            </select>
            <select aria-label="Plan tier" value={planTier} onChange={e => setPlanTier(e.target.value)} className="input text-xs py-2">
              <option value="sandbox">sandbox</option>
              <option value="starter">starter</option>
              <option value="growth">growth</option>
              <option value="enterprise">enterprise</option>
            </select>
            <input
              type="number"
              min={1}
              aria-label="Monthly quota"
              value={quota}
              onChange={e => setQuota(Number(e.target.value))}
              className="input text-xs py-2 mono"
              title="Monthly Quota"
            />
          </div>
          <button type="submit" className="btn-primary w-full justify-center text-xs py-2">
            Create Tenant
          </button>
        </form>

        <form onSubmit={handleMintKey} className="xl:col-span-2 card p-5 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <p className="title">2. Mint API Key (Shown Once)</p>
            <select
              aria-label="Tenant"
              value={selectedTenantId}
              onChange={e => setSelectedTenantId(e.target.value)}
              className="input text-xs py-1.5 w-64"
            >
              <option value="">-- Select Tenant --</option>
              {tenants.map(t => (
                <option key={t.id} value={t.id}>{t.name} ({t.plan_tier})</option>
              ))}
            </select>
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
            <input
              type="text"
              aria-label="Key label"
              value={keyName}
              onChange={e => setKeyName(e.target.value)}
              placeholder="Key Label"
              className="input text-xs py-2"
            />
            <select aria-label="Key environment" value={keyEnv} onChange={e => setKeyEnv(e.target.value as any)} className="input text-xs py-2">
              <option value="live">live (kf_live_ billed)</option>
              <option value="test">test (kf_test_ sandbox)</option>
            </select>
            <input
              type="number"
              min={1}
              max={10000}
              aria-label="Requests per minute"
              value={keyRpm}
              onChange={e => setKeyRpm(Number(e.target.value))}
              className="input text-xs py-2 mono"
              title="Rate Limit (RPM)"
            />
          </div>
          <div className="flex flex-wrap gap-2">
            {ALL_SCOPES.map(sc => {
              const checked = keyScopes.includes(sc)
              return (
                <button
                  type="button"
                  key={sc}
                  onClick={() => setKeyScopes(checked ? keyScopes.filter(x => x !== sc) : [...keyScopes, sc])}
                  className={`text-[10px] font-mono px-2 py-1 rounded border ${
                    checked ? 'bg-teal-500/15 border-teal-500/35 text-teal-300' : 'bg-white/[0.03] border-white/10 text-slate-500'
                  }`}
                >
                  {sc}
                </button>
              )
            })}
          </div>
          <button type="submit" className="btn-primary text-xs py-2 px-5">
            Generate API Key
          </button>

          {mintedSecret && (
            <div className="mt-3 p-3 rounded-xl border border-emerald-500/40 bg-emerald-500/[0.08] space-y-2">
              <p className="text-xs font-bold text-emerald-300">Copy Secret Now — It will never be shown again:</p>
              <div className="flex flex-wrap items-center gap-2">
                <code className="mono text-xs text-white bg-black/40 px-2.5 py-1.5 rounded flex-1 break-all">
                  {mintedSecret}
                </code>
                <button
                  type="button"
                  onClick={() => navigator.clipboard.writeText(mintedSecret)}
                  className="btn-secondary text-xs py-1.5 px-3"
                >
                  Copy
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setApiKey(mintedSecret)
                    saveCredentials(adminToken, mintedSecret, selectedTenantId)
                  }}
                  className="btn-primary text-xs py-1.5 px-3"
                >
                  Activate in Workstation
                </button>
              </div>
            </div>
          )}
        </form>
      </div>

      {/* ── Keys Table ── */}
      {keys.length > 0 && (
        <div className="card overflow-hidden">
          <div className="px-5 py-3.5 border-b border-white/[0.06] flex items-center justify-between">
            <p className="title">API Keys Registry</p>
            <span className="text-xs text-slate-500">{keys.length} keys</span>
          </div>
          <div className="overflow-x-auto">
            <table className="w-full text-xs">
              <thead>
                <tr className="border-b border-white/[0.04] text-left text-[10px] uppercase text-slate-500">
                  <th className="px-4 py-2.5">Prefix</th>
                  <th className="px-4 py-2.5">Name</th>
                  <th className="px-4 py-2.5">Env</th>
                  <th className="px-4 py-2.5">RPM</th>
                  <th className="px-4 py-2.5">Scopes</th>
                  <th className="px-4 py-2.5">Status</th>
                  <th className="px-4 py-2.5">Action</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-white/[0.04]">
                {keys.map(k => (
                  <tr key={k.key_id}>
                    <td className="px-4 py-2.5 mono text-teal-400">{k.key_prefix}…</td>
                    <td className="px-4 py-2.5 text-slate-200 font-medium">{k.name}</td>
                    <td className="px-4 py-2.5 mono">{k.environment}</td>
                    <td className="px-4 py-2.5 mono">{k.rate_limit_rpm}</td>
                    <td className="px-4 py-2.5 text-slate-400">{k.scopes.join(', ')}</td>
                    <td className="px-4 py-2.5">
                      <span className={`badge ${k.is_active ? 'badge-approved' : 'badge-high'}`}>
                        {k.is_active ? 'Active' : 'Revoked'}
                      </span>
                    </td>
                    <td className="px-4 py-2.5">
                      {k.is_active && (
                        <button onClick={() => handleRevoke(k.key_id)} className="text-red-400 hover:text-red-300 font-bold">
                          Revoke
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* ── Live Usage & Webhooks ── */}
      <div className="grid grid-cols-1 xl:grid-cols-2 gap-5">
        <div className="card p-5 space-y-4">
          <div className="flex items-center justify-between">
            <p className="title">Usage &amp; Billing Meter</p>
            {apiKey && (
              <button
                onClick={() => downloadUsageCsv(apiKey).catch(e => setErrMsg(e.message))}
                className="btn-secondary text-xs py-1.5 px-3"
              >
                Export CSV Invoice
              </button>
            )}
          </div>
          {!usage ? (
            <p className="text-xs text-slate-500">Connect an active API key above to load live monthly quota and usage metrics.</p>
          ) : (
            <div className="space-y-4">
              <div>
                <div className="flex justify-between text-xs mb-1">
                  <span className="text-slate-400">Monthly Billable Quota ({usage.plan_tier})</span>
                  <span className="mono font-bold text-teal-400">{usage.used_this_month} / {usage.monthly_quota} ({quotaPct}%)</span>
                </div>
                <div className="h-2.5 rounded-full bg-white/[0.06] overflow-hidden">
                  <div className="h-full bg-teal-500 rounded-full" style={{ width: `${quotaPct}%` }} />
                </div>
              </div>
              <div className="grid grid-cols-3 gap-3 text-center">
                <div className="bg-white/[0.03] rounded-xl p-3 border border-white/[0.06]">
                  <p className="text-lg font-bold text-slate-100">{usage.total_recorded_events}</p>
                  <p className="text-[10px] text-slate-500">Total Calls</p>
                </div>
                <div className="bg-white/[0.03] rounded-xl p-3 border border-white/[0.06]">
                  <p className="text-lg font-bold text-indigo-400">{usage.sandbox_calls}</p>
                  <p className="text-[10px] text-slate-500">Sandbox (0 Billed)</p>
                </div>
                <div className="bg-white/[0.03] rounded-xl p-3 border border-white/[0.06]">
                  <p className="text-lg font-bold text-emerald-400">{usage.avg_latency_ms}ms</p>
                  <p className="text-[10px] text-slate-500">Avg Latency</p>
                </div>
              </div>
            </div>
          )}
        </div>

        <div className="card p-5 space-y-3">
          <p className="title">Signed Webhooks (HMAC-SHA256)</p>
          <form onSubmit={handleRegisterWebhook} className="flex gap-2">
            <input
              type="url"
              aria-label="Webhook URL"
              placeholder="https://los.yourcompany.com/webhooks/kiranaflow"
              value={whUrl}
              onChange={e => setWhUrl(e.target.value)}
              className="input text-xs py-2 flex-1"
            />
            <button type="submit" className="btn-primary text-xs px-4">Register</button>
          </form>
          {mintedWhSecret && (
            <div className="p-2.5 rounded-lg border border-emerald-500/35 bg-emerald-500/[0.08] text-xs">
              <span className="text-emerald-300 font-bold">Signing Secret (Shown Once): </span>
              <code className="mono text-white break-all">{mintedWhSecret}</code>
            </div>
          )}
          <div className="space-y-1.5">
            {webhooks.map(h => (
              <div key={h.webhook_id} className="flex items-center justify-between text-xs p-2.5 rounded-lg bg-white/[0.03] border border-white/[0.06]">
                <div className="min-w-0">
                  <p className="mono text-slate-200 truncate">{h.url}</p>
                  <p className="text-[10px] text-slate-500">{h.events.join(', ')} · {h.is_active ? 'active' : 'disabled'}</p>
                </div>
                {h.is_active && (
                  <button
                    onClick={() => deleteWebhook(apiKey, h.webhook_id).then(() => refreshPortalData(adminToken, apiKey))}
                    className="text-red-400 font-bold ml-3"
                  >
                    Disable
                  </button>
                )}
              </div>
            ))}
          </div>
        </div>
      </div>

      {/* ── Developer Quickstart Snippets ── */}
      <div className="card p-5 space-y-3">
        <div className="flex items-center justify-between">
          <p className="title">Quickstart Integration Snippets</p>
          <div className="flex gap-1.5">
            {(['curl', 'python', 'node'] as const).map(t => (
              <button
                key={t}
                onClick={() => setDocTab(t)}
                className={`text-xs font-mono px-3 py-1 rounded-lg border ${
                  docTab === t ? 'bg-teal-500/15 border-teal-500/30 text-teal-300' : 'bg-white/[0.03] border-white/10 text-slate-400'
                }`}
              >
                {t}
              </button>
            ))}
          </div>
        </div>
        <pre className="text-xs mono text-slate-300 bg-black/30 rounded-xl p-4 border border-white/[0.06] overflow-x-auto leading-relaxed">
          {SNIPPETS[docTab]}
        </pre>
      </div>

      {/* ── Enterprise RBAC Operator Accounts & JWT Login ── */}
      <div className="grid grid-cols-1 xl:grid-cols-2 gap-5">
        <form onSubmit={handleOperatorLogin} className="card p-5 space-y-3">
          <div className="flex items-center justify-between">
            <p className="title">Operator JWT Sign-In (RBAC Session)</p>
            {activeOperatorEmail && (
              <button type="button" onClick={handleOperatorLogout} className="text-xs text-red-400 font-bold">
                Sign Out
              </button>
            )}
          </div>
          {activeOperatorEmail ? (
            <div className="p-3 rounded-xl border border-teal-500/30 bg-teal-500/[0.07] text-xs space-y-1">
              <p className="text-teal-300 font-bold">Active Session: {activeOperatorEmail}</p>
              <p className="text-slate-400 mono">Role: {activeOperatorRole}</p>
            </div>
          ) : (
            <p className="text-xs text-slate-500">Authenticate underwriters/analysts via signed JWT instead of sharing static API keys.</p>
          )}
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
            <input
              type="email"
              required
              placeholder="analyst@lender.in"
              aria-label="Sign-in email"
              value={loginEmail}
              onChange={e => setLoginEmail(e.target.value)}
              className="input text-xs py-2"
            />
            <input
              type="password"
              required
              placeholder="Password"
              aria-label="Sign-in password"
              value={loginPassword}
              onChange={e => setLoginPassword(e.target.value)}
              className="input text-xs py-2"
            />
            <input
              inputMode="numeric"
              aria-label="Authenticator code, if set up"
              placeholder="Authenticator code (if set up)"
              value={loginCode}
              onChange={e => setLoginCode(e.target.value)}
              className="input text-xs py-2 mono"
            />
          </div>
          <button type="submit" className="btn-primary text-xs px-4 py-2">Sign In Operator</button>
        </form>

        <OperatorSecurity sessionToken={activeOperatorEmail ? loadB2BCredentials().operatorToken || '' : ''} />

        <form onSubmit={handleCreateOperator} className="card p-5 space-y-3">
          <p className="title">Provision Team RBAC User</p>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
            <input
              type="text"
              required
              placeholder="Full Name"
              aria-label="New operator full name"
              value={opName}
              onChange={e => setOpName(e.target.value)}
              className="input text-xs py-2"
            />
            <input
              type="email"
              required
              placeholder="Email address"
              aria-label="New operator email"
              value={opEmail}
              onChange={e => setOpEmail(e.target.value)}
              className="input text-xs py-2"
            />
            <input
              type="password"
              required
              minLength={8}
              placeholder="Password (min 8 chars)"
              aria-label="New operator password"
              value={opPassword}
              onChange={e => setOpPassword(e.target.value)}
              className="input text-xs py-2"
            />
            <select aria-label="New operator role" value={opRole} onChange={e => setOpRole(e.target.value)} className="input text-xs py-2">
              <option value="viewer">viewer</option>
              <option value="credit_analyst">credit_analyst (Maker)</option>
              <option value="senior_underwriter">senior_underwriter (Checker)</option>
              <option value="tenant_admin">tenant_admin</option>
            </select>
          </div>
          <button type="submit" className="btn-secondary text-xs px-4 py-2">Create Operator User</button>
          {operators.length > 0 && (
            <div className="space-y-1 pt-2 border-t border-white/[0.06] max-h-36 overflow-y-auto">
              {operators.map(u => (
                <div key={u.user_id} className="flex items-center justify-between text-xs py-1 px-2 rounded bg-white/[0.02]">
                  <span className="text-slate-300 truncate">{u.full_name} ({u.email})</span>
                  <span className="mono text-[10px] text-teal-400">{u.role}</span>
                </div>
              ))}
            </div>
          )}
        </form>
      </div>
    </div>
  )
}
