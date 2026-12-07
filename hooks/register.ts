import type { On } from 'claude-code'

/**
 * decision-pack's mod half.
 *
 * The local daemon (lib/dpd.py, started by the SessionStart hook through `decision-pack ensure`) serves every pack at
 * http://127.0.0.1:47851/p/<project>/ and queues the page's answers for a session. This module is the primary
 * channel, the way Carat delivers notes: it spawns `decision-pack monitor --jsonl` for this session, which holds the
 * daemon's stream open, and submits each answer as a prompt the moment it is saved (it runs once the session is
 * idle). The plugin monitor (monitors/monitors.json) is the same stream for sessions without this module; the
 * daemon hands each message to one stream per session, never both. This module also:
 *   - shows the open decisions under the prompt ("3 open · next due 5:00 PM EST · 1 not closed"); UI only;
 *   - answers `/decision-pack [status | open <p> | poll | sync <p> | due | local <p>]`;
 *   - is the fallback channel too. Every 5 s it reads ~/.claude/decision-pack/summary.json (the daemon rewrites it every
 *     2 s); when a message routed to this session has waited 30 s with no monitor ack, it claims it
 *     (`ctl msg-claim`), submits it as the user's next prompt, and acks it handed (or the exact error). A message this
 *     process already submitted is never submitted again: after a lost ack only the ack is resent;
 *   - tags the turn a message starts ([dp:<project>:<msg_id>], as Carat does) and, when the turn completes, tells the
 *     daemon (`ctl msg-status <id> --status answered`), so the page's send bar knows Claude has it;
 *   - runs `decision-pack ensure` when the summary is more than 30 s old (the daemon is down);
 *   - stays out of scripted runs (-p, the SDK).
 */
const REFRESH_MS = 60_000
const SUMMARY_MS = 5_000
const HELLO_MS = 30_000
const STALE_MS = 30_000
const ACK_TRIES = 3
const TAG = /^\[dp:([A-Za-z0-9._-]+):(m_[0-9a-f]+)\]/

type Summary = { updated_at?: number; msgq?: Record<string, { n: number; oldest: number }> }
type Msg = { id: string; project: string; text: string }

const st = { sid: '', summaryPath: '', lastEnsure: 0, delivering: false, interactive: true, streaming: false }
const outcomes = new Map<string, string[]>()
const inFlight = new Set<string>() // submitted, prompt not yet in: the stream and the 30 s claim never both submit it
const turnToMsg = new Map<string, string>()

async function dp($: any, args: string[], timeoutMs = 20_000): Promise<{ ok: boolean; out: string }> {
  try {
    const r = await $.process.run(['python3', '-I', `${$.plugin.root}/lib/dp.py`, ...args], { timeoutMs })
    return { ok: r.exitCode === 0, out: (r.exitCode === 0 ? r.stdout : r.stderr || r.stdout).trim() }
  } catch (err) {
    return { ok: false, out: `could not run python3 (${err instanceof Error ? err.message : String(err)})` }
  }
}

async function refresh($: any): Promise<void> {
  const r = await dp($, ['status', '--line'])
  $.ui.status(r.ok ? r.out.replace(/^Decisions: /, '') : 'status failed')
}

async function ack($: any, id: string, args: string[]): Promise<void> {
  for (let i = 0; i < ACK_TRIES; i++) {
    if ((await dp($, ['ctl', 'msg-ack', id, ...args, '--session', st.sid])).ok) return
  }
}

async function deliver($: any): Promise<void> {
  if (!st.sid || st.delivering) return
  st.delivering = true
  try {
    const r = await dp($, ['ctl', 'msg-claim', '--session', st.sid])
    if (!r.ok) return
    let got: Msg[] = []
    try {
      got = JSON.parse(r.out) as Msg[]
    } catch {
      return
    }
    for (const m of got) await submit($, m)
  } finally {
    st.delivering = false
  }
}

/** Submit one message as the user's next prompt, once: a message this process already submitted only gets its ack. */
async function submit($: any, m: Msg): Promise<void> {
  const done = outcomes.get(m.id)
  if (done) return ack($, m.id, done)
  if (inFlight.has(m.id)) return
  inFlight.add(m.id)
  let err = ''
  try {
    await $.prompt.submit({ text: m.text, asUser: true })
  } catch (e) {
    err = e instanceof Error ? e.message : String(e)
  }
  const args = err ? ['--error', err.slice(0, 200)] : ['--handed']
  outcomes.set(m.id, args)
  inFlight.delete(m.id)
  await ack($, m.id, args)
}

/**
 * The live channel (Carat's pattern): a long-lived `decision-pack monitor --jsonl` for this session. Each line is
 * one message, submitted at once. The ack here (handed, or the submit error) is the only one: the stream does not ack
 * what it prints. If the stream ends, it is started again after a short wait.
 */
async function stream($: any, cwd: string): Promise<void> {
  if (st.streaming) return
  st.streaming = true
  // The hook environment carries CLAUDE_PID, so the stream stops when this Claude does instead of staying behind.
  const proc = $.process.spawn({
    argv: ['python3', '-I', `${$.plugin.root}/lib/dp.py`, 'monitor', '--session', st.sid, '--cwd', cwd, '--jsonl'],
    env: await $.process.hookEnv(),
  })
  let pending = ''
  void (async () => {
    try {
      for await (const piece of proc) {
        if (piece.stream === 'stderr') continue
        pending += piece.text
        const lines = pending.split('\n')
        pending = lines.pop() ?? ''
        for (const line of lines) {
          if (!line.trim()) continue
          let m: { id?: string; project?: string; text?: string }
          try {
            m = JSON.parse(line)
          } catch {
            continue
          }
          if (m.id && m.project && m.text) void submit($, { id: m.id, project: m.project, text: `[dp:${m.project}:${m.id}] ${m.text}` })
        }
      }
    } catch (err) {
      $.ui.log(`decision-pack: answer stream stopped (${err instanceof Error ? err.message : String(err)})`, { to: 'debug' })
    } finally {
      st.streaming = false
      $.clock.after(5_000, () => void stream($, cwd))
    }
  })()
}

async function poll($: any): Promise<void> {
  let s: Summary | null = null
  try {
    s = JSON.parse(await $.fs.read(st.summaryPath)) as Summary
  } catch {
    s = null
  }
  const now = $.clock.now()
  if (!s || !s.updated_at || now - s.updated_at > STALE_MS) {
    if (now - st.lastEnsure > 60_000) {
      st.lastEnsure = now
      void dp($, ['ensure', '--quiet'])
    }
    return
  }
  const mine = s.msgq?.[st.sid]
  if (mine && mine.n > 0 && now - mine.oldest >= STALE_MS) void deliver($)
}

export function register(on: On) {
  on('session.start', async ($, e: any, next) => {
    await $.command.register({
      name: 'decision-pack',
      description: 'Decision packs: list them, open one, or `sync <project>` to read answers back',
      argumentHint: '[status|open <project>|poll|sync <project>|due|local <project>]',
      immediate: true,
    })
    $.clock.every(REFRESH_MS, () => {
      void refresh($)
    })
    void refresh($)
    // Scripted runs (-p, the SDK) never take page answers: a prompt submitted there has no one to read it.
    st.interactive = e?.isInteractive !== false
    if (!st.interactive) return next(e)
    try {
      st.sid = await $.session.id()
    } catch {
      st.sid = ''
    }
    const home = await $.env.get('HOME')
    const stateDir = await $.env.get('DP_STATE_DIR')
    st.summaryPath = stateDir ? `${stateDir}/summary.json` : `${home}/.claude/decision-pack/summary.json`
    if (st.sid) {
      $.clock.every(SUMMARY_MS, () => {
        void poll($)
      })
      $.clock.every(HELLO_MS, () => {
        void dp($, ['ctl', 'hello', '--session', st.sid])
      })
      void dp($, ['ctl', 'hello', '--session', st.sid])
      void stream($, await $.session.cwd())
    }
    return next(e)
  })

  on('command.run', { command: 'decision-pack' }, async ($, e) => {
    const parts = e.args.trim().split(/\s+/).filter(Boolean)
    const sub = (parts[0] || 'status').toLowerCase()
    let r
    if (sub === 'status') r = await dp($, ['status'])
    else if (sub === 'open' && parts[1]) r = await dp($, ['open', parts[1], ...(parts[2] ? [parts[2]] : [])])
    else if (sub === 'sync' && parts[1]) r = await dp($, ['sync', parts[1]])
    else if (sub === 'poll') r = await dp($, ['poll'])
    else if (sub === 'due') r = await dp($, ['due'])
    else if (sub === 'local' && parts[1]) r = await dp($, ['local', parts[1]])
    else return { text: 'Usage: /decision-pack [status | open <project> | poll | sync <project> | due | local <project>]' }
    await refresh($)
    return { text: r.ok ? r.out : `${sub} failed: ${r.out}` }
  })

  // A turn that starts with a delivered page message is that message's answer.
  on('turn.start', async ($, e: any, next) => {
    if (st.interactive && e.agentId === undefined && typeof e.text === 'string') {
      const m = e.text.match(TAG)
      if (m) turnToMsg.set(e.turnId, m[2])
    }
    return next(e)
  })

  on('turn.complete', async ($, e: any, next) => {
    const id = turnToMsg.get(e.turnId)
    if (id) {
      turnToMsg.delete(e.turnId)
      void dp($, ['ctl', 'msg-status', id, '--status', e.reason === 'answer' ? 'answered' : 'ended'])
    }
    return next(e)
  })
}
