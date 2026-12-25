'use client'

import { FormEvent, useEffect, useRef, useState } from 'react'
import Link from 'next/link'
import { getCaptureToken, submitPrediction } from '@/lib/api'
import { loadB2BCredentials } from '@/lib/store'

const CATEGORIES = ['Balanced', 'Staples-heavy', 'FMCG-dominant', 'Specialist']
const PROBLEMS: Record<string, string> = {
  officer_has_no_second_factor: 'Set up a second factor on your account first.',
  location_missing: 'The shop location was missing.',
  photos_not_from_in_app_camera: 'The photos did not come from this camera.',
}

export default function VisitPage() {
  const [token, setToken] = useState('')
  const [storeRef, setStoreRef] = useState('')
  const [category, setCategory] = useState('Balanced')
  const [consent, setConsent] = useState(false)
  const [photos, setPhotos] = useState<{ file: File; preview: string }[]>([])
  const [position, setPosition] = useState<{ lat: number; lon: number } | null>(null)
  const [cameraOpen, setCameraOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const videoRef = useRef<HTMLVideoElement>(null)
  const streamRef = useRef<MediaStream | null>(null)

  const stopCamera = () => {
    streamRef.current?.getTracks().forEach(t => t.stop())
    streamRef.current = null
    setCameraOpen(false)
  }

  useEffect(() => {
    // Only a logged-in officer counts as a visit, so an API key is not used here.
    setToken(loadB2BCredentials().operatorToken || '')
    return () => streamRef.current?.getTracks().forEach(t => t.stop())
  }, [])

  useEffect(() => {
    if (cameraOpen && videoRef.current) videoRef.current.srcObject = streamRef.current
  }, [cameraOpen])

  const openCamera = async () => {
    setMessage('')
    try {
      streamRef.current = await navigator.mediaDevices.getUserMedia({
        video: { facingMode: { ideal: 'environment' }, width: { ideal: 1280 }, height: { ideal: 960 } },
        audio: false,
      })
      setCameraOpen(true)
    } catch {
      setMessage('The camera could not be opened. Allow camera access and try again.')
    }
  }

  const capture = () => {
    const video = videoRef.current
    if (!video || video.videoWidth === 0) return
    const canvas = document.createElement('canvas')
    canvas.width = video.videoWidth
    canvas.height = video.videoHeight
    canvas.getContext('2d')?.drawImage(video, 0, 0)
    canvas.toBlob(blob => {
      if (!blob) return
      const file = new File([blob], `live_capture_${Date.now()}.jpg`, { type: 'image/jpeg' })
      setPhotos(p => [...p, { file, preview: URL.createObjectURL(file) }].slice(0, 5))
    }, 'image/jpeg', 0.92)
  }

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
    if (photos.length < 3) return setMessage('Take 3 to 5 photos.')
    if (!position) return setMessage('Record the shop location first.')
    setBusy(true)
    setMessage('')
    stopCamera()
    try {
      const result = await submitPrediction(photos.map(p => p.file), null, null, null, position.lat, position.lon,
        undefined, undefined, undefined, {
          apiKey: token,
          externalRefId: storeRef.trim(),
          consentGranted: consent,
          consentId: `visit_${Date.now()}`,
          storeCategory: category,
          captureToken: await getCaptureToken(),
        })
      if (result.site_visit?.verified) {
        setMessage(`Visit recorded: ${result.assessment_id}. Another person can now review it in the Audit Log.`)
        setStoreRef('')
        setPhotos([])
        setPosition(null)
        setConsent(false)
      } else {
        const why = (result.site_visit?.problems || []).map(p => PROBLEMS[p] || p).join(' ')
        setMessage(`Assessed as ${result.assessment_id}, but it does not count as a visit. ${why}`)
      }
    } catch (err: any) {
      const reasons: string[] = err.reasonCodes || []
      setMessage(err.status === 422
        ? `These photos did not pass the shop check, so this is not a visit. Take them again. ${reasons.join(', ')}`
        : err.message || 'Could not save. Check your connection and try again.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="max-w-xl mx-auto px-4 sm:px-6 py-6 space-y-4">
      <h1 className="text-xl font-bold text-slate-100 tracking-tight">Site visit</h1>
      <p className="text-sm text-slate-500">
        Take these photos yourself, inside the shop. A loan cannot be approved without them.
      </p>
      {!token && (
        <p role="alert" className="card p-4 text-sm text-amber-400">
          Sign in as an operator in the <Link href="/console" className="underline">Console</Link> first. An API key does not count.
        </p>
      )}

      <form onSubmit={submit} className="card p-5 space-y-3">
        <label className="label block">Shop reference (use the application&apos;s reference)
          <input required minLength={2} value={storeRef} onChange={e => setStoreRef(e.target.value)} className="input text-sm py-2 w-full" />
        </label>
        <label className="label block">Store category
          <select value={category} onChange={e => setCategory(e.target.value)} className="input text-sm py-2 w-full">
            {CATEGORIES.map(c => <option key={c}>{c}</option>)}
          </select>
        </label>

        {cameraOpen ? (
          <div className="space-y-2">
            <video ref={videoRef} autoPlay playsInline muted className="w-full rounded-lg bg-black" />
            <div className="flex gap-2">
              <button type="button" onClick={capture} disabled={photos.length >= 5} className="btn-primary flex-1 justify-center text-xs py-2">
                Take photo ({photos.length}/5)
              </button>
              <button type="button" onClick={stopCamera} className="btn-secondary text-xs px-3 py-2">Done</button>
            </div>
          </div>
        ) : (
          <button type="button" onClick={openCamera} className="btn-secondary w-full justify-center text-xs py-2">
            Open camera ({photos.length}/5 taken)
          </button>
        )}

        {photos.length > 0 && (
          <div className="grid grid-cols-3 gap-1.5">
            {photos.map((photo, i) => (
              <button key={photo.preview} type="button" onClick={() => setPhotos(photos.filter((_, j) => j !== i))} aria-label={`Remove photo ${i + 1}`}>
                {/* eslint-disable-next-line @next/next/no-img-element */}
                <img src={photo.preview} alt={`Photo ${i + 1}`} className="w-full aspect-square object-cover rounded-lg" />
              </button>
            ))}
          </div>
        )}

        <button type="button" onClick={locate} className="btn-secondary w-full justify-center text-xs py-2">
          {position ? `Location recorded: ${position.lat.toFixed(5)}, ${position.lon.toFixed(5)}` : 'Record shop location'}
        </button>

        <label className="flex items-start gap-2 text-xs text-slate-400">
          <input type="checkbox" required checked={consent} onChange={e => setConsent(e.target.checked)} className="mt-0.5" />
          <span>The owner agrees to the shop being photographed and assessed.</span>
        </label>

        <button type="submit" disabled={busy || !token} className="btn-primary w-full justify-center text-sm py-2 disabled:opacity-50">
          {busy ? 'Assessing…' : 'Submit visit'}
        </button>
        {message && <p role="status" className="text-sm text-teal-400">{message}</p>}
      </form>
    </div>
  )
}
