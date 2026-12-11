/**
 * POST /api/foundry/executive/{cao|coo|cto|cmo|cos|cso|dr_aqua} {message, history?, reset_epoch?} -> backend POST /api/{agent}, with that
 * executive's own key. Founder only; the key stays on the server. An executive answer is one long model call, so maxDuration asks the
 * host for enough time (a host with a lower limit cuts the call short and the caller sees the error).
 */

import { authorizeFounder } from "@/lib/foundry-auth";
import { proxyExecutive } from "@/lib/foundry-proxy";

export const maxDuration = 300;

export async function POST(request: Request, ctx: { params: Promise<{ agent: string }> }) {
  const { agent } = await ctx.params;
  return proxyExecutive({ authorize: authorizeFounder }, request, agent);
}
