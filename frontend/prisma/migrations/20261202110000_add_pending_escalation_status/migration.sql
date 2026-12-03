-- AlterEnum
-- A negative-outcome donation the COO escalated to the CEO is now RECORDED (status pending_escalation, nothing paid) instead of dropped.
-- This migration only ADDS one value to the enum; it is kept apart from the table changes because a new enum value cannot be used in the
-- transaction that adds it.
ALTER TYPE "NegativeDonationStatus" ADD VALUE 'pending_escalation';
