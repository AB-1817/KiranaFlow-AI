import Link from 'next/link'

/** Shown when the database could not be read, instead of quietly showing other data. */
export default function LoadError({ message, onRetry }: { message: string; onRetry: () => void }) {
  return (
    <div role="alert" className="card p-6 border-red-500/35">
      <p className="text-sm font-bold text-red-400">Could not load data from the database</p>
      <p className="text-xs text-slate-500 mt-1 break-words">{message}</p>
      <div className="flex flex-wrap gap-2 mt-3">
        <button type="button" onClick={onRetry} className="btn-secondary text-xs">Try again</button>
        <Link href="/console" className="btn-ghost text-xs">Check sign-in in Console</Link>
      </div>
    </div>
  )
}
