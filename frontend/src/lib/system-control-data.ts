'use client';

// Data layer for the System Control (founder console).
//
// WHERE THE DATA COMES FROM. Real data only: the hooks at the bottom call lib/system-control-api.ts, which calls this site's /api/foundry/*
// proxy routes (the backend keys stay on the server). The exports AGENTS, TABS, PULSE and ACTIVITY keep their names and shapes so
// SystemControl.tsx compiles unchanged, but they are now EMPTY DEFAULTS (design copy, no invented figures): the build* functions turn
// API data into the same shapes, and Chunk 2 will make the UI use them through the hooks.
//
// "live" comes from the backend roster (backend/app/api/founder_console.py ROSTER). CSO and Chief of Staff are listed there as
// live: false, so they show as planned until the backend says otherwise.

import { useCallback, useEffect, useState } from 'react';
import {
  errorMessage,
  getAgentRoster,
  getPendingApprovals,
  getRecentAudit,
  getSystemPulse,
  type AgentRoster,
  type AgentStatus,
  type AuditEvents,
  type PendingJobs,
  type SystemPulse,
} from './system-control-api';

export { sendExecutiveMessage, SystemControlApiError } from './system-control-api';
export type { AgentRoster, AuditEvents, ExecutiveResponse, PendingJobs, SystemPulse } from './system-control-api';

// ----------------------------------------------------------------------------------------------------------------------- shapes (unchanged)
export type AgentId = 'cos' | 'cao' | 'coo' | 'cto' | 'cmo' | 'cso';

export type Agent = {
  id: AgentId;
  code: string;
  title: string;
  role: string;
  live: boolean;
  stats: string;
  placeholder: string;
  chips: string[];
  messages: { who: 'you' | 'exec'; text: string }[];
};

export type TabId = 'console' | 'dash' | 'board' | 'coo' | 'auth' | 'audit' | 'ingest' | 'route';
export type Tab = { id: TabId; label: string; planned: boolean; badge?: string; href?: string };
export type PulseItem = { value: string; label: string };
export type ActivityItem = { time: string; text: string };

// ----------------------------------------------------------------------------------------------------------------------- static design copy (not data)
// Everything here is wording the design needs (titles, prompts, suggestion chips). `live`, `stats` and `messages` are NOT facts: the backend
// decides live, the hooks supply stats, and a conversation only exists once the founder has one.
/** Shown for an executive until the roster has answered: the UI must not call it PLANNED while the status is merely unknown. */
export const AGENT_CHECKING = 'Checking status…';

const AGENT_BASE: Agent[] = [
  {
    id: 'cos', code: 'CoS', title: 'Chief of Staff', role: 'Chief of Staff & Strategic Advisor',
    live: true, stats: AGENT_CHECKING, placeholder: 'Ask the Chief of Staff for strategic context or to explain its reasoning…',
    chips: ['What should I focus on this week?', 'Explain the trade-offs in our next big decision', 'Where are we exposed?'], messages: [],
  },
  {
    id: 'cao', code: 'CAO', title: 'Chief Aquaculture Officer', role: 'Protocols, practices, species, farm systems',
    live: false, stats: AGENT_CHECKING, placeholder: 'Ask the CAO about a protocol, species or system…',
    chips: ['Compare RAS vs flow-through for tilapia', 'Draft a stocking protocol', 'Summarise recent feed trials'], messages: [],
  },
  {
    id: 'coo', code: 'COO', title: 'Chief Operating Officer', role: 'Operations, decisions, escalations to you',
    live: false, stats: AGENT_CHECKING, placeholder: 'Ask the COO for status, trade-offs or a decision brief…',
    chips: ['What is waiting on me?', 'Summarise this week', 'Explain the supplier escalation'], messages: [],
  },
  {
    id: 'cto', code: 'CTO', title: 'Chief Technology Officer', role: 'Aquatech, systems, engineering',
    live: false, stats: AGENT_CHECKING, placeholder: 'Ask the CTO about systems, sensors or architecture…',
    chips: ['Review the dissolved oxygen sensor options', 'Outline the data ingestion pipeline', 'Estimate integration effort'], messages: [],
  },
  {
    id: 'cmo', code: 'CMO', title: 'Chief Marketing and Media Officer', role: 'Market intelligence, content, media',
    live: false, stats: AGENT_CHECKING, placeholder: 'Ask the CMO about market, positioning or content…',
    chips: ['Scan the regional tilapia market', 'Draft a research-page post', 'Suggest three outreach angles'], messages: [],
  },
  {
    id: 'cso', code: 'CSO', title: 'Chief Science Officer', role: 'Fish health: disease and vaccines',
    live: true, stats: AGENT_CHECKING, placeholder: 'Ask the CSO about fish health, disease or vaccines…',
    chips: ['What do we know about TiLV vaccine options?', 'Summarise the evidence on oral vaccines for tilapia', 'What are the biosecurity priorities for a hatchery?'], messages: [],
  },
];

// The backend's roster names (founder_console.py ROSTER) -> the console's ids. Dr. Aqua has no slot in the console's roster.
const NAME_TO_ID: Record<string, AgentId> = {
  'Chief of Staff': 'cos', CAO: 'cao', COO: 'coo', CTO: 'cto', CMO: 'cmo', CSO: 'cso',
};

// Defaults used until the API answers (and by the unchanged UI): nothing live, no figures.
export const AGENTS: Agent[] = AGENT_BASE;

// href: the existing Mission Control routes. The "needs your decision" badge is added from real data by buildTabs().
export const TABS: Tab[] = [
  { id: 'console', label: 'Executive console', planned: false },
  { id: 'dash', label: 'Dashboard', planned: false, href: '/mission-control/dashboard' },
  { id: 'board', label: 'Boardroom', planned: false, href: '/mission-control/council' },
  { id: 'coo', label: 'COO decisions', planned: false, href: '/mission-control/coo-decisions' },
  { id: 'auth', label: 'Needs your decision', planned: false, href: '/mission-control/authorizations' },
  { id: 'audit', label: 'Audit log', planned: false, href: '/mission-control/audit' },
  { id: 'ingest', label: 'Knowledge ingest', planned: true },
  { id: 'route', label: 'Dr. Aqua routing', planned: true },
];

export const PULSE: PulseItem[] = [
  { value: '–', label: 'Executives live' },
  { value: '–', label: 'Waiting for you' },
  { value: '–', label: 'Active queries now' },
  { value: '–', label: 'Tokens used today' },
];

export const ACTIVITY: ActivityItem[] = [];

// ----------------------------------------------------------------------------------------------------------------------- pure mappers (API data -> the shapes above)
const STATUS_TEXT: Record<AgentStatus['status'], string> = {
  idle: 'Idle',
  processing: 'Working now',
  waiting_approval: 'Waiting for your approval',
};

/** "12 Dec, 09:30 UTC" style short stamp for a UTC ISO time; '' when there is none. */
function shortStamp(iso: string | null): string {
  if (!iso) return '';
  const moment = new Date(iso);
  if (Number.isNaN(moment.getTime())) return '';
  return `${moment.getUTCDate()} ${moment.toLocaleString('en-GB', { month: 'short', timeZone: 'UTC' })}, ${moment.toISOString().slice(11, 16)} UTC`;
}

/** The six console agents with the backend's real `live` flag and status. An agent the backend did not list stays not live. */
export function buildAgents(roster: AgentRoster | null): Agent[] {
  if (!roster) return AGENT_BASE;
  const byId = new Map<AgentId, AgentStatus>();
  for (const item of roster.agents) {
    const id = NAME_TO_ID[item.name];
    if (id) byId.set(id, item);
  }
  return AGENT_BASE.map((base) => {
    const item = byId.get(base.id);
    if (!item || !item.live) return { ...base, role: item?.role || base.role, live: false, stats: 'Not yet active' };
    const last = shortStamp(item.last_activity);
    const stats = `${STATUS_TEXT[item.status] ?? 'Idle'}${last ? ` · last answer ${last}` : ''}`;
    return { ...base, role: item.role || base.role, live: true, stats };
  });
}

/** The backend's polled status of one console agent ("idle" | "processing" | "waiting_approval"), or null when the roster has not answered or does not list it. */
export function statusOf(roster: AgentRoster | null, id: AgentId): AgentStatus['status'] | null {
  return roster?.agents.find((a) => NAME_TO_ID[a.name] === id)?.status ?? null;
}

/** Real polled work status of one agent (for the "thinking" row): null unless the backend says it is processing. */
export function currentWork(roster: AgentRoster | null, id: AgentId): string | null {
  const item = roster?.agents.find((a) => NAME_TO_ID[a.name] === id);
  return item && item.status === 'processing' ? item.current_query ?? 'Working…' : null;
}

/** The four System Pulse tiles. A tile whose source has not loaded (or failed) shows an en dash, never a guess. */
export function buildPulse(roster: AgentRoster | null, pulse: SystemPulse | null, pending: PendingJobs | null): PulseItem[] {
  const consoleAgents = buildAgents(roster);
  return [
    { value: roster ? `${consoleAgents.filter((a) => a.live).length} / ${consoleAgents.length}` : '–', label: 'Executives live' },
    { value: pending ? String(pending.jobs.length) : '–', label: 'Waiting for you' },
    { value: pulse ? String(pulse.active_queries) : '–', label: 'Active queries now' },
    { value: pulse ? pulse.token_usage_today.toLocaleString('en-GB') : '–', label: 'Tokens used today' },
  ];
}

/** "09:12" for today (UTC), "Yest." for yesterday, else "12 Dec". */
export function activityTime(iso: string | null, now: Date = new Date()): string {
  if (!iso) return '';
  const moment = new Date(iso);
  if (Number.isNaN(moment.getTime())) return '';
  const day = (d: Date) => Math.floor(d.getTime() / 86_400_000);
  const age = day(now) - day(moment);
  if (age === 0) return moment.toISOString().slice(11, 16);
  if (age === 1) return 'Yest.';
  return `${moment.getUTCDate()} ${moment.toLocaleString('en-GB', { month: 'short', timeZone: 'UTC' })}`;
}

/** "agent.reset" -> "Agent reset": the audit action in plain words. */
function actionText(action: string): string {
  const words = action.replace(/[._-]+/g, ' ').trim();
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : 'Event';
}

export function buildActivity(audit: AuditEvents | null, now: Date = new Date()): ActivityItem[] {
  if (!audit) return ACTIVITY;
  return audit.events.map((e) => ({
    time: activityTime(e.timestamp, now),
    text: e.agent ? `${e.agent}: ${actionText(e.action)}` : actionText(e.action),
  }));
}

/** TABS with the real count of reports waiting for the CEO on "Needs your decision" (no badge when there are none or it is unknown). */
export function buildTabs(pending: PendingJobs | null): Tab[] {
  const count = pending?.jobs.length ?? 0;
  return TABS.map((t) => (t.id === 'auth' && count > 0 ? { ...t, badge: String(count) } : t));
}


// ----------------------------------------------------------------------------------------------------------------------- hooks
export type ApiState<T> = {
  data: T | null;
  error: string | null; // a sentence fit to show; null when the last call worked
  loading: boolean; // true only until the first answer (data or error) arrives: a refresh does not flash a loading state
  refresh: () => void;
};

const DEFAULT_POLL_MS = 30_000; // the backend allows 100 requests a minute per key; four hooks polling every 30 s is far under it

/**
 * Load `fetcher` on mount and again every `pollMs` while the tab is visible (0 turns polling off). Keeps the last good data when a
 * refresh fails, and reports the error alongside it. `fetcher` must be a stable reference (a module function or a useCallback).
 */
export function useApi<T>(fetcher: () => Promise<T>, pollMs: number = DEFAULT_POLL_MS): ApiState<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [tick, setTick] = useState(0);

  useEffect(() => {
    let cancelled = false;
    fetcher().then(
      (value) => { if (!cancelled) { setData(value); setError(null); } },
      (failure: unknown) => { if (!cancelled) setError(errorMessage(failure)); },
    );
    return () => { cancelled = true; };
  }, [fetcher, tick]);

  useEffect(() => {
    if (pollMs <= 0) return undefined;
    const timer = setInterval(() => { if (document.visibilityState === 'visible') setTick((n) => n + 1); }, pollMs);
    return () => clearInterval(timer);
  }, [pollMs]);

  const refresh = useCallback(() => setTick((n) => n + 1), []);
  return { data, error, loading: data === null && error === null, refresh };
}

/** GET /api/agents/status: the roster. Polled (default 30 s; use a shorter pollMs for the live "thinking" status). */
export function useAgentRoster(pollMs?: number): ApiState<AgentRoster> {
  return useApi(getAgentRoster, pollMs);
}

/** GET /api/system/pulse: queries, tokens, optimizer, memory, boardroom. */
export function useSystemPulse(pollMs?: number): ApiState<SystemPulse> {
  return useApi(getSystemPulse, pollMs);
}

/** GET /api/audit/recent: the newest audit events (limit 1-100, default 20). */
export function useRecentAudit(limit = 20, pollMs?: number): ApiState<AuditEvents> {
  const fetcher = useCallback(() => getRecentAudit(limit), [limit]);
  return useApi(fetcher, pollMs);
}

/** GET /api/boardroom/pending: reports waiting for the CEO. */
export function usePendingApprovals(pollMs?: number): ApiState<PendingJobs> {
  return useApi(getPendingApprovals, pollMs);
}

