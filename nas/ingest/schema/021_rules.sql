-- 決まり(ユーザーの指示)の印
--
-- - facts.rule_section: 索引でこの決まりを載せる見出し。NULL は決まりではない事実。
--   印のある行は LLM にまとめさせず、索引の先頭に content をそのまま写す(nightly.py の fetch_rules)
-- - facts.rule_order: 並び順。見出しの順は、その見出しの最小値で決まる
-- 登録と訂正は nas/batch/rule.py で行う。夜間バッチは印のある行を置き換えない・統合しない
-- 適用: docker compose exec -T db psql -U claude -d claude_memory -v ON_ERROR_STOP=1 -f - < 021_rules.sql

BEGIN;

ALTER TABLE facts ADD COLUMN IF NOT EXISTS rule_section text;
ALTER TABLE facts ADD COLUMN IF NOT EXISTS rule_order int;

-- ビューの列は作成時に固定されるので、列を足したら作り直す
CREATE OR REPLACE VIEW current_facts AS
SELECT f.* FROM facts f
WHERE f.retired_by IS NULL
  AND NOT EXISTS (SELECT 1 FROM facts g WHERE g.replaces = f.id);

COMMIT;
