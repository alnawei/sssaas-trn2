-- M-02 Forward Migration: Allow micro_deposit_orders.user_id NULL and add order_scope
-- IMPORTANT: Compare against `SHOW CREATE TABLE micro_deposit_orders` from precheck.sql first!
-- Baseline schema.sql defines `user_id bigint(20) NOT NULL` (signed, no FK, no default).
-- If production has UNSIGNED, COMMENT, or FK constraints on user_id, preserve them explicitly in MODIFY COLUMN!

ALTER TABLE micro_deposit_orders
    MODIFY COLUMN user_id BIGINT(20) NULL DEFAULT NULL,
    ADD COLUMN order_scope VARCHAR(24) NOT NULL DEFAULT 'USER_BALANCE' COMMENT '充值归属: USER_BALANCE/TENANT_DEPOSIT' AFTER user_id,
    ADD KEY idx_micro_deposit_scope_status (order_scope, status, expired_at);

-- Backfill any pre-existing tenant deposit rows (user_id IS NULL) to TENANT_DEPOSIT
START TRANSACTION;
UPDATE micro_deposit_orders
SET order_scope = 'TENANT_DEPOSIT'
WHERE user_id IS NULL;
COMMIT;
