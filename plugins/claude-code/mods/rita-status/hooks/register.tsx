// rita-status: rita's state inside Claude Code, read-only.
//
// - a status line: profile, daemon up or down, pending grants, today's spend against the budget;
// - a toast when a new grant request is pending;
// - a panel (`/rita-panel`) listing pending grants and recent denies, with where to approve.
//
// Everything comes from `rita status --json`, which writes nothing. There is no button or command
// here that approves, denies or revokes: that stays with the operator, in their own terminal.
import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { RitaView } from '../types'
import { newlyPending, paneLines, parseSnapshot, statusText } from './view'

const PANE = 'rita'
const EVERY_MS = 15_000
const view = atom({ plugin: 'rita-status', key: 'view' } as const, { snapshot: null, problem: null, at: 0 } as RitaView, {
  shape: 'view-1',
})

const refresh = async ($: EngineInterface): Promise<void> => {
  let next: RitaView
  try {
    const ran = await $.process.run(['rita', 'status', '--json', '--denies', '5'], { timeoutMs: 10_000 })
    const snapshot = ran.exitCode === 0 ? parseSnapshot(ran.stdout) : null
    const problem = snapshot ? null : (ran.stderr.trim() || `rita status exited ${ran.exitCode}`).slice(0, 200)
    next = { snapshot, problem, at: await $.clock.now() }
  } catch (err) {
    next = { snapshot: null, problem: 'rita is not on PATH', at: await $.clock.now() }
  }
  const before = await read($, view)
  await update($, view, () => next)
  $.ui.status(statusText(next.snapshot, next.problem))
  if (next.snapshot) {
    for (const g of newlyPending(before.snapshot, next.snapshot)) {
      $.ui.toast(`rita: grant ${g} is pending. Approve in your own terminal: rita grant approve <id>`)
    }
  }
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    const started = await next(e)
    await $.command.register({
      name: 'rita-panel',
      description: 'Show rita pending grants and recent denies in a panel (read-only)',
    })
    await refresh($)
    $.clock.every(EVERY_MS, () => refresh($))
    return started
  })

  // A turn can open a grant request or hit a deny: look again when it ends.
  on('turn.complete', async ($, e, next) => {
    const done = await next(e)
    await refresh($)
    return done
  })

  on('command.run', { command: 'rita-panel' }, async $ => {
    await refresh($)
    await $.ui.open({ id: PANE, title: 'rita' })
    return { text: 'rita panel opened (read-only; approving stays in your terminal).' }
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Text, Button } = $.ui.resolve(e)
    const v = await read($, view)
    const lines = paneLines(v.snapshot, v.problem)
    return (
      <Box flexDirection="column">
        {lines.map(l => (
          <Text bold={l.tone === 'bold'} dimColor={l.tone === 'dim'} color={l.tone === 'warn' ? 'yellow' : undefined}>
            {l.text === '' ? ' ' : l.text}
          </Text>
        ))}
        <Button key="refresh" label="Refresh" onPress={() => refresh($)} />
      </Box>
    )
  })
}
