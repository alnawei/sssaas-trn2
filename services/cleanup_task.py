import asyncio
import logging
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Optional

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.ext.asyncio import AsyncSession

from models import (
    EnergyOrder,
    FinancialDailySummary,
    MicroDepositOrder,
    ProcessedTx,
    SaaSOrder,
    WithdrawOrder,
)
from utils.time_utils import utc_now

PENDING_ORDER_VALID_MINUTES = 10
EXPIRED_ORDER_RETENTION_DAYS = 10
PROCESSED_TX_RETENTION_DAYS = 10
FINANCIAL_DETAIL_RETENTION_DAYS = 10
FINANCIAL_SUMMARY_RETENTION_DAYS = 365
SPECIAL_ORDER_TIMEOUT_SECONDS = 60
CLEANUP_INTERVAL_SECONDS = 60
ORDER_BATCH_SIZE = 500
ROLLUP_BATCH_SIZE = 200
PROCESSED_TX_BATCH_SIZE = 1000


def _to_decimal(value) -> Decimal:
    return Decimal(str(value or 0))


def _zero_bucket() -> dict:
    return {
        "deposit_success_count": 0,
        "deposit_trx": Decimal("0"),
        "energy_success_count": 0,
        "energy_refund_count": 0,
        "energy_failed_count": 0,
        "energy_user_paid_trx": Decimal("0"),
        "energy_refund_trx": Decimal("0"),
        "admin_cost_trx": Decimal("0"),
        "tenant_profit_trx": Decimal("0"),
        "withdraw_paid_count": 0,
        "withdraw_paid_trx": Decimal("0"),
        "withdraw_rejected_count": 0,
        "withdraw_rejected_trx": Decimal("0"),
        "saas_paid_count": 0,
        "saas_paid_usdt": Decimal("0"),
    }


async def _upsert_summary_deltas(session: AsyncSession, deltas: dict[tuple[date, int], dict]) -> tuple[int, set[date]]:
    """
    在当前事务内按确定排序 (summary_date, tenant_id) 执行原子累加 Upsert。
    依赖 UNIQUE KEY uq_financial_daily_summary_date_tenant (summary_date, tenant_id)，
    保证与明细行 DELETE 在同一事务提交/回滚，实现真正的 Exactly-Once 财务汇总（修复 F-17）。
    """
    touched_rows = 0
    touched_days: set[date] = set()
    now = utc_now()

    for (summary_date, tenant_id) in sorted(deltas.keys()):
        d = deltas[(summary_date, tenant_id)]
        insert_stmt = mysql_insert(FinancialDailySummary).values(
            summary_date=summary_date,
            tenant_id=int(tenant_id),
            deposit_success_count=int(d["deposit_success_count"]),
            deposit_trx=d["deposit_trx"],
            energy_success_count=int(d["energy_success_count"]),
            energy_refund_count=int(d["energy_refund_count"]),
            energy_failed_count=int(d["energy_failed_count"]),
            energy_user_paid_trx=d["energy_user_paid_trx"],
            energy_refund_trx=d["energy_refund_trx"],
            admin_cost_trx=d["admin_cost_trx"],
            tenant_profit_trx=d["tenant_profit_trx"],
            withdraw_paid_count=int(d["withdraw_paid_count"]),
            withdraw_paid_trx=d["withdraw_paid_trx"],
            withdraw_rejected_count=int(d["withdraw_rejected_count"]),
            withdraw_rejected_trx=d["withdraw_rejected_trx"],
            saas_paid_count=int(d["saas_paid_count"]),
            saas_paid_usdt=d["saas_paid_usdt"],
            created_at=now,
            updated_at=now,
        )
        upsert_stmt = insert_stmt.on_duplicate_key_update(
            deposit_success_count=FinancialDailySummary.deposit_success_count + insert_stmt.inserted.deposit_success_count,
            deposit_trx=FinancialDailySummary.deposit_trx + insert_stmt.inserted.deposit_trx,
            energy_success_count=FinancialDailySummary.energy_success_count + insert_stmt.inserted.energy_success_count,
            energy_refund_count=FinancialDailySummary.energy_refund_count + insert_stmt.inserted.energy_refund_count,
            energy_failed_count=FinancialDailySummary.energy_failed_count + insert_stmt.inserted.energy_failed_count,
            energy_user_paid_trx=FinancialDailySummary.energy_user_paid_trx + insert_stmt.inserted.energy_user_paid_trx,
            energy_refund_trx=FinancialDailySummary.energy_refund_trx + insert_stmt.inserted.energy_refund_trx,
            admin_cost_trx=FinancialDailySummary.admin_cost_trx + insert_stmt.inserted.admin_cost_trx,
            tenant_profit_trx=FinancialDailySummary.tenant_profit_trx + insert_stmt.inserted.tenant_profit_trx,
            withdraw_paid_count=FinancialDailySummary.withdraw_paid_count + insert_stmt.inserted.withdraw_paid_count,
            withdraw_paid_trx=FinancialDailySummary.withdraw_paid_trx + insert_stmt.inserted.withdraw_paid_trx,
            withdraw_rejected_count=FinancialDailySummary.withdraw_rejected_count + insert_stmt.inserted.withdraw_rejected_count,
            withdraw_rejected_trx=FinancialDailySummary.withdraw_rejected_trx + insert_stmt.inserted.withdraw_rejected_trx,
            saas_paid_count=FinancialDailySummary.saas_paid_count + insert_stmt.inserted.saas_paid_count,
            saas_paid_usdt=FinancialDailySummary.saas_paid_usdt + insert_stmt.inserted.saas_paid_usdt,
            updated_at=now,
        )
        await session.execute(upsert_stmt)
        touched_rows += 1
        touched_days.add(summary_date)

    return touched_rows, touched_days


async def _rollup_and_delete_batch(
    session: AsyncSession,
    *,
    model,
    where_clauses: list,
    accumulate_fn,
) -> tuple[int, int, set[date]]:
    """
    单事务 Exactly-Once 批处理：
    1. SELECT ... FOR UPDATE 锁定最多 ROLLUP_BATCH_SIZE 行终态历史明细；
    2. 按 (summary_date, tenant_id) 计算增量并执行原子累加 Upsert；
    3. 同一事务内 DELETE WHERE id IN (:locked_ids)；
    4. COMMIT —— 崩溃或异常必然整体回滚，绝不重复入账、绝不永久丢账！
    """
    rows = (
        await session.execute(
            select(model)
            .where(*where_clauses)
            .order_by(model.id.asc())
            .limit(ROLLUP_BATCH_SIZE)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    if not rows:
        return 0, 0, set()

    deltas: dict[tuple[date, int], dict] = defaultdict(_zero_bucket)
    locked_ids: list[int] = []
    for row in rows:
        locked_ids.append(row.id)
        accumulate_fn(deltas, row)

    touched_rows, touched_days = await _upsert_summary_deltas(session, deltas)
    del_res = await session.execute(delete(model).where(model.id.in_(locked_ids)))
    await session.commit()
    return int(del_res.rowcount or 0), touched_rows, touched_days


async def rollup_and_prune_financial_details(session: AsyncSession, now: Optional[datetime] = None) -> dict:
    """
    Exactly-Once 财务日报汇总与历史明细裁剪（修复 F-17，遵循 D-05）：
    - 仅裁剪 created_at < cutoff_day 00:00:00 的已终态订单（保留最近 10 天明细）
    - 同一事务内锁行 + 累加 Upsert + 删明细，兼容迟到终态单（如 15 天后裁决的 MANUAL_REVIEW）
    - 财务日报保留 365 天（D-05）
    """
    now = now or utc_now()
    cutoff_day = (now - timedelta(days=FINANCIAL_DETAIL_RETENTION_DAYS)).date()
    detail_cutoff = datetime.combine(cutoff_day, datetime.min.time())

    stats = {
        "summary_days": 0,
        "summary_rows": 0,
        "micro_deleted": 0,
        "energy_deleted": 0,
        "withdraw_deleted": 0,
        "saas_deleted": 0,
        "summary_deleted": 0,
    }
    all_touched_days: set[date] = set()

    # 1. 微充成功单
    def _acc_micro(deltas, row: MicroDepositOrder):
        key = (row.created_at.date(), int(row.tenant_id or 0))
        deltas[key]["deposit_success_count"] += 1
        deltas[key]["deposit_trx"] += _to_decimal(row.expected_amount)

    while True:
        deleted, touched, days = await _rollup_and_delete_batch(
            session,
            model=MicroDepositOrder,
            where_clauses=[
                MicroDepositOrder.status == "SUCCESS",
                MicroDepositOrder.created_at.is_not(None),
                MicroDepositOrder.created_at < detail_cutoff,
            ],
            accumulate_fn=_acc_micro,
        )
        if not deleted:
            break
        stats["micro_deleted"] += deleted
        stats["summary_rows"] += touched
        all_touched_days.update(days)
        await asyncio.sleep(0.02)

    # 2. 能量终态单（不裁剪仍在 PROCESSING / MANUAL_REVIEW 的在途单）
    def _acc_energy(deltas, row: EnergyOrder):
        key = (row.created_at.date(), int(row.tenant_id or 0))
        b = deltas[key]
        if row.status == "SUCCESS":
            b["energy_success_count"] += 1
            b["energy_user_paid_trx"] += _to_decimal(row.total_user_deducted)
            b["admin_cost_trx"] += _to_decimal(row.admin_base_cost)
            b["tenant_profit_trx"] += _to_decimal(row.tenant_markup)
        elif row.status == "FAILED_REFUNDED":
            b["energy_refund_count"] += 1
            b["energy_refund_trx"] += _to_decimal(row.total_user_deducted)
        else:
            b["energy_failed_count"] += 1

    while True:
        deleted, touched, days = await _rollup_and_delete_batch(
            session,
            model=EnergyOrder,
            where_clauses=[
                EnergyOrder.status.in_(["SUCCESS", "FAILED_REFUNDED", "FAILED_SILENT", "FAILED_INSUFFICIENT_DEPOSIT"]),
                EnergyOrder.created_at.is_not(None),
                EnergyOrder.created_at < detail_cutoff,
            ],
            accumulate_fn=_acc_energy,
        )
        if not deleted:
            break
        stats["energy_deleted"] += deleted
        stats["summary_rows"] += touched
        all_touched_days.update(days)
        await asyncio.sleep(0.02)

    # 3. 提现终态单
    def _acc_withdraw(deltas, row: WithdrawOrder):
        key = (row.created_at.date(), int(row.tenant_id or 0))
        b = deltas[key]
        if row.status == "PAID":
            b["withdraw_paid_count"] += 1
            b["withdraw_paid_trx"] += _to_decimal(row.amount)
        elif row.status == "REJECTED":
            b["withdraw_rejected_count"] += 1
            b["withdraw_rejected_trx"] += _to_decimal(row.amount)

    while True:
        deleted, touched, days = await _rollup_and_delete_batch(
            session,
            model=WithdrawOrder,
            where_clauses=[
                WithdrawOrder.status.in_(["PAID", "REJECTED"]),
                WithdrawOrder.created_at.is_not(None),
                WithdrawOrder.created_at < detail_cutoff,
            ],
            accumulate_fn=_acc_withdraw,
        )
        if not deleted:
            break
        stats["withdraw_deleted"] += deleted
        stats["summary_rows"] += touched
        all_touched_days.update(days)
        await asyncio.sleep(0.02)

    # 4. SaaS 终态已付订单（clone 必须 ACTIVATED，special / renew 支付即生效）
    def _acc_saas(deltas, row: SaaSOrder):
        key = (row.created_at.date(), 0)
        deltas[key]["saas_paid_count"] += 1
        deltas[key]["saas_paid_usdt"] += _to_decimal(row.price)

    while True:
        deleted, touched, days = await _rollup_and_delete_batch(
            session,
            model=SaaSOrder,
            where_clauses=[
                (
                    (SaaSOrder.status == "ACTIVATED")
                    | ((SaaSOrder.status == "PAID") & SaaSOrder.order_type.in_(["special", "renew"]))
                ),
                SaaSOrder.created_at.is_not(None),
                SaaSOrder.created_at < detail_cutoff,
            ],
            accumulate_fn=_acc_saas,
        )
        if not deleted:
            break
        stats["saas_deleted"] += deleted
        stats["summary_rows"] += touched
        all_touched_days.update(days)
        await asyncio.sleep(0.02)

    stats["summary_days"] = len(all_touched_days)

    # 5. 财务日报保留 365 天后裁剪 (D-05)
    summary_cutoff = now.date() - timedelta(days=FINANCIAL_SUMMARY_RETENTION_DAYS)
    while True:
        ids = (
            await session.execute(
                select(FinancialDailySummary.id)
                .where(FinancialDailySummary.summary_date < summary_cutoff)
                .limit(ORDER_BATCH_SIZE)
            )
        ).scalars().all()
        if not ids:
            break

        result = await session.execute(delete(FinancialDailySummary).where(FinancialDailySummary.id.in_(ids)))
        await session.commit()
        stats["summary_deleted"] += result.rowcount or 0
        await asyncio.sleep(0.02)

    return stats


async def expire_and_prune_stale_orders(session: AsyncSession, now: Optional[datetime] = None) -> dict:
    """
    两阶段超时未支付订单生命周期管理（遵循 D-05）：
    - Phase 1: 超过 10 分钟仍未支付的 PENDING 订单标记为 EXPIRED（不直接物理删除，留存审计/客服核对）
    - Phase 2: EXPIRED 订单保留 10 天后再分批物理清理
    """
    now = now or utc_now()
    stale_saas_threshold = now - timedelta(minutes=PENDING_ORDER_VALID_MINUTES)
    expired_prune_cutoff = now - timedelta(days=EXPIRED_ORDER_RETENTION_DAYS)

    stats = {
        "micro_expired": 0,
        "saas_expired": 0,
        "micro_deleted": 0,
        "saas_deleted": 0,
    }

    # Phase 1A: MicroDepositOrder PENDING -> EXPIRED
    while True:
        pending_ids = (
            await session.execute(
                select(MicroDepositOrder.id)
                .where(
                    MicroDepositOrder.status == "PENDING",
                    MicroDepositOrder.expired_at < now,
                )
                .limit(ORDER_BATCH_SIZE)
            )
        ).scalars().all()
        if not pending_ids:
            break
        res = await session.execute(
            update(MicroDepositOrder)
            .where(MicroDepositOrder.id.in_(pending_ids), MicroDepositOrder.status == "PENDING")
            .values(status="EXPIRED")
        )
        await session.commit()
        stats["micro_expired"] += res.rowcount or 0
        await asyncio.sleep(0.02)

    # Phase 1B: SaaSOrder PENDING -> EXPIRED
    while True:
        pending_ids = (
            await session.execute(
                select(SaaSOrder.id)
                .where(
                    SaaSOrder.status == "PENDING",
                    SaaSOrder.created_at < stale_saas_threshold,
                )
                .limit(ORDER_BATCH_SIZE)
            )
        ).scalars().all()
        if not pending_ids:
            break
        res = await session.execute(
            update(SaaSOrder)
            .where(SaaSOrder.id.in_(pending_ids), SaaSOrder.status == "PENDING")
            .values(status="EXPIRED")
        )
        await session.commit()
        stats["saas_expired"] += res.rowcount or 0
        await asyncio.sleep(0.02)

    # Phase 2A: 物理删除保留超过 10 天的 EXPIRED MicroDepositOrder
    while True:
        stale_ids = (
            await session.execute(
                select(MicroDepositOrder.id)
                .where(
                    MicroDepositOrder.status == "EXPIRED",
                    MicroDepositOrder.expired_at < expired_prune_cutoff,
                )
                .limit(ORDER_BATCH_SIZE)
            )
        ).scalars().all()
        if not stale_ids:
            break
        result = await session.execute(delete(MicroDepositOrder).where(MicroDepositOrder.id.in_(stale_ids)))
        await session.commit()
        stats["micro_deleted"] += result.rowcount or 0
        await asyncio.sleep(0.02)

    # Phase 2B: 物理删除保留超过 10 天的 EXPIRED SaaSOrder
    while True:
        stale_ids = (
            await session.execute(
                select(SaaSOrder.id)
                .where(
                    SaaSOrder.status == "EXPIRED",
                    SaaSOrder.created_at < expired_prune_cutoff,
                )
                .limit(ORDER_BATCH_SIZE)
            )
        ).scalars().all()
        if not stale_ids:
            break
        result = await session.execute(delete(SaaSOrder).where(SaaSOrder.id.in_(stale_ids)))
        await session.commit()
        stats["saas_deleted"] += result.rowcount or 0
        await asyncio.sleep(0.02)

    return stats


async def finalize_stale_special_orders(
    session: AsyncSession,
    now: Optional[datetime] = None,
    bot=None,
) -> int:
    """
    超时处理中订单（同时覆盖 DIRECT_SPECIAL* 与 BALANCE_*）统一转入 MANUAL_REVIEW，
    绝不在结果未知时自动退还代理本金或用户余额（修复 F-05、F-17、NEW-01）。
    """
    now = now or utc_now()
    timeout_threshold = now - timedelta(seconds=SPECIAL_ORDER_TIMEOUT_SECONDS)
    total_moved = 0
    moved_order_ids: list[int] = []

    while True:
        stale_orders = (
            await session.execute(
                select(EnergyOrder)
                .where(
                    EnergyOrder.status == "PROCESSING",
                    EnergyOrder.order_type.in_(
                        [
                            "DIRECT_SPECIAL",
                            "DIRECT_SPECIAL_65K",
                            "DIRECT_SPECIAL_131K",
                            "BALANCE_65K",
                            "BALANCE_131K",
                        ]
                    ),
                    EnergyOrder.created_at < timeout_threshold,
                )
                .limit(ORDER_BATCH_SIZE)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalars().all()
        if not stale_orders:
            break

        for order in stale_orders:
            order.status = "MANUAL_REVIEW"
            moved_order_ids.append(order.id)

        await session.commit()
        total_moved += len(stale_orders)
        await asyncio.sleep(0.02)

    if moved_order_ids:
        logging.warning(
            "⚠️ [Cleanup Cron] 共将 %d 笔超时 PROCESSING 订单转入 MANUAL_REVIEW 待人工核对: %s",
            total_moved,
            moved_order_ids[:20],
        )
        if bot is not None:
            try:
                from config import SUPER_ADMIN_ID
                await bot.send_message(
                    chat_id=SUPER_ADMIN_ID,
                    text=(
                        f"⚠️ <b>【发货超时巡检预警】</b>\n\n"
                        f"系统发现 <b>{total_moved}</b> 笔超过 {SPECIAL_ORDER_TIMEOUT_SECONDS} 秒仍处于 PROCESSING 的能量订单，"
                        f"已安全转入 <code>MANUAL_REVIEW</code> 待核对（未自动退款）。\n"
                        f"订单 ID 示例：<code>{', '.join(str(i) for i in moved_order_ids[:10])}</code>"
                    ),
                    parse_mode="HTML",
                )
            except Exception:
                pass

    return total_moved


reconcile_stale_processing_orders = finalize_stale_special_orders


async def purge_processed_tx_history(session: AsyncSession, now: Optional[datetime] = None) -> int:
    now = now or utc_now()
    threshold_time = now - timedelta(days=PROCESSED_TX_RETENTION_DAYS)
    deleted_count = 0

    while True:
        stale_hashes = (
            await session.execute(
                select(ProcessedTx.tx_hash)
                .where(ProcessedTx.created_at < threshold_time)
                .limit(PROCESSED_TX_BATCH_SIZE)
            )
        ).scalars().all()
        if not stale_hashes:
            break

        result = await session.execute(delete(ProcessedTx).where(ProcessedTx.tx_hash.in_(stale_hashes)))
        await session.commit()
        deleted_count += result.rowcount or 0
        await asyncio.sleep(0.02)

    return deleted_count


async def run_cleanup_cron(
    session_maker,
    *,
    engine=None,
    acquire_lock: bool = True,
    stop_event: Optional[asyncio.Event] = None,
    bot=None,
):
    """
    自动清理失效待支付单、过期防重放哈希、超时处理中订单（带单实例分布式锁保护）
    """
    from models import engine as default_engine
    from services.instance_lock import CLEANUP_LEADER_LOCK, MySQLNamedLock

    logging.info("🧹 [Cleanup Cron] 自动清理任务已后台启动...")
    lock_engine = engine or default_engine
    cleanup_lock: Optional[MySQLNamedLock] = None

    try:
        while stop_event is None or not stop_event.is_set():
            if acquire_lock:
                if cleanup_lock is None or not cleanup_lock.is_held:
                    if cleanup_lock is not None:
                        await cleanup_lock.release()
                    cleanup_lock = MySQLNamedLock(lock_engine, CLEANUP_LEADER_LOCK, heartbeat_interval=15.0)
                    got_lock = await cleanup_lock.acquire(timeout=0)
                    if not got_lock:
                        logging.warning("⚠️ [Cleanup Cron] 已有其他实例持有清理锁，本实例待命重试...")
                        await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)
                        continue

            try:
                async with session_maker() as session:
                    now = utc_now()
                    order_stats = await expire_and_prune_stale_orders(session, now=now)
                    timeout_moved = await finalize_stale_special_orders(session, now=now, bot=bot)
                    processed_deleted = await purge_processed_tx_history(session, now=now)
                    financial_stats = await rollup_and_prune_financial_details(session, now=now)

                if any(order_stats.values()) or timeout_moved or processed_deleted or any(financial_stats.values()):
                    logging.info(
                        "🧹 [Cleanup Cron] 本轮完成："
                        f"微充过期 {order_stats['micro_expired']} / 删 {order_stats['micro_deleted']}，"
                        f"SaaS 过期 {order_stats['saas_expired']} / 删 {order_stats['saas_deleted']}，"
                        f"超时转人工核对 {timeout_moved} 条，"
                        f"processed_txs 删 {processed_deleted} 条，"
                        f"汇总天数 {financial_stats['summary_days']} 天，"
                        f"明细删 {financial_stats['micro_deleted'] + financial_stats['energy_deleted'] + financial_stats['withdraw_deleted'] + financial_stats['saas_deleted']} 条，"
                        f"旧汇总删 {financial_stats['summary_deleted']} 条。"
                    )

            except asyncio.CancelledError:
                raise
            except Exception as e:
                logging.error(f"❌ [Cleanup Cron] 清理任务发生异常: {str(e)}", exc_info=True)

            await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)
    finally:
        if cleanup_lock is not None:
            await cleanup_lock.release()
