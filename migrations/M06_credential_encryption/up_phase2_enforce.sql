-- M-06 阶段 2 正向迁移 SQL（强约束切换）：
-- ⚠️ 强门禁：必须在完成离线密钥备份与恢复演练、执行 `python scripts/rotate_secrets.py --mode backfill`
-- 且 `python scripts/rotate_secrets.py --mode verify` 返回退出码 0 之后，方可运行本文件！

-- 将 bot_token_hash 切换为 NOT NULL，并移除已失去意义的随机密文唯一索引 bot_token
ALTER TABLE tenants
    MODIFY COLUMN bot_token_hash VARCHAR(64) NOT NULL,
    DROP INDEX bot_token;
