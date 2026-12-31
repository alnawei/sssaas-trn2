-- M-04 回滚 SQL：移除纯运行态节点冷却与分页检查点元数据列（无财务数据损失）

ALTER TABLE tron_api_nodes
    DROP COLUMN cooldown_until;

ALTER TABLE block_scan_pointers
    DROP COLUMN checkpoint_node_id,
    DROP COLUMN snapshot_max_ts,
    DROP COLUMN next_fingerprint;
