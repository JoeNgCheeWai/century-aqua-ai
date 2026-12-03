-- AlterTable
-- The memory controller's lifecycle for an executive memory: active (served), probation (held back until promoted) or archived (a SOFT delete: kept, never served).
-- This migration only ADDS one column (every existing row becomes 'active') and one index; it changes nothing that exists. The backend works with or without it:
-- until it is applied, no insert names the column and the controller treats every row as active.
ALTER TABLE "ExecutiveMemory" ADD COLUMN "status" TEXT NOT NULL DEFAULT 'active';

-- CreateIndex
CREATE INDEX "ExecutiveMemory_role_status_idx" ON "ExecutiveMemory"("role", "status");
