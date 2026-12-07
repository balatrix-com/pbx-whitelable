ALTER TABLE "tenant_features"
    ADD COLUMN IF NOT EXISTS "transcriptionEnabled" BOOLEAN NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS "transcriptionEnabledAt" TIMESTAMP(3),
    ADD COLUMN IF NOT EXISTS "transcriptionLanguage" TEXT,
    ADD COLUMN IF NOT EXISTS "transcriptionSyncStatus" TEXT NOT NULL DEFAULT 'SYNCED',
    ADD COLUMN IF NOT EXISTS "transcriptionSyncedAt" TIMESTAMP(3),
    ADD COLUMN IF NOT EXISTS "transcriptionSyncError" TEXT;
