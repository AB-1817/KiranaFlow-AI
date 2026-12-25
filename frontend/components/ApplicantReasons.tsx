import Link from 'next/link'

/** Plain-language reasons the officer can read out to the applicant. */
export default function ApplicantReasons({ reasons }: { reasons?: string[] }) {
  if (!reasons?.length) return null
  return (
    <div className="card p-5">
      <p className="label mb-2">What this means for the applicant</p>
      <ul className="list-disc pl-5 space-y-1 text-sm text-slate-300">
        {reasons.map(line => <li key={line}>{line}</li>)}
      </ul>
      <p className="text-xs text-slate-500 mt-2">
        The applicant can <Link href="/privacy#review" className="text-teal-400 font-semibold">ask for a review</Link> with
        the assessment reference.
      </p>
    </div>
  )
}
