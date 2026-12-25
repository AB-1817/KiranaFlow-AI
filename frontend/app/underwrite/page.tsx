'use client'

import { useEffect, useState } from 'react'
import { UploadedFile, PredictionResponse, FlashcardData, GatekeeperRejectionDetail } from '@/types'
import { ApiRequestError, submitPrediction } from '@/lib/api'
import { validateFiles } from '@/lib/utils'
import UploadPanel from '@/components/UploadPanel'
import ResultsPanel from '@/components/ResultsPanel'
import ValidationPanel from '@/components/ValidationPanel'
import { loadB2BCredentials, saveAssessment } from '@/lib/store'
import FraudFlashcardModal from '@/components/FraudFlashcardModal'

const BENIGN_FLAG_SUBSTRINGS = [
  'no fraud indicators detected',
  'bank statement parsing incomplete',
  'supplier bill value unverified',
]

function isBenignFlag(flag: string): boolean {
  const low = flag.toLowerCase()
  return BENIGN_FLAG_SUBSTRINGS.some(sub => low.includes(sub))
}

function generateFlashcards(result: PredictionResponse, storePhotos: UploadedFile[]): FlashcardData[] {
  const flashcards: FlashcardData[] = []
  const seenTitles = new Set<string>()
  let idCounter = 1
  const defaultImg = storePhotos.length > 0 ? storePhotos[0].preview : undefined

  // Process structured high/medium risk flags
  result.risk_flags?.forEach(flag => {
    if (flag.severity === 'high' || flag.severity === 'medium') {
      let category = 'Risk Analysis'
      let proTip = ['Review evidence documents and verify discrepancies with store owner.']
      let leftLabel = 'Detected Signal'
      let rightLabel = 'Expected Baseline'
      let leftValue = flag.severity === 'high' ? 'Critical Anomaly' : 'Moderate Anomaly'
      let rightValue = 'Standard Merchant Profile'
      let logic = `Automated verification triggered "${flag.flag}" (${flag.severity.toUpperCase()}) from ${flag.source} engine.`

      if (flag.flag.toLowerCase().includes('vision') || flag.flag.toLowerCase().includes('inventory')) {
        category = 'Visual Mismatch'
        proTip = [
          'Verify recent bulk purchase invoices for excess visible stock.',
          'Check if store doubles as a local sub-distributor.',
        ]
        leftLabel = 'Visual Shelf Density'
        rightLabel = 'Invoice / Geo Baseline'
        leftValue = 'Unusual Inventory Profile'
        rightValue = 'Location Baseline'
      } else if (flag.flag.toLowerCase().includes('geo') || flag.flag.toLowerCase().includes('address')) {
        category = 'Geo / GPS Audit'
        proTip = [
          'Confirm GPS exif coordinates match claimed shop pin.',
          'Verify utility bill or shop license address.',
        ]
        leftLabel = 'EXIF GPS Signal'
        rightLabel = 'Submitted Coordinates'
      }

      seenTitles.add(flag.flag.toLowerCase())
      flashcards.push({
        id: `fc-${idCounter++}`,
        title: flag.flag,
        category,
        severity: flag.severity,
        detectedSignal: { label: leftLabel, value: leftValue, imageSrc: defaultImg },
        conflictingReality: { label: rightLabel, value: rightValue },
        logicBreakdown: logic,
        proTip,
      })
    }
  })

  // Process actual critical fraud / reconciliation flags (never benign informational strings)
  result.fraud_flags?.forEach(flag => {
    if (isBenignFlag(flag)) return
    const title = flag.replace(/_/g, ' ').toUpperCase()
    if (seenTitles.has(title.toLowerCase())) return
    seenTitles.add(title.toLowerCase())

    const low = flag.toLowerCase()
    let category = 'Document & Integrity'
    let severity: 'high' | 'medium' = 'high'
    let proTip = ['Verify submitted shop photos and financial records before disbursal.']

    if (low.includes('duplicate') || low.includes('cross_broker')) {
      category = 'Duplicate Evidence'
      proTip = ['Check image fingerprint match across prior merchant/broker submissions.']
    } else if (low.includes('payment_bill_date_mismatch')) {
      category = 'Payment Reconciliation'
      proTip = ['Confirm why supplier bill date differs from UPI/bank payment receipt date.']
    } else if (low.includes('bank_vs_vision')) {
      category = 'Cash-Flow Divergence'
      severity = 'medium'
      proTip = ['Compare bank inflows against estimated inventory turnover (>3x gap detected).']
    } else if (low.includes('metadata') || low.includes('stale') || low.includes('screenshot')) {
      category = 'EXIF / Provenance'
      severity = low.includes('stale') || low.includes('spoof') || low.includes('internet') ? 'high' : 'medium'
      proTip = ['Capture fresh live photos inside camera app without screenshot re-encoding.']
    }

    flashcards.push({
      id: `fc-${idCounter++}`,
      title,
      category,
      severity,
      detectedSignal: { label: 'Automated Signal', value: flag, imageSrc: defaultImg },
      conflictingReality: { label: 'Underwriting Policy', value: 'Consistent Verified Evidence' },
      logicBreakdown: `System raised ${flag} during multi-layer fraud, provenance, and document checks.`,
      proTip,
    })
  })

  return flashcards
}

export default function Home() {
  const [storePhotos, setStorePhotos] = useState<UploadedFile[]>([])
  const [bankStatement, setBankStatement] = useState<File | null>(null)
  const [supplierBill, setSupplierBill] = useState<UploadedFile | null>(null)
  const [paymentReceipt, setPaymentReceipt] = useState<UploadedFile | null>(null)
  const [shopVideo, setShopVideo] = useState<File | null>(null)
  const [inventoryDays, setInventoryDays] = useState(15)
  const [receivableDays, setReceivableDays] = useState(3)
  const [payableDays, setPayableDays] = useState(10)
  const [storeCategory, setStoreCategory] = useState('Balanced')
  const [lat, setLat] = useState('')
  const [lon, setLon] = useState('')
  const [consentGranted, setConsentGranted] = useState(true)
  const [activeApiKey, setActiveApiKey] = useState('')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [errorStatus, setErrorStatus] = useState<number | null>(null)
  const [errorDetail, setErrorDetail] = useState<GatekeeperRejectionDetail | null>(null)
  const [result, setResult] = useState<PredictionResponse | null>(null)
  const [showFlashcards, setShowFlashcards] = useState(false)
  const [flashcardsData, setFlashcardsData] = useState<FlashcardData[]>([])

  useEffect(() => {
    setActiveApiKey(loadB2BCredentials().apiKey)
  }, [])

  const canSubmit = storePhotos.length >= 3 && consentGranted

  const handleSubmit = async () => {
    setError(null)
    setErrorStatus(null)
    setErrorDetail(null)
    if (!consentGranted) {
      setError('Merchant DPDP consent checkbox must be checked before underwriting.')
      return
    }
    const validation = validateFiles(storePhotos.map(p => p.file), bankStatement, supplierBill?.file || null)
    if (!validation.valid) { setError(validation.error || 'Validation failed'); return }
    setLoading(true)
    try {
      const creds = loadB2BCredentials()
      const authToken = creds.apiKey || creds.operatorToken || ''
      setActiveApiKey(authToken)
      const res = await submitPrediction(
        storePhotos.map(p => p.file),
        bankStatement,
        supplierBill?.file || null,
        shopVideo,
        lat ? parseFloat(lat) : undefined,
        lon ? parseFloat(lon) : undefined,
        inventoryDays,
        receivableDays,
        payableDays,
        {
          paymentReceipt: paymentReceipt?.file || null,
          apiKey: authToken || null,
          consentGranted,
          storeCategory,
          consentId: `dpdp_web_${Date.now()}`,
          // The token counts only when every store photo came from the in-app camera.
          captureToken: storePhotos.every(p => p.captureToken)
            ? storePhotos[storePhotos.length - 1]?.captureToken
            : undefined,
        }
      )
      saveAssessment(res)
      setResult(res)

      const cards = generateFlashcards(res, storePhotos)
      setFlashcardsData(cards)
      if (cards.some(c => c.severity === 'high')) {
        setShowFlashcards(true)
      }

      setTimeout(() => document.getElementById('results')?.scrollIntoView({ behavior: 'smooth' }), 100)
    } catch (err: any) {
      if (err instanceof ApiRequestError) {
        setErrorStatus(err.status)
        setErrorDetail(err.detail)
        setError(err.message)
      } else {
        setError(err.message || 'Failed to process request')
      }
    } finally {
      setLoading(false)
    }
  }

  const handleReset = () => {
    setStorePhotos([]); setBankStatement(null); setSupplierBill(null); setPaymentReceipt(null); setShopVideo(null)
    setInventoryDays(15); setReceivableDays(3); setPayableDays(10)
    setLat(''); setLon(''); setResult(null); setError(null); setErrorStatus(null); setErrorDetail(null); setFlashcardsData([])
  }

  return (
    <div className="max-w-[1800px] mx-auto px-4 sm:px-6 py-6">
      <h1 className="sr-only">Underwrite a store</h1>
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-5">

        {/* ── LEFT: Upload Panel ── */}
        <div className="xl:col-span-3 lg:col-span-4">
          <UploadPanel
            storePhotos={storePhotos} setStorePhotos={setStorePhotos}
            bankStatement={bankStatement} setBankStatement={setBankStatement}
            supplierBill={supplierBill} setSupplierBill={setSupplierBill}
            paymentReceipt={paymentReceipt} setPaymentReceipt={setPaymentReceipt}
            shopVideo={shopVideo} setShopVideo={setShopVideo}
            inventoryDays={inventoryDays} setInventoryDays={setInventoryDays}
            receivableDays={receivableDays} setReceivableDays={setReceivableDays}
            payableDays={payableDays} setPayableDays={setPayableDays}
            storeCategory={storeCategory} setStoreCategory={setStoreCategory}
            showFraudSummary={!!result}
            duplicateDetected={Boolean(result?.duplicate_detected || result?.fraud_flags?.some(flag => flag.toLowerCase().includes('duplicate')))}
            hasMetadataWarning={result?.fraud_flags?.some(flag => flag.toLowerCase().includes('metadata_stripped_suspicious')) ?? false}
            consentGranted={consentGranted}
            setConsentGranted={setConsentGranted}
            lat={lat} setLat={setLat} lon={lon} setLon={setLon}
          />
        </div>

        {/* ── CENTER: Workstation ── */}
        <div className="xl:col-span-6 lg:col-span-8 space-y-4">

          {/* Action bar */}
          <div className="card p-4 flex items-center justify-between gap-3">
            <button onClick={handleReset} disabled={loading} className="btn-secondary disabled:opacity-40">
              <svg className="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15" />
              </svg>
              Reset
            </button>

            <div className="flex items-center gap-2">
              {/* Evidence chips */}
              <div className="hidden md:flex items-center gap-1.5">
                {[
                  { label: `${storePhotos.length}/3 Photos`, done: storePhotos.length >= 3 },
                  { label: 'Bank Stmt', done: !!bankStatement },
                  { label: 'Bill', done: !!supplierBill },
                ].map(c => (
                  <span key={c.label} className={`inline-flex items-center gap-1 text-[10px] font-bold px-2 py-1 rounded-md border ${c.done ? 'bg-teal-500/10 border-teal-500/25 text-teal-400' : 'bg-white/[0.03] border-white/10 text-slate-500'}`}>
                    <span className={`w-1.5 h-1.5 rounded-full ${c.done ? 'bg-teal-400' : 'bg-slate-600'}`} />
                    {c.label}
                  </span>
                ))}
              </div>

              <button
                onClick={handleSubmit}
                disabled={loading || !canSubmit}
                className="flex items-center gap-2 px-5 py-2.5 bg-[var(--primary)] hover:bg-[var(--primary-active)] text-white disabled:opacity-50 disabled:cursor-not-allowed rounded-xl font-bold text-sm transition-all shadow-lg hover:shadow-[var(--primary)]/25"
              >
                {loading ? (
                  <>
                    <svg className="animate-spin h-4 w-4" fill="none" viewBox="0 0 24 24">
                      <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4"/>
                      <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"/>
                    </svg>
                    Analysing…
                  </>
                ) : (
                  <>
                    <svg className="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                      <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M13 10V3L4 14h7v7l9-11h-7z" />
                    </svg>
                    Run Assessment
                  </>
                )}
              </button>
            </div>
          </div>

          {/* Error / Structured 422 Gatekeeper Rejection */}
          {error && (
            <div className={`p-4 space-y-3 fade-up rounded-xl border ${errorStatus === 422 ? 'bg-amber-500/[0.08] border-amber-500/35' : 'card-red'}`}>
              <div className="flex items-start justify-between gap-3">
                <div className="flex items-start gap-3">
                  <svg className={`w-5 h-5 mt-0.5 flex-shrink-0 ${errorStatus === 422 ? 'text-amber-400' : 'text-red-400'}`} fill="none" stroke="currentColor" viewBox="0 0 24 24">
                    <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M12 8v4m0 4h.01M21 12a9 9 0 11-18 0 9 9 0 0118 0z" />
                  </svg>
                  <div>
                    <p className={`text-sm font-bold ${errorStatus === 422 ? 'text-amber-300' : 'text-red-300'}`}>
                      {errorStatus === 422 ? 'Stage-1 Gatekeeper Rejected Upload (HTTP 422)' : 'Assessment Error'}
                    </p>
                    <p className={`text-sm mt-0.5 ${errorStatus === 422 ? 'text-amber-200/80' : 'text-red-400/80'}`}>{error}</p>
                  </div>
                </div>
                {errorStatus && (
                  <span className="text-[10px] font-mono font-bold px-2 py-0.5 rounded bg-black/30 border border-white/10 text-slate-300">
                    HTTP {errorStatus}
                  </span>
                )}
              </div>
              {errorDetail?.borrower_explanation?.map(line => (
                <p key={line} className="text-sm text-slate-300 pl-8">{line}</p>
              ))}
              {errorDetail?.reason_codes && errorDetail.reason_codes.length > 0 && (
                <div className="flex flex-wrap gap-1.5 pl-8">
                  {errorDetail.reason_codes.map(code => (
                    <span key={code} className="text-[10px] font-mono font-bold px-2 py-0.5 rounded bg-red-500/15 border border-red-500/30 text-red-300">
                      {code}
                    </span>
                  ))}
                </div>
              )}
              {errorDetail?.per_image && errorDetail.per_image.length > 0 && (
                <div className="pl-8 space-y-1">
                  {errorDetail.per_image.filter(p => p.passed === false).map((p, idx) => (
                    <p key={idx} className="text-xs text-slate-300 mono">
                      • {p.file?.split(/[/\\]/).pop()}: {(p.reason_codes || []).join(', ')}
                    </p>
                  ))}
                </div>
              )}
            </div>
          )}

          {/* B2B API Key routing indicator */}
          <div className="flex items-center justify-between text-[11px] px-1 text-slate-500">
            <span>
              Pipeline target:{' '}
              <span className="mono font-semibold text-slate-300">
                {activeApiKey ? '/v1/assessments (Persisted DB)' : '/predict (Session Only)'}
              </span>
            </span>
            {activeApiKey && (
              <span className="text-[10px] font-mono px-2 py-0.5 rounded bg-teal-500/10 border border-teal-500/25 text-teal-400">
                Key: {activeApiKey.slice(0, 14)}…
              </span>
            )}
          </div>

          {/* Loading skeleton */}
          {loading && (
            <div className="card p-6 space-y-5 fade-up">
              <div className="flex items-center gap-3">
                <div className="w-8 h-8 rounded-full bg-teal-500/15 border border-teal-500/25 flex items-center justify-center flex-shrink-0">
                  <svg className="animate-spin w-4 h-4 text-teal-400" fill="none" viewBox="0 0 24 24">
                    <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4"/>
                    <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4z"/>
                  </svg>
                </div>
                <div>
                  <p className="text-sm font-bold text-slate-200">Running AI Pipeline</p>
                  <p className="text-xs text-slate-500">This takes 30–60s — YOLO + OSM geo lookup are the slow steps</p>
                </div>
              </div>
              <div className="space-y-2.5">
                {[
                  { label: '1. YOLO Vision Inference', sub: 'Detecting products across store photos…' },
                  { label: '2. OSM Geo Intelligence', sub: 'Querying OpenStreetMap for location signals…' },
                  { label: '3. Fraud & EXIF Checks', sub: 'Cross-validating metadata and signals…' },
                  { label: '4. ML Scoring (kirana_model.pkl)', sub: 'Computing revenue & loan band…' },
                ].map((step, i) => (
                  <div key={i} className="flex items-center gap-3 p-3 rounded-xl bg-white/[0.02] border border-white/[0.05]">
                    <div className="w-5 h-5 rounded-full bg-teal-500/10 border border-teal-500/20 flex items-center justify-center flex-shrink-0">
                      <span className="text-[9px] font-bold text-teal-400">{i + 1}</span>
                    </div>
                    <div className="flex-1 min-w-0">
                      <p className="text-xs font-semibold text-slate-300">{step.label}</p>
                      <p className="text-[10px] text-slate-600">{step.sub}</p>
                    </div>
                    <div className="shimmer w-16 h-4 rounded" />
                  </div>
                ))}
              </div>
              <p className="text-[10px] text-slate-600 text-center">Check the backend terminal for live progress logs</p>
            </div>
          )}

          {/* Results */}
          {result && !loading && (
            <div id="results" className="fade-up">
              <ResultsPanel result={result} apiKey={activeApiKey || null} />
            </div>
          )}

          {/* Empty state */}
          {!result && !loading && !error && (
            <div className="card p-10 text-center fade-up">
              <div className="max-w-sm mx-auto">
                <div className="w-16 h-16 rounded-2xl bg-teal-500/10 border border-teal-500/20 flex items-center justify-center mx-auto mb-5">
                  <svg className="w-8 h-8 text-teal-400" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                    <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={1.5} d="M13 10V3L4 14h7v7l9-11h-7z" />
                  </svg>
                </div>
                <h3 className="text-lg font-bold text-slate-100 mb-2">Workstation Ready</h3>
                <p className="text-sm text-slate-500 leading-relaxed mb-7">
                  Upload store evidence to begin AI-powered cash-flow analysis and credit risk assessment
                </p>
                <div className="space-y-2 text-left">
                  <p className="label text-center mb-3">Evidence Checklist</p>
                  {[
                    { label: '3–5 store interior photos (Required)', done: storePhotos.length >= 3, status: storePhotos.length > 0 ? `${storePhotos.length} uploaded` : 'Not uploaded' },
                    { label: 'Bank statement (PDF) (Optional)', done: !!bankStatement, status: bankStatement ? bankStatement.name : 'Not uploaded' },
                    { label: 'Supplier bill (image) (Optional)', done: !!supplierBill, status: supplierBill ? supplierBill.file.name : 'Not uploaded' },
                  ].map(item => (
                    <div key={item.label} className={`flex items-center gap-3 p-3 rounded-xl border ${item.done ? 'bg-teal-500/[0.07] border-teal-500/20' : 'bg-white/[0.02] border-white/[0.07]'}`}>
                      <div className={`w-5 h-5 rounded-full flex items-center justify-center flex-shrink-0 ${item.done ? 'bg-teal-500' : 'bg-white/10'}`}>
                        <svg className="w-3 h-3 text-white" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={3} d="M5 13l4 4L19 7" />
                        </svg>
                      </div>
                      <div className="flex-1 min-w-0">
                        <p className={`text-sm font-semibold ${item.done ? 'text-teal-300' : 'text-slate-400'}`}>{item.label}</p>
                        <p className={`text-xs truncate ${item.done ? 'text-teal-500' : 'text-slate-600'}`}>{item.status}</p>
                      </div>
                    </div>
                  ))}
                  <div className="flex items-center gap-3 p-3 rounded-xl border bg-white/[0.02] border-white/[0.07] opacity-60">
                    <div className="w-5 h-5 rounded-full bg-white/10 flex items-center justify-center flex-shrink-0">
                      <svg className="w-3 h-3 text-slate-400" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                        <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M17.657 16.657L13.414 20.9a1.998 1.998 0 01-2.827 0l-4.244-4.243a8 8 0 1111.314 0z" />
                      </svg>
                    </div>
                    <div>
                      <p className="text-sm font-semibold text-slate-400">GPS Coordinates</p>
                      <p className="text-xs text-slate-600">{lat && lon ? `${lat}, ${lon}` : 'Optional — boosts geo accuracy'}</p>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          )}
        </div>

        {/* ── RIGHT: Validation Panel ── */}
        <div className="xl:col-span-3 lg:col-span-12">
          {result ? (
            <div className="space-y-4">
              <ValidationPanel
                fraudFlags={result.fraud_flags}
                locationTier={result.location_tier}
                geoMultiplier={result.geo_multiplier}
                confidenceScore={result.confidence_score}
                trustScore={result.trust_score}
                reasonCodes={result.reason_codes}
                visionFeatures={result.vision_features}
                riskFlags={result.risk_flags}
              />
              
              {/* Show Flashcards Button if any exist */}
              {flashcardsData.length > 0 && (
                <button 
                  onClick={() => setShowFlashcards(true)}
                  className="w-full flex items-center justify-center gap-2 p-3 bg-[var(--surface)] border border-[var(--semantic-error)] text-[var(--semantic-error)] hover:bg-[rgba(229,64,96,0.05)] rounded-xl font-semibold transition-colors"
                >
                  <svg className="w-5 h-5" fill="none" viewBox="0 0 24 24" stroke="currentColor">
                    <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M12 9v2m0 4h.01m-6.938 4h13.856c1.54 0 2.502-1.667 1.732-3L13.732 4c-.77-1.333-2.694-1.333-3.464 0L3.34 16c-.77 1.333.192 3 1.732 3z" />
                  </svg>
                  Review {flashcardsData.length} Fraud Signals
                </button>
              )}
            </div>
          ) : (
            <div className="card p-5 sticky top-[105px]">
              <div className="flex items-center gap-2 mb-5">
                <svg className="w-4 h-4 text-slate-500" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                  <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M9 12l2 2 4-4m5.618-4.016A11.955 11.955 0 0112 2.944a11.955 11.955 0 01-8.618 3.04A12.02 12.02 0 003 9c0 5.591 3.824 10.29 9 11.622 5.176-1.332 9-6.03 9-11.622 0-1.042-.133-2.052-.382-3.016z" />
                </svg>
                <h3 className="title">Validation & Risk Flags</h3>
              </div>
              <div className="space-y-2 mb-6">
                {['Address Mismatch', 'Inventory Staging', 'Vision vs Geo', 'Entity Conflict', 'Confidence Penalty'].map(name => (
                  <div key={name} className="flex items-center justify-between p-2.5 bg-white/[0.02] rounded-lg border border-white/[0.06]">
                    <span className="text-xs font-medium text-slate-500">{name}</span>
                    <span className="text-[10px] font-bold text-slate-600 bg-white/[0.04] border border-white/[0.07] px-2 py-0.5 rounded">PENDING</span>
                  </div>
                ))}
              </div>
              <div className="text-center py-4 border-t border-white/[0.06]">
                <p className="text-xs text-slate-600 font-medium">Risk assessment appears after analysis</p>
              </div>
            </div>
          )}
        </div>

      </div>

      <FraudFlashcardModal 
        isOpen={showFlashcards} 
        onClose={() => setShowFlashcards(false)} 
        flashcards={flashcardsData} 
      />
    </div>
  )
}
