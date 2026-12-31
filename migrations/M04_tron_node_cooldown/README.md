# M-04：`tron_api_nodes.cooldown_until` 与 `block_scan_pointers` 分页检查点迁移

## 1. 变更目标
- 解决 `F-27`：为 `tron_api_nodes` 增加 `cooldown_until DATETIME NULL`，节点连续失败后进入 5 分钟冷却而非永久 `is_active = 0`，避免节点池耗尽后永久降级无 Key 公网节点。
- 配套 `F-04`（Batch 1）：为 `block_scan_pointers` 增加 `next_fingerprint`、`snapshot_max_ts`、`checkpoint_node_id` 三个可空列，实现 TronGrid 持久化指纹续页与固定时间窗防漏扫。

## 2. 迁移前只读核查与备份
1. 执行 `precheck.sql` 确认两张表的真实结构与节点池健康度。
2. 逻辑备份（按目标数据库发行版选择对应工具，避免在 MariaDB 上误传 MySQL 专有 `--set-gtid-purged=OFF`）：
   - **MariaDB 10.x / 11.x**：
     ```bash
     mariadb-dump --single-transaction --routines --triggers -u <user> -p <db_name> tron_api_nodes block_scan_pointers > backup_before_M04_$(date +%Y%m%d_%H%M%S).sql
     ```
   - **MySQL 8.x**：
     ```bash
     mysqldump --single-transaction --routines --triggers --set-gtid-purged=OFF -u <user> -p <db_name> tron_api_nodes block_scan_pointers > backup_before_M04_$(date +%Y%m%d_%H%M%S).sql
     ```

## 3. 执行与回滚说明
- **正向**：执行 `up.sql`（若此前随 Batch 1 已手工添加过 `block_scan_pointers` 三列，请仅执行 `tron_api_nodes` 语句）。
- **回滚**：先停止扫块进程或回退应用代码，再执行 `down.sql`。
- **数据恢复与不可逆风险**：新增列均为纯运行态元数据，回滚删除不会丢失任何财务或订单数据。回滚后请勿回退 `block_scan_pointers.last_scanned_block` 超过 10 分钟，且严禁清空 `processed_txs`。
