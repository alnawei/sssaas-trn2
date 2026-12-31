-- M-03 Forward Migration: Add independent tenants.special_expire_time column
-- Prerequisite: Verify financial_daily_summaries has UNIQUE KEY uq_financial_daily_summary_date_tenant via precheck.sql.
-- IMPORTANT (Rule D-03): Leave special_expire_time = NULL for existing VIP tenants until per-tenant reconciliation
-- using reconcile_vip.sql is reviewed and approved. Do NOT execute `UPDATE tenants SET special_expire_time = expire_time`!

ALTER TABLE tenants
    ADD COLUMN special_expire_time DATETIME DEFAULT NULL COMMENT '特价插件独立到期时间' AFTER has_special_energy_right;
