export type RitaGrant = { id: string; name: string; rule: string; session: string | null; reason: string; requested_ms: number }
export type RitaDeny = { seq: number; ts_ms: number; tool: string; event: string; rule: string; reason: string }
export type RitaSnapshot = {
  daemon: { up: boolean; pid: number | null }
  profile: { name: string; chain: string[]; switches: Record<string, string> } | null
  error: string | null
  plugins: { name: string; switch: string | null; required: boolean; state: string | null }[]
  alerts: string[]
  grants: { pending: RitaGrant[]; active: number }
  spend: { today_usd: number | null; budget_usd_per_day: number | null }
  denies: RitaDeny[]
  approve: { how: string; console: string }
}
export type RitaView = { snapshot: RitaSnapshot | null; problem: string | null; at: number }

declare module 'claude-code' {
  interface PluginState {
    'rita-status': { view: Shaped<RitaView> }
  }
}
