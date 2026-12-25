'use client'

import { FormEvent, useEffect, useState } from 'react'
import Link from 'next/link'
import { createFieldRecord, submitPrediction } from '@/lib/api'
import { loadB2BCredentials } from '@/lib/store'

const METHODS = [
  ['upi_statement', 'UPI statement'],
  ['pos_records', 'Billing machine records'],
  ['distributor_invoices', 'Distributor invoices'],
  ['sales_ledger', 'Written daily sales book'],
  ['owner_declared', 'Owner’s own estimate (not counted)'],
]
const CATEGORIES = ['Balanced', 'Staple-heavy', 'FMCG-heavy', 'Snacks/Beverages']

export default function CollectPage() {
  const [token, setToken] = useState('')
  const [form, setForm] = useState({
    storeRef: '', city: '', size: '', category: 'Balanced', sales: '', method: 'upi_statement', days: '30',
  })
  const [photos, setPhotos] = useState<File[]>([])
  const [position, setPosition] = useState<{ lat: number; lon: number } | null>(null)
  const [consentAssess, setConsentAssess] = useState(false)
  const [consentResearch, setConsentResearch] = useState(false)
  // Kept if saving the record fails, so a retry does not assess the shop twice.
  const [assessmentId, setAssessmentId] = useState('')
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')

  useEffect(() => {
    const creds = loadB2BCredentials()
    setToken(creds.apiKey || creds.operatorToken || '')
  }, [])

  const set = (key: keyof typeof form) => (e: { target: { value: string } }) =>
    setForm(f => ({ ...f, [key]: e.target.value }))

  const locate = () => {
    setMessage('')
    navigator.geolocation.getCurrentPosition(
      p => setPosition({ lat: p.coords.latitude, lon: p.coords.longitude }),
      () => setMessage('Location was not shared. Allow location access and try again.'),
      { enableHighAccuracy: true, timeout: 15000 }
    )
  }

  const submit = async (e: FormEvent) => {
    e.preventDefault()
    if (photos.length < 3 || photos.length > 5) return setMessage('Add 3 to 5 photos.')
    if (!position) return setMessage('Record the shop location first.')
    setBusy(true)
    setMessage('')
    try {
      let id = assessmentId
      if (!id) {
        const result = await submitPrediction(photos, null, null, null, position.lat, position.lon,
          undefined, undefined, undefined, {
            apiKey: token,
            externalRefId: form.storeRef.trim(),
            consentGranted: true,
            consentId: `field_${Date.now()}`,
            storeCategory: form.category,
          })
        id = result.assessment_id || ''
        if (!id) throw new Error('The assessment did not return a reference.')
        setAssessmentId(id)
      }
      await createFieldRecord(token, {
        assessment_id: id,
        store_ref: form.storeRef.trim(),
        city: form.city.trim(),
        store_size_sqft: form.size,
        verified_monthly_sales: form.sales,
        verification_method: form.method,
        verification_days: form.days,
        consent_research: 'true',
      }, photos)
      setMessage(`Saved ${form.storeRef.trim()}.`)
      setForm(f => ({ ...f, storeRef: '', size: '', sales: '' }))
      setPhotos([])
      setPosition(null)
      setConsentAssess(false)
      setConsentResearch(false)
      setAssessmentId('')
      ;(e.target as HTMLFormElement).reset()
    } catch (err: any) {
      setMessage(err.message || 'Could not save. Check your connection and try again.')
    } finally {
      setBusy(false)
    }
  }

  const field = 'input text-sm py-2 w-full'

  return (
    <div className="max-w-xl mx-auto px-4 sm:px-6 py-6 space-y-4">
      <h1 className="text-xl font-bold text-slate-100 tracking-tight">Field collection</h1>
      <p className="text-sm text-slate-500">
        For the accuracy study. Note the verified sales before anyone looks at the estimate.
      </p>
      {!token && (
        <p role="alert" className="card p-4 text-sm text-amber-400">
          Sign in as an operator or add an API key in the <Link href="/console" className="underline">Console</Link> first.
        </p>
      )}

      <form onSubmit={submit} className="card p-5 space-y-3">
        <label className="label block">Shop reference
          <input required minLength={2} value={form.storeRef} onChange={set('storeRef')} className={field} placeholder="Same code on every visit" />
        </label>
        <div className="grid grid-cols-2 gap-2">
          <label className="label block">City
            <input required minLength={2} value={form.city} onChange={set('city')} className={field} />
          </label>
          <label className="label block">Size (sq ft)
            <input required type="number" min={20} max={20000} value={form.size} onChange={set('size')} className={field} />
          </label>
        </div>
        <label className="label block">Store category
          <select value={form.category} onChange={set('category')} className={field}>
            {CATEGORIES.map(c => <option key={c}>{c}</option>)}
          </select>
        </label>
        <label className="label block">Verified monthly sales (₹)
          <input required type="number" min={1} value={form.sales} onChange={set('sales')} className={field} />
        </label>
        <div className="grid grid-cols-2 gap-2">
          <label className="label block">How verified
            <select value={form.method} onChange={set('method')} className={field}>
              {METHODS.map(([value, text]) => <option key={value} value={value}>{text}</option>)}
            </select>
          </label>
          <label className="label block">Days of records
            <input required type="number" min={1} max={366} value={form.days} onChange={set('days')} className={field} />
          </label>
        </div>
        <label className="label block">Shop photos (3 to 5)
          <input type="file" accept="image/jpeg,image/png" capture="environment" multiple className={field}
            onChange={e => { setPhotos(Array.from(e.target.files || [])); setAssessmentId('') }} />
        </label>
        <button type="button" onClick={locate} className="btn-secondary text-xs">
          {position ? `Location recorded: ${position.lat.toFixed(4)}, ${position.lon.toFixed(4)}` : 'Record shop location'}
        </button>
        <label className="flex gap-2 text-sm text-slate-400">
          <input type="checkbox" required checked={consentAssess} onChange={e => setConsentAssess(e.target.checked)} />
          The owner agrees to the shop being assessed.
        </label>
        <label className="flex gap-2 text-sm text-slate-400">
          <input type="checkbox" required checked={consentResearch} onChange={e => setConsentResearch(e.target.checked)} />
          The owner agrees that the sales figure and photos (faces blurred) are kept to test accuracy, and knows this can be withdrawn.
        </label>
        <button type="submit" disabled={busy || !token} className="btn-primary text-sm px-4 py-2 w-full justify-center">
          {busy ? 'Saving…' : 'Assess and save'}
        </button>
        {message && <p role="status" className="text-sm text-teal-400">{message}</p>}
      </form>
    </div>
  )
}
