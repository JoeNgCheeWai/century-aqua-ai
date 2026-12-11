/** GET /api/foundry/pulse -> backend GET /api/system/pulse (X-Internal-Founder-Key). Founder only; the key stays on the server. */

import { authorizeFounder } from "@/lib/foundry-auth";
import { proxyPulse } from "@/lib/foundry-proxy";

export async function GET() {
  return proxyPulse({ authorize: authorizeFounder });
}
