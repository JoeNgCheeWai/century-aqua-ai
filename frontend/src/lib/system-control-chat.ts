// Pure logic for the System Control chat and status dots. NO runtime imports (type-only imports are erased), so it is tested directly
// with `node --test scripts/system_control_chat.test.mjs`. The component (SystemControl.tsx) holds the React state and calls these.

import type { ChatTurn, ExecutiveResponse } from './system-control-api';
import type { Agent, AgentId } from './system-control-data';

export type ChatMessage = Agent['messages'][number];
export type ChatThreads = Record<AgentId, ChatMessage[]>;
export type SendFn = (agent: string, message: string, options?: { history?: ChatTurn[] }) => Promise<ExecutiveResponse>;

export const PLANNING_NOTE = 'This executive is currently in planning phase.';
export const MAX_HISTORY_TURNS = 20; // the proxy keeps the last 20 as well
const SENDABLE: readonly AgentId[] = ['cos', 'cao', 'coo', 'cto', 'cmo', 'cso']; // the executives the proxy will talk to (every console agent)

export function emptyThreads(): ChatThreads {
  return { cos: [], cao: [], coo: [], cto: [], cmo: [], cso: [] };
}

/** May the founder message this agent? Only a live executive the proxy knows. The backend's `live` flag decides, never the UI. */
export function canMessage(agent: Pick<Agent, 'id' | 'live'>): boolean {
  return agent.live && SENDABLE.includes(agent.id);
}

export type RosterState = 'loading' | 'error' | 'ready';

/** The tooltip for a composer that cannot send, or null when it can. Honest about WHY: planned, or the status is simply not known yet. */
export function composerNote(agent: Pick<Agent, 'id' | 'live'>, roster: RosterState): string | null {
  if (roster === 'loading') return 'Connecting…';
  if (roster === 'error') return 'Status unavailable. Retrying…';
  return canMessage(agent) ? null : PLANNING_NOTE;
}

/** The small status line for a panel: null when everything is fine. A failed refresh keeps the old data and only adds this note. */
export function connectionNote(state: { loading: boolean; error: string | null }): string | null {
  if (state.error) return 'Connection lost. Retrying…';
  return state.loading ? 'Connecting…' : null;
}

export function toHistory(thread: ChatMessage[]): ChatTurn[] {
  return thread.slice(-MAX_HISTORY_TURNS).map((m) => ({ role: m.who === 'you' ? 'user' : 'assistant', content: m.text }));
}

/** The text to show for an answer: the short conversational `chat_reply` when there is one, else the full `reply`, else `response`. */
export function replyText(answer: ExecutiveResponse): string {
  for (const candidate of [answer.chat_reply, answer.reply, answer.response]) {
    if (typeof candidate === 'string' && candidate.trim()) return candidate.trim();
  }
  return 'The executive sent an empty answer.';
}

export type SendOutcome = { ok: true; user: ChatMessage; reply: ChatMessage } | { ok: false; error: string };

/** One chat turn. Never throws: a refusal or a failure comes back as {ok:false, error} and the caller keeps the draft. */
export async function sendTurn(send: SendFn, agent: Pick<Agent, 'id' | 'live'>, text: string, thread: ChatMessage[]): Promise<SendOutcome> {
  const message = text.trim();
  if (!canMessage(agent)) return { ok: false, error: PLANNING_NOTE };
  if (!message) return { ok: false, error: 'Type a message first.' };
  try {
    const answer = await send(agent.id.toLowerCase(), message, { history: toHistory(thread) });
    return { ok: true, user: { who: 'you', text: message }, reply: { who: 'exec', text: replyText(answer) } };
  } catch (failure) {
    const detail = failure instanceof Error && failure.message ? ` ${failure.message}` : ' Please try again.';
    return { ok: false, error: `Failed to send.${detail}` };
  }
}

export type DotTone = 'idle' | 'processing' | 'waiting';

/** The status dot for a roster row, from the polled `status` field only. null: no dot (not live, or the status is not known yet). */
export function statusDot(live: boolean, status: string | null): { tone: DotTone; label: string } | null {
  if (!live || status === null) return null;
  if (status === 'processing') return { tone: 'processing', label: 'Working now' };
  if (status === 'waiting_approval') return { tone: 'waiting', label: 'Waiting for your approval' };
  return { tone: 'idle', label: 'Idle' };
}
