# middlewares/auth.py

from typing import Any, Awaitable, Callable, Dict

from aiogram import BaseMiddleware
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    TelegramObject,
)
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from config import MASTER_BOT_TOKEN, SAAS_BOT_URL
from models import AsyncSessionLocal, SystemConfig, Tenant, User
from utils.time_utils import utc_now


class AuthMiddleware(BaseMiddleware):
    """
    全局身份鉴权与风控隔离中间件（强类型隔离 + 母/子机器人边界 + 封禁阻断）
    """

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        if not isinstance(event, (Message, CallbackQuery)):
            return await handler(event, data)

        if event.from_user is None:
            return

        user_id = event.from_user.id
        bot_token = data["bot"].token

        role = "guest"
        current_tenant = None
        current_user = None

        async with AsyncSessionLocal() as session:
            # 🛡️ 防御 1：实时动态读取超管ID，并强制转换为去空格字符串
            sys_config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
            super_admin_id_str = (
                str(sys_config.super_admin_tg_id).strip()
                if sys_config and sys_config.super_admin_tg_id
                else None
            )
            user_id_str = str(user_id).strip()

            # ================= 1. 查明当前互动的机器人身份 =================
            is_master_bot = bot_token == MASTER_BOT_TOKEN

            if not is_master_bot:
                # ------ 场景 A：当前是【租户克隆机器人】 ------
                from utils.crypto import secret_manager

                token_hashes = secret_manager.all_token_hashes(bot_token)
                if secret_manager.require_encrypted:
                    tenant_bot_stmt = select(Tenant).where(Tenant.bot_token_hash.in_(token_hashes))
                else:
                    tenant_bot_stmt = select(Tenant).where(
                        (Tenant.bot_token_hash.in_(token_hashes)) | (Tenant.bot_token == bot_token)
                    )
                bot_tenant_owner = await session.scalar(tenant_bot_stmt)

                if not bot_tenant_owner:
                    if isinstance(event, Message):
                        await event.answer("⚠️ <b>服务已终止</b>\n该数字商铺已被注销，服务不可用。", parse_mode="HTML")
                    elif isinstance(event, CallbackQuery):
                        await event.answer("⚠️ 该数字商铺已被注销，服务不可用。", show_alert=True)
                    return

                # 🛡️ [核级封禁拦截] 优先检查封禁，同时拦截 Message 与 CallbackQuery
                if getattr(bot_tenant_owner, "is_banned", False):
                    if isinstance(event, Message):
                        await event.answer(
                            "⚠️ <b>服务暂停通知</b>\n\n抱歉，本机器人因违反平台风控规则已被强制关停。",
                            parse_mode="HTML",
                        )
                    elif isinstance(event, CallbackQuery):
                        await event.answer("⚠️ 本机器人因违反平台风控规则已被关停。", show_alert=True)
                    return

                # 🌟 [核级生命周期拦截 - 过期引流裂变]
                now = utc_now()
                if bot_tenant_owner.expire_time < now:
                    if isinstance(event, Message):
                        if event.text and event.text.strip() == "🚀 克隆我的机器人":
                            kb = InlineKeyboardMarkup(
                                inline_keyboard=[
                                    [InlineKeyboardButton(text="🤖 前往 SaaS 主平台开通", url=SAAS_BOT_URL)]
                                ]
                            )
                            promo_text = (
                                "✅ <b>独立专属数字分销商铺</b>\n"
                                "✅ <b>自定义高溢价，纯利 100% 归你</b>\n"
                                "✅ <b>对接全网极速低价能量池</b>"
                            )
                            await event.answer(promo_text, reply_markup=kb, parse_mode="HTML")
                        else:
                            kb = ReplyKeyboardMarkup(
                                keyboard=[[KeyboardButton(text="🚀 克隆我的机器人")]],
                                resize_keyboard=True,
                                is_persistent=True,
                            )
                            await event.answer(
                                "⚠️ <b>该机器人的服务期已到期</b>\n\n"
                                "👇 请使用下方菜单栏选择您需要的服务：",
                                reply_markup=kb,
                                parse_mode="HTML",
                            )
                    elif isinstance(event, CallbackQuery):
                        await event.answer("⚠️ 机器人服务已到期，请克隆属于您自己的机器人！", show_alert=True)
                    return

                current_tenant = bot_tenant_owner

                # 先查询当前租户下是否已有该散客，避免每次消息都重复建档
                user_stmt = select(User).where(
                    User.tenant_id == bot_tenant_owner.id,
                    User.tg_user_id == user_id,
                )
                current_user = await session.scalar(user_stmt)

                if not current_user:
                    try:
                        current_user = User(
                            tenant_id=bot_tenant_owner.id,
                            tg_user_id=user_id,
                            tg_first_name=event.from_user.first_name[:120] if event.from_user.first_name else "Unknown",
                            balance=0,
                            total_orders=0,
                            total_spent_trx=0,
                        )
                        session.add(current_user)
                        await session.commit()
                        await session.refresh(current_user)
                    except IntegrityError:
                        await session.rollback()
                        current_user = await session.scalar(user_stmt)

                if super_admin_id_str and user_id_str == super_admin_id_str:
                    role = "admin"
                elif user_id_str == str(bot_tenant_owner.owner_tg_id).strip():
                    role = "tenant"
                else:
                    role = "user"

            else:
                # ------ 场景 B：当前是【SaaS 母平台机器人】 ------
                if super_admin_id_str and user_id_str == super_admin_id_str:
                    role = "admin"
                else:
                    owner_stmt = select(Tenant).where(Tenant.owner_tg_id == user_id)
                    my_tenant = await session.scalar(owner_stmt)
                    if my_tenant:
                        # 🛡️ 修复 F-07：被封禁的租户在母平台也必须被阻断，禁止继续提现/改配置/绕过风控
                        if getattr(my_tenant, "is_banned", False):
                            if isinstance(event, Message):
                                await event.answer(
                                    "⚠️ <b>账号已封禁</b>\n\n您的代理账号因违反平台风控规则已被封禁，暂无法使用后台功能，请联系官方客服。",
                                    parse_mode="HTML",
                                )
                            elif isinstance(event, CallbackQuery):
                                await event.answer("⚠️ 您的代理账号已被封禁，无法操作。", show_alert=True)
                            return
                        role = "tenant"
                        current_tenant = my_tenant
                    else:
                        role = "guest"

            # ================= 1.5 更新租户活跃心跳 (节流 1 小时写一次，修复 F-14) =================
            if current_tenant is not None:
                now_ts = utc_now()
                last_seen = getattr(current_tenant, "last_active_time", None)
                if last_seen is None or (now_ts - last_seen).total_seconds() >= 3600:
                    try:
                        from sqlalchemy import update
                        await session.execute(
                            update(Tenant)
                            .where(Tenant.id == current_tenant.id)
                            .values(last_active_time=now_ts)
                        )
                        await session.commit()
                        current_tenant.last_active_time = now_ts
                    except Exception:
                        await session.rollback()

            # ================= 2. 注入上下文并放行 =================
            data["role"] = role
            data["is_master_bot"] = is_master_bot
            data["current_tenant"] = current_tenant
            data["current_user"] = current_user
            data["session"] = session

            return await handler(event, data)
