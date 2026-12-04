-- AlterTable
-- Who donated a staged donation, and who approved an escalated one and when. All three are nullable, so every existing row stays valid.
ALTER TABLE "NegativeDonationStaging" ADD COLUMN "contributorId" TEXT,
ADD COLUMN "approvedAt" TIMESTAMP(3),
ADD COLUMN "approvedBy" TEXT;

-- CreateTable
-- The auditable record of every token payout, written in the same transaction that approves the donation.
CREATE TABLE "TokenLedger" (
    "id" TEXT NOT NULL,
    "contributorId" TEXT NOT NULL,
    "donationSignature" TEXT NOT NULL,
    "amount" INTEGER NOT NULL,
    "kind" TEXT NOT NULL,
    "createdAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "TokenLedger_pkey" PRIMARY KEY ("id")
);

-- CreateIndex
-- One payout of each kind per donation: this is what strictly prevents a double payout.
CREATE UNIQUE INDEX "TokenLedger_donationSignature_kind_key" ON "TokenLedger"("donationSignature", "kind");

-- CreateIndex
CREATE INDEX "TokenLedger_contributorId_createdAt_idx" ON "TokenLedger"("contributorId", "createdAt");
