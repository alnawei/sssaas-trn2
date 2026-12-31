-- M-01 Forward Migration: Case-sensitive Base58 collation & UNIQUE index on tenants.special_energy_address
-- Prerequisite: precheck.sql must show 0 binary duplicates and 0 platform conflicts.
-- Note: Verify `SHOW CREATE TABLE tenants` before running to ensure no extra column attributes differ from baseline.

START TRANSACTION;

-- 1. Normalize empty/whitespace-only addresses to NULL (NULLs do not collide in UNIQUE index)
UPDATE tenants
SET special_energy_address = NULL
WHERE special_energy_address IS NOT NULL
  AND TRIM(special_energy_address) = '';

-- 2. Strip accidental leading/trailing whitespace
UPDATE tenants
SET special_energy_address = TRIM(special_energy_address)
WHERE special_energy_address IS NOT NULL
  AND special_energy_address <> TRIM(special_energy_address);

COMMIT;

-- 3. Switch collation to utf8mb4_bin (TRON Base58Check is case-sensitive) and add UNIQUE constraint
ALTER TABLE tenants
    MODIFY COLUMN special_energy_address VARCHAR(34) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL,
    ADD UNIQUE KEY uq_tenants_special_energy_address (special_energy_address);
