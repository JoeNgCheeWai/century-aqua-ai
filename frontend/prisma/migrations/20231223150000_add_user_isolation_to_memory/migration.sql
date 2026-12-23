   -- Add the ownerId column to the ExecutiveMemory table
   ALTER TABLE "ExecutiveMemory" ADD COLUMN "ownerId" TEXT;

   -- Add an index to the ownerId column for efficient querying
   CREATE INDEX "ExecutiveMemory_ownerId_idx" ON "ExecutiveMemory"("ownerId");