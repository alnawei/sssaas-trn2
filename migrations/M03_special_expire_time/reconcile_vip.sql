-- M-03 Per-Tenant Historical VIP Special-Plugin Reconciliation Query (Rule D-03)
-- DO NOT blindly copy tenants.expire_time into tenants.special_expire_time!
-- DO NOT rely solely on MAX(created_at) to infer stacked renewal windows!
-- Export ALL three result sets below and compute each tenant's true special_expire_time chronologically:
--   For each paid grant (ordered by grant_time ASC):
--     if current_special_exp is NULL or current_special_exp < grant_time:
--         current_special_exp = grant_time + INTERVAL duration_days DAY
--     else:
--         current_special_exp = current_special_exp + INTERVAL duration_days DAY

-- Result Set 1: Complete list of tenants currently holding has_special_energy_right = 1
SELECT id AS tenant_id,
       owner_tg_id,
       is_active,
       is_banned,
       created_at AS tenant_created_at,
       expire_time AS main_bot_expire_time,
       special_expire_time AS current_special_expire_time
FROM tenants
WHERE has_special_energy_right = 1
ORDER BY id ASC;

-- Result Set 2: ALL historical PAID/ACTIVATED special plugin orders per tenant (full timeline, NOT MAX)
SELECT t.id AS tenant_id,
       t.owner_tg_id,
       s.id AS saas_order_id,
       s.order_type,
       s.days AS granted_days,
       s.price AS paid_usdt,
       s.status,
       s.created_at AS order_created_at
FROM tenants t
JOIN saas_orders s ON s.tg_user_id = t.owner_tg_id
WHERE t.has_special_energy_right = 1
  AND s.order_type = 'special'
  AND s.status IN ('PAID', 'ACTIVATED')
ORDER BY t.id ASC, s.created_at ASC, s.id ASC;

-- Result Set 3: ALL historical pro activation codes (includes_special_energy = 1) redeemed by VIP tenants
SELECT t.id AS tenant_id,
       t.owner_tg_id,
       a.id AS code_id,
       a.code,
       a.duration_days AS granted_days,
       a.used_at AS redeemed_at,
       a.created_at AS code_created_at
FROM tenants t
JOIN activation_codes a ON a.used_by_tg_id = CAST(t.owner_tg_id AS CHAR)
WHERE t.has_special_energy_right = 1
  AND a.includes_special_energy = 1
  AND a.is_used = 1
ORDER BY t.id ASC, a.used_at ASC, a.id ASC;

-- Result Set 4: Historical VIP tenants with NO matching special order and NO pro activation code
-- (These were likely older than 10-day detail pruning or manually granted; MUST be manually approved!)
SELECT t.id AS tenant_id,
       t.owner_tg_id,
       t.created_at,
       t.expire_time AS main_bot_expire_time
FROM tenants t
WHERE t.has_special_energy_right = 1
  AND NOT EXISTS (
      SELECT 1 FROM saas_orders s
      WHERE s.tg_user_id = t.owner_tg_id
        AND s.order_type = 'special'
        AND s.status IN ('PAID', 'ACTIVATED')
  )
  AND NOT EXISTS (
      SELECT 1 FROM activation_codes a
      WHERE a.used_by_tg_id = CAST(t.owner_tg_id AS CHAR)
        AND a.includes_special_energy = 1
        AND a.is_used = 1
  )
ORDER BY t.id ASC;

-- Example per-tenant manual update template AFTER business sign-off:
-- START TRANSACTION;
-- UPDATE tenants SET special_expire_time = '2026-XX-XX XX:XX:XX' WHERE id = <tenant_id> AND has_special_energy_right = 1;
-- COMMIT;
