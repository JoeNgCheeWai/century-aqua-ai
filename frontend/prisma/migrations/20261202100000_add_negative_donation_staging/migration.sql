-- CreateEnum
CREATE TYPE "NegativeDonationStatus" AS ENUM ('staging', 'promoted', 'rejected');

-- CreateTable
-- Negative Design Space pipeline: a negative-outcome donation that passed the automated screener and that the COO accepted waits here for
-- its challenge window (30 days) before it can be promoted. One row per donation; the structured signature is UNIQUE, so the same
-- donation cannot be staged twice. This migration only ADDS one enum, one table and two indexes; it changes nothing that exists.
CREATE TABLE "NegativeDonationStaging" (
    "id" SERIAL NOT NULL,
    "signature" TEXT NOT NULL,
    "donationData" JSONB NOT NULL,
    "status" "NegativeDonationStatus" NOT NULL DEFAULT 'staging',
    "riskLevel" TEXT NOT NULL,
    "tokenPayoutImmediate" DOUBLE PRECISION NOT NULL,
    "tokenPayoutDelayed" DOUBLE PRECISION NOT NULL,
    "createdAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "challengeWindowEnd" TIMESTAMP(3) NOT NULL,

    CONSTRAINT "NegativeDonationStaging_pkey" PRIMARY KEY ("id")
);

-- CreateIndex
CREATE UNIQUE INDEX "NegativeDonationStaging_signature_key" ON "NegativeDonationStaging"("signature");

-- CreateIndex
CREATE INDEX "NegativeDonationStaging_status_challengeWindowEnd_idx" ON "NegativeDonationStaging"("status", "challengeWindowEnd");
