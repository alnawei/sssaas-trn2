-- M-05 回滚 SQL
-- ⚠️ 强烈警告：balance_audit_logs 属于财务审计证据表！
-- 生产回滚应用代码时建议仅回退代码而不执行 DROP TABLE；
-- 仅在已完成离线归档备份且确认需还原 Schema 时方可执行下列语句：

DROP TABLE IF EXISTS balance_audit_logs;

ALTER TABLE saas_orders
    DROP COLUMN tx_hash;
