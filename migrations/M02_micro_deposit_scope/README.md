# M-02: `micro_deposit_orders.user_id` 允许 NULL 与新增 `order_scope` 迁移

## 变更目标
修复 `F-13` / `F-15` 中代理进货本金微充订单 `user_id=None` 与历史 `NOT NULL` 约束冲突，并显式通过 `order_scope` (`USER_BALANCE` / `TENANT_DEPOSIT`) 区分 C 端散客充值与 B 端代理本金充值。

## 1. 迁移前只读检查
在生产只读库执行 `precheck.sql`：
- 重点核对 `SHOW CREATE TABLE micro_deposit_orders` 中 `user_id` 是否存在 `UNSIGNED`、自定义 `COMMENT`、默认值或外键约束；若生产表定义与基线 `schema.sql` 存在差异，须在 `up.sql` 的 `MODIFY COLUMN` 中完整保留原有属性，不得照抄简化语句。

## 2. 迁移前备份方案
- **MariaDB 10.x / 11.x（不要传 MySQL 专属 `--set-gtid-purged`）**：
  ```bash
  mariadb-dump --single-transaction --routines --triggers -u <backup_user> -p <db_name> micro_deposit_orders > backup_M02_micro_deposit_$(date +%F_%H%M%S).sql
  ```
- **MySQL 8.x**：
  ```bash
  mysqldump --single-transaction --routines --triggers --set-gtid-purged=OFF -u <backup_user> -p <db_name> micro_deposit_orders > backup_M02_micro_deposit_$(date +%F_%H%M%S).sql
  ```

## 3. 执行与回滚
- 正向执行：`up.sql`
- 回滚执行：`down.sql`

## 4. 数据恢复与不可逆警告
- **重要警告**：一旦业务写入了 `order_scope='TENANT_DEPOSIT'` 且 `user_id IS NULL` 的真实代理本金充值单，直接执行 `down.sql` 将因 `NOT NULL` 约束失败而中止（这是刻意的防丢数据保护）。如需强行回滚，必须先将 `user_id IS NULL` 行归档备份后再处理。
