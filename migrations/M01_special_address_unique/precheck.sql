-- M-01 Pre-Migration Read-Only Inspection SQL
-- Run BEFORE executing up.sql. All anomaly queries MUST return 0 rows before applying UNIQUE constraint.

-- 0. Inspect real table definition (preserve exact column attributes, defaults, comments, indexes)
SHOW CREATE TABLE tenants;

-- 1. Check exact binary duplicates (Base58 case-sensitive exact collision)
SELECT BINARY special_energy_address AS addr_bin,
       COUNT(*) AS cnt,
       GROUP_CONCAT(id ORDER BY id) AS tenant_ids
FROM tenants
WHERE special_energy_address IS NOT NULL AND TRIM(special_energy_address) <> ''
GROUP BY BINARY special_energy_address
HAVING COUNT(*) > 1;

-- 2. Check case-insensitive duplicates that differ only by letter case
SELECT LOWER(TRIM(special_energy_address)) AS addr_ci,
       COUNT(*) AS total_rows,
       COUNT(DISTINCT BINARY TRIM(special_energy_address)) AS distinct_case_variants,
       GROUP_CONCAT(CONCAT(id, ':', special_energy_address) ORDER BY id) AS detail
FROM tenants
WHERE special_energy_address IS NOT NULL AND TRIM(special_energy_address) <> ''
GROUP BY LOWER(TRIM(special_energy_address))
HAVING COUNT(*) > 1;

-- 3. Check conflicts with reserved platform addresses (master_receive_address / global_special_address)
SELECT t.id AS tenant_id,
       t.owner_tg_id,
       t.special_energy_address,
       CASE
           WHEN BINARY TRIM(t.special_energy_address) = BINARY TRIM(sc.master_receive_address) THEN 'CONFLICT_MASTER_ADDRESS'
           WHEN sc.global_special_address IS NOT NULL AND BINARY TRIM(t.special_energy_address) = BINARY TRIM(sc.global_special_address) THEN 'CONFLICT_GLOBAL_SPECIAL_ADDRESS'
           ELSE 'CASE_INSENSITIVE_CONFLICT_PLATFORM'
       END AS conflict_type
FROM tenants t
JOIN system_configs sc ON sc.id = 1
WHERE t.special_energy_address IS NOT NULL
  AND TRIM(t.special_energy_address) <> ''
  AND (
      LOWER(TRIM(t.special_energy_address)) = LOWER(TRIM(sc.master_receive_address))
      OR (sc.global_special_address IS NOT NULL AND LOWER(TRIM(t.special_energy_address)) = LOWER(TRIM(sc.global_special_address)))
  );

-- 4. Check empty strings or leading/trailing whitespace
SELECT id, owner_tg_id, CONCAT('[', special_energy_address, ']') AS raw_val, LENGTH(special_energy_address) AS len
FROM tenants
WHERE special_energy_address IS NOT NULL
  AND (TRIM(special_energy_address) = '' OR special_energy_address <> TRIM(special_energy_address));

-- 5. Check structurally invalid TRON addresses (not 34 chars or not starting with uppercase 'T')
SELECT id, owner_tg_id, special_energy_address, LENGTH(special_energy_address) AS len
FROM tenants
WHERE special_energy_address IS NOT NULL
  AND TRIM(special_energy_address) <> ''
  AND (LENGTH(TRIM(special_energy_address)) <> 34 OR BINARY LEFT(TRIM(special_energy_address), 1) <> 'T');
