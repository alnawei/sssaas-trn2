# M-05：资金审计流水表 `balance_audit_logs` 与 `saas_orders.tx_hash`

## 1. 变更目标
- 解决 `F-29`：建立完整的 `balance_audit_logs` 不可篡改审计流水表（含幂等唯一键 `uq_balance_audit_idempotency_key`、操作人、科目、前后余额、关联单据与时间索引），并为 `saas_orders` 增加 `tx_hash VARCHAR(64) NULL` 记录链上收款哈希。
- 解决 `F-37`：清理 `energy_orders.status` 与 `tenants.special_energy_duration` 历史 NULL 值以与 ORM 非空约束对齐。

## 2. 迁移前只读核查与备份
1. 执行 `precheck.sql` 确认目标表结构。
2. 逻辑备份（按数据库发行版选择对应命令）：
   - **MariaDB 10.x / 11.x**：
     ```bash
     mariadb-dump --single-transaction --routines --triggers -u <user> -p <db_name> saas_orders energy_orders tenants > backup_before_M05_$(date +%Y%m%d_%H%M%S).sql
     ```
   - **MySQL 8.x**：
     ```bash
     mysqldump --single-transaction --routines --triggers --set-gtid-purged=OFF -u <user> -p <db_name> saas_orders energy_orders tenants > backup_before_M05_$(date +%Y%m%d_%H%M%S).sql
     ```

## 3. 回滚与不可逆风险警告
- **生产回滚守则**：`balance_audit_logs` 与 `saas_orders.tx_hash` 均为纯增量兼容结构。若生产需回滚应用代码，**强烈建议保留表与历史审计证据，不要执行 `down.sql`**。
- 若确需在测试环境或归档后移除表，必须先完整导出 `balance_audit_logs` 离线留存，否则 `DROP TABLE` 将不可逆删除财务调账与人工复核证据。
