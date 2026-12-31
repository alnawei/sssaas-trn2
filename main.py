import asyncio
import logging
import netts_api
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from sqlalchemy import select
from middlewares.auth import AuthMiddleware
# 👇 【修复重点3】：主机器人只导入 admin 和 tenant 的路由
from routers.admin import admin_router
from routers.tenant import tenant_router, tenant_activation_router  # 👈 这里加一下导入
from bot_manager import bot_manager
from cron_jobs import start_scheduler
from tasks import auto_update_netts_price  # 👈 导入我们刚才写好的守护协程
from routers.user import get_user_router  
from services.monitor_task import run_financial_monitor
from services.cleanup_task import run_cleanup_cron
from tron_scanner import run_scanner
# 导入您项目中的数据库会话工厂 (确保名称匹配 models.py)
from decimal import Decimal
from models import AsyncSessionLocal, Tenant, SystemConfig
from config import MASTER_BOT_TOKEN, SUPER_ADMIN_ID
from models import engine # 请导入你 models.py 里的 engine 变量

from aiogram.fsm.storage.redis import RedisStorage, DefaultKeyBuilder
from redis.asyncio import Redis
from middlewares.throttle import ThrottlingMiddleware
from config import REDIS_URL


logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')

from utils.crypto import (
    TokenDecryptionError,
    install_sensitive_log_filter,
    secret_manager,
)

install_sensitive_log_filter()


async def init_system_config():
    """💡 核心：系统全局配置自动化自检与超管双向同步引擎（数据库异常时 fail-fast 阻止带病启动）"""
    logging.info("⚙️ 正在执行系统全局配置自检与超管防线核对...")
    try:
        async with AsyncSessionLocal() as session:
            stmt = select(SystemConfig).where(SystemConfig.id == 1)
            config = (await session.execute(stmt)).scalar_one_or_none()

            dummy_address = "T111111111111111111111111111111111"
            local_super_admin_id = str(SUPER_ADMIN_ID).strip()

            if not config:
                logging.warning("⚠️ [自检引擎] 检测到全新部署环境，正在自动初始化全局配置...")
                config = SystemConfig(
                    id=1,
                    master_receive_address=dummy_address,
                    netts_alert_threshold=Decimal("50.00"),
                    tenant_alert_threshold=Decimal("15.00"),
                    super_admin_tg_id=local_super_admin_id,
                )
                session.add(config)
                logging.info(f"✅ [自检引擎] 全新环境初始化成功！已自动绑定超管专线: {local_super_admin_id}")
            else:
                current_db_id = getattr(config, 'super_admin_tg_id', None)
                if str(current_db_id) != local_super_admin_id:
                    logging.info(f"🔄 [自检引擎] 检测到本地超管配置变更 (DB:{current_db_id} -> Local:{local_super_admin_id})，正在自动同步至数据库...")
                    config.super_admin_tg_id = local_super_admin_id
                    logging.info(f"✅ [自检引擎] 超管专线已自动同步更新为: {local_super_admin_id}")
                else:
                    logging.info("✅ [自检引擎] 数据库与本地超管专线校验通过。")

            await session.commit()

    except Exception as e:
        logging.critical(f"❌ [自检引擎] 系统配置初始化或数据库连接失败，终止启动: {e}", exc_info=True)
        raise


async def mount_active_tenants(session_maker, manager, sm=None) -> dict:
    """
    从数据库加载存活且未封禁的子机器人并逐个解密挂载：
    - 单个租户 Token 解密失败 (TokenDecryptionError) 严格隔离跳过，绝不拖垮其他租户启动 (修复 F-23)
    """
    crypto = sm or secret_manager
    async with session_maker() as session:
        stmt = select(Tenant).where(Tenant.is_active == True, Tenant.is_banned == False)
        active_tenants = (await session.scalars(stmt)).all()

    mounted_ids: list[int] = []
    decrypt_failed_ids: list[int] = []
    mount_failed_ids: list[int] = []

    for t in active_tenants:
        try:
            plain_token = crypto.decrypt_secret(t.bot_token)
            if not plain_token:
                raise TokenDecryptionError("empty decrypted bot token")
        except TokenDecryptionError as dec_err:
            logging.critical(
                "🚨 [Crypto] 租户 #%s Bot Token 解密失败，已隔离跳过（不影响其他租户）: %s",
                t.id,
                dec_err,
            )
            decrypt_failed_ids.append(t.id)
            continue

        is_success = await manager.mount_bot(t.id, plain_token)
        if is_success:
            mounted_ids.append(t.id)
        else:
            mount_failed_ids.append(t.id)
        await asyncio.sleep(0.1)

    logging.info(
        "✅ 成功挂载 %d 个租户子机器人（解密隔离失败: %d，挂载失败: %d）！",
        len(mounted_ids),
        len(decrypt_failed_ids),
        len(mount_failed_ids),
    )
    return {
        "mounted_ids": mounted_ids,
        "decrypt_failed_ids": decrypt_failed_ids,
        "mount_failed_ids": mount_failed_ids,
    }


async def startup_all_active_bots():
    logging.info("🔄 正在从数据库加载存活的租户机器人矩阵...")
    return await mount_active_tenants(AsyncSessionLocal, bot_manager, secret_manager)


import os
import sys
from cron_jobs import shutdown_scheduler
from services.instance_lock import APP_LEADER_LOCK, LocalFileLock, MySQLNamedLock


async def main():
    logging.info("🚀=========================================🚀")
    logging.info("    Telegram 多租户能量 SaaS 平台正在启动...")
    logging.info("🚀=========================================🚀")

    # 启动前立即校验凭据加密配置（密钥非法或强加密模式缺密钥时 fail-fast）
    secret_manager.validate_on_startup()

    stop_event = asyncio.Event()
    file_lock: LocalFileLock | None = None
    app_lock: MySQLNamedLock | None = None
    master_bot: Bot | None = None
    master_dp: Dispatcher | None = None
    redis_client: Redis | None = None
    background_tasks: list[asyncio.Task] = []

    async def _on_app_lock_lost(reason: str) -> None:
        logging.critical("🚨 [Main] 应用级主实例锁已丢失 (%s)，立即停止轮询、定时任务与所有子机器人！", reason)
        stop_event.set()
        shutdown_scheduler()
        for t in background_tasks:
            if not t.done():
                t.cancel()
        for tid in list(bot_manager._running_bots.keys()):
            try:
                await bot_manager.unmount_bot(tid)
            except Exception as exc:
                logging.error("⚠️ [Main] 失锁卸载子机器人 #%s 失败: %s", tid, exc)
        if master_dp is not None:
            try:
                await master_dp.stop_polling()
            except Exception as exc:
                logging.warning("⚠️ [Main] 失锁停止母机器人轮询异常: %s", exc)

    # -1. 应用级单实例保护（阻止同机/跨机多实例同时启动轮询、Scheduler 与扫块）
    lock_file_path = os.getenv("APP_LOCK_FILE", "").strip()
    if lock_file_path:
        file_lock = LocalFileLock(lock_file_path)
        if not file_lock.acquire():
            logging.critical("🚫 [Main] 本地进程文件锁 %s 已被占用，禁止重复启动多实例！", lock_file_path)
            raise SystemExit(1)

    app_lock = MySQLNamedLock(
        engine,
        APP_LEADER_LOCK,
        heartbeat_interval=15.0,
        on_lock_lost=_on_app_lock_lost,
    )
    if not await app_lock.acquire(timeout=0):
        if file_lock is not None:
            file_lock.release()
        await engine.dispose()
        logging.critical("🚫 [Main] MySQL 应用级单实例锁 %s 已被其他实例持有，禁止多实例并发运行！", APP_LEADER_LOCK)
        raise SystemExit(1)

    try:
        # 0. 数据库配置自检与底层初始化 (必须第一步执行，失败则 fail-fast)
        await init_system_config()

        # 1. 初始化共享 Redis 连接（母机器人与所有子机器人复用同一连接池）
        from bot_manager import register_global_error_handler

        redis_client = Redis.from_url(REDIS_URL, decode_responses=True)
        bot_manager.bind_shared_redis(redis_client)

        # 2. 启动生命周期管理与存活子机器人
        start_scheduler()
        await startup_all_active_bots()
        price_task = asyncio.create_task(auto_update_netts_price(AsyncSessionLocal))
        background_tasks.append(price_task)

        # 3. 初始化母平台机器人
        master_bot = Bot(token=MASTER_BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
        master_storage = RedisStorage(redis_client, key_builder=DefaultKeyBuilder(with_bot_id=True))
        master_dp = Dispatcher(storage=master_storage)
        register_global_error_handler(master_dp)

        # 挂载第一道防线：Redis 漏斗防刷 (母平台也防 DDOS，Redis 故障自动降级为有界本地内存)
        throttle_mw = ThrottlingMiddleware(redis_client, rate_limit=1)
        master_dp.message.outer_middleware(throttle_mw)
        master_dp.callback_query.outer_middleware(throttle_mw)

        # 挂载第二道防线：鉴权与状态判定
        master_dp.message.outer_middleware(AuthMiddleware())
        master_dp.callback_query.outer_middleware(AuthMiddleware())

        master_dp.include_router(admin_router)
        master_dp.include_router(tenant_router)
        master_dp.include_router(tenant_activation_router)
        master_dp.include_router(get_user_router())

        logging.info("👑 母平台机器人主进程已就绪，开始接收消息...")

        monitor_task = asyncio.create_task(run_financial_monitor(AsyncSessionLocal, master_bot, netts_api))
        scanner_task = asyncio.create_task(run_scanner(master_bot, AsyncSessionLocal, engine=engine, stop_event=stop_event))
        cleanup_task = asyncio.create_task(run_cleanup_cron(AsyncSessionLocal, engine=engine, stop_event=stop_event))
        background_tasks.extend([monitor_task, scanner_task, cleanup_task])

        # 启动机器人轮询 (非阻塞地与 scanner_task 并发运行)
        await master_dp.start_polling(master_bot)
        if stop_event.is_set() and app_lock.lost_event.is_set():
            logging.critical("🛑 [Main] 因主实例锁丢失退出进程，等待进程管理器受控重启。")
            raise SystemExit(2)
    finally:
        logging.info("🧹 正在执行优雅退出...")
        stop_event.set()
        shutdown_scheduler()

        pending_tasks = []
        for t in background_tasks:
            if not t.done():
                t.cancel()
                pending_tasks.append(t)

        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)
            logging.info(f"✅ {len(pending_tasks)} 个后台挂起任务已彻底交接并终止。")

        try:
            await bot_manager.close()
        except Exception as exc:
            logging.warning("⚠️ 关闭子机器人调度器异常: %s", exc)

        if master_bot is not None:
            try:
                await master_bot.session.close()
            except Exception as exc:
                logging.warning("⚠️ 关闭母机器人会话异常: %s", exc)

        try:
            from services.runtime_tasks import runtime_tasks
            await runtime_tasks.drain(timeout=15.0)
        except Exception as rt_err:
            logging.warning("⚠️ 等待后台发货任务收尾异常: %s", rt_err)

        try:
            await netts_api.close_http_session()
        except Exception as http_err:
            logging.warning("⚠️ 关闭 Netts HTTP 会话异常: %s", http_err)

        try:
            from tron_scanner import close_scanner_http_session
            await close_scanner_http_session()
        except Exception as scan_http_err:
            logging.warning("⚠️ 关闭扫块 HTTP 会话异常: %s", scan_http_err)

        if redis_client is not None:
            try:
                await redis_client.aclose()
            except Exception as exc:
                logging.warning("⚠️ 关闭 Redis 连接异常: %s", exc)

        if app_lock is not None:
            await app_lock.release()
        if file_lock is not None:
            file_lock.release()

        try:
            await engine.dispose()
            logging.info("🔌 数据库异步连接池已安全释放。")
        except Exception as db_err:
            logging.error(f"⚠️ 释放数据库连接池时发生异常: {db_err}")

        logging.info("💤 系统已安全关停。")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logging.info("🛑 收到用户强制退出信号！")
    except SystemExit as exc:
        sys.exit(exc.code)
