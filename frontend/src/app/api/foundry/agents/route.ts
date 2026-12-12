/** GET /api/foundry/agents -> backend GET /api/agents/status (X-Internal-Founder-Key). Founder only; the key stays on the server. */

import { authorizeFounder } from "@/lib/foundry-auth";
import { proxyAgents } from "@/lib/foundry-proxy";

export async function GET() {
  return proxyAgents({ authorize: authorizeFounder });
}
