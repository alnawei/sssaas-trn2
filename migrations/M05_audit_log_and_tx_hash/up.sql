-- M-05 正向迁移 SQL：
-- 1. 新增可执行完整建表语句 balance_audit_logs（账变审计不可篡改流水，修复 F-29）
-- 2. 为 saas_orders 补齐 tx_hash（订单链上交易哈希全链路溯源，修复 F-29）
-- 3. 补齐 energy_orders.status 与 tenants.special_energy_duration 默认非空值并对齐 ORM (修复 F-37)

ALTER TABLE saas_orders
    ADD COLUMN tx_hash VARCHAR(64) NULL AFTER status;

CREATE TABLE IF NOT EXISTS balance_audit_logs (
    id BIGINT(20) NOT NULL AUTO_INCREMENT,
    idempotency_key VARCHAR(128) NOT NULL COMMENT '幂等防重键',
    operator_type VARCHAR(24) NOT NULL COMMENT '操作人类型: admin/system/scanner/user/tenant',
    operator_id BIGINT(20) DEFAULT NULL COMMENT '操作人 Telegram ID（系统任务可空）',
    tenant_id INT(11) NOT NULL DEFAULT 0,
    user_id BIGINT(20) DEFAULT NULL,
    account_type VARCHAR(32) NOT NULL COMMENT '账户科目: TENANT_DEPOSIT/TENANT_PROFIT/USER_BALANCE',
    delta_amount DECIMAL(18,6) NOT NULL COMMENT '变动金额（正增负减）',
    balance_before DECIMAL(18,6) NOT NULL COMMENT '变动前余额',
    balance_after DECIMAL(18,6) NOT NULL COMMENT '变动后余额',
    ref_order_type VARCHAR(32) DEFAULT NULL COMMENT '关联单据类型',
    ref_order_id BIGINT(20) DEFAULT NULL COMMENT '关联单据ID',
    reason VARCHAR(255) NOT NULL COMMENT '变动原因说明',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_balance_audit_idempotency_key (idempotency_key),
    KEY idx_balance_audit_tenant_created (tenant_id, created_at),
    KEY idx_balance_audit_ref (ref_order_type, ref_order_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;

UPDATE energy_orders SET status = 'PENDING' WHERE status IS NULL;
UPDATE tenants SET special_energy_duration = '1h' WHERE special_energy_duration IS NULL;
