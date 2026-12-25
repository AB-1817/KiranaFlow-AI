'use client'

import { useState } from 'react'
import { correctSizing } from '@/lib/api'
import { LoanSizing, PredictionResponse } from '@/types'

const rupees = (n: number) => `₹${Math.round(n).toLocaleString('en-IN')}`

export default function LoanSizingPanel({ result, apiKey }: { result: PredictionResponse; apiKey?: string | null }) {
  const [corrected, setCorrected] = useState<LoanSizing | null>(null)
  const [stockValue, setStockValue] = useState('')
  const [turnoverDays, setTurnoverDays] = useState('')
  const [bankInflow, setBankInflow] = useState('')
  const [notes, setNotes] = useState('')
  const [message, setMessage] = useState<string | null>(null)

  const sizing = corrected ?? result.loan_sizing
  if (!sizing) return null
  const a = sizing.assumptions
  const canCorrect = Boolean(apiKey && result.assessment_id)

  const rows: [string, string][] = [
    ['Visible stock value', rupees(a.stock_value)],
    ['Stock turnover', `${a.turnover_days} days`],
    ['Bank monthly inflow', a.bank_monthly_inflow ? rupees(a.bank_monthly_inflow) : 'Not available'],
    ['Revenue used (lowest credible)', `${rupees(sizing.monthly_revenue)} from ${sizing.revenue_basis.replace('_', ' ')}`],
    ['Margin', `${(a.margin * 100).toFixed(1)}% (${a.store_category})`],
    ['Instalment', `${rupees(sizing.monthly_instalment)} a month`],
    ['Rate and tenure', `${(a.annual_interest_rate * 100).toFixed(0)}% a year, ${a.tenure_months} months`],
    ['Trust factor', `${(a.trust_score * 100).toFixed(0)}%`],
    ['Loan amount', rupees(sizing.recommended_loan_amount) + (a.location_cap_applied ? ' (capped: location not verified)' : '')],
  ]

  const recalculate = async (e: React.FormEvent) => {
    e.preventDefault()
    setMessage(null)
    const num = (v: string) => (v.trim() === '' ? undefined : Number(v))
    try {
      setCorrected(await correctSizing(apiKey!, result.assessment_id!, {
        stock_value: num(stockValue),
        turnover_days: num(turnoverDays),
        bank_monthly_inflow: num(bankInflow),
        notes,
      }))
      setMessage('Recalculated and recorded in the audit log. The decision is unchanged.')
    } catch (err: any) {
      setMessage(err.message)
    }
  }

  return (
    <div className="card p-5 space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="label">How the loan was calculated</p>
        <span className="text-[10px] font-bold uppercase px-2 py-0.5 rounded border border-amber-500/30 bg-amber-500/10 text-amber-600">
          {result.estimate_label ?? sizing.label}
        </span>
      </div>
      {result.recommended_action && result.recommended_action !== result.decision_status && (
        <p className="text-xs text-slate-500">
          Pilot mode: the system would suggest <strong>{result.recommended_action}</strong>; a person decides.
        </p>
      )}
      <table className="w-full text-xs">
        <tbody>
          {rows.map(([label, value]) => (
            <tr key={label} className="border-t border-black/5">
              <th scope="row" className="py-1.5 pr-3 text-left font-medium text-slate-500">{label}</th>
              <td className="py-1.5 text-right mono">{value}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {canCorrect && (
        <form onSubmit={recalculate} className="grid grid-cols-1 sm:grid-cols-3 gap-2">
          {[
            { id: 'stock', label: 'Corrected stock value (₹)', value: stockValue, set: setStockValue },
            { id: 'days', label: 'Corrected turnover (days)', value: turnoverDays, set: setTurnoverDays },
            { id: 'bank', label: 'Corrected bank inflow (₹)', value: bankInflow, set: setBankInflow },
          ].map(f => (
            <label key={f.id} className="text-[11px] text-slate-500">
              {f.label}
              <input type="number" min="0" value={f.value} onChange={e => f.set(e.target.value)} className="input text-xs py-2 mt-1 w-full" />
            </label>
          ))}
          <label className="text-[11px] text-slate-500 sm:col-span-2">
            Reason for the correction
            <input required minLength={3} value={notes} onChange={e => setNotes(e.target.value)} className="input text-xs py-2 mt-1 w-full" />
          </label>
          <button type="submit" className="btn-secondary text-xs self-end justify-center py-2">Recalculate</button>
        </form>
      )}
      {message && <p role="status" className="text-xs text-slate-500">{message}</p>}
    </div>
  )
}
