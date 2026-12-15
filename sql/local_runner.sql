-- local_runner — let a user's own computer run that user's jobs ("local runner").
-- Run in Supabase SQL Editor to apply. Safe to re-run (IF NOT EXISTS / OR REPLACE).
--
-- Why (2026-12): students of the 2027 spring course run jobs on their own
-- ChatGPT/Claude subscriptions. A Docker "runner" on the student's computer logs
-- into codex/claude locally (credentials never reach the platform), pulls the
-- student's own jobs through runner_api.py, runs Foam-Agent + OpenFOAM locally
-- and uploads results to the same Storage path platform jobs use
-- (simulation_results bucket, public/<user_id>/<job_id>/). See
-- docs/active/local-runner-plan.md §3–§4.
--
-- The runner never holds the service key. It authenticates with a runner token
-- obtained once through a short-lived pairing code; only sha256 hashes of the
-- token and of the code are stored here.
--
-- ┌ Deploy order ──────────────────────────────────────────────────────────────┐
-- │ Any order is safe, but the feature only switches on once this file is      │
-- │ applied:                                                                   │
-- │  * code before SQL: the API refuses run_on='local' (503) because the       │
-- │    column is missing, runner endpoints answer 5xx, quota/queue queries     │
-- │    fall back to the old unfiltered form. Nothing local can exist, so the   │
-- │    old claim_next_job() cannot hand a local job to a platform worker.      │
-- │  * SQL before code: the old API never writes run_on, so every row stays    │
-- │    'platform' and the new claim_next_job() behaves exactly like the old.   │
-- │ The column and the new claim_next_job() are created in ONE transaction, so │
-- │ there is no moment where local jobs can exist and the old claim function   │
-- │ is still live.                                                             │
-- │ Section 4 was checked against the live function on 2026-12-14          │
-- │ (pg_get_functiondef); it keeps the live deleted_at filter. Re-check if   │
-- │ claim_next_job() has been changed since.                                 │
-- └────────────────────────────────────────────────────────────────────────────┘

BEGIN;

-- 1. Registered runners --------------------------------------------------------

CREATE TABLE IF NOT EXISTS public.runners (
  id           uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id      uuid        NOT NULL REFERENCES auth.users (id) ON DELETE CASCADE,
  name         text        NOT NULL CHECK (char_length(name) BETWEEN 1 AND 64),
  token_hash   text        NOT NULL UNIQUE,   -- sha256 hex of the runner token; never the token
  created_at   timestamptz NOT NULL DEFAULT now(),
  last_seen_at timestamptz,
  revoked_at   timestamptz                    -- set = token no longer accepted
);

CREATE INDEX IF NOT EXISTS runners_user_id_idx ON public.runners (user_id);

-- 2. Pairing codes (single use, ~10 minutes) ----------------------------------

CREATE TABLE IF NOT EXISTS public.runner_pairing_codes (
  id         uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id    uuid        NOT NULL REFERENCES auth.users (id) ON DELETE CASCADE,
  code_hash  text        NOT NULL UNIQUE,     -- sha256 hex of the normalised code
  created_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL,            -- the API sets created_at + 10 min
  used_at    timestamptz,                     -- set once; a used code never pairs again
  runner_id  uuid        REFERENCES public.runners (id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS runner_pairing_codes_user_id_idx ON public.runner_pairing_codes (user_id);

-- 3. Where a simulation runs ---------------------------------------------------

ALTER TABLE public.simulations
  ADD COLUMN IF NOT EXISTS run_on text NOT NULL DEFAULT 'platform'
    CHECK (run_on IN ('platform', 'local'));

ALTER TABLE public.simulations
  ADD COLUMN IF NOT EXISTS runner_id uuid REFERENCES public.runners (id) ON DELETE SET NULL;

-- A runner's claim looks up one user's queued local jobs.
CREATE INDEX IF NOT EXISTS simulations_local_queue_idx
  ON public.simulations (user_id, created_at)
  WHERE status = 'queued' AND run_on = 'local';

-- 4. Platform workers must never claim a local job -----------------------------
-- Live definition checked 2026-12-14 (pg_get_functiondef): identical except
-- for the run_on filter added here. Keep deleted_at: soft-deleted queued jobs
-- must never be claimed.
CREATE OR REPLACE FUNCTION public.claim_next_job()
RETURNS SETOF simulations AS $$
  UPDATE simulations
  SET status = 'running', updated_at = now()
  WHERE id = (
    SELECT id FROM simulations
    WHERE status = 'queued' AND deleted_at IS NULL
      AND run_on = 'platform'
    ORDER BY created_at
    LIMIT 1
    FOR UPDATE SKIP LOCKED
  )
  RETURNING *;
$$ LANGUAGE sql;

-- 5. Row level security ----------------------------------------------------------
-- All writes go through the API with the service key (which bypasses RLS).
-- Signed-in users may only READ their own runners, and never the token hash.

ALTER TABLE public.runners ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "users read own runners" ON public.runners;
CREATE POLICY "users read own runners"
  ON public.runners
  FOR SELECT
  TO authenticated
  USING (user_id = auth.uid());

REVOKE ALL ON public.runners FROM anon, authenticated;
GRANT SELECT (id, user_id, name, created_at, last_seen_at, revoked_at)
  ON public.runners TO authenticated;

-- Pairing codes take no direct traffic: RLS on with no policy denies anon and
-- authenticated outright.
ALTER TABLE public.runner_pairing_codes ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.runner_pairing_codes FROM anon, authenticated;

COMMENT ON TABLE public.runners IS
  'Local runners (user''s own computer). Token stored as sha256 only. Written by cfdqanda-server/runner_api.py.';
COMMENT ON TABLE public.runner_pairing_codes IS
  'Single-use, ~10 minute pairing codes, stored as sha256. Written by cfdqanda-server/runner_api.py.';
COMMENT ON COLUMN public.simulations.run_on IS
  '''platform'' = claimed by platform workers via claim_next_job(); ''local'' = only the owner''s runner may claim it.';

COMMIT;
