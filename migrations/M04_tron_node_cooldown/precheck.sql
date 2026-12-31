-- M-04 迁移前只读核查 SQL (tron_api_nodes.cooldown_until 与 block_scan_pointers 分页检查点)
-- 仅执行 SELECT / SHOW，绝不修改数据。

SHOW CREATE TABLE tron_api_nodes;
SHOW CREATE TABLE block_scan_pointers;

-- 1. 核查当前节点池健康度、历史熔断节点及非法 RPC URL (P-08)
SELECT id, rpc_url, is_active, fail_count, last_used_at
FROM tron_api_nodes
ORDER BY id;

-- 2. 核查是否存在非 https:// 的潜在不安全 RPC URL
SELECT id, rpc_url
FROM tron_api_nodes
WHERE rpc_url IS NOT NULL AND LOWER(TRIM(rpc_url)) NOT LIKE 'https://%';

-- 3. 核查现有扫块指针记录数
SELECT job_name, asset_type, address, last_scanned_block, updated_at
FROM block_scan_pointers
ORDER BY updated_at DESC;
