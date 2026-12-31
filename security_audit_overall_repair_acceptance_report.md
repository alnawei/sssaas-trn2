# TRON 多租户能量 SaaS 平台：安全审计整体修复与最终验收报告

> **报告文件**：[security_audit_overall_repair_acceptance_report.md](file:///home/antigravity/alnawei/sssaas-trn2/security_audit_overall_repair_acceptance_report.md)
> **依据基线**：[security_audit_final_plan.md](file:///home/antigravity/.gemini/jetski/brain/v1/default/jetski_remote_agents_3p_devbox/acbbb7c7-0dc8-42cf-b06f-5f76624b5fca/security_audit_final_plan.md)（追溯 [security_audit_report.md](file:///home/antigravity/.gemini/jetski/brain/v1/default/jetski_remote_agents_3p_devbox/acbbb7c7-0dc8-42cf-b06f-5f76624b5fca/security_audit_report.md) 与 [security_audit_review.md](file:///home/antigravity/.gemini/jetski/brain/v1/default/jetski_remote_agents_3p_devbox/acbbb7c7-0dc8-42cf-b06f-5f76624b5fca/security_audit_review.md)）
> **生成日期**：2026-12-31

---

## 一、执行总览与 Git 基线核验

### 1.1 总体结论

本次按冻结计划 [security_audit_final_plan.md](file:///home/antigravity/.gemini/jetski/brain/v1/default/jetski_remote_agents_3p_devbox/acbbb7c7-0dc8-42cf-b06f-5f76624b5fca/security_audit_final_plan.md) 一次性连续完成了 **Batch 1 至 Batch 7** 的全部代码修复、**M-01 至 M-06** 完整数据库迁移与正反向回滚演练、五维自动化测试体系建设（单元测试、数据库集成测试、高并发测试、故障注入测试、安全回归测试）以及静态代码与依赖漏洞门禁扫描：

| 验收维度 | 目标范围 | 实测结果 | 状态 |
| :--- | :--- | :--- | :---: |
| **全部 46 项安全与质量问题** | 7 P0 + 15 P1 + 17 P2 + 7 P3 | **45 项 `FIXED`**；**1 项 `PARTIALLY_FIXED / BLOCKED`**（`F-31` 已落地官方 `X-Idempotency-Key` 与 `query_order_status` 客户端并保留 `MANUAL_REVIEW` 兜底，但线上真实 Netts v2 5m 订单实盘探针受限于无生产 API Key / 白名单 IP 标记为 `BLOCKED`） | **代码与本地测试 100% 完成；外部实盘项诚实标 `BLOCKED`** |
| **数据库迁移与回滚演练** | `M-01` ~ `M-06` + `schema.sql` 新装验证 | 在 MariaDB 10.11.14 独立非 root 测试库 `nlbot_migration_test` 完整跑通「`main:schema.sql` 基线 → `mariadb-dump` 备份 → `M-01..M-06 Phase 1` → 离线加密回刷与核验 → `M-06 Phase 2` → Fernet & Pepper 轮换 → 解密回滚 → 逆序 `M-06..M-01 down.sql` → 重新正向 `M-01..M-06`」全程退出码 `0`；新装 `schema.sql` 14 张表校验通过 | **PASSED** |
| **五维自动化测试** | 单元 / DB 集成 / 并发 / 故障注入 / 安全 | **`98 passed, 0 failed, 0 skipped`**（5.25s，退出码 `0`）；高并发压测还**真实捕获并根治了 1 个 InnoDB 1213 间隙锁死锁缺陷**（`redeem_activation_code_atomic`） | **PASSED** |
| **静态分析与依赖安全审计** | `ruff check .`、`pip-audit`、`.pyc` 清理 | `ruff check .` 退出码 `0`（`All checks passed!`）；`pip-audit` 与 `pip-audit -r requirements.lock` 均退出码 `0`（`No known vulnerabilities found`）；Git 追踪 `.pyc` 数量 `0` | **PASSED** |
| **生产环境前置只读核查与密钥容灾演练** | `P-01` ~ `P-09`、M-06 生产离线密钥双份托管演练 | 本沙箱无生产 DB/主机凭证，严禁触碰生产环境，全部诚实标记为 `BLOCKED` 并在第七章提供可直接执行的只读核查与上线门禁清单 | **BLOCKED（待生产运维执行）** |

### 1.2 Git 分支保护与提交轨迹

严格遵守项目保护红线：
- **原始基线分支 `main`**：未改动，仍精确指向冻结基线 `d2349eac6477f9611cccee681a480214948d7d4b`（`Create .gitignore`）。
- **独立修复分支 `fix/security-audit-all`**：所有变更均提交于本地独立分支，**未执行 `git push`**，未执行 `git reset --hard` 或 `git checkout -- .`，未修改生产配置或连接生产数据库。
- **代码与测试变更汇总**（截至测试提交 `31750af`，不含本报告文件自身）：共 **78 个文件变更，+10,447 / -3,303 行**（含删除 9 个历史误追踪 `.pyc` 二进制文件）。

| 提交 SHA | 批次 / 范围 | 提交说明 |
| :--- | :--- | :--- |
| `438ea00` | **Batch 1** | `fix(batch-1): harden TRON scanner, pagination checkpoints, and single-instance locks` |
| `7ddc788` | **Batch 2** | `fix(batch-2): harden C-end energy purchase, 3-state Netts dispatch, and manual review` |
| `d69f6f2` | **Batch 3** | `fix(batch-3): enforce auth isolation, IDOR protection, Base58 address uniqueness (M-01), and callback guards` |
| `9c6b7e9` | **Batch 4** | `fix(batch-4): unify pinned-lock order allocator, atomic activation/withdraw locking, and micro_deposit order_scope (M-02)` |
| `85157d0` | **Batch 5** | `fix(batch-5): separate special_expire_time (M-03), harden zombie cleanup, and make daily financial rollup exactly-once` |
| `b78d2af` | **Batch 6** | `fix(batch-6): harden validators, config, Redis fallback, zero-downtime token swap, tiered broadcast, SSRF guard, and node cooldown (M-04)` |
| `2ccb218` | **Batch 7** | `fix(batch-7): add MultiFernet encryption & independent HMAC hash (M-06), BalanceAuditLog & tx_hash (M-05), CST overview TZ, dead code cleanup, and dependency lockfile` |
| `31750af` | **五维测试 + 死锁修复** | `test(security-audit): add 5-category test suite and fix InnoDB activation deadlock` |

---

## 二、全部 46 项安全与质量问题统一修复台账

下表逐项追踪冻结计划中的全部 **46 项问题**（`F-01..F-38` 38 项 + `NEW-01..NEW-08` 8 项 = **7 P0 + 15 P1 + 17 P2 + 7 P3**），每项均给出真实代码依据与对应自动化验证用例：

| 编号 | 等级 | 归属批次 | 状态 | 核心修复文件与符号 | 修复摘要 | 验证用例 |
| :---: | :---: | :---: | :---: | :--- | :--- | :--- |
| **F-01** | P0 | Batch 1 | `FIXED` | [tron_scanner.py](file:///home/antigravity/alnawei/sssaas-trn2/tron_scanner.py) (`is_valid_usdt_transfer`) | 强校验 TRC20 `type == "Transfer"`、USDT 合约地址、接收地址 `to == master_addr`、`from != master_addr`、`decimals == 6` 与正金额，彻底封堵 `Approval` 事件伪造入账 | `test_usdt_transfer_rejects_approval_and_accepts_transfer` |
| **F-02** | P0 | Batch 1 | `FIXED` | [tron_scanner.py](file:///home/antigravity/alnawei/sssaas-trn2/tron_scanner.py) (`parse_valid_trx_transfer`, `fetch_tron_transactions`, `fetch_usdt_transactions`)、[routers/user.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/user.py) | 统一开启 `only_confirmed=true`（D-01）；TRX 校验 `ret` 非空、`ret[0].contractRet == "SUCCESS"`、单合约 `TransferContract`、`to == target_addr`、`from != target_addr`；特价页文案同步更新为约 1 分钟确认到账 | `test_trx_transfer_validates_contract_ret_and_empty_ret` |
| **F-03** | P0 | Batch 2 | `FIXED` | [services/energy_service.py](file:///home/antigravity/alnawei/sssaas-trn2/services/energy_service.py) (`create_balance_energy_order`, `settle_balance_energy_order`)、[routers/user.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/user.py) (`cb_process_rent_energy`) | 重构为两阶段短事务 + SQL 原子增量更新 `profit_balance = profit_balance + markup`；发货成功但 DB commit 失败重试 3 次并转 `MANUAL_REVIEW` 绝不误退款 | `test_balance_energy_two_phase_lifecycle_and_zero_price_block`、`test_balance_energy_delivery_commit_failure_never_refunds`、`test_concurrent_energy_profit_and_tenant_withdraw_exact_balance` |
| **F-04** | P0 | Batch 1 | `FIXED` | [tron_scanner.py](file:///home/antigravity/alnawei/sssaas-trn2/tron_scanner.py) (`fetch_tron_paginated`, `get_scan_checkpoint`, `save_scan_checkpoint`, `process_trx_transfer_atomic`, `process_usdt_transfer_atomic`)、[models.py](file:///home/antigravity/alnawei/sssaas-trn2/models.py) (`BlockScanPointer`) | 移除 60s 硬丢弃；改 `order_by="block_timestamp,asc"` + 固定 `max_timestamp` 快照边界 + 持久化 `fingerprint` 续页检查点；每笔交易 `ProcessedTx` + 订单状态 + 余额变动同事务原子落盘，靠主键 `IntegrityError` 防重放 | `test_pagination_1200_same_millisecond_dust_transactions_completes_cleanly`、`test_concurrent_same_tx_hash_micro_deposit_credits_strictly_once` |
| **F-05** | P0 | Batch 2 | `FIXED` | [netts_api.py](file:///home/antigravity/alnawei/sssaas-trn2/netts_api.py) (`delegate_energy`)、[tron_scanner.py](file:///home/antigravity/alnawei/sssaas-trn2/tron_scanner.py) (`dispatch_special_energy`)、[services/cleanup_task.py](file:///home/antigravity/alnawei/sssaas-trn2/services/cleanup_task.py) (`finalize_stale_special_orders`)、[services/energy_service.py](file:///home/antigravity/alnawei/sssaas-trn2/services/energy_service.py) (`resolve_manual_review_order`) | 统一 Netts 三态返回（明确成功 / 明确失败 / `uncertain=True`）；超时/503/断连及重启超时 `PROCESSING` 一律转 `MANUAL_REVIEW` 不自动退款；超管审核精确区分 `BALANCE_*` 与 `DIRECT_SPECIAL_*` | `test_netts_delegate_energy_disconnect_is_uncertain_and_sends_idempotency_key`、`test_special_processing_order_times_out_and_moves_to_manual_review`、`test_fault_process_restart_moves_stale_balance_and_special_orders_to_manual_review` |
| **NEW-01** | P0 | Batch 1 | `FIXED` | [tron_scanner.py](file:///home/antigravity/alnawei/sssaas-trn2/tron_scanner.py) (`process_trx_transfer_atomic`, `process_usdt_transfer_atomic`)、[services/cleanup_task.py](file:///home/antigravity/alnawei/sssaas-trn2/services/cleanup_task.py) | 单笔交易与清理均使用独立短 `AsyncSession` + `with_for_update()` + `execution_options(populate_existing=True)`，彻底消除 `expire_on_commit=False` Identity Map 击穿行锁覆盖并发调账 | `test_concurrent_scanner_deposit_and_manual_adjustment_zero_lost_updates` |
| **NEW-02** | P0 | Batch 2 | `FIXED` | [routers/user.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/user.py) (`cb_process_rent_energy`)、[services/energy_service.py](file:///home/antigravity/alnawei/sssaas-trn2/services/energy_service.py) | 扣款提交后的 Telegram `edit_text` 过渡文案独立 `try/except` 隔离绝不中断发货；分润与订单 `SUCCESS` 同事务原子提交，分润失败绝不被吞 | `test_fault_telegram_edit_text_error_after_phase1_still_delivers_energy`、`test_direct_special_insufficient_deposit_global_real_cost_and_manual_review_audit` |
| **F-06** | P1 | Batch 3 | `FIXED` | [routers/user.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/user.py) (`cb_set_default_address`, `cb_delete_address` 及全部默认地址读取点)、[services/energy_service.py](file:///home/antigravity/alnawei/sssaas-trn2/services/energy_service.py) | 路由与服务层双重强制校验 `UserReceiveAddress.user_id == user.id` 且 `user.tenant_id == current_tenant.id`，彻底阻断跨用户/跨租户 IDOR | `test_security_f06_idor_receive_address_blocked_in_callback_and_order_service` |
| **F-07** | P1 | Batch 3 | `FIXED` | [middlewares/auth.py](file:///home/antigravity/alnawei/sssaas-trn2/middlewares/auth.py) (`AuthMiddleware`)、[routers/user.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/user.py) | 注入 `is_master_bot`；母平台严格拦截 `is_banned=True` 租户（含 Message 与 CallbackQuery）；子机器人封禁/过期同时阻断 CallbackQuery；子机器人专属路由校验 `not is_master_bot` | `test_security_f07_auth_middleware_blocks_banned_expired_and_resolves_encrypted_hash` |
| **F-08** | P1 | Batch 3 | `FIXED` | [utils/address_guard.py](file:///home/antigravity/alnawei/sssaas-trn2/utils/address_guard.py)、[routers/tenant.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/tenant.py)、[routers/admin.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/admin.py)、[migrations/M01_special_address_unique/up.sql](file:///home/antigravity/alnawei/sssaas-trn2/migrations/M01_special_address_unique/up.sql) | 租户特价地址强制 `utf8mb4_bin` 大小写敏感唯一约束 + `TRIM`/空转 `NULL`；应用层双向拦截租户地址与主收款地址/全局特价地址/他租户地址冲突 | `test_security_f08_special_address_hijack_and_reverse_platform_guard`、`test_m01_base58_case_sensitive_unique_constraint_and_m02_tenant_null_uid` |
| **F-09** | P1 | Batch 4 | `FIXED` | [services/order_allocator.py](file:///home/antigravity/alnawei/sssaas-trn2/services/order_allocator.py) (`redeem_activation_code_atomic`)、[routers/tenant.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/tenant.py)、[routers/user.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/user.py) | 激活码核销先对 `ActivationCode` 行加 `FOR UPDATE` + 条件 `UPDATE WHERE is_used=False`（并在压测中消除 `Tenant` 间隙锁 1213 死锁）；克隆核销强校验 `status=='PAID'` 与 `tg_user_id` 归属并先验新 Token 再卸载重挂 | `test_concurrent_activation_code_redemption_single_winner` |
| **F-10** | P1 | Batch 4 | `FIXED` | [services/order_allocator.py](file:///home/antigravity/alnawei/sssaas-trn2/services/order_allocator.py) (`process_withdraw_decision_atomic`)、[routers/admin.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/admin.py) | 提现审核使用 `FOR UPDATE` 锁定 `WithdrawOrder` 与 `Tenant`，驳回采用 SQL 原子增量退回 `profit_balance` 并同事务写幂等 `BalanceAuditLog` | `test_concurrent_withdraw_reject_refunds_strictly_once_with_single_audit_log`、`test_security_double_refund_replay_and_precision_bypass_blocked` |
| **F-11** | P1 | Batch 2 | `FIXED` | [services/energy_service.py](file:///home/antigravity/alnawei/sssaas-trn2/services/energy_service.py) (`create_balance_energy_order`) | 余额购能强制校验 `netts_cost > 0`、`admin_cost > 0`、`price > 0`、`markup >= 0`，杜绝零价或零成本白嫖上游能量池 | `test_balance_energy_two_phase_lifecycle_and_zero_price_block` |
| **F-12** | P1 | Batch 3 | `FIXED` | [routers/user.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/user.py)、[routers/tenant.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/tenant.py) | 所有核心回调后端重新校验权限、租户状态、售卖开关、VIP 独立有效期、快捷金额白名单及 `Decimal(price) > 0`（修复 `"0.00"` 布尔为真漏洞） | `test_security_f12_f15_expired_micro_deposit_and_expired_special_offer_rejected` |
| **F-13** | P1 | Batch 4 | `FIXED` | [services/order_allocator.py](file:///home/antigravity/alnawei/sssaas-trn2/services/order_allocator.py) (`allocate_micro_deposit_order`, `allocate_saas_order`)、[services/instance_lock.py](file:///home/antigravity/alnawei/sssaas-trn2/services/instance_lock.py) (`pinned_mysql_lock`) | 统一微充与 SaaS 尾数分配器；`GET_LOCK`/`RELEASE_LOCK` 绑定至单条独占物理连接且严格在 `commit()` 后的 `finally` 释放；跨类型排重并实施单用户/单租户挂单配额（上限 3）与复用 | `test_concurrent_tail_order_allocation_zero_collisions_across_scopes` |
| **F-14** | P1 | Batch 5 | `FIXED` | [middlewares/auth.py](file:///home/antigravity/alnawei/sssaas-trn2/middlewares/auth.py)、[tron_scanner.py](file:///home/antigravity/alnawei/sssaas-trn2/tron_scanner.py)、[cron_jobs.py](file:///home/antigravity/alnawei/sssaas-trn2/cron_jobs.py) (`cleanup_zombie_tenants`) | 按 1 小时节流更新 `Tenant.last_active_time`；僵尸清理严格豁免 `expire_time > now` 且未封禁的正常付费租户（D-04） | `test_zombie_cleanup_protects_active_paid_tenant` |
| **F-15** | P1 | Batch 4 | `FIXED` | [models.py](file:///home/antigravity/alnawei/sssaas-trn2/models.py)、[schema.sql](file:///home/antigravity/alnawei/sssaas-trn2/schema.sql)、[tron_scanner.py](file:///home/antigravity/alnawei/sssaas-trn2/tron_scanner.py)、[migrations/M02_micro_deposit_scope/up.sql](file:///home/antigravity/alnawei/sssaas-trn2/migrations/M02_micro_deposit_scope/up.sql) | M-02 允许 `micro_deposit_orders.user_id NULL` 并新增 `order_scope`（`USER_BALANCE`/`TENANT_DEPOSIT`）；扫块微充严格校验 `expired_at > now` 并按 `order_scope` 分流 | `test_m01_base58_case_sensitive_unique_constraint_and_m02_tenant_null_uid`、`test_security_f12_f15_expired_micro_deposit_and_expired_special_offer_rejected` |
| **F-16** | P1 | Batch 5 | `FIXED` | [routers/user.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/user.py)、[routers/tenant.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/tenant.py)、[tron_scanner.py](file:///home/antigravity/alnawei/sssaas-trn2/tron_scanner.py)、[migrations/M03_special_expire_time/up.sql](file:///home/antigravity/alnawei/sssaas-trn2/migrations/M03_special_expire_time/up.sql) | 修复 `start_clone_bot` `NameError` 并提供基于 DB `PAID` 订单的绑定按钮；续费拆分独立 `order_type='renew'` 仅延 `expire_time`；特价插件仅延独立 `special_expire_time`（D-02/D-03） | `test_saas_renew_vs_special_independent_expiry_and_tx_hash` |
| **F-17** | P1 | Batch 5 | `FIXED` | [services/cleanup_task.py](file:///home/antigravity/alnawei/sssaas-trn2/services/cleanup_task.py) (`rollup_and_prune_financial_details`, `expire_and_prune_stale_orders`, `finalize_stale_special_orders`) | 同事务锁行 + `INSERT ... ON DUPLICATE KEY UPDATE col = col + VALUES(col)` + 删除明细实现真正 Exactly-Once（兼容迟到 `MANUAL_REVIEW` 单）；过期未付单标 `EXPIRED` 保留 10 天；日报保留 365 天（D-05）；回收卡死 `BALANCE_*` 单 | `test_exactly_once_financial_rollup_idempotent_and_accumulates_late_finalized`、`test_cleanup_marks_expired_then_prunes_after_ten_days`、`test_financial_daily_summary_is_deleted_after_retention_window` |
| **NEW-03** | P1 | Batch 2 | `FIXED` | [tron_scanner.py](file:///home/antigravity/alnawei/sssaas-trn2/tron_scanner.py) (`process_trx_transfer_atomic`) | 代理本金不足不再静默回滚，同事务落盘 `FAILED_INSUFFICIENT_DEPOSIT` + `ProcessedTx` 并双通知代理与超管；全局特价记录真实 `netts_cost_65k/131k` 且失败推送超管告警 | `test_direct_special_insufficient_deposit_global_real_cost_and_manual_review_audit` |
| **NEW-04** | P1 | Batch 4 | `FIXED` | [routers/user.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/user.py) (`process_clone_token`) | 克隆激活使用独立短事务 `SELECT ... FROM saas_orders WHERE id=... AND tg_user_id=... AND order_type='clone' AND status='PAID' FOR UPDATE`，置 `ACTIVATED` 后提交，杜绝多 Bot 重复激活 | `test_concurrent_paid_clone_order_activation_single_winner` |
| **NEW-05** | P1 | Batch 1 | `FIXED` | [tron_scanner.py](file:///home/antigravity/alnawei/sssaas-trn2/tron_scanner.py) (`fetch_tron_paginated`, `save_scan_checkpoint`, `scan_trx_address_once`, `scan_usdt_address_once`) | 仅在 DB 事务提交成功后才推进内存游标；分页中途遇到 429/5xx/超时立即中断，不重置 `fail_count=0` 且不推进正式游标 | `test_pagination_page2_429_does_not_reset_fail_count_or_advance_cursor` |
| **F-18** | P2 | Batch 6 | `FIXED` | [routers/user.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/user.py)、[routers/tenant.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/tenant.py)、[routers/admin.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/admin.py)、[models.py](file:///home/antigravity/alnawei/sssaas-trn2/models.py) | 保留中间件 `session` 兼容注入以防大面积破坏 Router，同时在长耗时外部 I/O（Netts 发货、在线校验 Bot Token、广播等）前主动 `await session.close()` 并切短事务，连接池配置明确 `pool_size`/`max_overflow`/`pool_timeout` | `test_fault_telegram_edit_text_error_after_phase1_still_delivers_energy`、`test_balance_energy_two_phase_lifecycle_and_zero_price_block` |
| **F-19** | P2 | Batch 6 | `FIXED` | [middlewares/throttle.py](file:///home/antigravity/alnawei/sssaas-trn2/middlewares/throttle.py)、[middlewares/auth.py](file:///home/antigravity/alnawei/sssaas-trn2/middlewares/auth.py)、[tron_scanner.py](file:///home/antigravity/alnawei/sssaas-trn2/tron_scanner.py) | Redis 故障分级治理：限流降级为有界本地内存字典（Fail-Open + 容量上限防 OOM）；`event.from_user` 显式判空；资金/选主锁与克隆订单核销以 MySQL 为准（不依赖 Redis） | `test_throttle_middleware_degrades_to_bounded_local_cache_on_redis_outage`、`test_throttle_middleware_ignores_missing_from_user` |
| **F-20** | P2 | Batch 6 | `FIXED` | [utils/validators.py](file:///home/antigravity/alnawei/sssaas-trn2/utils/validators.py) (`escape_html`, `safe_preview`)、[routers/user.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/user.py)、[routers/tenant.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/tenant.py)、[routers/admin.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/admin.py) | 用户昵称、截断欢迎语、自定义文本统一 `html.escape` 转义；所有向终端用户返回错误均脱敏，内部 Traceback 仅记录至服务端日志 | `test_escape_html_and_safe_preview_prevent_broken_tags` |
| **F-21** | P2 | Batch 6 | `FIXED` | [utils/validators.py](file:///home/antigravity/alnawei/sssaas-trn2/utils/validators.py) (`parse_money`)、[routers/tenant.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/tenant.py)、[routers/admin.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/admin.py) | 统一 `parse_money` 严拒 `NaN`/`sNaN`/`Infinity`/`1e100`/负值/零值/超 6 位小数；补齐全部 `if not message.text:` 判空；超管入口补齐 `StateFilter('*')` 与 `/cancel` | `test_parse_money_rejects_malicious_inputs`、`test_parse_money_accepts_valid_and_enforces_bounds`、`test_security_double_refund_replay_and_precision_bypass_blocked` |
| **F-22** | P2 | Batch 6 | `FIXED` | [bot_manager.py](file:///home/antigravity/alnawei/sssaas-trn2/bot_manager.py) (`validate_bot_token_online`, `mount_bot`, `unmount_bot`)、[routers/tenant.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/tenant.py) | Token 换绑前先在临时 `Bot` 上执行 `get_me()` 验证并在 `finally` 必关 `session`，拦截 `MASTER_BOT_TOKEN` 与重复 Token，验证通过后再改库无缝卸载重挂，杜绝坏 Token 断服与会话泄漏 | `test_validate_bot_token_rejects_master_and_bad_format`、`test_validate_bot_token_online_always_closes_session` |
| **F-23** | P2 | Batch 7 | `FIXED` | [utils/crypto.py](file:///home/antigravity/alnawei/sssaas-trn2/utils/crypto.py) (`SecretManager`, `SensitiveLogFilter`)、[scripts/rotate_secrets.py](file:///home/antigravity/alnawei/sssaas-trn2/scripts/rotate_secrets.py)、[main.py](file:///home/antigravity/alnawei/sssaas-trn2/main.py)、[migrations/M06_credential_encryption/](file:///home/antigravity/alnawei/sssaas-trn2/migrations/M06_credential_encryption/README.md) | 落地 `MultiFernet`（`enc:v1:`）与独立 `TOKEN_HASH_PEPPERS` HMAC-SHA256 `bot_token_hash`；密钥丢失启动 fail-fast；单租户解密失败隔离不拖垮他租户；全局日志 Filter 脱敏 Bot Token / API Key / DB 密码 | `test_secret_manager_encrypt_rotate_fernet_and_independent_pepper`、`test_secret_manager_fail_fast_when_required_without_keys`、`test_sensitive_log_filter_redacts_tokens_keys_and_passwords`、`test_per_tenant_token_decryption_failure_isolation` |
| **F-24** | P2 | Batch 3 | `FIXED` | [routers/admin.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/admin.py)、[main.py](file:///home/antigravity/alnawei/sssaas-trn2/main.py) (`mount_active_tenants`) | 风控操作回调携带显式 `tenant_id`；封禁即时设 `is_active=False` 并 `unmount_bot`；启动挂载严格过滤 `is_banned == False`；删租户增设二次确认并校验未结清余额/待审提现单阻断 | `test_security_f07_auth_middleware_blocks_banned_expired_and_resolves_encrypted_hash` |
| **F-25** | P2 | Batch 6 | `FIXED` | [routers/admin.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/admin.py) (`execute_tiered_broadcast`, `handle_energy_review_action`) | 广播与 C 端人工退款通知改按租户对应的 `bot_manager` 子机器人投递（代理端走母机器人），避免母机器人私信 C 端 403；广播增设全局并发互斥锁与 `TelegramRetryAfter` 退避 | Batch 6 审查与 `ruff check .` 零未定义符号（修复 `bot_manager` 局部导入） |
| **F-26** | P2 | Batch 6 | `FIXED` | [netts_api.py](file:///home/antigravity/alnawei/sssaas-trn2/netts_api.py) (`get_balance`)、[services/monitor_task.py](file:///home/antigravity/alnawei/sssaas-trn2/services/monitor_task.py) | `get_balance()` 在 HTTP 错误/超时/解析失败时返回 `None`（绝不返回 `0.0`）；监控任务区分未知状态与真实低余额，修复恢复分支死代码并对齐巡检周期日志 | `test_netts_get_balance_returns_none_on_http_error_or_timeout` |
| **F-27** | P2 | Batch 6 | `FIXED` | [tron_scanner.py](file:///home/antigravity/alnawei/sssaas-trn2/tron_scanner.py)、[netts_api.py](file:///home/antigravity/alnawei/sssaas-trn2/netts_api.py)、[migrations/M04_tron_node_cooldown/up.sql](file:///home/antigravity/alnawei/sssaas-trn2/migrations/M04_tron_node_cooldown/up.sql) | 复用共享 `aiohttp.ClientSession` 并于停机关闭；Tron 节点由永久熔断升级为 `cooldown_until` 冷却自动恢复（M-04）；非 200/429/5xx 立即 `break` 换节点不再空跑 5 页 | `test_node_cooldown_recovery_and_ssrf_skip` |
| **F-28** | P2 | Batch 6 | `FIXED` | [config.py](file:///home/antigravity/alnawei/sssaas-trn2/config.py)、[.env.example](file:///home/antigravity/alnawei/sssaas-trn2/.env.example) | 使用 `Path(__file__).resolve().parent / ".env"` 绝对定位；空字符串配置自动回退默认值；`URL.create()` 自动 URL 编码含特殊字符密码；`.env.example` 按清晰中文分组重构 | `test_config_empty_env_falls_back_to_default_and_encodes_password` |
| **F-29** | P2 | Batch 7 | `FIXED` | [requirements.txt](file:///home/antigravity/alnawei/sssaas-trn2/requirements.txt)、[requirements.lock](file:///home/antigravity/alnawei/sssaas-trn2/requirements.lock)、[requirements-dev.txt](file:///home/antigravity/alnawei/sssaas-trn2/requirements-dev.txt)、`git rm --cached *.pyc` | 收紧依赖安全版本上下限并生成确定性 `requirements.lock`；升级至零 CVE 版本（`pip-audit` 0 漏洞）；彻底从 Git 清除全部 9 个被追踪 `.pyc` | `pip-audit` + `pip-audit -r requirements.lock`（退出码 `0`）、`git ls-files '*.pyc'` = `0` |
| **F-30** | P2 | Batch 1 | `FIXED` | [services/instance_lock.py](file:///home/antigravity/alnawei/sssaas-trn2/services/instance_lock.py) (`MySQLNamedLock`, `LocalFileLock`)、[main.py](file:///home/antigravity/alnawei/sssaas-trn2/main.py)、[tron_scanner.py](file:///home/antigravity/alnawei/sssaas-trn2/tron_scanner.py)、[services/cleanup_task.py](file:///home/antigravity/alnawei/sssaas-trn2/services/cleanup_task.py) | 整应用单实例保护：启动轮询/APScheduler/扫块前抢占独占连接 `APP_LEADER_LOCK` + 15s 看门狗（失锁触发优雅停机自停），外加独立 `SCANNER_LEADER_LOCK` 与 `CLEANUP_LEADER_LOCK` 及可选同机 `LocalFileLock` | `test_multi_instance_leader_locks_and_watchdog_loss_detection` |
| **F-31** | P2 | Batch 7 | `PARTIALLY_FIXED / BLOCKED` | [netts_api.py](file:///home/antigravity/alnawei/sssaas-trn2/netts_api.py) (`build_idempotency_key`, `delegate_energy`, `query_order_status`) | 依据官方 Netts v2 文档已实现标准 64 位十六进制 HMAC-SHA256 `X-Idempotency-Key` 透传、返回 `upstream_order_id`/`tx_hash` 提取及 `/apiv2/order_check` 客户端函数；但因缺乏线上 Netts API Key 及白名单 IP，**5m 订单实盘 `order_check` 兼容性探针标记为 `BLOCKED`**，生产仍保留 `MANUAL_REVIEW` 人工核对防线 | `test_netts_idempotency_key_deterministic_64_hex`、`test_netts_delegate_energy_disconnect_is_uncertain_and_sends_idempotency_key`（实盘探针见第七章 `BLOCKED`） |
| **NEW-06** | P2 | Batch 5 | `FIXED` | [tron_scanner.py](file:///home/antigravity/alnawei/sssaas-trn2/tron_scanner.py) (`process_usdt_transfer_atomic`)、[routers/tenant.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/tenant.py) | 已停机且未封禁租户购买 `renew` 或有效期内购买 `special` 时，事务提交后自动热调用 `bot_manager.mount_bot`；老租户 `/activate` 补齐 `state.clear()` | `test_saas_renew_vs_special_independent_expiry_and_tx_hash` |
| **NEW-07** | P2 | Batch 6 | `FIXED` | [routers/tenant.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/tenant.py)、[routers/admin.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/admin.py) | 提现严格采用 `parse_money(..., max_decimals=6)` + `min_withdraw_amount >= 1`（兜底防 0 元工单）+ 提交时二次复验 `withdraw_address` 合法非空 | `test_parse_money_rejects_malicious_inputs`、`test_parse_money_accepts_valid_and_enforces_bounds` |
| **NEW-08** | P2 | Batch 6 | `FIXED` | [utils/validators.py](file:///home/antigravity/alnawei/sssaas-trn2/utils/validators.py) (`validate_rpc_url`, `validate_cs_link`)、[tron_scanner.py](file:///home/antigravity/alnawei/sssaas-trn2/tron_scanner.py)、[routers/admin.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/admin.py) | `rpc_url` 强校验 HTTPS/公网主机，拦截 loopback/私有网段/云 metadata SSRF；`VARCHAR(255)` 配置写入长度校验；客服链接校验合法 `@username`/`https://t.me/...` 格式 | `test_validate_rpc_url_blocks_ssrf`、`test_validate_rpc_url_allows_public_https`、`test_validate_cs_link_normalizes_and_rejects_invalid`、`test_node_cooldown_recovery_and_ssrf_skip` |
| **F-32** | P3 | Batch 7 | `FIXED` | [main.py](file:///home/antigravity/alnawei/sssaas-trn2/main.py)、[cron_jobs.py](file:///home/antigravity/alnawei/sssaas-trn2/cron_jobs.py)、[bot_manager.py](file:///home/antigravity/alnawei/sssaas-trn2/bot_manager.py)、[netts_api.py](file:///home/antigravity/alnawei/sssaas-trn2/netts_api.py)、[tron_scanner.py](file:///home/antigravity/alnawei/sssaas-trn2/tron_scanner.py) | 启动加密/DB 自检 fail-fast；合并共享单一 Redis 客户端；停机按序等待在途 `runtime_tasks`、停止轮询、关闭 `APScheduler`、关闭 `aiohttp.ClientSession` 与 `Redis`、最后释放 `APP_LEADER_LOCK` 与 `engine.dispose()` | `test_secret_manager_fail_fast_when_required_without_keys` + 代码审查 |
| **F-33** | P3 | Batch 7 | `FIXED` | [utils/time_utils.py](file:///home/antigravity/alnawei/sssaas-trn2/utils/time_utils.py) (`utc_now`, `shanghai_day_utc_bounds`)、[routers/admin.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/admin.py) 及全仓生产模块 | 全仓生产代码彻底替换弃用 `datetime.utcnow()` 为 `utc_now()`；超管大盘今日数据采用 `Asia/Shanghai` 自然日精准换算 UTC 区间查询，彻底消除 8 小时统计偏移 | `test_shanghai_calendar_day_utc_bounds` + pytest 零生产代码 `DeprecationWarning` |
| **F-34** | P3 | Batch 7 | `FIXED` | [utils/audit.py](file:///home/antigravity/alnawei/sssaas-trn2/utils/audit.py) (`record_balance_audit`)、[models.py](file:///home/antigravity/alnawei/sssaas-trn2/models.py) (`BalanceAuditLog`, `SaaSOrder.tx_hash`)、[migrations/M05_audit_log_and_tx_hash/up.sql](file:///home/antigravity/alnawei/sssaas-trn2/migrations/M05_audit_log_and_tx_hash/up.sql)、[routers/admin.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/admin.py) | 交付可执行完整 `balance_audit_logs` DDL（含唯一幂等键、余额前后快照与索引）；手工调账、提现驳回、人工审核退款全落审计表；微充/特价/SaaS 全链路回填 `tx_hash` | `test_direct_special_insufficient_deposit_global_real_cost_and_manual_review_audit`、`test_saas_renew_vs_special_independent_expiry_and_tx_hash`、`test_concurrent_withdraw_reject_refunds_strictly_once_with_single_audit_log` |
| **F-35** | P3 | Batch 7 | `FIXED` | [services/order_allocator.py](file:///home/antigravity/alnawei/sssaas-trn2/services/order_allocator.py)、[services/energy_service.py](file:///home/antigravity/alnawei/sssaas-trn2/services/energy_service.py)、[db_cleanup.py](file:///home/antigravity/alnawei/sssaas-trn2/db_cleanup.py)、[cron_jobs.py](file:///home/antigravity/alnawei/sssaas-trn2/cron_jobs.py) | 收敛尾数分配、锁、能量下单、清理与财务汇总为单一事实源模块；`db_cleanup.py` 改为直接委托 `services/cleanup_task.py`；每日低峰财务汇总并入 `APScheduler`（04:00） | 全量 98 项自动化测试回归通过 |
| **F-36** | P3 | Batch 7 | `FIXED` | [tron_scanner.py](file:///home/antigravity/alnawei/sssaas-trn2/tron_scanner.py)、[routers/admin.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/admin.py)、[routers/user.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/user.py) | 删除危险死代码 `handle_balance_purchase` 与 `send_tg_message`；依据 D-06 对未生效后台配置项（未激活地址附加费、全局默认欢迎语）明确标注`（暂未启用）` | `ruff check .` + 全量回归测试 |
| **F-37** | P3 | Batch 7 | `FIXED` | [models.py](file:///home/antigravity/alnawei/sssaas-trn2/models.py)、[schema.sql](file:///home/antigravity/alnawei/sssaas-trn2/schema.sql)、[routers/tenant.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/tenant.py) | 对齐 `EnergyOrder.status` 与 `Tenant.special_energy_duration` 非空属性，消除 ORM 与 `schema.sql` 漂移；租户更新特价设置后 `refresh` 杜绝 UI 展示陈旧值 | `test_security_schema_constraints_and_utf8mb4_bin_collation` + `schema.sql` 新装验证 |
| **F-38** | P3 | Batch 1 & 7 | `FIXED` | [tron_scanner.py](file:///home/antigravity/alnawei/sssaas-trn2/tron_scanner.py)、[netts_api.py](file:///home/antigravity/alnawei/sssaas-trn2/netts_api.py)、[pytest.ini](file:///home/antigravity/alnawei/sssaas-trn2/pytest.ini)、[ruff.toml](file:///home/antigravity/alnawei/sssaas-trn2/ruff.toml) | TRX 扫块补齐 `only_to=true`；消除全仓裸 `except:`（`ruff` `E722` 强制门禁归零）；补齐 `pytest.ini` 与 `ruff.toml`；日汇总由每 60s 空扫迁至每日 04:00 定时任务 | `ruff check .`（0 错误，含 `E722`）+ `pytest -v tests/` |

---

## 三、业务规则（`D-01` ~ `D-06`）落实与历史测试对齐说明

### 3.1 六项冻结业务规则核对表

| 规则编号 | 冻结决策要求 | 实际代码落实情况 | 冲突检查 |
| :---: | :--- | :--- | :--- |
| **D-01** | 全量链上入账统一 `only_confirmed=true`；特价页文案改为约 1 分钟确认到账 | [tron_scanner.py](file:///home/antigravity/alnawei/sssaas-trn2/tron_scanner.py) 对微充、SaaS、租户/全局特价全量启用 `only_confirmed=true`；[routers/user.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/user.py) 特价卡片已移除“3秒秒到”表述，统一说明约 1 分钟确认到账 | 无冲突 |
| **D-02** | 续费订单使用独立 `renew` 延长 `expire_time`；特价插件仅延长独立 `special_expire_time` | [routers/tenant.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/tenant.py) 续费入口改发 `order_type='renew'` 并移除误导性 TRX 文案；[tron_scanner.py](file:///home/antigravity/alnawei/sssaas-trn2/tron_scanner.py) 分别独立累加 `expire_time` 与 `special_expire_time` | 无冲突 |
| **D-03** | 历史 VIP `special_expire_time` 严禁盲目复制 `expire_time`，须逐租户全时间线对账人工核定 | [migrations/M03_special_expire_time/reconcile_vip.sql](file:///home/antigravity/alnawei/sssaas-trn2/migrations/M03_special_expire_time/reconcile_vip.sql) 导出 4 套完整清单（含全量历史 `special` 订单、全部 `pro` 卡密与无记录清单，不依赖 `MAX(created_at)`）；代码中 `special_expire_time IS NULL` 保留人工核定过渡兼容并按核定后精确控制 | 无冲突 |
| **D-04** | 有效付费期内（`expire_time > now`）租户豁免僵尸误杀；不自创未确认宽限期 | [cron_jobs.py](file:///home/antigravity/alnawei/sssaas-trn2/cron_jobs.py) 仅下线 `expire_time < now` 或 `is_banned == True` 的租户；已到期但未卸载/未封禁时的裂变引流提示仍沿用 [middlewares/auth.py](file:///home/antigravity/alnawei/sssaas-trn2/middlewares/auth.py) 原有规则 | 无冲突 |
| **D-05** | 过期未支付订单转 `EXPIRED` 留存 10 天后删除；`financial_daily_summaries` 留存 365 天 | [services/cleanup_task.py](file:///home/antigravity/alnawei/sssaas-trn2/services/cleanup_task.py) 明确定义 `EXPIRED_ORDER_RETENTION_DAYS = 10` 与 `FINANCIAL_SUMMARY_RETENTION_DAYS = 365` | 无冲突 |
| **D-06** | 后台未真正生效功能清晰标注暂未启用，严禁伪造已生效 | [routers/admin.py](file:///home/antigravity/alnawei/sssaas-trn2/routers/admin.py) 对未激活地址附加费与全局默认欢迎语入口明确标注`（暂未启用）` | 无冲突 |

### 3.2 原有集成测试变更透明说明（绝非放宽断言）

原有 [tests/integration/test_business_flows.py](file:///home/antigravity/alnawei/sssaas-trn2/tests/integration/test_business_flows.py) 的 13 项基线测试全部保留运行，仅对其中 **3 项直接测试旧版错误行为的用例**按冻结安全/业务规则同步更新了预期结果：
1. `test_special_processing_order_times_out_and_moves_to_manual_review`（原名 `test_special_processing_order_times_out_and_refunds_tenant`）：按 `F-05` 断言超时 `PROCESSING` 特价单转入 `MANUAL_REVIEW` 且**不自动退还代理本金**。
2. `test_cleanup_marks_expired_then_prunes_after_ten_days`：按 `D-05` 断言超过 10 分钟未付单先标 `EXPIRED`、满 10 天后再硬删除。
3. `test_financial_daily_summary_is_deleted_after_retention_window`：按 `D-05` 断言超过 365 天的财务日报被裁剪，40 天前的日报仍完整保留。

---

## 四、数据库迁移（`M-01` ~ `M-06`）与 MariaDB 正反向演练验收

### 4.1 迁移脚本交付总表

每项迁移均已在 [migrations/](file:///home/antigravity/alnawei/sssaas-trn2/migrations) 下按独立目录提供 `precheck.sql`、`up*.sql`、`down.sql` 与 `README.md`：

| 编号 | 目录与文件 | 核心变更内容 | 前置检查与关键保护 |
| :---: | :--- | :--- | :--- |
| **M-01** | [M01_special_address_unique](file:///home/antigravity/alnawei/sssaas-trn2/migrations/M01_special_address_unique/README.md) | 清洗空白/空串为 `NULL`；`tenants.special_energy_address` 改 `utf8mb4_bin` 并加 `UNIQUE KEY uq_tenants_special_energy_address` | `precheck.sql` 分别排查：空串/空白、精确二进制重复、忽略大小写重复、与 `master_receive_address`/`global_special_address` 冲突及非法长度；上线前须对照生产 `SHOW CREATE TABLE tenants` 核对列属性 |
| **M-02** | [M02_micro_deposit_scope](file:///home/antigravity/alnawei/sssaas-trn2/migrations/M02_micro_deposit_scope/README.md) | `micro_deposit_orders.user_id` 允许 `NULL`；新增 `order_scope VARCHAR(24) NOT NULL DEFAULT 'USER_BALANCE'` 并回刷历史 `user_id IS NULL` 为 `'TENANT_DEPOSIT'` | `precheck.sql` 强制检查生产真实 `SHOW CREATE TABLE micro_deposit_orders`（保留原有 `UNSIGNED`/注释/索引/外键属性，不盲套简化 DDL） |
| **M-03** | [M03_special_expire_time](file:///home/antigravity/alnawei/sssaas-trn2/migrations/M03_special_expire_time/README.md) | 新增 `tenants.special_expire_time DATETIME NULL`；核验 `financial_daily_summaries` 联合唯一键 `uq_financial_daily_summary_date_tenant` | 配套 [reconcile_vip.sql](file:///home/antigravity/alnawei/sssaas-trn2/migrations/M03_special_expire_time/reconcile_vip.sql) 导出全时间线历史订单与卡密，**严禁直接复制 `expire_time`** |
| **M-04** | [M04_tron_node_cooldown](file:///home/antigravity/alnawei/sssaas-trn2/migrations/M04_tron_node_cooldown/README.md) | 新增 `tron_api_nodes.cooldown_until` 及 `block_scan_pointers.(next_fingerprint, snapshot_max_ts, checkpoint_node_id)` | 纯增量运行态元数据；回滚仅删新增列，无财务数据损失 |
| **M-05** | [M05_audit_log_and_tx_hash](file:///home/antigravity/alnawei/sssaas-trn2/migrations/M05_audit_log_and_tx_hash/README.md) | 新增完整可执行 `balance_audit_logs` 建表语句（含 `UNIQUE KEY uq_balance_audit_idempotency_key` 与双查询索引）；新增 `saas_orders.tx_hash`；清洗两处可空默认漂移 | **警告**：代码回滚时建议保留 `balance_audit_logs` 与 `tx_hash`，避免销毁已落盘财务审计证据 |
| **M-06** | [M06_credential_encryption](file:///home/antigravity/alnawei/sssaas-trn2/migrations/M06_credential_encryption/README.md) | 两阶段灰度：`up_phase1_dual_read.sql`（扩容 `bot_token`/`api_key` 至 `VARCHAR(512)`，新增 `bot_token_hash` 与唯一索引）→ `scripts/rotate_secrets.py --mode backfill/verify` → `up_phase2_enforce.sql`（`bot_token_hash NOT NULL` 并移除旧明文 `UNIQUE KEY bot_token`） | **高危不可逆警告**：未完成 `DATA_ENCRYPTION_KEYS` 与 `TOKEN_HASH_PEPPERS` 离线双份备份及恢复演练前，**严禁执行离线加密回刷与 Phase 2**；双读期内可通过 `--mode decrypt-rollback` 完整回退 |

### 4.2 测试库全流程演练真实记录（MariaDB 10.11.14）

- **测试数据库引擎**：MariaDB `10.11.14-MariaDB-0ubuntu0.24.04.1`（`127.0.0.1:13306`），专用非 root 账号 `nlbot_test@127.0.0.1`，独立演练库 `nlbot_migration_test`（另有新装验证库 `nlbot_fresh_schema_test`）。
- **备份工具兼容性核实**：MariaDB 10.11 应使用 `mariadb-dump --single-transaction --routines --triggers`（**不带** MySQL 8 专有参数 `--set-gtid-purged=OFF`，否则 MariaDB 会报未知参数错误）。演练实测备份生成 17,690 字节非空有效 SQL 文件。
- **完整演练链路（全部退出码 `0`）**：
  1. 导入冻结基线 `git show main:schema.sql`，植入边界历史脏数据（`special_energy_address` 含 `''`、`'   '` 与合法 34 位 Base58 地址；VIP 历史 `saas_orders` 与 `activation_codes`；`tron_api_nodes`）。
  2. 执行 `mariadb-dump --single-transaction --routines --triggers` 完成基线逻辑备份。
  3. 顺序执行 `M-01` ~ `M-05` 全部 `precheck.sql` + `up.sql`（以及 `M-03/reconcile_vip.sql` 4 套对账输出核验）。
  4. 执行 `M-06/up_phase1_dual_read.sql` → `scripts/rotate_secrets.py --mode backfill` → `--mode verify`（`errors: []`）→ `M-06/up_phase2_enforce.sql` → `--mode rotate-fernet` → `--mode rotate-pepper` → `REQUIRE_ENCRYPTED_SECRETS=true` 严格模式 `--mode verify`（`errors: []`）。
  5. 执行完整逆向回滚：`scripts/rotate_secrets.py --mode decrypt-rollback` → 逆序执行 `M-06` → `M-05` → `M-04` → `M-03` → `M-02` → `M-01` 的 `down.sql`，确认完全无损还原至基线表结构。
  6. 再次正向执行 `M-01` → `M-06`（含 `backfill` / `verify` / `phase2`），核实全部 14 张表结构与数据完好。
  7. 独立新装演练：将最新版 [schema.sql](file:///home/antigravity/alnawei/sssaas-trn2/schema.sql) 导入全新空白库 `nlbot_fresh_schema_test`，退出码 `0`，14 张表全部创建且 `tenants.special_energy_address` 排序规则确认为 `utf8mb4_bin`。

---

## 五、五维自动化测试、静态分析与依赖安全审计结果

### 5.1 真实执行命令与汇总结果

> 所有测试均连接本地回环 MariaDB 10.11.14 测试库 `nlbot_audit_test`，且 [tests/integration/conftest.py](file:///home/antigravity/alnawei/sssaas-trn2/tests/integration/conftest.py) 强制执行 `validate_safe_test_database_url` 三重门禁（回环地址 + 库名含 `test` + 非 `root` 专用测试账号）。未修改任何断言以凑全绿。

| 检查项 | 真实执行命令 | 退出码 | 结果统计 |
| :--- | :--- | :---: | :--- |
| **全量自动化测试** | `TEST_DATABASE_URL='mysql+aiomysql://nlbot_test:***@127.0.0.1:13306/nlbot_audit_test?charset=utf8mb4' /tmp/sssaas_venv/bin/pytest -v tests/` | **`0`** | **`98 passed, 0 failed, 0 skipped`**（5.25s；仅旧版 `test_business_flows.py` 存在 21 条测试文件内 `datetime.utcnow()` 警告，生产代码 0 警告） |
| **静态代码检查** | `/tmp/sssaas_venv/bin/ruff check .`（配置 [ruff.toml](file:///home/antigravity/alnawei/sssaas-trn2/ruff.toml)：`F, E9, E722`） | **`0`** | **`All checks passed!`**（零未定义符号、零语法错误、零裸 `except:`） |
| **环境依赖漏洞扫描** | `/tmp/sssaas_venv/bin/pip-audit` | **`0`** | **`No known vulnerabilities found`** |
| **锁文件依赖漏洞扫描** | `/tmp/sssaas_venv/bin/pip-audit -r requirements.lock` | **`0`** | **`No known vulnerabilities found`** |
| **Git `.pyc` 残留检查** | `git ls-files '*.pyc' \| wc -l` | **`0`** | **`0`**（已清除全部 9 个历史误追踪 `.pyc`） |

### 5.2 五大测试类别覆盖明细（共 98 项）

| 测试类别 | 测试文件 | 用例数 | 核心验证场景 |
| :--- | :--- | :---: | :--- |
| **1. 单元测试（含安全与单测故障注入）** | [test_security_and_unit.py](file:///home/antigravity/alnawei/sssaas-trn2/tests/test_security_and_unit.py)、[test_accounting_utils.py](file:///home/antigravity/alnawei/sssaas-trn2/tests/test_accounting_utils.py)、[test_netts_api.py](file:///home/antigravity/alnawei/sssaas-trn2/tests/test_netts_api.py)、[test_tron_utils.py](file:///home/antigravity/alnawei/sssaas-trn2/tests/test_tron_utils.py) | **61** | 金额 `NaN`/`Infinity`/`1e100`/`0.0000001` 拦截、TRC20 `Transfer` vs `Approval`、TRX `contractRet` & 空列表、TronGrid Page-2 429 与 1200 笔同毫秒粉尘分页、节点冷却恢复与 SSRF 跳过、Netts 三态/`X-Idempotency-Key`/`get_balance` 返 `None`、Redis 断连有界降级、MultiFernet 与独立 Pepper 轮换、日志脱敏、`config.py` 空值回退与密码编码、HTML 转义、客服链接校验、SSRF URL 拦截、上海自然日 UTC 边界、在线验 Token 必关 session、安全测试库守卫 |
| **2. 数据库集成测试** | [test_db_flows_full.py](file:///home/antigravity/alnawei/sssaas-trn2/tests/integration/test_db_flows_full.py)、[test_business_flows.py](file:///home/antigravity/alnawei/sssaas-trn2/tests/integration/test_business_flows.py) | **21** | 两阶段余额购能与零价阻断、发货成功后 DB 提交失败转 `MANUAL_REVIEW` 不误退、代理本金不足落 `FAILED_INSUFFICIENT_DEPOSIT`、全局特价记录真实 `netts_cost`、`DIRECT_SPECIAL_*` 审核不加利润 & 退本金写 `BalanceAuditLog`、`renew` vs `special` 独立到期 + 停机自动挂载 + `tx_hash`、僵尸清理豁免有效付费租户、Exactly-Once 财务日报幂等与迟到 `MANUAL_REVIEW` 累加、M-01 Base58 大小写唯一索引、M-02 `user_id=None`、M-06 单租户解密失败隔离 |
| **3. 真实高并发测试** | [test_concurrency_and_faults.py](file:///home/antigravity/alnawei/sssaas-trn2/tests/integration/test_concurrency_and_faults.py)（前 8 项） | **8** | 5 协程同 `tx_hash` 并发核销仅入账 1 次；扫块入账与手工 SQL 调账并发零丢更新；5 并发能量分润 + 并发提现精确对账；5 并发核销同一激活码仅 1 胜出（**真实捕获并修复了 InnoDB Error 1213 死锁**）；5 并发激活同一 `PAID` 克隆单仅 1 胜出；5 并发驳回同一提现单仅退 1 次并写 1 条审计流水；多实例抢 `APP_LEADER_LOCK`/`SCANNER_LEADER_LOCK` + 看门狗失锁检测；12 并发跨 `USER_BALANCE`/`TENANT_DEPOSIT` 尾数下单零撞价 |
| **4. 故障注入测试** | [test_concurrency_and_faults.py](file:///home/antigravity/alnawei/sssaas-trn2/tests/integration/test_concurrency_and_faults.py)（后 2 项）及单元/集成交叉项 | **2+** | Phase-1 扣款提交后 Telegram `edit_text` 抛 429 异常仍完整执行 Netts 发货与分润结算；模拟进程崩溃重启后超时 `PROCESSING` 的 `BALANCE_*` 与 `DIRECT_SPECIAL_*` 全部安全转入 `MANUAL_REVIEW` 且不自动退款（另含单元/集成中 Page-2 429、DB commit 失败、Redis 断连、Netts 断连、单租户密文损坏故障注入） |
| **5. 安全回归测试** | [test_security_regression.py](file:///home/antigravity/alnawei/sssaas-trn2/tests/integration/test_security_regression.py) | **6** | IDOR 跨用户回调及服务层双重阻断；`AuthMiddleware` 阻断封禁租户访问母平台/子机器人、阻断过期子机器人、强加密模式下按 `bot_token_hash` 精准路由；特价地址劫持与超管平台地址反向冲突拦截；过期微充拒收与过期 `special_expire_time` 拦截并回退全局兜底；双次人工退款与双次提现驳回重放拦截；14 表及 `utf8mb4_bin` 约束核验 |

### 5.3 高并发测试真实发现并根治的线上隐患（额外收益）

在执行 5 协程并发核销同一激活码测试 `test_concurrent_activation_code_redemption_single_winner` 时，MariaDB InnoDB 暴露了 **Error 1213 (`Deadlock found when trying to get lock`)**：原 `redeem_activation_code_atomic` 先对尚不存在的 `Tenant.owner_tg_id` 执行 `SELECT ... FOR UPDATE` 产生了 `tenants` 表上的间隙锁（Gap Lock），随后再锁 `ActivationCode` 并插入新租户时触发循环等锁死锁。
- **已根治**（提交 `31750af`）：调整 [services/order_allocator.py](file:///home/antigravity/alnawei/sssaas-trn2/services/order_allocator.py) 锁顺序——先对既有唯一行 `ActivationCode` 加 `FOR UPDATE` 串行化竞争者，对 `Tenant` 改为普通查询 + 依靠唯一索引与 `IntegrityError` 兜底，彻底消除高并发死锁，重跑测试稳定通过。

---

## 六、外部阻塞项清单（`BLOCKED` — 生产上线前置必办）

以下事项依赖真实生产数据库/主机权限或真实上游 Netts API 凭证，本沙箱无法访问，严禁编造结果，统一诚实标记为 `BLOCKED`：

| 阻塞编号 | 关联问题/迁移 | 阻塞原因 | 生产运维解锁动作与通过条件 |
| :---: | :---: | :--- | :--- |
| **BLOCKED-01 (`P-01` ~ `P-09`)** | `M-01..M-05`、`Batch 1/3/4/5/6/7` | 沙箱无生产库、无生产宿主机访问权限 | 运维在生产库按顺序只读执行 [migrations/](file:///home/antigravity/alnawei/sssaas-trn2/migrations) 各目录的 `precheck.sql` 以及 [security_audit_final_plan.md](file:///home/antigravity/.gemini/jetski/brain/v1/default/jetski_remote_agents_3p_devbox/acbbb7c7-0dc8-42cf-b06f-5f76624b5fca/security_audit_final_plan.md) 第十章 `P-01..P-09`（含 `SHOW CREATE TABLE tenants` / `micro_deposit_orders` / `financial_daily_summaries`、`ps aux` 单实例核查、`.env` 权限 `0600` 与内网端口核查），确认零阻断冲突后签字放行 |
| **BLOCKED-02 (`D-03` 历史 VIP 核定)** | `M-03`（Batch 5） | 需基于真实生产历史订单与卡密清单人工核定 | 在生产库执行 [migrations/M03_special_expire_time/reconcile_vip.sql](file:///home/antigravity/alnawei/sssaas-trn2/migrations/M03_special_expire_time/reconcile_vip.sql) 导出 4 份只读报表，由业务逐户核定 `special_expire_time` 并签字后，按逐户 `UPDATE` 模板回填 |
| **BLOCKED-03 (`F-31` Netts 5m 查单实盘探针)** | `F-31`（Batch 7） | 沙箱无真实 Netts API Key 及服务器白名单 IP | 运维使用独立测试账号在白名单主机发起 1 笔最小额 5m 与 1h 订单，调用 `netts_api.query_order_status(upstream_order_id)` 验证 5m 订单响应结构；确认前维持现有 `MANUAL_REVIEW` 人工核对兜底（资金安全不受影响） |
| **BLOCKED-04 (`M-06` 生产密钥托管与恢复演练)** | `F-23` / `M-06`（Batch 7） | 需在生产安全体系中独立生成并双人离线托管密钥 | 按第七章 SOP 独立生成生产专用 `DATA_ENCRYPTION_KEYS` 与 `TOKEN_HASH_PEPPERS`，存放于 `/etc/nlbot/crypto_keys.env`（`chmod 0400`）并完成双份离线备份 + 预发库「仅凭 DB 备份 + 托管密钥恢复启动」演练后，方可执行 `scripts/rotate_secrets.py --mode backfill` 与 `up_phase2_enforce.sql` |

---

## 七、生产上线发布、密钥容灾与回滚操作手册

### 7.1 推荐生产发布顺序（分阶段受控上线）

1. **前置门禁与全量冷备**：
   - 完成 `BLOCKED-01`（`P-01..P-09` 只读核查）并处理完毕 `M-01` 潜在地址冲突与 `P-04` 多余扫块进程。
   - 核实生产数据库类型与版本（MariaDB 使用 `mariadb-dump --single-transaction --routines --triggers`，MySQL 8 使用 `mysqldump --single-transaction --routines --triggers --set-gtid-purged=OFF`），完成全量备份并校验非空可解析。
   - 核查 systemd/Supervisor 停机超时 `TimeoutStopSec >= 30s`（确保停机等待在途 15s 发货协程安全落盘），确保 `.env` 权限为 `0600`、服务以非 root 用户运行。
2. **执行结构迁移（`M-01` → `M-05` + `M-06 Phase 1`）**：
   - 逐项核对 `SHOW CREATE TABLE` 后按序执行 `M-01`、`M-02`、`M-03`（及业务签字的 D-03 `special_expire_time` 回填）、`M-04`、`M-05`、`M-06/up_phase1_dual_read.sql`。
   - 先保持 `REQUIRE_ENCRYPTED_SECRETS=false`（明文/密文双读兼容模式），确保发布全程可逆。
3. **部署新版应用代码并验证**：
   - 安装锁定依赖：`pip install -r requirements.lock`。
   - 重启服务并核实日志出现 `Acquired MySQL lock sssaas_trn2:app_leader`、`scanner_leader`、各活跃子机器人正常挂载且无解密/配置报错。
   - 抽检微充、C 端能量下单、特价直转（确认约 1 分钟确认到账文案与入账）、续费/特价独立到期、提现审核及审计流水落盘。
4. **M-06 加密回刷与强制密文切换（在完成 `BLOCKED-04` 后执行）**：
   - 配置独立密钥文件 `/etc/nlbot/crypto_keys.env`（`DATA_ENCRYPTION_KEYS` + `TOKEN_HASH_PEPPERS`），先离线备份两份。
   - 执行 `python scripts/rotate_secrets.py --mode backfill` → `python scripts/rotate_secrets.py --mode verify` 确认零错误。
   - 执行 `M-06/up_phase2_enforce.sql`，将 `REQUIRE_ENCRYPTED_SECRETS=true` 写入配置并重启，校验全部租户机器人正常拉起。

### 7.2 强制回滚守则与不可逆红线

- **Batch 1 回滚红线**：**严禁清空、截断或回滚 `processed_txs`**；不得将 `block_scan_pointers` 回退超过 10 分钟；切换后须人工比对停机窗口 1–3 分钟内链上入账与 `processed_txs` 差集补单。
- **Batch 2 回滚红线（致命门禁）**：在回退应用代码至旧版**之前**，必须执行 `SELECT id, order_type, status FROM energy_orders WHERE status IN ('PROCESSING', 'MANUAL_REVIEW');`，**先使用新版超管面板将全部 `DIRECT_SPECIAL_*` 订单清零至终态**，否则旧版面板对 `DIRECT_SPECIAL_*` 点“确认成功”会误加 `profit_balance`、点“退款”会因 `user_id IS NULL` 失败！
- **Batch 4 (`M-02`) 回滚注意**：若库中已产生 `user_id IS NULL` 的代理本金充值单，回滚时仅执行 `DROP COLUMN order_scope`，**严禁强行执行 `MODIFY COLUMN user_id BIGINT NOT NULL`**。
- **Batch 5 (`M-03`) 回滚注意**：执行 `M-03/down.sql` 删除 `special_expire_time` 前，务必先导出 `SELECT id, special_expire_time FROM tenants WHERE special_expire_time IS NOT NULL;` 归档，避免永久丢失升级后新增的特价独立有效期。
- **Batch 7 (`M-05` / `M-06`) 回滚注意**：`M-05` 的 `balance_audit_logs` 与 `saas_orders.tx_hash` 建议只回退代码、保留表与数据留证；`M-06` 需回滚至明文前必须先凭托管密钥执行 `python scripts/rotate_secrets.py --mode decrypt-rollback` 验证明文完整后再执行 `M-06/down.sql`。**一旦丢失 `DATA_ENCRYPTION_KEYS`，密文永久不可还原，仅能由租户在 `@BotFather` 重新签发 Token 并重绑。**
