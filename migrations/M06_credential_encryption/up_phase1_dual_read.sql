-- M-06 阶段 1 正向迁移 SQL（双读兼容灰度扩容）：
-- 1. 扩容 tenants.bot_token 与 tron_api_nodes.api_key 至 VARCHAR(512) 以容纳 Fernet enc:v1: 密文
-- 2. 新增 tenants.bot_token_hash VARCHAR(64) NULL 及唯一索引 uq_tenants_bot_token_hash
-- 注意：阶段 1 保留历史 UNIQUE KEY bot_token 兼容双读，待离线回刷并验证通过后再执行阶段 2。

ALTER TABLE tenants
    ADD COLUMN bot_token_hash VARCHAR(64) NULL AFTER bot_token,
    MODIFY COLUMN bot_token VARCHAR(512) NOT NULL,
    ADD UNIQUE KEY uq_tenants_bot_token_hash (bot_token_hash);

ALTER TABLE tron_api_nodes
    MODIFY COLUMN api_key VARCHAR(512) NOT NULL;
