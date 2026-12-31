import asyncio
import logging
from datetime import timedelta
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select, delete

from models import Tenant, ActivationCode
from models import AsyncSessionLocal
from bot_manager import bot_manager

from utils.time_utils import utc_now


async def cleanup_zombie_tenants():
    """
    到期与封禁租户自动下线清理引擎（修复 F-14，遵循 D-04）：
    - 严禁因 last_active_time 误删仍在有效付费期内（expire_time > now）的正常租户；
    - 仅对已到期（expire_time < now）或已被封禁（is_banned = True）但仍标记 is_active = True 的租户执行子机器人卸载与停用；
    - 不擅自新增未确认的宽限期或物理删除策略，保持已到期租户原有处理边界。
    """
    logging.info("🧹 启动每日自动化扫描：过期/封禁租户机器人下线清理...")

    async with AsyncSessionLocal() as session:
        now = utc_now()
        stmt = select(Tenant).where(
            Tenant.is_active == True,
            (Tenant.expire_time < now) | (Tenant.is_banned == True),
        )
        target_tenants = (await session.scalars(stmt)).all()

        if not target_tenants:
            logging.info("✨ 今日扫描完毕，暂无需要下线的过期或封禁租户。")
            return

        for tenant in target_tenants:
            reason = "风控封禁" if getattr(tenant, "is_banned", False) else "主套餐已到期"
            logging.info(f"☠️ 下线租户 (ID: {tenant.id}), 原因: {reason}。正在执行卸载程序...")
            await bot_manager.unmount_bot(tenant.id)
            tenant.is_active = False
            await asyncio.sleep(0.5)

        await session.commit()
        logging.info(f"✅ 租户生命周期清理完成，共下线 {len(target_tenants)} 个过期/封禁租户。")

# ==================== 【新增】废弃卡密自动销毁任务 ====================
async def cleanup_expired_unused_codes():
    """清理生成超过 10 天但仍未被使用的废弃激活码"""
    logging.info("🗑️ 启动自动清理：超过 10 天未使用的废弃卡密...")
    
    async with AsyncSessionLocal() as session:
        threshold_time = utc_now() - timedelta(days=10)
        stmt = delete(ActivationCode).where(
            ActivationCode.is_used == False,
            ActivationCode.created_at < threshold_time
        )
        result = await session.execute(stmt)
        await session.commit()
        
        if result.rowcount > 0:
            logging.info(f"✅ 废弃卡密清理完成！共硬删除 {result.rowcount} 个过期未使用的激活码。")
        else:
            logging.info("✨ 暂无超过 10 天未使用的激活码。")


async def run_daily_financial_rollup_job():
    """每日低峰期执行 Exactly-Once 财务日报汇总与超期防重记录清理（修复 F-17、F-35）"""
    from services.cleanup_task import purge_processed_tx_history, rollup_and_prune_financial_details

    logging.info("📊 启动每日低峰财务日报汇总与历史归档清理任务...")
    try:
        async with AsyncSessionLocal() as session:
            now = utc_now()
            stats = await rollup_and_prune_financial_details(session, now=now)
            purged_txs = await purge_processed_tx_history(session, now=now)
        logging.info("✅ 每日财务日报汇总完成: %s | 清理历史 ProcessedTx=%d", stats, purged_txs)
    except Exception as exc:
        logging.error("❌ 每日财务日报汇总任务异常: %s", exc, exc_info=True)


_scheduler: AsyncIOScheduler | None = None


def start_scheduler():
    """启动全局定时任务引擎"""
    global _scheduler
    if _scheduler is not None and _scheduler.running:
        return _scheduler

    scheduler = AsyncIOScheduler(timezone="Asia/Shanghai")

    # 每天凌晨 03:00 执行到期/封禁租户下线清理
    scheduler.add_job(cleanup_zombie_tenants, trigger='cron', hour=3, minute=0, id='cleanup_zombie_tenants', replace_existing=True)

    # 每天凌晨 03:30 执行废弃激活码清理
    scheduler.add_job(cleanup_expired_unused_codes, trigger='cron', hour=3, minute=30, id='cleanup_expired_unused_codes', replace_existing=True)

    # 每天凌晨 04:00 执行财务日报汇总与历史防重记录清理
    scheduler.add_job(run_daily_financial_rollup_job, trigger='cron', hour=4, minute=0, id='daily_financial_rollup', replace_existing=True)

    scheduler.start()
    _scheduler = scheduler
    logging.info("⏰ APScheduler 定时任务引擎已启动。包含：[僵尸租户清理]、[废弃卡密销毁]、[每日财务日报汇总]")
    return scheduler


def shutdown_scheduler() -> None:
    """安全关闭 APScheduler，防止失锁或优雅退出后定时任务继续触发"""
    global _scheduler
    if _scheduler is not None:
        try:
            if _scheduler.running:
                _scheduler.shutdown(wait=False)
                logging.info("🛑 APScheduler 定时任务引擎已安全关闭。")
        except Exception as exc:
            logging.warning(f"⚠️ 关闭 APScheduler 发生异常: {exc}")
        finally:
            _scheduler = None
