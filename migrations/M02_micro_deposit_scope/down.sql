-- M-02 Rollback Migration: Remove order_scope and restore NOT NULL on user_id
-- WARNING (IRREVERSIBLE DATA RISK):
--   If TENANT_DEPOSIT rows with user_id IS NULL exist in micro_deposit_orders,
--   `MODIFY COLUMN user_id BIGINT(20) NOT NULL` WILL FAIL until those rows are archived and removed or reassigned!
--   Do NOT blindly delete tenant deposit history; archive to a backup table before running rollback if any NULL rows exist.

ALTER TABLE micro_deposit_orders
    DROP INDEX idx_micro_deposit_scope_status,
    DROP COLUMN order_scope,
    MODIFY COLUMN user_id BIGINT(20) NOT NULL;
