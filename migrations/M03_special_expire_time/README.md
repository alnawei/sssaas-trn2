# M-03: `tenants.special_expire_time` 独立特价插件到期时间与财务日报唯一约束核验

## 变更目标
- 修复 `F-16` / `D-02`：将租户主机器人有效期 `expire_time` 与特价插件有效期 `special_expire_time` 彻底分离。
- 修复 `F-17`：核验 `financial_daily_summaries` 存在联合唯一索引 `uq_financial_daily_summary_date_tenant (summary_date, tenant_id)`，支撑单事务 Exactly-Once 累加 Upsert 汇总。

## 1. 迁移前只读检查与历史 VIP 对账（遵循业务规则 D-03）
1. 执行 `precheck.sql` 确认 `financial_daily_summaries` 联合唯一索引存在且无重复 `(summary_date, tenant_id)` 行。
2. 执行 `reconcile_vip.sql` 导出所有现有 VIP 租户的全部历史 `special` 已支付订单和 `pro` 激活码兑换记录（**严禁仅按 `MAX(created_at)` 推算，也严禁直接将主 `expire_time` 复制给 `special_expire_time`**）。
3. 逐租户按时间顺序叠加计算真实特价插件到期时间；对已被历史清理裁剪掉明细的租户，保留 `special_expire_time = NULL` 的人工核定状态（应用层不会擅自缩短或中断其现有权益，直至人工核定写入准确时间）。

## 2. 迁移前备份方案
- **MariaDB 10.x / 11.x（不要使用 `--set-gtid-purged`）**：
  ```bash
  mariadb-dump --single-transaction --routines --triggers -u <backup_user> -p <db_name> tenants saas_orders activation_codes financial_daily_summaries > backup_M03_$(date +%F_%H%M%S).sql
  ```
- **MySQL 8.x**：
  ```bash
  mysqldump --single-transaction --routines --triggers --set-gtid-purged=OFF -u <backup_user> -p <db_name> tenants saas_orders activation_codes financial_daily_summaries > backup_M03_$(date +%F_%H%M%S).sql
  ```

## 3. 执行与回滚
- 正向执行：`up.sql`（再按审批后的逐租户清单手工执行回填）
- 回滚执行：`down.sql`

## 4. 不可逆警告
- 执行 `down.sql` 将删除 `special_expire_time` 列并丢失上线后新续费的特价插件独立到期时间，回滚前必须导出 `SELECT id, owner_tg_id, expire_time, special_expire_time FROM tenants WHERE special_expire_time IS NOT NULL`。
