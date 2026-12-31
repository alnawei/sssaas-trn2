# middlewares/throttle.py
import logging
import time
from typing import Any, Awaitable, Callable, Dict

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject
from redis.asyncio import Redis


class ThrottlingMiddleware(BaseMiddleware):
    """
    基于 Redis 的全局漏斗限流中间件 (1 秒级冷却防刷屏)
    - 支持 Redis 故障时自动 Fail-Open 降级为进程内有界 TTL 字典，避免单点缓存故障导致全站不可读 (修复 F-19)
    - 防御 from_user is None 的匿名/频道更新 (修复 F-20)
    """

    def __init__(self, redis_client: Redis, rate_limit: int = 1, max_local_keys: int = 10000):
        self.redis = redis_client
        self.rate_limit = max(1, int(rate_limit))
        self.max_local_keys = max(100, int(max_local_keys))
        self._local_buckets: dict[str, float] = {}
        self._last_redis_warn_ts: float = 0.0

    def _allow_local(self, throttle_key: str) -> bool:
        now = time.monotonic()
        if len(self._local_buckets) >= self.max_local_keys:
            # 清理已过期条目；若仍超限则按最老条目淘汰一半，保证内存严格有界
            expired = [k for k, exp in self._local_buckets.items() if exp <= now]
            for k in expired:
                self._local_buckets.pop(k, None)
            if len(self._local_buckets) >= self.max_local_keys:
                overflow = len(self._local_buckets) - (self.max_local_keys // 2)
                for k in list(self._local_buckets.keys())[:overflow]:
                    self._local_buckets.pop(k, None)

        expires_at = self._local_buckets.get(throttle_key)
        if expires_at is not None and expires_at > now:
            return False
        self._local_buckets[throttle_key] = now + self.rate_limit
        return True

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        if not isinstance(event, (Message, CallbackQuery)):
            return await handler(event, data)

        if not event.from_user:
            return await handler(event, data)

        user_id = event.from_user.id
        bot = data.get("bot")
        bot_id = getattr(bot, "id", 0)
        throttle_key = f"throttle:{bot_id}:{user_id}"

        try:
            is_allowed = await self.redis.set(throttle_key, 1, ex=self.rate_limit, nx=True)
        except Exception as exc:
            now = time.monotonic()
            if now - self._last_redis_warn_ts >= 30.0:
                self._last_redis_warn_ts = now
                logging.warning(
                    "⚠️ [Throttle] Redis 限流服务不可用，已自动降级为有界本地内存限流 (%s)",
                    type(exc).__name__,
                )
            is_allowed = self._allow_local(throttle_key)

        if not is_allowed:
            logging.warning("🛡️ [防刷拦截] 租户 #%s | 用户 %s 点击太快，已被节流！", bot_id, user_id)
            if isinstance(event, CallbackQuery):
                try:
                    await event.answer("⚠️ 操作太快，请休息 1 秒~", show_alert=False)
                except Exception:
                    pass
            return None

        return await handler(event, data)