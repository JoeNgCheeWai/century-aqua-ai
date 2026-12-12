/** GET /api/foundry/boardroom/pending -> backend GET /api/boardroom/pending (X-Internal-CEO-Key, the stricter key). Founder only. */

import { authorizeFounder } from "@/lib/foundry-auth";
import { proxyBoardroomPending } from "@/lib/foundry-proxy";

export async function GET() {
  return proxyBoardroomPending({ authorize: authorizeFounder });
}
