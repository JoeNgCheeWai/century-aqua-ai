/**
 * Server-side core of the Founder Console proxy (/api/foundry/*). Used ONLY by those route handlers.
 *
 * THE BROWSER NEVER SEES A BACKEND KEY. Every key (INTERNAL_FOUNDER_KEY, INTERNAL_CEO_KEY, INTERNAL_CAO/COO/CTO/CMO/COS/CSO_KEY,
 * INTERNAL_DR_AQUA_KEY) is read from the server environment here and added to the outgoing request. Nothing in this file is
 * imported by client code, and no key is ever put in a response body, a log line or an error message.
 *
 * This file deliberately has no "@/" imports, so it can be tested directly with `node --test` (see scripts/foundry_proxy.test.mjs).
 * The Clerk check is injected (`deps.authorize`); the real one is lib/foundry-auth.ts.
 *
 * Status codes: 401 not signed in, 403 signed in but not founder/staff, 404 unknown executive, 400 bad request body,
 * 500 the key for this endpoint is not set on this server, 502 the backend is unreachable / timed out / sent something that is
 * not JSON / refused our key, 503 sign-in itself is unavailable. Any other status (200, 429, the backend's own 503 ...) is the
 * backend's answer, passed through as-is.
 */

export const DEFAULT_BACKEND_URL = "https://caip-backend-wr3i.onrender.com";

// Render's free tier can take 30-60 s to wake, and an executive answer is one long model call.
export const READ_TIMEOUT_MS = 70_000;
export const EXECUTIVE_TIMEOUT_MS = 170_000;

export const AUDIT_DEFAULT_LIMIT = 20;
export const AUDIT_MAX_LIMIT = 100;
export const MAX_HISTORY = 20;

export type Env = Record<string, string | undefined>;

export type FounderAuthResult = { ok: true; userId: string } | { ok: false; status: 401 | 403 | 503 };

export interface ProxyDeps {
  /** Who is calling: the Clerk check. Must never throw for an ordinary refusal. */
  authorize: () => Promise<FounderAuthResult>;
  /** Defaults to process.env. Injected by tests. */
  env?: Env;
  /** Defaults to the global fetch. Injected by tests. */
  fetchImpl?: typeof fetch;
}

/** The environment variable that holds a key, and the header the backend expects it in. */
export interface KeySpec {
  env: string;
  header: string;
}

export const FOUNDER_KEY: KeySpec = { env: "INTERNAL_FOUNDER_KEY", header: "X-Internal-Founder-Key" };
export const CEO_KEY: KeySpec = { env: "INTERNAL_CEO_KEY", header: "X-Internal-CEO-Key" };

export interface ExecutiveSpec {
  path: string;
  key: KeySpec;
  maxMessageChars: number;
  /** The backend's name for the message field. Defaults to "message"; the Chief of Staff's and the CSO's endpoints (POST /api/cos, /api/cso) call it "query". */
  messageField?: string;
  /**
   * Fields the SERVER adds to the backend body, after the founder check. They are never read from the browser's request, so a caller cannot choose them.
   * The CSO's endpoint requires the caller's tier (and refuses anything below enterprise); the console's callers are staff, so the proxy states "internal".
   * The CAO and COO take it as optional (a missing one counts as "pro"); stating "internal" is what offers them record_prediction, so the console's forecasts are logged,
   * resolved against farm data and used to weigh their sources (backlog B-084). It also gives them the internal-tier tools and the shared executive memory pool, as the CTO has.
   */
  fixedFields?: Readonly<Record<string, string>>;
}

/** The only executives the proxy will talk to. The path is looked up here, never built from the URL, so a caller cannot reach any other endpoint. */
export const EXECUTIVES: Readonly<Record<string, ExecutiveSpec>> = {
  cao: { path: "/api/cao", key: { env: "INTERNAL_CAO_KEY", header: "X-Internal-CAO-Key" }, maxMessageChars: 8000, fixedFields: { user_tier: "internal" } },
  coo: { path: "/api/coo", key: { env: "INTERNAL_COO_KEY", header: "X-Internal-COO-Key" }, maxMessageChars: 8000, fixedFields: { user_tier: "internal" } },
  cto: { path: "/api/cto", key: { env: "INTERNAL_CTO_KEY", header: "X-Internal-CTO-Key" }, maxMessageChars: 8000 },
  cmo: { path: "/api/cmo", key: { env: "INTERNAL_CMO_KEY", header: "X-Internal-CMO-Key" }, maxMessageChars: 8000 },
  cos: { path: "/api/cos", key: { env: "INTERNAL_COS_KEY", header: "X-Internal-Cos-Key" }, maxMessageChars: 8000, messageField: "query" },
  // The backend's CSORequest accepts at most 4000 characters of `query` and REQUIRES user_tier (see backend/app/api/cso.py).
  cso: { path: "/api/cso", key: { env: "INTERNAL_CSO_KEY", header: "X-Internal-CSO-Key" }, maxMessageChars: 4000, messageField: "query", fixedFields: { user_tier: "internal" } },
  dr_aqua: { path: "/api/dr_aqua", key: { env: "INTERNAL_DR_AQUA_KEY", header: "X-Internal-Dr-Aqua-Key" }, maxMessageChars: 4000 },
};

// ----------------------------------------------------------------------------------------------------------------------- helpers
const NO_STORE = { "cache-control": "no-store" };
// The .env.example placeholders ("your-key-here", "your-64-char-hex-key-here") count as NOT set, so a forgotten key is a clear 500, not a confusing backend 401.
const PLACEHOLDER = /^your-.*-here$/i;

export function jsonResponse(body: unknown, status: number, extraHeaders: Record<string, string> = {}): Response {
  return Response.json(body, { status, headers: { ...NO_STORE, ...extraHeaders } });
}

export function backendUrl(env: Env): string {
  return (env.BACKEND_URL?.trim() || DEFAULT_BACKEND_URL).replace(/\/+$/, "");
}

/** The key's value, or null when it is unset, blank or still the placeholder. */
export function readKey(env: Env, name: string): string | null {
  const value = env[name]?.trim();
  return value && !PLACEHOLDER.test(value) ? value : null;
}

/** ?limit= for the audit feed: an integer clamped to 1..100, default 20 (also for anything that is not a number). */
export function auditLimit(url: string): number {
  const raw = new URL(url, "http://localhost").searchParams.get("limit");
  const parsed = raw === null ? NaN : Number.parseInt(raw, 10);
  if (!Number.isFinite(parsed)) return AUDIT_DEFAULT_LIMIT;
  return Math.min(AUDIT_MAX_LIMIT, Math.max(1, parsed));
}

const REFUSALS = {
  401: { error: "UNAUTHENTICATED", detail: "Sign in to use System Control." },
  403: { error: "FORBIDDEN", detail: "System Control is limited to founder (staff) accounts." },
  503: { error: "UNAVAILABLE", detail: "Sign-in is not available on this server right now." },
} as const;

async function authorize(deps: ProxyDeps): Promise<{ ok: true; userId: string } | { ok: false; response: Response }> {
  let result: FounderAuthResult;
  try {
    result = await deps.authorize();
  } catch (error) {
    console.error("foundry: the founder check failed:", (error as Error).name);
    result = { ok: false, status: 503 };
  }
  if (result.ok) return result;
  return { ok: false, response: jsonResponse(REFUSALS[result.status], result.status) };
}

interface BackendRequest {
  method: "GET" | "POST";
  path: string;
  key: KeySpec;
  body?: unknown;
  userId?: string;
  timeoutMs: number;
}

/** Call the backend with the key and relay its JSON as-is. Never throws. */
async function callBackend(deps: ProxyDeps, req: BackendRequest): Promise<Response> {
  const env = deps.env ?? process.env;
  const key = readKey(env, req.key.env);
  if (!key) {
    console.error(`foundry: ${req.key.env} is not set on the server`);
    return jsonResponse({ error: "KEY_NOT_CONFIGURED", detail: "This endpoint is not configured on the server (its backend key is missing)." }, 500);
  }

  const headers: Record<string, string> = { [req.key.header]: key, Accept: "application/json" };
  if (req.userId) headers["X-User-Id"] = req.userId;
  if (req.body !== undefined) headers["Content-Type"] = "application/json";

  const route = req.path.split("?")[0];
  let response: Response;
  try {
    response = await (deps.fetchImpl ?? fetch)(`${backendUrl(env)}${req.path}`, {
      method: req.method,
      headers,
      body: req.body === undefined ? undefined : JSON.stringify(req.body),
      cache: "no-store",
      signal: AbortSignal.timeout(req.timeoutMs),
    });
  } catch (error) {
    const name = (error as Error).name;
    console.error("foundry: backend call failed:", route, name);
    const timedOut = name === "TimeoutError" || name === "AbortError";
    return jsonResponse(
      {
        error: timedOut ? "BACKEND_TIMEOUT" : "BACKEND_UNREACHABLE",
        detail: timedOut ? "The backend took too long to answer. It may be waking up; try again in a minute." : "The backend could not be reached.",
      },
      502,
    );
  }

  let body: unknown;
  try {
    body = await response.json();
  } catch {
    console.error("foundry: backend sent a non-JSON answer:", route, response.status);
    return jsonResponse({ error: "BAD_RESPONSE", detail: "The backend sent an answer that is not JSON." }, 502);
  }

  // A 401 from the BACKEND means the key this server sent was refused (the env var here differs from the backend's). It must not reach the
  // browser as a 401, which means "you are signed out": report it as a bad gateway instead.
  if (response.status === 401) {
    console.error(`foundry: the backend refused ${req.key.env} for ${route} (the value differs from the backend's)`);
    return jsonResponse({ error: "BACKEND_KEY_REJECTED", detail: "The backend refused the key this server sent. The key on the web host does not match the backend's." }, 502);
  }

  const passed: Record<string, string> = {};
  const retryAfter = response.headers.get("retry-after");
  if (retryAfter) passed["retry-after"] = retryAfter;
  return jsonResponse(body, response.status, passed);
}

/** Check the caller, then forward. The check is first, so an outsider learns nothing about the configuration. */
async function guardedForward(deps: ProxyDeps, req: BackendRequest): Promise<Response> {
  const who = await authorize(deps);
  if (!who.ok) return who.response;
  return callBackend(deps, req);
}

// ----------------------------------------------------------------------------------------------------------------------- the five routes
export const proxyAgents = (deps: ProxyDeps) =>
  guardedForward(deps, { method: "GET", path: "/api/agents/status", key: FOUNDER_KEY, timeoutMs: READ_TIMEOUT_MS });

export const proxyPulse = (deps: ProxyDeps) =>
  guardedForward(deps, { method: "GET", path: "/api/system/pulse", key: FOUNDER_KEY, timeoutMs: READ_TIMEOUT_MS });

export const proxyAudit = (deps: ProxyDeps, request: Request) =>
  guardedForward(deps, { method: "GET", path: `/api/audit/recent?limit=${auditLimit(request.url)}`, key: FOUNDER_KEY, timeoutMs: READ_TIMEOUT_MS });

export const proxyBoardroomPending = (deps: ProxyDeps) =>
  guardedForward(deps, { method: "GET", path: "/api/boardroom/pending", key: CEO_KEY, timeoutMs: READ_TIMEOUT_MS });


async function readJsonObject(request: Request): Promise<Record<string, unknown> | null> {
  try {
    const value: unknown = await request.json();
    return typeof value === "object" && value !== null && !Array.isArray(value) ? (value as Record<string, unknown>) : null;
  } catch {
    return null;
  }
}

const invalid = (detail: string) => jsonResponse({ error: "INVALID_REQUEST", detail }, 400);

/** POST /api/foundry/executive/{agent} {message, history?, reset_epoch?}: one chat turn with an executive (the Chief of Staff and the CSO included: their backend field is "query"). */
export async function proxyExecutive(deps: ProxyDeps, request: Request, agent: string): Promise<Response> {
  const who = await authorize(deps);
  if (!who.ok) return who.response;

  if (!Object.hasOwn(EXECUTIVES, agent)) return jsonResponse({ error: "UNKNOWN_AGENT", detail: "That executive does not exist." }, 404);
  const spec = EXECUTIVES[agent];

  const input = await readJsonObject(request);
  if (!input) return invalid("The request body must be a JSON object.");
  const message = typeof input.message === "string" ? input.message.trim() : "";
  if (!message) return invalid("message is required.");
  if (message.length > spec.maxMessageChars) return invalid(`message is too long (at most ${spec.maxMessageChars} characters).`);

  const history: { role: "user" | "assistant"; content: string }[] = [];
  if (input.history !== undefined) {
    if (!Array.isArray(input.history)) return invalid("history must be a list.");
    for (const entry of input.history) {
      const e = entry as { role?: unknown; content?: unknown } | null;
      if (!e || (e.role !== "user" && e.role !== "assistant") || typeof e.content !== "string") return invalid("history entries need a role (user or assistant) and text content.");
      history.push({ role: e.role, content: e.content });
    }
  }

  // fixedFields go in LAST, so nothing the browser sent can override them.
  const body: Record<string, unknown> = { [spec.messageField ?? "message"]: message, history: history.slice(-MAX_HISTORY), ...spec.fixedFields };
  if (input.reset_epoch !== undefined) {
    if (typeof input.reset_epoch !== "number" || !Number.isInteger(input.reset_epoch) || input.reset_epoch < 0) return invalid("reset_epoch must be a whole number, 0 or more.");
    body.reset_epoch = input.reset_epoch;
  }

  // X-User-Id is the signed-in founder's Clerk id: the audit trail (and, for Dr. Aqua, the server-side tier lookup) records who asked.
  return callBackend(deps, { method: "POST", path: spec.path, key: spec.key, body, userId: who.userId, timeoutMs: EXECUTIVE_TIMEOUT_MS });
}

