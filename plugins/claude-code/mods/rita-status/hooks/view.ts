// What the status line and the panel say, from one `rita status --json` snapshot. Pure: no `$`,
// so it reads the same in a session and under `claude plugin test`.
import type { RitaSnapshot } from '../types'

const usd = (v: number | null | undefined): string =>
  typeof v === 'number' ? `$${v.toFixed(2)}` : '?'

export const parseSnapshot = (stdout: string): RitaSnapshot | null => {
  try {
    const v = JSON.parse(stdout) as RitaSnapshot
    return v && typeof v === 'object' && 'grants' in v ? v : null
  } catch {
    return null
  }
}

// `rita: minimal | daemon up | 1 pending | $0.42/$5.00`, the same words as `rita status --line`.
export const statusText = (s: RitaSnapshot | null, problem: string | null): string => {
  if (s === null) return `rita: not available${problem ? ` (${problem})` : ''}`
  const profile = s.profile?.name ?? 'core only'
  const daemon = s.daemon.up ? 'daemon up' : 'daemon down'
  const pending = s.grants.pending.length
  const budget = s.spend.budget_usd_per_day
  const money = usd(s.spend.today_usd) + (typeof budget === 'number' ? `/${usd(budget)}` : '')
  const broken = s.error ? ' | PROFILE ERROR' : ''
  return `rita: ${profile} | ${daemon} | ${pending} pending | ${money}${broken}`
}

// The pending grants that were not pending in the previous snapshot: each gets one toast.
export const newlyPending = (before: RitaSnapshot | null, now: RitaSnapshot): string[] => {
  const seen = new Set((before?.grants.pending ?? []).map(g => g.id))
  return now.grants.pending.filter(g => !seen.has(g.id)).map(g => `${g.name} (${g.id})`)
}

const iso = (ms: number): string => new Date(ms).toISOString().replace(/\.\d+Z$/, 'Z')

export type PaneLine = { text: string; tone?: 'dim' | 'bold' | 'warn' }

// The panel's lines: read-only. Approving is named, never offered: it is the operator's, in a
// terminal, with the operator token.
export const paneLines = (s: RitaSnapshot | null, problem: string | null): PaneLine[] => {
  if (s === null) {
    return [
      { text: 'rita is not available.', tone: 'warn' },
      { text: problem ?? 'No answer from `rita status`.', tone: 'dim' },
      { text: 'Fix: put the rita binary on PATH (make build).', tone: 'dim' },
    ]
  }
  const out: PaneLine[] = [{ text: statusText(s, null), tone: 'bold' }]
  if (s.error) out.push({ text: `Profile error: ${s.error}`, tone: 'warn' })
  for (const a of s.alerts ?? []) out.push({ text: `alert: ${a}`, tone: 'warn' })
  out.push({ text: '' })
  out.push({ text: `Pending grants (${s.grants.pending.length})`, tone: 'bold' })
  if (s.grants.pending.length === 0) out.push({ text: 'none', tone: 'dim' })
  for (const g of s.grants.pending) {
    out.push({ text: `${g.id}  ${g.name}  rule ${g.rule}` })
    if (g.reason) out.push({ text: `  ${g.reason}`, tone: 'dim' })
  }
  out.push({ text: '' })
  out.push({ text: `Recent denies (${s.denies.length})`, tone: 'bold' })
  if (s.denies.length === 0) out.push({ text: 'none', tone: 'dim' })
  for (const d of s.denies) {
    out.push({ text: `#${d.seq} ${iso(d.ts_ms)} ${d.tool || d.event} ${d.rule}` })
    if (d.reason) out.push({ text: `  ${d.reason}`, tone: 'dim' })
  }
  out.push({ text: '' })
  out.push({ text: 'Approve in your own terminal: rita grant approve <id>', tone: 'dim' })
  out.push({ text: `Console (loopback): ${s.approve.console}`, tone: 'dim' })
  return out
}
