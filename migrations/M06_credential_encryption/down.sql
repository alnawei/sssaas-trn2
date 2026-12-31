-- M-06 回滚 SQL（仅限持有有效 DATA_ENCRYPTION_KEYS 的灰度窗口内执行）
-- ⚠️ 前置必做：先将应用切回 REQUIRE_ENCRYPTED_SECRETS=false 并执行：
--     python scripts/rotate_secrets.py --mode decrypt-rollback
-- 确认 `SELECT COUNT(*) FROM tenants WHERE bot_token LIKE 'enc:v1:%'` 与
--     `SELECT COUNT(*) FROM tron_api_nodes WHERE api_key LIKE 'enc:v1:%'` 均为 0 后再执行本脚本！

ALTER TABLE tenants
    DROP INDEX uq_tenants_bot_token_hash,
    DROP COLUMN bot_token_hash,
    MODIFY COLUMN bot_token VARCHAR(128) NOT NULL,
    ADD UNIQUE KEY bot_token (bot_token);

ALTER TABLE tron_api_nodes
    MODIFY COLUMN api_key VARCHAR(128) NOT NULL;
