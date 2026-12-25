-- 事実の会話日時と、失敗したプロジェクトのやり直し範囲
--
-- - facts.observed_at: 根拠の会話(または自動メモの更新)の日時。created_at は登録した時刻なので、
--   溜まった会話を後から処理すると古い内容が新しく見える。NULL は 020 より前の行で、
--   日付は nightly.py の observed_sql() が根拠のターンから求める
-- - batch_retry: 夜間バッチで失敗したプロジェクトの処理範囲。次の回が先頭でやり直し、
--   成功したら行を消す。範囲は (lo, hi]
-- 適用: docker compose exec -T db psql -U claude -d claude_memory -v ON_ERROR_STOP=1 -f - < 020_observed_retry.sql

BEGIN;

ALTER TABLE facts ADD COLUMN IF NOT EXISTS observed_at timestamptz;

-- ビューの列は作成時に固定されるので、列を足したら作り直す
CREATE OR REPLACE VIEW current_facts AS
SELECT f.* FROM facts f
WHERE f.retired_by IS NULL
  AND NOT EXISTS (SELECT 1 FROM facts g WHERE g.replaces = f.id);

CREATE TABLE IF NOT EXISTS batch_retry (
  id          bigserial PRIMARY KEY,
  project_key text NOT NULL,
  turn_lo     bigint NOT NULL,
  turn_hi     bigint NOT NULL,
  snap_lo     bigint NOT NULL,
  snap_hi     bigint NOT NULL,
  attempts    int NOT NULL DEFAULT 1,
  last_error  text,
  run_id      bigint,                     -- 最後に失敗した run
  created_at  timestamptz NOT NULL DEFAULT now()
);

COMMIT;
