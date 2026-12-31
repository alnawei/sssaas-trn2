-- M-04 正向迁移 SQL：
-- 1. 为 tron_api_nodes 新增 cooldown_until（支持熔断后冷却自动恢复，修复 F-27）
-- 2. 为 block_scan_pointers 补齐持久化分页检查点字段（支持指纹续页与固定时间窗，修复 F-04）

ALTER TABLE tron_api_nodes
    ADD COLUMN cooldown_until DATETIME NULL AFTER last_used_at;

ALTER TABLE block_scan_pointers
    ADD COLUMN next_fingerprint VARCHAR(255) NULL AFTER asset_type,
    ADD COLUMN snapshot_max_ts BIGINT NULL AFTER next_fingerprint,
    ADD COLUMN checkpoint_node_id INT NULL AFTER snapshot_max_ts;
