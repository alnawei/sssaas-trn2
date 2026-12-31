# bot_manager.py

import asyncio
import logging
from typing import Optional

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.fsm.storage.redis import DefaultKeyBuilder, RedisStorage
from aiogram.types import ErrorEvent
from redis.asyncio import Redis
from redis.exceptions import RedisError

from config import REDIS_URL
from middlewares.auth import AuthMiddleware
from middlewares.throttle import ThrottlingMiddleware
from routers.user import get_user_router


def register_global_error_handler(dp: Dispatcher) -> None:
    """
    全局异常兜底处理器 (修复 F-19, F-20)：
    - Redis 异常（如 FSM 状态读写失败）执行 Fail-Closed 并返回友好中文重试提示
    - 其他未捕获异常仅内部记录日志，严禁向终端用户暴露数据库异常或内部堆栈
    """

    @dp.errors()
    async def _global_error_handler(event: ErrorEvent) -> bool:
        exc = event.exception
        update = event.update
        is_redis_err = isinstance(exc, RedisError) or "redis" in type(exc).__name__.lower()

        if is_redis_err:
            logging.error("⚠️ [GlobalError] Redis 状态存储不可用，触发 Fail-Closed 保护: %s", exc)
            user_msg = (
                "⚠️ <b>缓存服务短暂波动</b>\n"
                "当前交互步骤暂不可用，请 30 秒后重试。\n"
                "<i>注：您的资金余额与订单记录均安全保存在主数据库中，不受影响。</i>"
            )
        else:
            logging.error("❌ [GlobalError] 未捕获路由异常: %s", exc, exc_info=True)
            user_msg = "⚠️ 系统繁忙，当前操作未能完成，请稍后重试。"

        try:
            if update.callback_query:
                try:
                    await update.callback_query.answer(
                        "⚠️ 服务短暂波动，请稍后重试。" if is_redis_err else "⚠️ 系统繁忙，请稍后重试。",
                        show_alert=True,
                    )
                except Exception:
                    pass
                if update.callback_query.message:
                    await update.callback_query.message.answer(user_msg, parse_mode="HTML")
            elif update.message:
                await update.message.answer(user_msg, parse_mode="HTML")
        except Exception:
            pass
        return True


class SaaSBotManager:
    """SaaS 多租户机器人动态调度中心 (Redis 强隔离纯净版)"""

    def __init__(self, redis_client: Optional[Redis] = None):
        self._running_bots: dict[int, tuple[Bot, asyncio.Task, Dispatcher]] = {}
        self._owns_redis = redis_client is None
        self.redis_client = redis_client or Redis.from_url(REDIS_URL, decode_responses=True)
        self.storage = RedisStorage(self.redis_client, key_builder=DefaultKeyBuilder(with_bot_id=True))
        self.throttle_middleware = ThrottlingMiddleware(self.redis_client, rate_limit=1)

    def bind_shared_redis(self, redis_client: Redis) -> None:
        """绑定由主进程统一管理的共享 Redis 连接，避免双倍连接池与泄漏。"""
        self.redis_client = redis_client
        self._owns_redis = False
        self.storage = RedisStorage(self.redis_client, key_builder=DefaultKeyBuilder(with_bot_id=True))
        self.throttle_middleware = ThrottlingMiddleware(self.redis_client, rate_limit=1)

    async def validate_bot_token_online(self, bot_token: str, timeout: float = 10.0) -> tuple[bool, Optional[str], str]:
        """
        先用临时 Bot 实例校验 Token 有效性，无论成功失败均在 finally 关闭 aiohttp Session (修复 F-22)。
        返回: (is_valid, username, error_message)
        """
        temp_bot: Optional[Bot] = None
        try:
            temp_bot = Bot(token=bot_token, default=DefaultBotProperties(parse_mode="HTML"))
            bot_info = await asyncio.wait_for(temp_bot.get_me(), timeout=timeout)
            return True, getattr(bot_info, "username", None), "OK"
        except asyncio.TimeoutError:
            return False, None, "❌ 验证新 Token 超时，请检查网络后重试（原机器人未被中断）。"
        except Exception as exc:
            logging.warning("⚠️ [BotManager] 在线校验 Bot Token 失败: %s", type(exc).__name__)
            return False, None, "❌ Token 校验未通过：无效、已被吊销或被 Telegram 限制（原机器人仍正常运行）。"
        finally:
            if temp_bot is not None:
                try:
                    await temp_bot.session.close()
                except Exception:
                    pass

    async def _safe_polling(self, dp: Dispatcher, bot: Bot, tenant_id: int):
        """【防御堡垒】：沙盒化隔离轮询，防止单节点 401 崩溃引发全站雪崩"""
        try:
            await dp.start_polling(bot, handle_signals=False)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logging.error("🚨 [沙盒隔离] 租户 #%s 的机器人发生致命崩溃或被官方封禁: %s", tenant_id, type(e).__name__)
        finally:
            logging.info("🧹 租户 #%s 轮询任务已完全退出沙盒。", tenant_id)

    async def mount_bot(self, tenant_id: int, bot_token: str) -> bool:
        """动态挂载新机器人 (物理级内存隔离，异常时确保释放 Bot Session)"""
        if tenant_id in self._running_bots:
            return False

        new_bot: Optional[Bot] = None
        try:
            new_bot = Bot(token=bot_token, default=DefaultBotProperties(parse_mode="HTML"))
            bot_info = await asyncio.wait_for(new_bot.get_me(), timeout=10.0)

            new_dp = Dispatcher(storage=self.storage)
            register_global_error_handler(new_dp)

            new_dp.message.outer_middleware(self.throttle_middleware)
            new_dp.callback_query.outer_middleware(self.throttle_middleware)

            new_dp.message.outer_middleware(AuthMiddleware())
            new_dp.callback_query.outer_middleware(AuthMiddleware())

            new_dp.include_router(get_user_router())

            logging.info("🚀 动态挂载隔离实例: @%s (Tenant ID: %s)", bot_info.username, tenant_id)

            polling_task = asyncio.create_task(self._safe_polling(new_dp, new_bot, tenant_id))
            self._running_bots[tenant_id] = (new_bot, polling_task, new_dp)
            return True

        except Exception as e:
            logging.error("❌ 挂载租户 %s 机器人失败: %s", tenant_id, type(e).__name__)
            if new_bot is not None:
                try:
                    await new_bot.session.close()
                except Exception:
                    pass
            return False

    async def unmount_bot(self, tenant_id: int):
        """动态卸载机器人：等待轮询任务完全停止后再关闭 aiohttp Session，防并发竞态与资源泄漏 (修复 F-22)"""
        if tenant_id not in self._running_bots:
            return

        bot, polling_task, dp = self._running_bots.pop(tenant_id)
        try:
            try:
                await dp.stop_polling()
            except Exception:
                pass
            if polling_task and not polling_task.done():
                polling_task.cancel()
                try:
                    await asyncio.wait_for(asyncio.gather(polling_task, return_exceptions=True), timeout=5.0)
                except asyncio.TimeoutError:
                    logging.warning("⚠️ 卸载租户 %s 等待轮询任务退出超时。", tenant_id)
            await bot.session.close()
            logging.info("✅ 租户 %s 机器人已安全下线并释放沙盒内存。", tenant_id)
        except Exception as e:
            logging.error("⚠️ 卸载租户 %s 发生异常: %s", tenant_id, e)

    async def close(self) -> None:
        """优雅关闭所有运行中子机器人及自有 Redis 连接。"""
        for tenant_id in list(self._running_bots.keys()):
            await self.unmount_bot(tenant_id)
        if self._owns_redis and self.redis_client is not None:
            try:
                await self.redis_client.aclose()
            except Exception:
                pass


bot_manager = SaaSBotManager()