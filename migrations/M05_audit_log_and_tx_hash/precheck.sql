-- M-05 迁移前只读核查 SQL (balance_audit_logs 与 saas_orders.tx_hash 及 ORM 非空对齐)
-- 仅执行只读检查，绝不修改数据。

SHOW CREATE TABLE saas_orders;
SHOW CREATE TABLE energy_orders;
SHOW CREATE TABLE tenants;

-- 1. 核查是否已存在 balance_audit_logs 表
SHOW TABLES LIKE 'balance_audit_logs';

-- 2. 核查 energy_orders.status 与 tenants.special_energy_duration 是否存在 NULL 脏值
SELECT COUNT(*) AS null_energy_status_cnt FROM energy_orders WHERE status IS NULL;
SELECT COUNT(*) AS null_special_duration_cnt FROM tenants WHERE special_energy_duration IS NULL;
