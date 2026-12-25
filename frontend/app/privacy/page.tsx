'use client'

import { FormEvent, useState } from 'react'
import { requestReview } from '@/lib/api'

const sections: [string, string][] = [
  ['What we collect', 'Shop photos, the shop location, and any bank statement, supplier bill, payment receipt or video you choose to send.'],
  ['Why', 'To help a lender estimate the shop’s cash flow and check the evidence. A credit officer makes the decision.'],
  ['How long', 'Uploaded files are deleted after about an hour. The lender keeps the assessment result for as long as its record-keeping duties require.'],
  ['Accuracy study', 'Only if you agree separately: your verified sales figure and shop photos, with faces blurred, are kept to test how accurate the tool is. You can withdraw at any time.'],
  ['Who else handles it', 'Our hosting, storage and error-reporting providers. Address search on the map is sent to OpenStreetMap.'],
  ['Your choices', 'You can ask the lender what is held about you, ask for it to be corrected or erased, and ask for a decision to be reviewed.'],
]

export default function PrivacyPage() {
  const [assessmentId, setAssessmentId] = useState('')
  const [contact, setContact] = useState('')
  const [message, setMessage] = useState('')
  const [reply, setReply] = useState('')

  const submit = async (e: FormEvent) => {
    e.preventDefault()
    setReply('')
    try {
      setReply((await requestReview(assessmentId.trim(), contact.trim(), message.trim())).message)
      setMessage('')
    } catch (err: any) {
      setReply(err.message || 'Could not send the request. Please try again later.')
    }
  }

  return (
    <div className="max-w-2xl mx-auto px-4 sm:px-6 py-6 space-y-5">
      <h1 className="text-xl font-bold text-slate-100 tracking-tight">Privacy and review requests</h1>
      <p className="card p-4 text-xs text-amber-400">
        Draft notice, awaiting legal review. Do not rely on it for real borrower data yet.
      </p>
      {sections.map(([title, body]) => (
        <section key={title}>
          <h2 className="title mb-1">{title}</h2>
          <p className="text-sm text-slate-500">{body}</p>
        </section>
      ))}

      <form id="review" onSubmit={submit} className="card p-5 space-y-3">
        <h2 className="title">Ask for a decision to be reviewed</h2>
        <input required minLength={5} aria-label="Assessment reference" placeholder="Assessment reference (kf_asm_…)"
          value={assessmentId} onChange={e => setAssessmentId(e.target.value)} className="input text-sm py-2 mono" />
        <input required minLength={5} aria-label="Phone or email" placeholder="Your phone number or email"
          value={contact} onChange={e => setContact(e.target.value)} className="input text-sm py-2" />
        <textarea required minLength={5} maxLength={1000} rows={4} aria-label="What should be looked at"
          placeholder="What should be looked at again?" value={message} onChange={e => setMessage(e.target.value)}
          className="input text-sm py-2" />
        <button type="submit" className="btn-primary text-xs px-4 py-2">Send request</button>
        {reply && <p role="status" className="text-sm text-teal-400">{reply}</p>}
      </form>
    </div>
  )
}
