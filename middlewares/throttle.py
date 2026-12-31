# middlewares/throttle.py
import logging
from typing import Any, Awaitable, Callable, Dict
from aiogram import BaseMiddleware
from aiogram.types import TelegramObject, Message, CallbackQuery
from redis.asyncio import Redis

class ThrottlingMiddleware(BaseMiddleware):
    """
    基于 Redis 的全局漏斗限流中间件 (1秒级冷却防刷屏)
    """
    def __init__(self, redis_client: Redis, rate_limit: int = 1):
        self.redis = redis_client
        self.rate_limit = rate_limit  # 限制请求间隔 (秒)

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any]
    ) -> Any:
        # 只拦截文字消息和按钮点击
        if not isinstance(event, (Message, CallbackQuery)):
            return await handler(event, data)

        user_id = event.from_user.id
        bot_id = data["bot"].id
        
        # 构建唯一限流 Key (隔离不同子机器人下的同一个用户)
        throttle_key = f"throttle:{bot_id}:{user_id}"

        # 🛡️ Redis 原子操作：如果 Key 不存在则设置并返回 True，否则返回 False
        is_allowed = await self.redis.set(throttle_key, 1, ex=self.rate_limit, nx=True)

        if not is_allowed:
            # 触发限流：直接物理级抛弃该请求，绝不放行进入 MySQL 业务层
            logging.warning(f"🛡️ [防刷拦截] 租户 #{bot_id} | 用户 {user_id} 点击太快，已被 Redis 节流！")
            if isinstance(event, CallbackQuery):
                await event.answer("⚠️ 操作太快，请休息 1 秒~", show_alert=False)
            return None  # 物理阻断向下传递

        # 放行正常请求
        return await handler(event, data)