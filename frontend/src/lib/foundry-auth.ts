/**
 * The Clerk guard for /api/foundry/*: who may use the Founder Console proxy.
 *
 * "Founder" here means the repo's existing staff check (lib/access.ts): the signed-in user's row in OUR database has role
 * 'internal' and is not banned. The role is read from the database on every call, never from a token. There is no separate
 * "founder" role in this codebase; if one is added, change it here and every proxy route follows.
 *
 * 401 not signed in, 403 signed in but not staff or banned, 503 Clerk or the database is unavailable (fails closed, never open).
 * src/proxy.ts makes auth() available but does not guard /api/foundry, so every route checks here itself.
 */

import { auth } from "@clerk/nextjs/server";
import { checkStaff, statusFor } from "@/lib/access";
import { clerkConfigured } from "@/lib/clerk-config";
import type { FounderAuthResult } from "@/lib/foundry-proxy";

export async function authorizeFounder(): Promise<FounderAuthResult> {
  if (!clerkConfigured) return { ok: false, status: 503 };
  let userId: string | null;
  try {
    ({ userId } = await auth());
  } catch (error) {
    console.error("foundry: Clerk auth() failed:", (error as Error).name);
    return { ok: false, status: 503 };
  }
  const check = await checkStaff(userId);
  if (check.ok) return { ok: true, userId: check.clerkId };
  const status = statusFor(check.reason);
  return { ok: false, status: status === 401 || status === 503 ? status : 403 };
}
