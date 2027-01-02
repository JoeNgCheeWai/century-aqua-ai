-- CreateEnum
-- End-user feedback on an answer (backend/app/api/feedback.py, POST /api/feedback). This migration only ADDS one enum, one table and two indexes; it changes nothing that exists, so it is safe to apply
-- on a live database and safe to leave applied if the feature is never used. ``runId`` is the answer's AgentAuditLog.id as text and is UNIQUE (one piece of feedback per answer; the endpoint answers 409
-- for a second one). There is deliberately no foreign key to AgentAuditLog. ``userId`` is the answer's owner. ``comment`` is redacted of secrets before it is stored.
CREATE TYPE "FeedbackRating" AS ENUM ('UP', 'DOWN');

-- CreateTable
CREATE TABLE "UserFeedback" (
    "id" TEXT NOT NULL,
    "runId" TEXT NOT NULL,
    "rating" "FeedbackRating" NOT NULL,
    "comment" TEXT,
    "userId" TEXT NOT NULL,
    "createdAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "UserFeedback_pkey" PRIMARY KEY ("id")
);

-- CreateIndex
CREATE UNIQUE INDEX "UserFeedback_runId_key" ON "UserFeedback"("runId");

-- CreateIndex
CREATE INDEX "UserFeedback_rating_createdAt_idx" ON "UserFeedback"("rating", "createdAt");
