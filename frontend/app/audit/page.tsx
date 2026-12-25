'use client'

import { useEffect, useState } from 'react'
import Link from 'next/link'
import LoadError from '@/components/LoadError'
import {
  AuditEvent,
  clearStore,
  loadAuditEvents,
  loadB2BCredentials,
} from '@/lib/store'
import {
  getV1AuditLogs,
  listV1OverrideRequests,
  proposeV1Override,
  reviewV1OverrideRequest,
} from '@/lib/api'
import { OverrideRequestInfo } from '@/types'

const CHECKLIST = [
  ['sign_matches_applicant', 'The shop sign matches the applicant'],
  ['stock_looks_real', 'The stock looks real'],
  ['photos_show_one_shop', 'All photos show the same shop'],
]

const eventStyle = (event: string, status: string) => {
  if (status === 'flagged')                              return { icon: '⚠', color: 'text-red-400',     bg: 'bg-red-500/10 border-red-500/25' }
  if (event.includes('YOLO') || event.includes('Vision'))return { icon: '👁', color: 'text-purple-400',  bg: 'bg-purple-500/10 border-purple-500/25' }
  if (event.includes('Fraud') || event.includes('rejected') || event.includes('override'))
                                                         return { icon: '🛡', color: 'text-amber-400',   bg: 'bg-amber-500/10 border-amber-500/25' }
  if (event.includes('Geo'))                             return { icon: '📍', color: 'text-blue-400',    bg: 'bg-blue-500/10 border-blue-500/25' }
  if (event.includes('SHAP') || event.includes('Score')) return { icon: '📊', color: 'text-teal-400',    bg: 'bg-teal-500/10 border-teal-500/25' }
  if (event.includes('webhook'))                         return { icon: '🔗', color: 'text-indigo-400',  bg: 'bg-indigo-500/10 border-indigo-500/25' }
  if (event.includes('completed') || event.includes('Complete'))
                                                         return { icon: '✓', color: 'text-emerald-400', bg: 'bg-emerald-500/10 border-emerald-500/25' }
  return { icon: '·', color: 'text-slate-400', bg: 'bg-white/[0.04] border-white/10' }
}

export default function AuditPage() {
  const [events, setEvents] = useState<AuditEvent[]>([])
  const [search, setSearch] = useState('')
  const [apiKey, setApiKey] = useState('')
  const [dataSource, setDataSource] = useState<'database' | 'session'>('session')
  const [overrideId, setOverrideId] = useState('')
  const [overrideStatus, setOverrideStatus] = useState<'AUTO_APPROVE' | 'MANUAL_REVIEW' | 'REJECTED_FRAUD'>('MANUAL_REVIEW')
  const [overrideNotes, setOverrideNotes] = useState('')
  const [overrideMsg, setOverrideMsg] = useState<string | null>(null)
  const [pendingOverrides, setPendingOverrides] = useState<OverrideRequestInfo[]>([])
  const [ticked, setTicked] = useState<Record<string, string[]>>({})
  const [mounted, setMounted] = useState(false)
  const [loadError, setLoadError] = useState<string | null>(null)

  const refreshLogs = async (key: string) => {
    setLoadError(null)
    if (key) {
      try {
        const [dbLogs, reqs] = await Promise.all([
          getV1AuditLogs(key, 150),
          listV1OverrideRequests(key, 'pending').catch(() => []),
        ])
        setPendingOverrides(reqs)
        setEvents(
          dbLogs.map(log => {
            const rejected =
              log.action.includes('rejected') ||
              log.action.includes('failed') ||
              JSON.stringify(log.details || {}).includes('REJECTED_')
            return {
              timestamp: log.created_at ? log.created_at.replace('T', ' ').slice(0, 19) : '',
              caseId: log.resource_id,
              event: `${log.action} (${log.actor_type})`,
              details: JSON.stringify(log.details || {}),
              status: rejected ? 'flagged' : 'completed',
            }
          })
        )
        setDataSource('database')
        return
      } catch (err: any) {
        setPendingOverrides([])
        setEvents([])
        setDataSource('database')
        setLoadError(err.message || 'Request failed')
        return
      }
    }
    setPendingOverrides([])
    setEvents(loadAuditEvents())
    setDataSource('session')
  }

  useEffect(() => {
    const creds = loadB2BCredentials()
    const token = creds.operatorToken || creds.apiKey
    setApiKey(token)
    refreshLogs(token).finally(() => setMounted(true))
  }, [])

  const handleProposeMaker = async (e: React.FormEvent) => {
    e.preventDefault()
    setOverrideMsg(null)
    if (!apiKey || !overrideId.trim() || overrideNotes.trim().length < 3) return
    try {
      const created = await proposeV1Override(apiKey, overrideId.trim(), overrideStatus, overrideNotes.trim())
      setOverrideMsg(`Proposed Maker override ${created.request_id} (pending Checker review)`)
      setOverrideNotes('')
      await refreshLogs(apiKey)
    } catch (err: any) {
      setOverrideMsg(`Maker proposal failed: ${err.message}`)
    }
  }

  const handleCheckerAction = async (requestId: string, action: 'approve' | 'reject') => {
    setOverrideMsg(null)
    if (!apiKey) return
    try {
      await reviewV1OverrideRequest(apiKey, requestId, action, `${action} via audit console`, ticked[requestId])
      setOverrideMsg(`Checker ${action}d override request ${requestId}`)
      await refreshLogs(apiKey)
    } catch (err: any) {
      setOverrideMsg(`Checker review blocked: ${err.message}`)
    }
  }

  if (!mounted) return null

  const filtered = events.filter(e => !search || e.caseId.toLowerCase().includes(search.toLowerCase()))
  const uniqueCases = [...new Set(events.map(e => e.caseId))]

  return (
    <div className="max-w-[1800px] mx-auto px-4 sm:px-6 py-6 space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-bold text-slate-100 tracking-tight">Audit Log</h1>
          <p className="text-sm text-slate-500 mt-0.5">
            {events.length} immutable event{events.length !== 1 ? 's' : ''} across {uniqueCases.length} resource{uniqueCases.length !== 1 ? 's' : ''} —{' '}
            {dataSource === 'database' ? 'live B2B audit_logs table' : 'browser session'}
          </p>
        </div>
        <div className="flex items-center gap-2">
          {dataSource === 'session' ? (
            <>
              <Link href="/console" className="btn-secondary text-xs">Connect API Key</Link>
              {events.length > 0 && (
                <button onClick={() => { clearStore(); setEvents([]) }} className="btn-ghost text-red-400 hover:text-red-300 hover:bg-red-500/10">
                  Clear Log
                </button>
              )}
            </>
          ) : (
            <button onClick={() => refreshLogs(apiKey)} className="btn-secondary text-xs">Refresh DB Logs</button>
          )}
        </div>
      </div>

      {loadError ? (
        <LoadError message={loadError} onRetry={() => refreshLogs(apiKey)} />
      ) : events.length === 0 ? (
        <div className="card p-16 text-center">
          <h3 className="text-lg font-bold text-slate-200 mb-2">No audit events yet</h3>
          <p className="text-sm text-slate-500">
            Run an assessment on <Link href="/underwrite" className="text-teal-400 font-semibold">Underwrite</Link> or connect a B2B API key in <Link href="/console" className="text-teal-400 font-semibold">API Console</Link>.
          </p>
        </div>
      ) : (
        <div className="grid grid-cols-1 xl:grid-cols-4 gap-5">

          {/* Sidebar */}
          <div className="xl:col-span-1 space-y-4">
            <div className="card p-4">
              <p className="label mb-3">Filter by ID</p>
              <input type="text" placeholder="Search assessment/key ID…" value={search}
                onChange={e => setSearch(e.target.value)} className="input text-xs py-2" />
              {search && <button onClick={() => setSearch('')} className="mt-2 text-xs text-slate-500 hover:text-teal-400 transition-colors">✕ Clear</button>}
            </div>

            {dataSource === 'database' && (
              <>
                <form onSubmit={handleProposeMaker} className="card p-4 space-y-2.5">
                  <p className="label">Propose a Decision Override</p>
                  <input
                    type="text"
                    placeholder="kf_asm_..."
                    value={overrideId}
                    onChange={e => setOverrideId(e.target.value)}
                    className="input text-xs py-2 mono"
                  />
                  <select
                    value={overrideStatus}
                    onChange={e => setOverrideStatus(e.target.value as any)}
                    className="input text-xs py-2"
                  >
                    <option value="AUTO_APPROVE">AUTO_APPROVE</option>
                    <option value="MANUAL_REVIEW">MANUAL_REVIEW</option>
                    <option value="REJECTED_FRAUD">REJECTED_FRAUD</option>
                  </select>
                  <input
                    type="text"
                    placeholder="Reason / branch visit note"
                    value={overrideNotes}
                    onChange={e => setOverrideNotes(e.target.value)}
                    className="input text-xs py-2"
                  />
                  <button type="submit" className="btn-primary w-full justify-center text-xs py-2">
                    Propose Override
                  </button>
                  <p className="text-[11px] text-slate-500">A different logged-in operator must approve it.</p>
                  {overrideMsg && <p className="text-[11px] text-teal-400 mono">{overrideMsg}</p>}
                </form>

                {pendingOverrides.length > 0 && (
                  <div className="card p-4 space-y-2.5">
                    <p className="label">Pending Checker Approvals ({pendingOverrides.length})</p>
                    <div className="space-y-2 max-h-64 overflow-y-auto">
                      {pendingOverrides.map(req => (
                        <div key={req.request_id} className="p-2.5 rounded-lg bg-white/[0.03] border border-white/[0.08] space-y-1.5 text-xs">
                          <div className="flex items-center justify-between">
                            <span className="mono text-teal-400 font-bold">{req.assessment_id}</span>
                            <span className="text-[10px] font-bold text-amber-300">{req.proposed_status}</span>
                          </div>
                          <p className="text-[11px] text-slate-400">{req.notes}</p>
                          {req.proposed_status === 'AUTO_APPROVE' && CHECKLIST.map(([key, text]) => (
                            <label key={key} className="flex items-center gap-2 text-[11px] text-slate-400">
                              <input
                                type="checkbox"
                                checked={(ticked[req.request_id] || []).includes(key)}
                                onChange={e => setTicked(t => ({
                                  ...t,
                                  [req.request_id]: e.target.checked
                                    ? [...(t[req.request_id] || []), key]
                                    : (t[req.request_id] || []).filter(k => k !== key),
                                }))}
                              />
                              {text}
                            </label>
                          ))}
                          <div className="flex gap-1.5 pt-1">
                            <button
                              type="button"
                              onClick={() => handleCheckerAction(req.request_id, 'approve')}
                              className="flex-1 py-1 rounded bg-emerald-500/20 text-emerald-300 border border-emerald-500/30 font-bold text-[11px]"
                            >
                              Approve
                            </button>
                            <button
                              type="button"
                              onClick={() => handleCheckerAction(req.request_id, 'reject')}
                              className="flex-1 py-1 rounded bg-red-500/20 text-red-300 border border-red-500/30 font-bold text-[11px]"
                            >
                              Reject
                            </button>
                          </div>
                        </div>
                      ))}
                    </div>
                  </div>
                )}
              </>
            )}

            <div className="card p-4">
              <p className="label mb-3">Resources in Log</p>
              <div className="space-y-1.5 max-h-64 overflow-y-auto">
                {uniqueCases.map(id => {
                  const count = events.filter(e => e.caseId === id).length
                  const active = search === id
                  return (
                    <button key={id} onClick={() => setSearch(active ? '' : id)}
                      className={`w-full flex items-center justify-between px-3 py-2 rounded-lg border text-left transition-all ${active ? 'bg-teal-500/10 border-teal-500/25 text-teal-300' : 'bg-white/[0.02] border-white/[0.07] text-slate-400 hover:border-white/15'}`}>
                      <span className="mono text-xs font-bold truncate max-w-[150px]">{id}</span>
                      <span className="text-[10px] text-slate-600">{count}</span>
                    </button>
                  )
                })}
              </div>
            </div>
          </div>

          {/* Timeline */}
          <div className="xl:col-span-3 card p-5">
            <div className="flex items-center justify-between mb-5">
              <p className="title">Event Timeline</p>
              <span className="text-xs text-slate-500">{filtered.length} event{filtered.length !== 1 ? 's' : ''}{search ? ` · ${search}` : ''}</span>
            </div>

            {filtered.length === 0 ? (
              <div className="text-center py-12">
                <p className="text-sm text-slate-500">No events found matching this filter</p>
              </div>
            ) : (
              <div className="relative">
                <div className="absolute left-[22px] top-0 bottom-0 w-px bg-white/[0.06]" />
                <div className="space-y-1">
                  {filtered.map((e, i) => {
                    const cfg = eventStyle(e.event, e.status)
                    return (
                      <div key={i} className="flex items-start gap-4 py-2.5 pl-1">
                        <div className={`w-9 h-9 rounded-xl border flex items-center justify-center flex-shrink-0 text-sm z-10 ${cfg.bg}`}>
                          <span className={cfg.color}>{cfg.icon}</span>
                        </div>
                        <div className="flex-1 min-w-0 pt-1">
                          <div className="flex items-start justify-between gap-2 flex-wrap">
                            <div>
                              <span className="text-sm font-semibold text-slate-200">{e.event}</span>
                              <span className="ml-2 mono text-[10px] text-teal-500 bg-teal-500/10 px-1.5 py-0.5 rounded border border-teal-500/20">{e.caseId}</span>
                            </div>
                            <span className="mono text-[10px] text-slate-600 flex-shrink-0">{e.timestamp}</span>
                          </div>
                          <p className="text-xs text-slate-500 mt-0.5 break-all">{e.details}</p>
                        </div>
                      </div>
                    )
                  })}
                </div>
              </div>
            )}
          </div>

        </div>
      )}
    </div>
  )
}
