-- M-06 迁移前只读核查 SQL (Bot Token / Tron API Key 加密与独立 HMAC Hash 灰度迁移)
-- 仅执行只读检查，绝不修改数据。

SHOW CREATE TABLE tenants;
SHOW CREATE TABLE tron_api_nodes;

-- 1. 核查现有租户与节点数量及最大明文长度
SELECT COUNT(*) AS tenant_cnt, MAX(CHAR_LENGTH(bot_token)) AS max_token_len FROM tenants;
SELECT COUNT(*) AS node_cnt, MAX(CHAR_LENGTH(api_key)) AS max_api_key_len FROM tron_api_nodes;

-- 2. 核查是否存在空白或重复 bot_token
SELECT bot_token, COUNT(*) AS cnt
FROM tenants
GROUP BY bot_token
HAVING cnt > 1;
