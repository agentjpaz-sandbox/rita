import { expect, mock, test } from 'claude-code/testing'

const PANE = {
  plugin: 'rita-status',
  component: 'Pane',
  requestId: 'rita',
  props: {
    title: 'rita',
    isFocused: false,
    bodyColumns: 80,
    placement: 'dock',
    scroll: { offset: 0, bodyRows: 40 },
    view: {},
  },
} as const

const snapshot = (pending: number) => ({
  daemon: { up: true, pid: 4242 },
  profile: { name: 'minimal', chain: ['minimal'], switches: { gitguard: 'enforce' } },
  error: null,
  plugins: [{ name: 'gitguard', switch: 'enforce', required: true, state: 'loaded' }],
  off: [],
  alerts: [],
  grants: {
    pending: Array.from({ length: pending }, (_, i) => ({
      id: `g${i + 1}`, name: 'publish', rule: 'no-publish', session: 's1',
      reason: 'Publishing a package is visible to everyone.', requested_ms: 1_700_000_000_000,
    })),
    active: 0,
  },
  spend: { today_usd: 0.42, budget_usd_per_day: 5 },
  denies: [{ seq: 7, ts_ms: 1_700_000_000_000, session: 's1', event: 'pre_tool', tool: 'Bash', rule: 'no-rm-rf', reason: 'Recursive delete.' }],
  approve: { how: 'operator only', console: 'http://127.0.0.1:7482' },
})

const engine = (on: any, answers: Array<{ exitCode: number; stdout: string; stderr: string }>) => {
  const seen = { status: [] as (string | undefined)[], toasts: [] as string[], argv: [] as string[][] }
  mock.clock(on, { now: 1_700_000_000_000 })
  on('command.register', () => ({ value: { command: 'rita-panel' } }))
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('session.start', (_: any, e: any) => ({ cwd: e.cwd }))
  on('process.run', (_: any, e: any) => {
    seen.argv.push([...e.argv])
    const next = answers.length > 1 ? answers.shift()! : answers[0]!
    return { value: next }
  })
  on('ui.status', (_: any, e: any) => { seen.status.push(e.text); return { value: undefined } })
  on('ui.toast', (_: any, e: any) => { seen.toasts.push(e.text); return { value: undefined } })
  return seen
}

const ok = (pending: number) => ({ exitCode: 0, stdout: JSON.stringify(snapshot(pending)), stderr: '' })

test('the status line shows profile, daemon, pending grants and spend against budget', async ($, on) => {
  const seen = engine(on, [ok(0)])
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  expect(seen.argv[0]).toEqual(['rita', 'status', '--json', '--denies', '5'])
  expect(seen.status.at(-1)).toBe('rita: minimal | daemon up | 0 pending | $0.42/$5.00')
  expect(seen.toasts).toEqual([])
})

test('a new pending grant raises one toast, and the panel lists it read-only', async ($, on) => {
  const seen = engine(on, [ok(0), ok(1)])
  await $.session.start({ cwd: '/', surface: 'desktop', isInteractive: true })
  for (const surface of ['terminal', 'desktop'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    await ui.press({ key: 'refresh' })
    expect((await ui.find({ type: 'Text', text: /Pending grants/ }))?.text).toBe('Pending grants (1)')
    expect((await ui.find({ type: 'Text', text: /^g1 / }))?.text).toBe('g1  publish  rule no-publish')
    expect((await ui.find({ type: 'Text', text: /^#7 / }))?.text).toBe('#7 2023-11-14T22:13:20Z Bash no-rm-rf')
    expect((await ui.find({ type: 'Text', text: /rita grant approve/ }))?.text).toBe('Approve in your own terminal: rita grant approve <id>')
    // Read-only: the only button refreshes.
    expect(await ui.find({ type: 'Button', key: 'approve' })).toBeUndefined()
    await ui.unmount()
  }
  expect(seen.status.at(-1)).toBe('rita: minimal | daemon up | 1 pending | $0.42/$5.00')
  expect(seen.toasts.length).toBe(1)
  expect(seen.toasts[0]).toContain('publish (g1)')
})

test('no rita: the status line says so and the panel names the fix', async ($, on) => {
  const seen = engine(on, [{ exitCode: 1, stdout: '', stderr: 'rita: boom' }])
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  expect(seen.status.at(-1)).toBe('rita: not available (rita: boom)')
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /not available/ }))?.text).toBe('rita is not available.')
  await ui.unmount()
})
