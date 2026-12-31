-- M-01 Rollback Migration: Drop UNIQUE constraint and restore utf8mb4_general_ci collation
-- Warning: Rollback restores schema compatibility; empty strings normalized to NULL during up.sql remain NULL (safe semantic equivalent).

ALTER TABLE tenants
    DROP INDEX uq_tenants_special_energy_address,
    MODIFY COLUMN special_energy_address VARCHAR(34) CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci DEFAULT NULL;
