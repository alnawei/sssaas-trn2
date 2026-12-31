-- M-02 Pre-Migration Read-Only Inspection SQL
-- Run BEFORE executing up.sql. Verify exact existing column definition, UNSIGNED flags, defaults, comments, indexes, and foreign keys!

-- 1. Inspect full table DDL
SHOW CREATE TABLE micro_deposit_orders;

-- 2. Inspect all indexes
SHOW INDEX FROM micro_deposit_orders;

-- 3. Inspect any foreign keys referencing or defined on micro_deposit_orders.user_id
SELECT CONSTRAINT_NAME, TABLE_NAME, COLUMN_NAME, REFERENCED_TABLE_NAME, REFERENCED_COLUMN_NAME
FROM INFORMATION_SCHEMA.KEY_COLUMN_USAGE
WHERE TABLE_SCHEMA = DATABASE()
  AND (TABLE_NAME = 'micro_deposit_orders' OR REFERENCED_TABLE_NAME = 'micro_deposit_orders');

-- 4. Inspect existing NULL or zero user_id rows and status distribution
SELECT status,
       COUNT(*) AS total_rows,
       SUM(CASE WHEN user_id IS NULL THEN 1 ELSE 0 END) AS null_user_rows,
       SUM(CASE WHEN user_id = 0 THEN 1 ELSE 0 END) AS zero_user_rows
FROM micro_deposit_orders
GROUP BY status;
