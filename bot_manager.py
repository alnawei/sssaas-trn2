# bot_manager.py

import asyncio
import logging
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties

# 引入 Redis 相关模块
from aiogram.fsm.storage.redis import RedisStorage, DefaultKeyBuilder
from redis.asyncio import Redis

from config import REDIS_URL
from middlewares.throttle import ThrottlingMiddleware
from middlewares.auth import AuthMiddleware
from routers.user import get_user_router

class SaaSBotManager:
    """SaaS 多租户机器人动态调度中心 (Redis 强隔离纯净版)"""
    
    def __init__(self):
        self._running_bots: dict[int, tuple[Bot, asyncio.Task, Dispatcher]] = {}
        
        # 1. 初始化全局 Redis 连接池
        self.redis_client = Redis.from_url(REDIS_URL, decode_responses=True)
        
        # 2. 🛡️ 核心配置：开启 with_bot_id=True，实现数百个子机器人 FSM 状态的绝对物理隔离！
        self.storage = RedisStorage(self.redis_client, key_builder=DefaultKeyBuilder(with_bot_id=True))
        
        # 3. 实例化限流阀门
        self.throttle_middleware = ThrottlingMiddleware(self.redis_client, rate_limit=1)

    async def _safe_polling(self, dp: Dispatcher, bot: Bot, tenant_id: int):
        """【防御堡垒】：沙盒化隔离轮询，防止单节点 401 崩溃引发全站雪崩"""
        try:
            await dp.start_polling(bot, handle_signals=False)
        except Exception as e:
            logging.error(f"🚨 [沙盒隔离] 租户 #{tenant_id} 的机器人发生致命崩溃或被官方封禁: {e}")
        finally:
            logging.info(f"🧹 租户 #{tenant_id} 轮询任务已完全退出沙盒。")

    async def mount_bot(self, tenant_id: int, bot_token: str) -> bool:
        """动态挂载新机器人 (物理级内存隔离)"""
        if tenant_id in self._running_bots:
            return False

        try:
            new_bot = Bot(token=bot_token, default=DefaultBotProperties(parse_mode='HTML'))
            bot_info = await new_bot.get_me()
            
            # 🛡️ 修复 1：使用 self.storage (Redis)，彻底替代脆弱的 MemoryStorage
            new_dp = Dispatcher(storage=self.storage)

            # 🛡️ 修复 2：先挂载 Redis 防刷中间件，拦截恶意流量
            new_dp.message.outer_middleware(self.throttle_middleware)
            new_dp.callback_query.outer_middleware(self.throttle_middleware)

            # 🛡️ 修复 3：再挂载鉴权中间件 (防刷通过后才查库，保护 MySQL)
            new_dp.message.outer_middleware(AuthMiddleware())
            new_dp.callback_query.outer_middleware(AuthMiddleware())
            
            # 挂载业务路由
            new_dp.include_router(get_user_router())

            logging.info(f"🚀 动态挂载隔离实例: @{bot_info.username} (Tenant ID: {tenant_id})")

            # 🛡️ 防御：将轮询放入沙盒拦截器中启动
            polling_task = asyncio.create_task(self._safe_polling(new_dp, new_bot, tenant_id))

            self._running_bots[tenant_id] = (new_bot, polling_task, new_dp)
            return True

        except Exception as e:
            logging.error(f"❌ 挂载租户 {tenant_id} 机器人失败: {e}")
            return False

    async def unmount_bot(self, tenant_id: int):
        """动态卸载机器人 (内存安全释放)"""
        if tenant_id not in self._running_bots:
            return

        # 安全解构提取该租户的独立资产
        bot, polling_task, dp = self._running_bots.pop(tenant_id)
        try:
            polling_task.cancel()
            await bot.session.close()
            logging.info(f"✅ 租户 {tenant_id} 机器人已安全下线并释放沙盒内存。")
        except Exception as e:
            logging.error(f"⚠️ 卸载租户 {tenant_id} 发生异常: {e}")

bot_manager = SaaSBotManager()