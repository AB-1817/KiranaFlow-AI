'use client'

import { useEffect, useState } from 'react'
import Link from 'next/link'
import LoadError from '@/components/LoadError'
import {
  loadAssessments,
  loadB2BCredentials,
  normalizeV1AssessmentToStored,
  StoredAssessment,
} from '@/lib/store'
import { downloadReport, listV1Assessments } from '@/lib/api'
import { formatCurrency } from '@/lib/utils'
import { Bar, BarChart, Cell, Pie, PieChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'

const statusBadge: Record<string, string> = {
  'Auto Approved': 'badge badge-approved',
  'Manual Review': 'badge badge-review',
  'Flagged': 'badge badge-flagged',
  'Rejected': 'badge badge-high',
}

export default function PortfolioPage() {
  const [assessments, setAssessments] = useState<StoredAssessment[]>([])
  const [apiKey, setApiKey] = useState('')
  const [dataSource, setDataSource] = useState<'database' | 'session'>('session')
  const [mounted, setMounted] = useState(false)
  const [loadError, setLoadError] = useState<string | null>(null)

  useEffect(() => {
    let active = true
    const init = async () => {
      const creds = loadB2BCredentials()
      const token = creds.apiKey || creds.operatorToken || ''
      if (active) setApiKey(token)
      if (token) {
        try {
          const rows = await listV1Assessments(token, 100)
          if (active) {
            setAssessments(rows.map(normalizeV1AssessmentToStored))
            setDataSource('database')
          }
        } catch (err: any) {
          if (active) {
            setDataSource('database')
            setLoadError(err.message || 'Request failed')
          }
        }
      } else {
        setAssessments(loadAssessments())
        setDataSource('session')
      }
      if (active) setMounted(true)
    }
    init()
    return () => { active = false }
  }, [])

  if (!mounted) return null

  if (loadError) {
    return (
      <div className="max-w-[1800px] mx-auto px-4 sm:px-6 py-6">
        <LoadError message={loadError} onRetry={() => window.location.reload()} />
      </div>
    )
  }

  const total = assessments.length
  const totalRevenue = assessments.reduce((s, a) => s + a.result.monthly_revenue, 0)
  const avgConf = total ? assessments.reduce((s, a) => s + a.result.confidence_score, 0) / total : 0
  const autoApproved = assessments.filter(a => a.result.review_route === 'Auto Approved').length
  const flagged = assessments.filter(a => a.result.review_route === 'Flagged').length
  const rejected = assessments.filter(a => a.result.review_route === 'Rejected').length
  const manualReview = assessments.filter(a => a.result.review_route === 'Manual Review').length

  const statusData = [
    { name: 'Auto Approved', value: autoApproved, color: '#10b981' },
    { name: 'Manual Review', value: manualReview, color: '#f59e0b' },
    { name: 'Flagged', value: flagged, color: '#fb923c' },
    { name: 'Rejected', value: rejected, color: '#ef4444' },
  ].filter(item => item.value > 0)

  const decisionBars = statusData.map((item) => ({
    ...item,
    pct: total ? Math.round((item.value / total) * 100) : 0,
  }))

  const tierData = [
    { name: 'Tier 1 Metro', key: 'high', color: '#a855f7' },
    { name: 'Tier 2 City', key: 'medium', color: '#3b82f6' },
    { name: 'Tier 3 Town', key: 'low', color: '#10b981' },
    { name: 'Rural / Unknown', key: 'unknown', color: '#f43f5e' },
  ].map((item) => ({
    ...item,
    value: assessments.filter(a => (a.result.location_tier || 'unknown').toLowerCase() === item.key).length,
  })).filter((item) => item.value > 0)

  const recentAssessments = [...assessments]
    .sort((a, b) => new Date(a.timestamp).getTime() - new Date(b.timestamp).getTime())
    .slice(-7)

  const trendData = recentAssessments.map((a) => ({
    date: new Date(a.timestamp).toLocaleDateString('en-IN', { day: 'numeric', month: 'short' }),
    revenue: Math.round(a.result.monthly_revenue / 1000),
    cashFlow: Math.round(a.result.net_cash_flow / 1000),
  }))

  if (total === 0) {
    return (
      <div className="max-w-[1800px] mx-auto px-4 sm:px-6 py-6">
        <div className="flex items-center justify-between mb-6">
          <div>
            <h1 className="text-xl font-bold text-slate-100 tracking-tight">Portfolio</h1>
            <p className="text-sm text-slate-500 mt-0.5">All assessed cases — NBFC analyst view ({dataSource === 'database' ? 'B2B DB' : 'session'})</p>
          </div>
          {dataSource === 'session' && <Link href="/console" className="btn-secondary text-xs">Connect B2B API Key</Link>}
        </div>
        <div className="card p-16 text-center">
          <h3 className="text-lg font-bold text-slate-200 mb-2">No cases in portfolio</h3>
          <p className="text-sm text-slate-500">Complete an underwriting assessment on the <Link href="/underwrite" className="text-teal-400 font-semibold">Underwrite</Link> tab — cases will appear here automatically.</p>
        </div>
      </div>
    )
  }

  return (
    <div className="max-w-[1800px] mx-auto px-4 sm:px-6 py-6 space-y-5">

      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-xl font-bold text-slate-100 tracking-tight">Portfolio</h1>
          <p className="text-sm text-slate-500 mt-0.5">
            {total} case{total !== 1 ? 's' : ''} — {dataSource === 'database' ? 'live B2B database' : 'browser session'}
          </p>
        </div>
        <button className="btn-primary" onClick={() => {
          const rows = assessments.map(a => [
            a.id, a.result.decision_status ?? '', a.result.monthly_revenue, a.result.net_cash_flow,
            a.result.safe_loan_band, (a.result.confidence_score * 100).toFixed(0) + '%',
            a.result.location_tier, a.result.geo_features.geo_source ?? 'fallback', a.result.review_route,
            new Date(a.timestamp).toLocaleDateString('en-IN'),
          ].join(','))
          const csv = ['Case ID,Decision,Revenue,Cash Flow,Loan Band,Confidence,Location Tier,Geo Source,Route,Date', ...rows].join('\n')
          const el = document.createElement('a')
          el.href = URL.createObjectURL(new Blob([csv], { type: 'text/csv' }))
          el.download = 'kirana_portfolio.csv'
          el.click()
        }}>
          Export CSV
        </button>
      </div>

      {/* KPIs */}
      <div className="grid grid-cols-2 xl:grid-cols-4 gap-4">
        {[
          { label: 'Total Cases', value: total.toString(), sub: dataSource === 'database' ? 'B2B tenant ledger' : 'Session storage' },
          { label: 'Total Revenue Est.', value: formatCurrency(totalRevenue), sub: 'Aggregate monthly' },
          { label: 'Avg Confidence', value: `${Math.round(avgConf * 100)}%`, sub: 'Portfolio mean' },
          { label: 'Auto Approved', value: autoApproved.toString(), sub: `${total ? Math.round((autoApproved / total) * 100) : 0}% of portfolio` },
        ].map((c, i) => (
          <div key={i} className="card p-5">
            <p className="label mb-2">{c.label}</p>
            <p className="text-2xl font-bold text-slate-100">{c.value}</p>
            <p className="text-xs text-slate-500 mt-1">{c.sub}</p>
          </div>
        ))}
      </div>

      {/* Visual overview */}
      <div className="grid grid-cols-1 xl:grid-cols-3 gap-4">
        <div className="card p-5">
          <p className="label mb-2">Decision Mix</p>
          <p className="text-xs text-slate-500 mb-4">Approval, review &amp; veto distribution</p>
          <div className="h-56 flex flex-col justify-center gap-3">
            {decisionBars.map((item) => (
              <div key={item.name}>
                <div className="flex items-center justify-between text-xs mb-1">
                  <span className="text-slate-400 font-medium">{item.name}</span>
                  <span className="text-slate-400">{item.value} ({item.pct}%)</span>
                </div>
                <div className="h-2.5 rounded-full bg-white/[0.06] overflow-hidden border border-white/[0.06]">
                  <div className="h-full rounded-full" style={{ width: `${item.pct}%`, backgroundColor: item.color }} />
                </div>
              </div>
            ))}
          </div>
        </div>

        <div className="card p-5">
          <p className="label mb-2">Geographic Distribution</p>
          <p className="text-xs text-slate-500 mb-4">Loan exposure across India tiers</p>
          <div className="h-52">
            <ResponsiveContainer width="100%" height="100%">
              <PieChart>
                <Pie data={tierData} dataKey="value" nameKey="name" innerRadius={55} outerRadius={95} stroke="none" paddingAngle={4} cornerRadius={6}>
                  {tierData.map((entry) => (
                    <Cell key={entry.name} fill={entry.color} />
                  ))}
                </Pie>
                <Tooltip formatter={(value: number) => `${value} cases`} />
              </PieChart>
            </ResponsiveContainer>
          </div>
          <div className="grid grid-cols-2 gap-2 mt-4">
            {tierData.map((tier) => {
              const pct = total ? Math.round((tier.value / total) * 100) : 0
              return (
                <div key={tier.name} className="flex items-center gap-2 bg-white/[0.03] border border-white/[0.06] rounded-md px-2 py-1.5">
                  <span className="w-2.5 h-2.5 rounded-full flex-shrink-0" style={{ backgroundColor: tier.color }} />
                  <span className="text-[11px] font-semibold text-slate-300 whitespace-nowrap">
                    {tier.name} <span className="text-slate-500 font-normal ml-0.5">— {pct}%</span>
                  </span>
                </div>
              )
            })}
          </div>
        </div>

        <div className="card p-5">
          <p className="label mb-2">Recent Trend (7 Cases)</p>
          <p className="text-xs text-slate-500 mb-4">Revenue vs cash flow (₹K)</p>
          <div className="h-56">
            <ResponsiveContainer width="100%" height="100%">
              <BarChart data={trendData} barGap={8}>
                <XAxis dataKey="date" tick={{ fontSize: 11, fill: '#64748b' }} axisLine={false} tickLine={false} />
                <YAxis tick={{ fontSize: 11, fill: '#94a3b8' }} axisLine={false} tickLine={false} allowDecimals={false} />
                <Tooltip formatter={(value: number) => `₹${value}K`} />
                <Bar dataKey="revenue" name="Revenue" radius={[6, 6, 0, 0]} fill="#5b8def" />
                <Bar dataKey="cashFlow" name="Cash Flow" radius={[6, 6, 0, 0]} fill="#f6a23a" />
              </BarChart>
            </ResponsiveContainer>
          </div>
        </div>
      </div>

      {/* Table */}
      <div className="card overflow-hidden">
        <div className="px-5 py-4 border-b border-white/[0.06]">
          <p className="title">Case Portfolio</p>
        </div>
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b border-white/[0.04]">
                {['Case ID', 'Revenue', 'Cash Flow', 'Loan Band', 'Confidence', 'Geo Source', 'Status', 'Date', 'Report'].map(col => (
                  <th key={col} className="px-4 py-3 text-left text-[10px] font-bold text-slate-500 uppercase tracking-wider whitespace-nowrap">{col}</th>
                ))}
              </tr>
            </thead>
            <tbody className="divide-y divide-white/[0.04]">
              {assessments.map(a => {
                const r = a.result
                return (
                  <tr key={a.id} className="table-row">
                    <td className="px-4 py-3">
                      <span className="mono text-[11px] font-bold text-teal-400 bg-teal-500/10 px-2 py-0.5 rounded border border-teal-500/20">{a.id}</span>
                    </td>
                    <td className="px-4 py-3 font-semibold text-slate-200">{formatCurrency(r.monthly_revenue)}</td>
                    <td className="px-4 py-3 text-teal-400 font-semibold">{formatCurrency(r.net_cash_flow)}</td>
                    <td className="px-4 py-3 text-slate-300 text-xs font-medium whitespace-nowrap">{r.safe_loan_band}</td>
                    <td className="px-4 py-3">
                      <span className={`badge ${r.confidence_score >= 0.8 ? 'badge-approved' : r.confidence_score >= 0.6 ? 'badge-review' : 'badge-flagged'}`}>
                        {(r.confidence_score * 100).toFixed(0)}%
                      </span>
                    </td>
                    <td className="px-4 py-3 text-slate-400 text-xs mono">{r.geo_features.geo_source ?? r.data_provenance?.geo_source ?? 'fallback'}</td>
                    <td className="px-4 py-3">
                      <span className={statusBadge[r.review_route] ?? 'badge badge-neutral'}>{r.review_route}</span>
                    </td>
                    <td className="px-4 py-3 text-xs text-slate-500 mono whitespace-nowrap">
                      {new Date(a.timestamp).toLocaleDateString('en-IN')}
                    </td>
                    <td className="px-4 py-3">
                      <button
                        onClick={() => downloadReport(r, apiKey || null).catch(e => alert(e.message))}
                        className="text-[11px] font-bold text-teal-400 hover:text-teal-300"
                      >
                        PDF
                      </button>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      </div>

    </div>
  )
}
