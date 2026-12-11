/**
 * Typed client for the System Control (Founder Console) proxy routes, /api/foundry/*.
 *
 * It calls ONLY this site's own routes: the backend keys live in those route handlers (see lib/foundry-proxy.ts) and never
 * reach the browser, so nothing in this file knows a key, a header name or the backend's address. Safe to import from client code.
 *
 * The response types mirror what backend/app/api/founder_console.py and the executive endpoints (app/api/cao.py) return.
 * Every call uses cache: "no-store" and throws a SystemControlApiError whose message is fit to show to the founder.
 */

// ----------------------------------------------------------------------------------------------------------------------- types
export type AgentActivity = "idle" | "processing" | "waiting_approval";

export interface AgentStatus {
  name: string;
  role: string;
  status: AgentActivity;
  current_query: string | null;
  last_activity: string | null; // UTC, "2026-12-09T10:30:00Z"
  live: boolean;
}
export interface AgentRoster {
  agents: AgentStatus[];
}

export interface SystemPulse {
  active_queries: number;
  token_usage_today: number;
  token_usage_month: number;
  gaussian_optimizer: { status: string; last_tune: string | null; parameters_adjusted: number };
  memory_controller: { episodic_count: number; predictions_pending: number; predictions_resolved: number };
  boardroom_sessions: { queued: number; running: number; pending_approval: number; approved_today: number };
}

export interface AuditEvent {
  id: string | number;
  timestamp: string | null;
  action: string;
  agent: string | null;
  user_tier: string | null;
  tokens_used: number | null;
  status: string | null;
}
export interface AuditEvents {
  events: AuditEvent[];
}

export interface PendingJob {
  job_id: string;
  query: string;
  user_id: string; // a one-way pseudonym, never the real id
  created_at: string | null;
  status: string;
  final_report_preview: string;
}
export interface PendingJobs {
  jobs: PendingJob[];
}

export type ExecutiveId = "cao" | "coo" | "cto" | "cmo" | "cos" | "cso" | "dr_aqua";
export interface ChatTurn {
  role: "user" | "assistant";
  content: string;
}

/** An executive's answer (backend CAOResponse and its subclasses). Only `response` and `reply` are guaranteed; the rest depends on the agent. */
export interface ExecutiveResponse {
  response: string;
  reply: string;
  chat_reply?: string | null; // the short conversational answer, when the agent gave one
  reasoning_chain?: string[];
  scenarios?: unknown;
  constitutional_score?: number | null;
  needs_review?: boolean | null;
  audit_id?: number | null;
  reset_epoch?: number | null;
  history_discarded?: boolean;
  sources?: string[];
  model?: string | null;
  authorization_request?: { status?: string; action_summary?: string; risk_level?: string; [key: string]: unknown } | null;
  [key: string]: unknown;
}

export interface SendMessageOptions {
  history?: ChatTurn[];
  resetEpoch?: number;
}

// ----------------------------------------------------------------------------------------------------------------------- errors
export class SystemControlApiError extends Error {
  readonly status: number; // HTTP status, or 0 when the request never got an answer
  readonly code: string; // a short machine label, e.g. "FORBIDDEN", "BACKEND_UNREACHABLE", "NETWORK"

  constructor(message: string, status: number, code: string) {
    super(message);
    this.name = "SystemControlApiError";
    this.status = status;
    this.code = code;
  }
}

const FALLBACK_MESSAGES: Record<number, string> = {
  400: "That request was not valid.",
  401: "Your session has ended. Sign in again.",
  403: "System Control is limited to founder accounts.",
  404: "That executive was not found.",
  429: "Too many requests. Wait a moment and try again.",
  500: "The server is missing a key this feature needs. Check the environment variables.",
  502: "The backend could not be reached. It may be waking up; try again in a minute.",
  503: "This service is not available right now.",
};

/** The text for the founder: our proxy's `detail`, FastAPI's `detail` (a string), or a standard sentence for the status. */
function messageFrom(status: number, body: unknown): { message: string; code: string } {
  const object = typeof body === "object" && body !== null ? (body as Record<string, unknown>) : {};
  const code = typeof object.error === "string" ? object.error : `HTTP_${status}`;
  const detail = typeof object.detail === "string" && object.detail.trim() ? object.detail.trim() : null;
  return { message: detail ?? FALLBACK_MESSAGES[status] ?? `The request failed (HTTP ${status}).`, code };
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  let response: Response;
  try {
    response = await fetch(path, { ...init, cache: "no-store" });
  } catch {
    throw new SystemControlApiError("Could not reach the server. Check your connection and try again.", 0, "NETWORK");
  }
  let body: unknown = null;
  try {
    body = await response.json();
  } catch {
    // not JSON: handled below
  }
  if (!response.ok) {
    const { message, code } = messageFrom(response.status, body);
    throw new SystemControlApiError(message, response.status, code);
  }
  if (body === null || typeof body !== "object") {
    throw new SystemControlApiError("The server sent an answer that could not be read.", response.status, "BAD_RESPONSE");
  }
  return body as T;
}

/** The sentence to show for any thrown value. */
export function errorMessage(error: unknown): string {
  return error instanceof Error && error.message ? error.message : "Something went wrong. Try again.";
}

// ----------------------------------------------------------------------------------------------------------------------- calls
export function getAgentRoster(): Promise<AgentRoster> {
  return request<AgentRoster>("/api/foundry/agents");
}

export function getSystemPulse(): Promise<SystemPulse> {
  return request<SystemPulse>("/api/foundry/pulse");
}

/** The newest audit events. `limit` is 1-100 (default 20); the server clamps it too. */
export function getRecentAudit(limit = 20): Promise<AuditEvents> {
  const safe = Number.isFinite(limit) ? Math.min(100, Math.max(1, Math.trunc(limit))) : 20;
  return request<AuditEvents>(`/api/foundry/audit?limit=${safe}`);
}

export function getPendingApprovals(): Promise<PendingJobs> {
  return request<PendingJobs>("/api/foundry/boardroom/pending");
}

/** One chat turn with an executive. Slow by nature (one long model call): the caller should show a waiting state. */
export function sendExecutiveMessage(agent: string, message: string, options: SendMessageOptions = {}): Promise<ExecutiveResponse> {
  const body: { message: string; history?: ChatTurn[]; reset_epoch?: number } = { message };
  if (options.history) body.history = options.history;
  if (options.resetEpoch !== undefined) body.reset_epoch = options.resetEpoch;
  return request<ExecutiveResponse>(`/api/foundry/executive/${encodeURIComponent(agent)}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

