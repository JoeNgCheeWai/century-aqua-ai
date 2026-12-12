'use client';

import Link from 'next/link';
import { useState } from 'react';
import {
  buildActivity, buildAgents, buildPulse, buildTabs, currentWork, sendExecutiveMessage, statusOf,
  useAgentRoster, usePendingApprovals, useRecentAudit, useSystemPulse,
  type AgentId,
} from '@/lib/system-control-data';
import { composerNote, connectionNote, emptyThreads, sendTurn, statusDot, type ChatThreads, type RosterState } from '@/lib/system-control-chat';
import { sora, inter } from './fonts';
import './system-control.css';

// DeepAqua System Control: internal founder console. Every figure comes from the backend through the /api/foundry proxy (see lib/system-control-data.ts);
// an executive is live only when the backend's roster says so. The chat history is local React state: it lasts until the page is reloaded.
const ROSTER_POLL_MS = 10_000; // the roster carries the "working now" status, so it is polled faster than the rest (30 s)
const MAX_PENDING_SHOWN = 3;

type Sending = { agent: AgentId; text: string } | null;
type SendError = { agent: AgentId; text: string } | null;

export default function SystemControl() {
  const [agentId, setAgentId] = useState<AgentId>('cao');
  const [draft, setDraft] = useState('');
  const [threads, setThreads] = useState<ChatThreads>(emptyThreads);
  const [sending, setSending] = useState<Sending>(null);
  const [sendError, setSendError] = useState<SendError>(null);

  const roster = useAgentRoster(ROSTER_POLL_MS);
  const pulseState = useSystemPulse();
  const audit = useRecentAudit(20);
  const pending = usePendingApprovals();

  const agents = buildAgents(roster.data);
  const tabs = buildTabs(pending.data);
  const pulse = buildPulse(roster.data, pulseState.data, pending.data);
  const activity = buildActivity(audit.data);
  const rosterState: RosterState = roster.data ? 'ready' : roster.error ? 'error' : 'loading';
  const cur = agents.find((a) => a.id === agentId)!;
  const liveCount = agents.filter((a) => a.live).length;
  const thread = threads[agentId];
  const isSending = sending?.agent === agentId;
  const note = composerNote(cur, rosterState); // why this composer cannot send, or null when it can
  const working = currentWork(roster.data, agentId); // the backend's polled "processing" status, never a timer
  const jobs = pending.data?.jobs ?? [];

  const rosterNote = connectionNote(roster);
  const pulseNote = connectionNote({ loading: pulseState.loading || roster.loading, error: pulseState.error ?? roster.error });
  const pendingNote = connectionNote(pending);
  const activityNote = connectionNote(audit);

  async function send() {
    const text = draft.trim();
    if (note !== null || isSending || !text) return;
    const target = agentId;
    setSending({ agent: target, text });
    setSendError(null);
    const outcome = await sendTurn(sendExecutiveMessage, cur, text, thread);
    setSending(null);
    if (outcome.ok) {
      setThreads((all) => ({ ...all, [target]: [...all[target], outcome.user, outcome.reply] }));
      setDraft((d) => (d.trim() === text ? '' : d)); // only clear what was sent: never wipe something typed since
      roster.refresh();
      audit.refresh();
    } else {
      setSendError({ agent: target, text: outcome.error }); // the draft stays in the box
    }
  }

  return (
    <div className={`da-sc ${sora.variable} ${inter.variable}`}>
      <header className="hd">
        <div className="brand">
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img src="/deepaqua/logo-lockup-light.svg" alt="DeepAqua" />
          <div className="t">
            <h1>System Control</h1>
            <p>Copilot mode · Human-in-the-loop · Internal working surface</p>
          </div>
        </div>
        <div className="hdr">
          <span className="pill">Founder access · [NAME]</span>
          <button className="privacy" type="button" aria-label="Privacy mode">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="#0B6E82" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><rect x="4" y="11" width="16" height="10" rx="2" /><path d="M8 11V8a4 4 0 0 1 8 0v3" /></svg>
            Privacy mode: On
          </button>
        </div>
      </header>

      <nav className="tabs" aria-label="System Control sections">
        {tabs.map((t) => {
          const inner = (
            <>
              <span className="dot" aria-hidden="true" />
              {t.label}
              {t.badge && <span className="badge">{t.badge}</span>}
              {t.planned && <span className="tag">PLANNED</span>}
            </>
          );
          if (t.id === 'console') return <button key={t.id} type="button" className="tab" aria-current="page">{inner}</button>;
          if (t.planned || !t.href) return <button key={t.id} type="button" className="tab planned" aria-disabled="true">{inner}</button>;
          return <Link key={t.id} href={t.href} className="tab">{inner}</Link>;
        })}
      </nav>

      <div className="body">
        <aside className="panel roster">
          <div className="ph"><h2>Agent Roster</h2><span title={roster.error ?? undefined}>{rosterNote ?? `${liveCount} live · ${agents.length - liveCount} planned`}</span></div>
          {agents.map((a) => {
            const dot = statusDot(a.live, statusOf(roster.data, a.id));
            return (
              <button key={a.id} type="button" className="ag" aria-pressed={a.id === agentId} onClick={() => setAgentId(a.id)}>
                <span className={`glyph ${a.live ? 'live' : 'plan'}`}>{a.code}</span>
                <span className="nm"><b>{a.title}</b><i>{a.role}</i></span>
                {dot && <span className={`sdot ${dot.tone}`} role="img" aria-label={dot.label} title={dot.label} />}
                <span className={`st ${a.live ? 'live' : 'plan'}`}>{rosterState !== 'ready' ? '…' : a.live ? 'LIVE' : 'PLANNED'}</span>
              </button>
            );
          })}
          <p className="note">Dr. Aqua is the public face. Questions from the site reach the executives; here you speak to them directly. The Chief of Staff is live as your strategic advisor, and the CSO is live for fish health, disease and vaccine questions. An agent shows as planned only when the backend says it is not live.</p>
        </aside>

        <main className="work">
          <div className="wh">
            <div className="who">
              <span className={`glyph ${cur.live ? 'live' : 'plan'}`}>{cur.code}</span>
              <div><h2>{cur.title}</h2><p>{cur.role}</p></div>
            </div>
            <div className="chips"><span>{cur.stats}</span></div>
          </div>

          <div className="thread" aria-live="polite">
            {thread.map((m, i) => (
              <div key={i} className={`msg ${m.who}`}>
                <span className={`glyph ${m.who === 'you' ? 'you' : 'live'}`}>{m.who === 'you' ? 'JOE' : cur.code}</span>
                <div className="c">
                  <div className="l">{m.who === 'you' ? 'You' : `${cur.code} · ${cur.title}`}</div>
                  <div className="x">{m.text}</div>
                </div>
              </div>
            ))}
            {isSending && sending && (
              <div className="msg you">
                <span className="glyph you">JOE</span>
                <div className="c"><div className="l">You</div><div className="x">{sending.text}</div></div>
              </div>
            )}
            {cur.live && (isSending || working !== null) && (
              <div className="think">
                <span className="pulse" />
                {/* Real status only: a request in flight from this page, or the backend's polled "processing" status. No timer, no invented progress. */}
                <span className="tx">{isSending ? `${cur.code} is working on your message…` : `${cur.code} is working: ${working}`}</span>
              </div>
            )}
            {rosterState !== 'ready' && (
              <p className="sc-note" style={{ marginLeft: 46 }}>{rosterState === 'error' ? 'Connection lost. Retrying…' : 'Connecting…'}</p>
            )}
            {rosterState === 'ready' && !cur.live && (
              <div className="reserved">This executive is planned and not yet in the codebase. The panel is reserved so the layout does not change when it goes live. Dr. Aqua questions on this topic are currently handled by another executive.</div>
            )}
          </div>

          <div className="composer">
            <div className="qp">{cur.chips.map((c) => <button key={c} type="button" disabled={note !== null || isSending} title={note ?? undefined} onClick={() => setDraft(c)}>{c}</button>)}</div>
            <div className="box" title={note ?? undefined}>
              <button type="button" className="ib up" aria-label="Upload a file" disabled={note !== null}>
                <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#0B6E82" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="M21 12.5l-8.5 8.5a5.5 5.5 0 0 1-8-8L13 4.5a3.5 3.5 0 0 1 5 5L9.5 18a1.5 1.5 0 0 1-2-2L15 8.5" /></svg>
              </button>
              <label htmlFor="sc-msg" className="sr">Message {cur.title}</label>
              <textarea id="sc-msg" rows={2} placeholder={cur.placeholder} value={draft} disabled={note !== null} readOnly={isSending} aria-describedby={sendError?.agent === agentId ? 'sc-send-error' : undefined} onChange={(e) => setDraft(e.target.value)} />
              <button type="button" className="ib" aria-label="Stop generating" disabled={note !== null}>
                <svg width="14" height="14" viewBox="0 0 24 24" aria-hidden="true"><rect x="4" y="4" width="16" height="16" rx="2" fill="#3A5168" /></svg>
              </button>
              <button type="button" className="send" onClick={send} disabled={note !== null || isSending || !draft.trim()} aria-busy={isSending} title={note ?? undefined}>{isSending ? 'Sending…' : 'Send'}</button>
            </div>
            {sendError?.agent === agentId && <div id="sc-send-error" className="sc-err" role="alert">{sendError.text}</div>}
            <div className="hint">Answers cite sources. Anything that spends money, publishes or changes data waits for your approval.</div>
          </div>
        </main>


        <aside className="pulsecol">
          <section className="panel">
            <div className="ph" style={{ marginBottom: 12 }}><h2>System Pulse</h2><span title={pulseState.error ?? roster.error ?? undefined}>{pulseNote ?? 'Live data'}</span></div>
            <div className="grid2">{pulse.map((p) => <div key={p.label} className="kpi"><b>{p.value}</b><span>{p.label}</span></div>)}</div>
          </section>
          <section className="panel alertbox">
            <div className="ph" style={{ marginBottom: 10, alignItems: 'center' }}>
              <h2>Needs your decision</h2>
              {jobs.length > 0 && <span className="badge" style={{ color: '#fff' }}>{jobs.length}</span>}
            </div>
            {pendingNote && <p className="sc-note" title={pending.error ?? undefined} style={{ marginBottom: 10 }}>{pendingNote}</p>}
            {pending.data && jobs.length === 0 && <p className="sc-note">Nothing is waiting for you.</p>}
            {jobs.slice(0, MAX_PENDING_SHOWN).map((job, i, shown) => (
              <div key={job.job_id} className="item" style={i === shown.length - 1 && jobs.length <= MAX_PENDING_SHOWN ? { marginBottom: 0 } : undefined}>
                <small>BOARDROOM · AWAITING CEO APPROVAL</small>
                <p style={{ margin: '4px 0 0' }}>{job.query}</p>
              </div>
            ))}
            {jobs.length > MAX_PENDING_SHOWN && <p className="sc-note">+ {jobs.length - MAX_PENDING_SHOWN} more waiting</p>}
          </section>
          <section className="panel">
            <h2 style={{ fontSize: 14, fontWeight: 600, letterSpacing: '.4px', marginBottom: 10 }}>Recent activity</h2>
            {activityNote && <p className="sc-note" title={audit.error ?? undefined} style={{ marginBottom: 8 }}>{activityNote}</p>}
            {audit.data && activity.length === 0 && <p className="sc-note">No recent activity.</p>}
            {activity.map((e, i) => <div key={`${i}-${e.text}`} className="act"><span>{e.time}</span><span>{e.text}</span></div>)}
          </section>
        </aside>
      </div>
    </div>
  );
}

