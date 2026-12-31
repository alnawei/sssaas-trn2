# M-01: `tenants.special_energy_address` Base58 大小写敏感与唯一约束迁移

## 变更目标
修复 `F-08`：将 `tenants.special_energy_address` 改为 `utf8mb4_bin` 排序规则（匹配 TRON Base58Check 大小写敏感特性）并建立数据库级唯一约束 `uq_tenants_special_energy_address`，防止地址劫持与大小写误冲突。

## 1. 迁移前只读检查
在维护窗口前先在生产只读库执行 `precheck.sql`：
- 核对 `SHOW CREATE TABLE tenants` 的真实列定义、默认值、注释与约束；
- 确认以下检查全部为 0 行冲突，若有冲突须先人工通知租户修改地址后再执行迁移：
  1. 二进制完全重复；
  2. 忽略大小写重复（确认是否为不同 Base58 有效地址或误录入）；
  3. 与 `system_configs.master_receive_address` / `global_special_address` 冲突；
  4. 空字符串及前后空格；
  5. 非 34 位或非大写 `T` 开头的异常历史数据。

## 2. 迁移前备份方案
- **MariaDB 10.x / 11.x（不要使用 MySQL 专属 `--set-gtid-purged` 参数，MariaDB 不支持该参数会报错）**：
  ```bash
  mariadb-dump --single-transaction --routines --triggers -u <backup_user> -p <db_name> tenants system_configs > backup_M01_tenants_$(date +%F_%H%M%S).sql
  ```
- **MySQL 8.x**：
  ```bash
  mysqldump --single-transaction --routines --triggers --set-gtid-purged=OFF -u <backup_user> -p <db_name> tenants system_configs > backup_M01_tenants_$(date +%F_%H%M%S).sql
  ```

## 3. 执行与回滚
- 正向执行：`up.sql`
- 回滚执行：`down.sql`

## 4. 数据恢复与不可逆警告
- `up.sql` 会将纯空字符串/全空白 `special_energy_address` 规范为 `NULL`，并去除前后空格；`down.sql` 不会将 `NULL` 还原为空字符串，如需精确恢复原始空白值需从备份 SQL 恢复 `tenants` 表。
- 该迁移属于 DDL 变更，建议在业务低峰执行。
