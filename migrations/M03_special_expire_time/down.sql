-- M-03 Rollback Migration: Drop tenants.special_expire_time column
-- WARNING: Dropping special_expire_time discards independent special plugin expiry timestamps.
-- Back up tenants table before executing rollback if any new special plugin orders have been processed.

ALTER TABLE tenants
    DROP COLUMN special_expire_time;
