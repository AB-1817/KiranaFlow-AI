'use client'

import { FormEvent, useState } from 'react'
import { enableMfa, setupMfa, resetPassword } from '@/lib/api'

/** Second-factor enrolment for the signed-in operator, and password reset with a one-time token. */
export default function OperatorSecurity({ sessionToken }: { sessionToken: string }) {
  const [secret, setSecret] = useState('')
  const [code, setCode] = useState('')
  const [resetToken, setResetToken] = useState('')
  const [newPassword, setNewPassword] = useState('')
  const [message, setMessage] = useState('')

  const run = async (work: () => Promise<void>) => {
    setMessage('')
    try {
      await work()
    } catch (err: any) {
      setMessage(err.message || 'Request failed')
    }
  }

  const enrol = () => run(async () => setSecret((await setupMfa(sessionToken)).secret))

  const confirm = (e: FormEvent) => {
    e.preventDefault()
    run(async () => {
      await enableMfa(sessionToken, code)
      setSecret('')
      setCode('')
      setMessage('Second factor is on. You will need a code at each sign-in.')
    })
  }

  const reset = (e: FormEvent) => {
    e.preventDefault()
    run(async () => {
      await resetPassword(resetToken.trim(), newPassword)
      setResetToken('')
      setNewPassword('')
      setMessage('Password changed. Sign in with the new password.')
    })
  }

  return (
    <div className="card p-5 space-y-3">
      <p className="title">Account security</p>

      {sessionToken && !secret && (
        <button type="button" onClick={enrol} className="btn-secondary text-xs">Set up second factor</button>
      )}
      {secret && (
        <form onSubmit={confirm} className="space-y-2">
          <p className="text-xs text-slate-500">
            Add this key to an authenticator app, then enter its 6-digit code.
          </p>
          <p className="mono text-xs break-all">{secret}</p>
          <div className="flex gap-2">
            <input
              inputMode="numeric"
              pattern="\d{6}"
              required
              aria-label="Authenticator code"
              placeholder="123456"
              value={code}
              onChange={e => setCode(e.target.value)}
              className="input text-xs py-2 mono"
            />
            <button type="submit" className="btn-primary text-xs px-4">Turn on</button>
          </div>
        </form>
      )}

      <form onSubmit={reset} className="space-y-2">
        <p className="text-xs text-slate-500">Forgot your password? Ask an admin for a reset token.</p>
        <input
          required
          aria-label="Reset token"
          placeholder="kf_reset_..."
          value={resetToken}
          onChange={e => setResetToken(e.target.value)}
          className="input text-xs py-2 mono"
        />
        <div className="flex gap-2">
          <input
            type="password"
            required
            minLength={8}
            aria-label="New password"
            placeholder="New password (min 8 characters)"
            value={newPassword}
            onChange={e => setNewPassword(e.target.value)}
            className="input text-xs py-2"
          />
          <button type="submit" className="btn-secondary text-xs px-4">Set password</button>
        </div>
      </form>

      {message && <p role="status" className="text-xs text-teal-400">{message}</p>}
    </div>
  )
}
