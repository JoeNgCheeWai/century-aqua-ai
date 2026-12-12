/** GET /api/foundry/audit?limit=20 -> backend GET /api/audit/recent?limit=N (X-Internal-Founder-Key). limit is clamped to 1-100. Founder only. */

import { authorizeFounder } from "@/lib/foundry-auth";
import { proxyAudit } from "@/lib/foundry-proxy";

export async function GET(request: Request) {
  return proxyAudit({ authorize: authorizeFounder }, request);
}
