-- AlterTable
-- The memory controller's calibration counter (controller.calibrate): +1 when a person approves a strategy the memory bears on, -1 when one is rejected.
-- This migration only ADDS one column (every existing row becomes 0); it changes nothing that exists. IF NOT EXISTS makes it safe to run on a database where the
-- column was already added by hand. The backend works with or without it: until it is applied, calibrate answers calibration_column_missing and changes nothing.
ALTER TABLE "ExecutiveMemory" ADD COLUMN IF NOT EXISTS "calibrationScore" INTEGER NOT NULL DEFAULT 0;
