-- M-03 Pre-Migration Read-Only Inspection SQL
-- 1. Inspect tenants and financial_daily_summaries real definitions
SHOW CREATE TABLE tenants;
SHOW CREATE TABLE financial_daily_summaries;

-- 2. Verify financial_daily_summaries has UNIQUE KEY on (summary_date, tenant_id) and 0 duplicate keys
SHOW INDEX FROM financial_daily_summaries;

SELECT summary_date, tenant_id, COUNT(*) AS cnt
FROM financial_daily_summaries
GROUP BY summary_date, tenant_id
HAVING COUNT(*) > 1;

-- 3. Count historical VIP tenants requiring per-tenant manual special_expire_time reconciliation (D-03)
SELECT COUNT(*) AS vip_tenant_count
FROM tenants
WHERE has_special_energy_right = 1;
