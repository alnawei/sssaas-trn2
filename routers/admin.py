import asyncio
import json
import logging
import secrets
import string
from decimal import Decimal
from aiogram import Router, F
from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update, func
from filters.role import RoleFilter
from keyboards.reply import build_admin_keyboard
from models import WithdrawOrder, Tenant, User, EnergyOrder, MicroDepositOrder, SystemConfig, ActivationCode, TronApiNode
from utils.validators import (
    escape_html,
    format_amount,
    parse_money,
    safe_html_preview,
    validate_customer_service_link,
    validate_rpc_url,
)


MONEY_2 = Decimal("0.01")
_broadcast_lock = asyncio.Lock()


def parse_money_2(raw: str) -> Decimal:
    return parse_money(
        raw,
        allow_zero=True,
        max_decimals=2,
        max_value=Decimal("10000000"),
        quantize_exp=MONEY_2,
    )


def json_money(value: Decimal) -> str:
    return format(value, "f")


# =====================================================================
# ==================== 1. 路由与 FSM 状态定义区 ====================
# =====================================================================
admin_router = Router(name="admin_router")
admin_router.message.filter(RoleFilter(["admin"]))
admin_router.callback_query.filter(RoleFilter(["admin"]))


class AdminConfigFSM(StatesGroup):
    waiting_for_broadcast_content = State()
    wait_activation_days = State()
    wait_special_fee_65k = State()
    wait_special_fee_131k = State()
    # --- 基础定价参数 ---
    wait_markup_65k = State()
    wait_markup_131k = State()
    wait_special_fee = State()
    wait_unactivated_fee = State()
    wait_special_address = State()

    # --- 豪华版：克隆机器人套餐 ---
    wait_clone_pkg_days = State()
    wait_clone_pkg_price = State()
    wait_clone_pkg_edit_price = State()

    # --- 豪华版：特价功能授权套餐 ---
    wait_spec_pkg_days = State()
    wait_spec_pkg_price = State()
    wait_spec_pkg_edit_price = State()

    # --- 全局设置与财务 ---
    wait_master_wallet = State()
    wait_min_withdraw = State()
    wait_customer_service = State()
    wait_cs_del = State()
    wait_api_nodes = State()
    wait_welcome_message = State()
    wait_zombie_days = State()

    # --- 🚫 封禁与手工调账状态 ---
    wait_ban_tenant_id = State()
    wait_adjust_tg_id = State()
    wait_adjust_type = State()
    wait_adjust_amount = State()


class AdminAlertSetupFSM(StatesGroup):
    waiting_for_admin_limit = State()
    waiting_for_tenant_limit = State()


# =====================================================================
# ==================== 2. 主菜单响应区 (StateFilter('*') 防卡死，修复 F-20) ===
# =====================================================================
@admin_router.message(StateFilter("*"), Command("cancel"))
async def admin_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("✅ 已取消当前操作。", reply_markup=build_admin_keyboard())


@admin_router.message(StateFilter("*"), Command("start"))
async def admin_start(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("👑 欢迎来到 SaaS 超级控制台，请操作下方菜单：", reply_markup=build_admin_keyboard())


@admin_router.message(StateFilter("*"), F.text == "📊 平台核心数据总览 (大盘看板)")
async def admin_menu_overview(message: Message, session: AsyncSession, state: FSMContext):
    from utils.time_utils import shanghai_day_utc_bounds, shanghai_now

    await state.clear()
    day_start_utc, day_end_utc = shanghai_day_utc_bounds()
    now_shanghai = shanghai_now()

    active_tenants = await session.scalar(select(func.count(Tenant.id)).where(Tenant.is_active == True)) or 0
    total_users = await session.scalar(select(func.count(User.id))) or 0
    today_orders_count = await session.scalar(
        select(func.count(EnergyOrder.id)).where(
            EnergyOrder.created_at >= day_start_utc,
            EnergyOrder.created_at < day_end_utc,
            EnergyOrder.status == 'SUCCESS',
        )
    ) or 0
    today_deposit_trx = await session.scalar(
        select(func.sum(MicroDepositOrder.expected_amount)).where(
            MicroDepositOrder.created_at >= day_start_utc,
            MicroDepositOrder.created_at < day_end_utc,
            MicroDepositOrder.status == 'SUCCESS',
        )
    ) or Decimal('0.00')
    today_total_tx_count = await session.scalar(
        select(func.count(EnergyOrder.id)).where(
            EnergyOrder.created_at >= day_start_utc,
            EnergyOrder.created_at < day_end_utc,
        )
    ) or 0

    text = (
        "📊 <b>SaaS 平台核心数据总览</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"📅 <b>今日总交易单量</b>：{today_total_tx_count} 单\n"
        f"⚡️ <b>今日成功派发笔数</b>：{today_orders_count} 笔\n"
        f"💰 <b>今日总充值金额</b>：{format_amount(today_deposit_trx)} TRX\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"👥 <b>当前存活租户数</b>：{active_tenants} 位代理\n"
        f"👤 <b>当前散客总数</b>：{total_users} 人\n\n"
        f"<i>🕒 统计口径: 北京时间自然日 ({now_shanghai.strftime('%Y-%m-%d %H:%M:%S CST')})</i>"
    )
    await message.answer(text, parse_mode="HTML")


@admin_router.message(StateFilter("*"), F.text == "💰 定价管理")
async def admin_menu_pricing(message: Message, session: AsyncSession, state: FSMContext):
    await state.clear()
    config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))

    netts_65k = Decimal(str(getattr(config, 'netts_cost_65k', 0.0) or 0.0))
    draw_65k = Decimal(str(config.base_cost_65k or 0.0))
    agent_65k = netts_65k + draw_65k

    netts_131k = Decimal(str(getattr(config, 'netts_cost_131k', 0.0) or 0.0))
    draw_131k = Decimal(str(config.base_cost_131k or 0.0))
    agent_131k = netts_131k + draw_131k

    cost_special_65k = format_amount(getattr(config, 'special_base_cost_65k', 0))
    cost_special_131k = format_amount(getattr(config, 'special_base_cost_131k', 0))
    unactivated_fee = format_amount(getattr(config, 'unactivated_fee_trx', 2.0))

    text = (
        "💰 <b>系统定价与财务链路管理</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "🔋 <b>65K 能量财务链路：</b>\n"
        f"├─ 进货成本: <code>{netts_65k:.2f}</code> TRX (自动更新)\n"
        f"├─ 平台抽水: <code>{draw_65k:.2f}</code> TRX (超管设置)\n"
        f"└─ <b>代理拿货价: <code>{agent_65k:.2f}</code> TRX</b>\n\n"
        "🔋 <b>131K 能量财务链路：</b>\n"
        f"├─ 进货成本: <code>{netts_131k:.2f}</code> TRX (自动更新)\n"
        f"├─ 平台抽水: <code>{draw_131k:.2f}</code> TRX (超管设置)\n"
        f"└─ <b>代理拿货价: <code>{agent_131k:.2f}</code> TRX</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "🤖 克隆套餐：<b>已配置 (点击下方按钮管理)</b>\n"
        "💎 特权开通：<b>已配置 (点击下方按钮管理)</b>\n"
        f"🔥 65K 全局特价售价：<b>{cost_special_65k} TRX</b>\n"
        f"🔥 131K 全局特价售价：<b>{cost_special_131k} TRX</b>\n"
        f"⚠️ 未激活附加费（暂未启用）：<b>{unactivated_fee} TRX</b>\n"
        f"💡 全局授权开关：<b>{'✅ 开放授权' if getattr(config, 'is_special_energy_global_enabled', True) else '❌ 隐藏'}</b>\n\n"
        "👇 请选择您要配置的参数项目："
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🤖 设置克隆机器人费用(多套餐)", callback_data="admin_set_packages")],
        [InlineKeyboardButton(text="💎 设置特价功能授权(多套餐)", callback_data="admin_manage_spec_packages")],
        [
            InlineKeyboardButton(text="⚡ 设 65K 平台抽水", callback_data="admin_set_markup_65k"),
            InlineKeyboardButton(text="⚡ 设 131K 平台抽水", callback_data="admin_set_markup_131k")
        ],
        [
            InlineKeyboardButton(text="🔥 设 65K 特价售价", callback_data="admin_set_special_fee_65k"),
            InlineKeyboardButton(text="🔥 设 131K 特价售价", callback_data="admin_set_special_fee_131k")
        ],
        [InlineKeyboardButton(text="🪙 未激活附加费（暂未启用）", callback_data="admin_set_unactivated_fee")],
        [InlineKeyboardButton(text="👁 全局特价地址设置", callback_data="admin_set_special_address")],
        [InlineKeyboardButton(text="🔄 一键同步 Netts 上游底价", callback_data="admin_sync_netts_price")],
        [InlineKeyboardButton(text="🔄 切换特权全局开关", callback_data="admin_toggle_special_global")]
    ])

    if isinstance(message, CallbackQuery):
        await message.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    else:
        await message.answer(text, reply_markup=kb, parse_mode="HTML")


@admin_router.message(StateFilter("*"), F.text == "⚙️ 全局设置")
async def admin_menu_settings(message: Message, session: AsyncSession, state: FSMContext):
    from utils.crypto import TokenDecryptionError, secret_manager

    await state.clear()
    config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))

    welcome_preview = safe_html_preview(getattr(config, "global_welcome_template", None), max_len=24)
    cs_link = escape_html(config.customer_service_link) if config.customer_service_link else "未设置"

    nodes_stmt = select(TronApiNode).where(TronApiNode.is_active == True).order_by(TronApiNode.id)
    active_nodes = (await session.execute(nodes_stmt)).scalars().all()

    api_count = len(active_nodes)
    first_key_masked = "暂无节点"
    if api_count > 0:
        try:
            fk = secret_manager.decrypt_secret(active_nodes[0].api_key)
            first_key_masked = secret_manager.mask_secret(fk)
        except TokenDecryptionError:
            first_key_masked = "<解密失败>"

    text = (
        "⚙️ <b>系统全局设置中心</b>\n\n"
        f"🏦 主收款地址：<code>{escape_html(config.master_receive_address)}</code>\n"
        f"💁 客服显示状态：<b>{'✅ 开启' if config.show_customer_service else '❌ 隐藏'}</b>\n"
        f"🔗 当前客服链接：<code>{cs_link}</code>\n"
        f"👋 当前欢迎语（暂未启用）：<i>{welcome_preview}</i>\n"
        f"🌐 节点池概况：已挂载 <b>{api_count}</b> 个节点 (首节点: {escape_html(first_key_masked)})\n\n"
        "👇 请选择配置项："
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💁 客服配置", callback_data="admin_set_customer_service")],
        [InlineKeyboardButton(text="🏦 全站收款主地址配置", callback_data="admin_set_master_wallet")],
        [InlineKeyboardButton(text="🌐 Tron API 节点池管理", callback_data="admin_set_tron_api")],
        [InlineKeyboardButton(text="👋 全局默认欢迎语（暂未启用）", callback_data="admin_set_welcome_msg")],
        [InlineKeyboardButton(text="👁 切换客服显示状态", callback_data="admin_toggle_cs_display")],
        [InlineKeyboardButton(text="🔔 预警余额配置", callback_data="admin_set_alert_trigger")]
    ])

    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@admin_router.message(StateFilter("*"), F.text == "👥 租户管理")
async def admin_menu_tenants(message: Message, state: FSMContext):
    await state.clear()
    text = "👥 <b>SaaS 租户(代理)管理中心</b>\n\n在此管理您的下级代理，生成分销卡密、执行账户一键封禁或清理不活跃账号。"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ 生成新租户激活码", callback_data="admin_tenant:gen_code")],
        [InlineKeyboardButton(text="📊 租户利润与状态列表", callback_data="admin_tenant_list_profit")],
        [InlineKeyboardButton(text="🧟 僵尸租户清理设置", callback_data="admin_tenant_zombie_set")],
        [InlineKeyboardButton(text="🚫 封禁/解封指定租户", callback_data="admin_toggle_ban_tenant")]
    ])
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@admin_router.message(StateFilter("*"), F.text == "💰 财务管理")
async def admin_menu_finance(message: Message, session: AsyncSession, state: FSMContext):
    await state.clear()
    config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))

    text = (
        "💰 <b>平台财务结算中心</b>\n\n"
        f"📉 当前设置的最低提现门槛为：<b>{format_amount(config.min_withdraw_amount)} TRX</b>\n"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⏳ 待处理提现审核", callback_data="admin_fin_pending_wd")],
        [InlineKeyboardButton(text="🧾 发货人工确认", callback_data="admin_fin_manual_review")],
        [InlineKeyboardButton(text="🏆 租户余额排行榜(分页)", callback_data="admin_fin_tenant_ranks")],
        [InlineKeyboardButton(text="📉 设置最低提现门槛(TRX)", callback_data="admin_set_min_withdraw")],
        [InlineKeyboardButton(text="✍️ 手工资金调账", callback_data="admin_manual_adjust_balance")]
    ])
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@admin_router.message(StateFilter("*"), F.text == "📢 平台全员广播")
async def admin_menu_broadcast(message: Message, state: FSMContext):
    await state.clear()
    if _broadcast_lock.locked():
        return await message.answer("⏳ 当前已有一项广播任务正在后台执行，请等待本轮完成后再发起新广播。")
    await state.set_state(AdminConfigFSM.waiting_for_broadcast_content)
    text = (
        "📢 <b>全员消息广播引擎（分层通道版）</b>\n\n"
        "系统将通过母机器人向存活代理推送，并通过各自对应的子机器人向 C 端散客推送。\n"
        "⚠️ <i>注：底层引擎已配置互斥锁与 20条/秒 速率保护及 429 自动退避，严防 Telegram 官方限流。</i>\n\n"
        "👉 <b>HTML排版使用指南：</b>\n"
        "• 加粗文本：<code>&lt;b&gt;我是粗体&lt;/b&gt;</code>\n"
        "• 一键复制：<code>&lt;code&gt;点我复制&lt;/code&gt;</code>\n"
        "• 网页超链接：<code>&lt;a href=\"https://xxx.com\"&gt;点击访问&lt;/a&gt;</code>\n\n"
        "✍️ 请直接在此输入您要广播的内容，或者发送 /cancel 取消操作："
    )
    await message.answer(text, parse_mode="HTML")


# =====================================================================
# 🛡️ 分层安全全员广播引擎 (母机器人推代理 + 子机器人推对应散客 + 互斥锁 + 429退避，修复 F-25)
# =====================================================================
async def _send_with_retry_after(bot, chat_id: int, html_content: str) -> bool:
    for attempt in range(2):
        try:
            await bot.send_message(chat_id=chat_id, text=html_content, parse_mode="HTML")
            return True
        except TelegramRetryAfter as retry_err:
            if attempt == 0:
                await asyncio.sleep(float(retry_err.retry_after) + 0.5)
                continue
            return False
        except Exception:
            return False
    return False


@admin_router.message(AdminConfigFSM.waiting_for_broadcast_content)
async def process_broadcast_content(message: Message, state: FSMContext, session: AsyncSession):
    from bot_manager import bot_manager
    from services.runtime_tasks import runtime_tasks

    if not message.text:
        return await message.answer("❌ 无法识别内容，请输入纯文本格式广播，或发送 /cancel 取消。")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await message.answer("✅ 已取消广播发布。")

    broadcast_html = message.html_text
    if not broadcast_html:
        return await message.answer("❌ 无法识别内容，请输入有效的文本格式广播。")

    if _broadcast_lock.locked():
        await state.clear()
        return await message.answer("⏳ 已有广播任务正在执行中，请稍后再试。")

    await state.clear()

    tenant_owner_ids = list(
        set(
            (
                await session.scalars(
                    select(Tenant.owner_tg_id).where(Tenant.is_active == True, Tenant.is_banned == False)
                )
            ).all()
        )
    )
    user_rows = (await session.execute(select(User.tenant_id, User.tg_user_id))).all()
    users_by_tenant: dict[int, set[int]] = {}
    for tid, uid in user_rows:
        users_by_tenant.setdefault(int(tid), set()).add(int(uid))

    total_targets = len(tenant_owner_ids) + sum(len(uids) for uids in users_by_tenant.values())
    if total_targets == 0:
        return await message.answer("⚠️ 当前平台没有任何有效用户，广播取消。")

    # 释放中间件数据库连接再进入后台广播 (F-18)
    try:
        await session.close()
    except Exception:
        pass

    status_msg = await message.answer(
        "🚀 <b>全员分层广播已启动</b>\n\n"
        f"🎯 代理商目标：<b>{len(tenant_owner_ids)} 人</b>（母机器人推送）\n"
        f"👥 散客目标：<b>{total_targets - len(tenant_owner_ids)} 人</b>（各子机器人分层推送）\n"
        "⏳ 正在后台安全速率发送中，请耐心等待...",
        parse_mode="HTML",
    )

    master_bot = message.bot

    async def safe_tiered_broadcast_task():
        async with _broadcast_lock:
            success_count = 0
            fail_count = 0
            skipped_offline = 0

            for tg_id in tenant_owner_ids:
                if await _send_with_retry_after(master_bot, tg_id, broadcast_html):
                    success_count += 1
                else:
                    fail_count += 1
                await asyncio.sleep(0.05)

            for tid, uids in users_by_tenant.items():
                sub_info = bot_manager._running_bots.get(tid)
                if not sub_info:
                    skipped_offline += len(uids)
                    continue
                sub_bot = sub_info[0]
                for uid in uids:
                    if await _send_with_retry_after(sub_bot, uid, broadcast_html):
                        success_count += 1
                    else:
                        fail_count += 1
                    await asyncio.sleep(0.05)

            report = (
                "✅ <b>全员分层广播执行完毕！</b>\n\n"
                f"📨 成功送达：<b>{success_count}</b> 人\n"
                f"🚫 失败/拉黑：<b>{fail_count}</b> 人\n"
                f"⏸ 子机器人离线跳过：<b>{skipped_offline}</b> 人"
            )
            try:
                await status_msg.edit_text(report, parse_mode="HTML")
            except Exception:
                pass

    runtime_tasks.spawn(safe_tiered_broadcast_task(), name="admin_tiered_broadcast")

# =====================================================================
# ==================== 3. 豪华版：克隆机器人套餐管理 ====================
# =====================================================================
def get_clone_fee_dict(config_str: str) -> dict:
    if not config_str: return {"_is_open": True}
    try:
        data = json.loads(config_str)
        if "_is_open" not in data: data["_is_open"] = True
        return data
    except Exception:
        return {"_is_open": True}

async def render_clone_packages_panel(target, session: AsyncSession):
    config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
    data = get_clone_fee_dict(getattr(config, 'clone_fee_config', '{}'))
    is_open = data.get("_is_open", True)
    status_emoji = "🟢 开放购买" if is_open else "🔴 暂停购买"
    pkgs = {k: v for k, v in data.items() if k != "_is_open"}
    sorted_days = sorted(pkgs.keys(), key=lambda x: int(x) if str(x).isdigit() else 0)
    
    text = f"📦 <b>多级克隆套餐管理</b>\n\n· 当前状态：{status_emoji}\n· 套餐列表：\n"
    if not sorted_days:
        text += "<i>(当前暂无套餐数据)</i>\n"
    else:
        for day in sorted_days:
            text += f"🔷 <b>{day}天</b> ➡️ <code>{format_amount(pkgs[day])}</code> USDT\n"
            
    kb = InlineKeyboardBuilder()
    for day in sorted_days:
        kb.row(
            InlineKeyboardButton(text=f"✏️ 修改 {day}天", callback_data=f"admin_pkg_edit:{day}"),
            InlineKeyboardButton(text="🗑 删除", callback_data=f"admin_pkg_del:{day}")
        )
    kb.row(InlineKeyboardButton(text="➕ 添加套餐", callback_data="admin_pkg_add"))
    kb.row(InlineKeyboardButton(text="🔄 切换购买状态", callback_data="admin_pkg_toggle"))
    kb.row(InlineKeyboardButton(text="🔙 返回定价菜单", callback_data="admin_menu_pricing_back"))
    
    markup = kb.as_markup()
    if isinstance(target, CallbackQuery):
        await target.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    else:
        await target.answer(text, reply_markup=markup, parse_mode="HTML")

@admin_router.callback_query(F.data == "admin_set_packages")
async def trigger_packages_panel(call: CallbackQuery, session: AsyncSession, state: FSMContext):
    await state.clear()
    await render_clone_packages_panel(call, session)

# ⚠️ 共用返回按钮
@admin_router.callback_query(F.data == "admin_menu_pricing_back")
async def back_to_pricing_menu(call: CallbackQuery, session: AsyncSession, state: FSMContext):
    await admin_menu_pricing(call, session, state)

@admin_router.callback_query(F.data == "admin_pkg_toggle")
async def toggle_packages_status(call: CallbackQuery, session: AsyncSession):
    config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
    data = get_clone_fee_dict(getattr(config, 'clone_fee_config', '{}'))
    data["_is_open"] = not data.get("_is_open", True)
    await session.execute(update(SystemConfig).where(SystemConfig.id == 1).values(clone_fee_config=json.dumps(data)))
    await session.commit()
    await call.answer("✅ 购买状态已切换！")
    await render_clone_packages_panel(call, session)

@admin_router.callback_query(F.data.startswith("admin_pkg_del:"))
async def delete_package(call: CallbackQuery, session: AsyncSession):
    day_to_del = call.data.split(":")[1]
    config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
    data = get_clone_fee_dict(getattr(config, 'clone_fee_config', '{}'))
    if day_to_del in data:
        data.pop(day_to_del)
        await session.execute(update(SystemConfig).where(SystemConfig.id == 1).values(clone_fee_config=json.dumps(data)))
        await session.commit()
        await call.answer(f"✅ {day_to_del}天套餐已删除")
    else:
        await call.answer("⚠️ 套餐不存在", show_alert=True)
    await render_clone_packages_panel(call, session)

@admin_router.callback_query(F.data.startswith("admin_pkg_edit:"))
async def edit_package_start(call: CallbackQuery, state: FSMContext):
    day_to_edit = call.data.split(":")[1]
    await state.update_data(edit_pkg_day=day_to_edit)
    await state.set_state(AdminConfigFSM.wait_clone_pkg_edit_price)
    await call.message.edit_text(f"✏️ 请输入 <b>{day_to_edit} 天</b> 套餐的全新价格 (USDT)：\n<i>发送 /cancel 取消操作</i>", parse_mode="HTML")
    await call.answer()

# ----------------- 6. 豪华克隆面板：修改特定天数价格 -----------------
@admin_router.message(AdminConfigFSM.wait_clone_pkg_edit_price)
async def edit_package_finish(message: Message, state: FSMContext, session: AsyncSession):
    if not message.text:
        return await message.answer("❌ 请输入有效数字金额，或发送 /cancel 取消。")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await render_clone_packages_panel(message, session)

    try:
        new_price = parse_money_2(message.text)
    except ValueError:
        return await message.answer("❌ 格式错误！金额必须是有效的大于等于 0 且最多 2 位小数的数字，请重新输入：")

    try:
        state_data = await state.get_data()
        day_to_edit = state_data["edit_pkg_day"]

        config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
        data = get_clone_fee_dict(getattr(config, "clone_fee_config", "{}"))
        data[day_to_edit] = json_money(new_price)
        serialized = json.dumps(data)
        if len(serialized) > 255:
            return await message.answer("❌ 克隆套餐配置总长度超过数据库 255 字符限制，请删除部分冗余套餐后再保存。")

        await session.execute(update(SystemConfig).where(SystemConfig.id == 1).values(clone_fee_config=serialized))
        await session.commit()

        await message.answer("✅ 价格修改成功！")
        await state.clear()
        await render_clone_packages_panel(message, session)
    except Exception as e:
        await session.rollback()
        logging.error("❌ [Admin] 修改克隆套餐价格异常: %s", e, exc_info=True)
        await message.answer("❌ 数据库操作异常，已安全回滚，请稍后重试。")
        await state.clear()

@admin_router.callback_query(F.data == "admin_pkg_add")
async def add_package_start(call: CallbackQuery, state: FSMContext):
    await state.set_state(AdminConfigFSM.wait_clone_pkg_days)
    await call.message.edit_text("✏️ 第一步：请输入新套餐的 <b>有效天数</b> (例如: 30)：\n<i>发送 /cancel 取消操作</i>", parse_mode="HTML")
    await call.answer()

@admin_router.message(AdminConfigFSM.wait_clone_pkg_days)
async def add_package_days(message: Message, state: FSMContext):
    if not message.text:
        return await message.answer("❌ 请输入大于 0 的纯整数天数，或发送 /cancel 取消。")
    raw_day = message.text.strip()
    if raw_day.lower() == "/cancel":
        await state.clear()
        return await message.answer("✅ 操作已取消。")
    if not raw_day.isdigit() or int(raw_day) <= 0 or int(raw_day) > 3650:
        return await message.answer("❌ 天数必须是 1~3650 的纯正整数！请重新输入：")
    await state.update_data(new_pkg_day=str(int(raw_day)))
    await state.set_state(AdminConfigFSM.wait_clone_pkg_price)
    await message.answer(f"✏️ 第二步：请输入 <b>{int(raw_day)} 天</b> 套餐的价格 (USDT)：", parse_mode="HTML")

# ----------------- 7. 豪华克隆面板：添加新价格 -----------------
@admin_router.message(AdminConfigFSM.wait_clone_pkg_price)
async def add_package_finish(message: Message, state: FSMContext, session: AsyncSession):
    if not message.text:
        return await message.answer("❌ 请输入有效数字金额，或发送 /cancel 取消。")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await render_clone_packages_panel(message, session)

    try:
        new_price = parse_money_2(message.text)
    except ValueError:
        return await message.answer("❌ 格式错误！金额必须是有效的大于等于 0 且最多 2 位小数的数字，请重新输入：")

    try:
        state_data = await state.get_data()
        new_pkg_day = state_data["new_pkg_day"]

        config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
        data = get_clone_fee_dict(getattr(config, "clone_fee_config", "{}"))
        data[new_pkg_day] = json_money(new_price)
        serialized = json.dumps(data)
        if len(serialized) > 255:
            return await message.answer("❌ 克隆套餐配置总长度超过 255 字符上限，请精简套餐数量后再添加。")

        await session.execute(update(SystemConfig).where(SystemConfig.id == 1).values(clone_fee_config=serialized))
        await session.commit()

        await message.answer("✅ 新套餐添加成功！")
        await state.clear()
        await render_clone_packages_panel(message, session)
    except Exception as e:
        await session.rollback()
        logging.error("❌ [Admin] 添加克隆套餐异常: %s", e, exc_info=True)
        await message.answer("❌ 数据库操作异常，已安全回滚，请稍后重试。")
        await state.clear()


# =====================================================================
# ==================== 4. 豪华版：特价功能授权套餐管理 ====================
# =====================================================================
def get_spec_auth_dict(config_str: str) -> dict:
    if not config_str:
        return {}
    try:
        return json.loads(config_str)
    except Exception:
        return {}

async def render_spec_packages_panel(target, session: AsyncSession):
    config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
    is_open = config.is_special_energy_global_enabled
    status_emoji = "🟢 开放授权" if is_open else "🔴 暂停授权"
    data = get_spec_auth_dict(getattr(config, 'special_auth_config', '{}'))
    sorted_days = sorted(data.keys(), key=lambda x: int(x) if str(x).isdigit() else 0)

    text = f"💎 <b>特价功能授权套餐管理</b>\n\n· 当前全局状态：{status_emoji}\n· 套餐列表明细：\n"
    if not sorted_days:
        text += "<i>(当前暂无套餐数据，请添加)</i>\n"
    else:
        for day in sorted_days:
            text += f"🔷 <b>{escape_html(day)}天</b> ➡️ <code>{format_amount(data[day])}</code> USDT\n"

    kb = InlineKeyboardBuilder()
    for day in sorted_days:
        kb.row(
            InlineKeyboardButton(text=f"✏️ 修改 {day}天价格", callback_data=f"admin_edit_spec_pkg:{day}"),
            InlineKeyboardButton(text="🗑 删除", callback_data=f"admin_del_spec_pkg:{day}")
        )
    kb.row(InlineKeyboardButton(text="➕ 添加特价套餐", callback_data="admin_add_spec_pkg_start"))
    kb.row(InlineKeyboardButton(text="🔄 切换授权状态", callback_data="admin_toggle_spec_auth_status"))
    kb.row(InlineKeyboardButton(text="🔙 返回定价菜单", callback_data="admin_menu_pricing_back"))

    markup = kb.as_markup()
    if isinstance(target, CallbackQuery):
        await target.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    else:
        await target.answer(text, reply_markup=markup, parse_mode="HTML")

@admin_router.callback_query(F.data == "admin_manage_spec_packages")
async def trigger_spec_packages_panel(call: CallbackQuery, session: AsyncSession, state: FSMContext):
    await state.clear()
    await render_spec_packages_panel(call, session)

@admin_router.callback_query(F.data == "admin_toggle_spec_auth_status")
async def toggle_spec_auth_status(call: CallbackQuery, session: AsyncSession):
    try:
        config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
        new_status = not config.is_special_energy_global_enabled
        await session.execute(update(SystemConfig).where(SystemConfig.id == 1).values(is_special_energy_global_enabled=new_status))
        await session.commit()
        await call.answer("✅ 全局授权状态已切换！")
        await render_spec_packages_panel(call, session)
    except Exception as e:
        await session.rollback()
        logging.error("❌ [Admin] 切换特价授权状态失败: %s", e, exc_info=True)
        await call.answer("❌ 状态切换失败", show_alert=True)

@admin_router.callback_query(F.data.startswith("admin_del_spec_pkg:"))
async def delete_spec_package(call: CallbackQuery, session: AsyncSession):
    day_to_del = call.data.split(":")[1]
    try:
        config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
        data = get_spec_auth_dict(getattr(config, 'special_auth_config', '{}'))
        if day_to_del in data:
            data.pop(day_to_del)
            await session.execute(update(SystemConfig).where(SystemConfig.id == 1).values(special_auth_config=json.dumps(data)))
            await session.commit()
            await call.answer(f"✅ {day_to_del}天套餐已删除")
        else:
            await call.answer("⚠️ 该套餐不存在", show_alert=True)
        await render_spec_packages_panel(call, session)
    except Exception as e:
        await session.rollback()
        logging.error("❌ [Admin] 删除特价套餐失败: %s", e, exc_info=True)
        await call.answer("❌ 删除失败", show_alert=True)

@admin_router.callback_query(F.data.startswith("admin_edit_spec_pkg:"))
async def edit_spec_package_start(call: CallbackQuery, state: FSMContext):
    day_to_edit = call.data.split(":")[1]
    await state.update_data(edit_spec_day=day_to_edit)
    await state.set_state(AdminConfigFSM.wait_spec_pkg_edit_price)
    await call.message.edit_text(f"✏️ 请输入 <b>{escape_html(day_to_edit)} 天</b> 特价套餐的全新价格 (USDT)：\n<i>发送 /cancel 取消操作</i>", parse_mode="HTML")
    await call.answer()

# ----------------- 8. 豪华特价面板：修改特定天数价格 -----------------
@admin_router.message(AdminConfigFSM.wait_spec_pkg_edit_price)
async def edit_spec_package_finish(message: Message, state: FSMContext, session: AsyncSession):
    if not message.text:
        return await message.answer("❌ 请输入有效数字金额，或发送 /cancel 取消。")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await render_spec_packages_panel(message, session)

    try:
        new_price = parse_money_2(message.text)
    except ValueError:
        return await message.answer("❌ 格式错误！金额必须是有效的大于等于 0 且最多 2 位小数的数字，请重新输入：")

    try:
        state_data = await state.get_data()
        day_to_edit = str(state_data["edit_spec_day"])

        config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
        data = get_spec_auth_dict(getattr(config, "special_auth_config", "{}"))
        data[day_to_edit] = json_money(new_price)
        serialized = json.dumps(data)
        if len(serialized) > 1024:
            return await message.answer("❌ 特价套餐配置总长度超过 1024 字符上限，请精简后再试。")

        await session.execute(update(SystemConfig).where(SystemConfig.id == 1).values(special_auth_config=serialized))
        await session.commit()

        await message.answer("✅ 价格修改成功！")
        await state.clear()
        await render_spec_packages_panel(message, session)
    except Exception as e:
        await session.rollback()
        logging.error("❌ [Admin] 修改特价套餐价格异常: %s", e, exc_info=True)
        await message.answer("❌ 数据库操作异常，已安全回滚，请稍后重试。")
        await state.clear()

@admin_router.callback_query(F.data == "admin_add_spec_pkg_start")
async def add_spec_package_start(call: CallbackQuery, state: FSMContext):
    await state.set_state(AdminConfigFSM.wait_spec_pkg_days)
    await call.message.edit_text("✏️ 第一步：请输入特价授权套餐的 <b>有效天数</b> (例如: 30)：\n<i>发送 /cancel 取消操作</i>", parse_mode="HTML")
    await call.answer()

@admin_router.message(AdminConfigFSM.wait_spec_pkg_days)
async def add_spec_package_days(message: Message, state: FSMContext):
    if not message.text:
        return await message.answer("❌ 请输入大于 0 的纯整数天数，或发送 /cancel 取消。")
    raw_day = message.text.strip()
    if raw_day.lower() == "/cancel":
        await state.clear()
        return await message.answer("✅ 操作已取消。")
    if not raw_day.isdigit() or int(raw_day) <= 0 or int(raw_day) > 3650:
        return await message.answer("❌ 天数必须是 1~3650 的纯正整数！请重新输入：")
    await state.update_data(new_spec_day=str(int(raw_day)))
    await state.set_state(AdminConfigFSM.wait_spec_pkg_price)
    await message.answer(f"✏️ 第二步：请输入 <b>{int(raw_day)} 天</b> 授权套餐的价格 (USDT)：", parse_mode="HTML")

# ----------------- 9. 豪华特价面板：添加新价格 -----------------
@admin_router.message(AdminConfigFSM.wait_spec_pkg_price)
async def add_spec_package_finish(message: Message, state: FSMContext, session: AsyncSession):
    if not message.text:
        return await message.answer("❌ 请输入有效数字金额，或发送 /cancel 取消。")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await message.answer("✅ 操作已取消。")

    try:
        new_price = parse_money_2(message.text)
    except ValueError:
        return await message.answer("❌ 格式错误！金额必须是有效的大于等于 0 且最多 2 位小数的数字，请重新输入：")

    try:
        state_data = await state.get_data()
        new_spec_day = str(state_data["new_spec_day"])

        config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
        data = get_spec_auth_dict(getattr(config, "special_auth_config", "{}"))
        data[new_spec_day] = json_money(new_price)
        serialized = json.dumps(data)
        if len(serialized) > 1024:
            return await message.answer("❌ 特价套餐配置总长度超过 1024 字符上限，请精简后再试。")

        await session.execute(update(SystemConfig).where(SystemConfig.id == 1).values(special_auth_config=serialized))
        await session.commit()

        await message.answer("✅ 新的特价授权套餐添加成功！")
        await state.clear()
        await render_spec_packages_panel(message, session)
    except Exception as e:
        await session.rollback()
        logging.error("❌ [Admin] 添加特价套餐异常: %s", e, exc_info=True)
        await message.answer("❌ 数据库操作异常，已安全回滚，请稍后重试。")
        await state.clear()


# =====================================================================
# ==================== 5. 单一参数动态配置闭环 ====================
# =====================================================================

@admin_router.callback_query(F.data == "admin_toggle_special_global")
async def toggle_special_global(call: CallbackQuery, session: AsyncSession, state: FSMContext):
    try:
        config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
        new_status = not config.is_special_energy_global_enabled
        await session.execute(update(SystemConfig).where(SystemConfig.id == 1).values(is_special_energy_global_enabled=new_status))
        await session.commit()
        await call.answer(f"✅ 特价全局开关已{'开启' if new_status else '关闭'}！", show_alert=False)
        await admin_menu_pricing(call.message, session, state)
    except Exception as e:
        await session.rollback()
        logging.error("❌ [Admin] 切换特价全局开关异常: %s", e, exc_info=True)
        await call.answer("❌ 切换失败，请查看后台日志。", show_alert=True)

@admin_router.callback_query(F.data == "admin_toggle_cs_display")
async def toggle_cs_display(call: CallbackQuery, session: AsyncSession, state: FSMContext):
    try:
        config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
        new_status = not config.show_customer_service
        await session.execute(update(SystemConfig).where(SystemConfig.id == 1).values(show_customer_service=new_status))
        await session.commit()
        await call.answer(f"✅ 客服显示状态已{'开启' if new_status else '隐藏'}！", show_alert=False)
        try:
            await call.message.delete()
        except Exception:
            pass
        await admin_menu_settings(call.message, session, state)
    except Exception as e:
        await session.rollback()
        logging.error("❌ [Admin] 切换客服显示状态异常: %s", e, exc_info=True)
        await call.answer("❌ 切换失败，请查看后台日志。", show_alert=True)

# =====================================================================
# 模块：超管全局预警余额阈值动态配置 (仪表盘模式)
# =====================================================================

@admin_router.callback_query(F.data == "admin_set_alert_trigger")
async def cb_alert_dashboard(call: CallbackQuery, session: AsyncSession, state: FSMContext):
    """【仪表盘主页】展示当前预警阈值并提供分支选项"""
    await state.clear()
    config_stmt = select(SystemConfig).where(SystemConfig.id == 1)
    config = (await session.execute(config_stmt)).scalar_one_or_none()

    netts_alert = getattr(config, 'netts_alert_threshold', 50.0) if config else 50.0
    tenant_alert = getattr(config, 'tenant_alert_threshold', 15.0) if config else 15.0

    text = (
        "⚙️ <b>【全局设置 - 预警余额通知配置】</b>\n\n"
        f"1️⃣ <b>当前超管 Netts 余额预警线</b>：<code>{format_amount(netts_alert)}</code> TRX\n"
        f"2️⃣ <b>当前特价租户本金预警线</b>：<code>{format_amount(tenant_alert)}</code> TRX\n\n"
        "👇 <i>请选择您需要单独修改的预警项目：</i>"
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✏️ 修改 Netts 预警阈值", callback_data="admin_edit_netts_alert")],
        [InlineKeyboardButton(text="✏️ 修改租户本金预警阈值", callback_data="admin_edit_tenant_alert")],
        [InlineKeyboardButton(text="🔙 返回全局设置", callback_data="admin_menu_settings_back")]
    ])

    await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    await call.answer()

@admin_router.callback_query(F.data == "admin_edit_netts_alert")
async def cb_edit_netts_alert(call: CallbackQuery, state: FSMContext):
    await call.message.edit_text(
        "✏️ <b>请输入全新的【超管 Netts 余额预警值】（TRX 数量，例如 50）：</b>\n"
        "<i>当您的 Netts 上游进货池余额低于此数值时，系统将向您报警。</i>\n\n"
        "(发送 /cancel 可退出配置)", parse_mode="HTML"
    )
    await state.set_state(AdminAlertSetupFSM.waiting_for_admin_limit)
    await call.answer()

@admin_router.message(AdminAlertSetupFSM.waiting_for_admin_limit)
async def process_netts_alert(message: Message, state: FSMContext, session: AsyncSession):
    if not message.text:
        return await message.answer("❌ 格式错误！请输入有效的纯数字文本。")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await message.answer("✅ 已取消预警配置。")

    try:
        val = parse_money_2(message.text)
    except ValueError:
        return await message.answer("❌ 输入错误！请输入有效的非负数字（如 50 或 100.5）：")

    try:
        config = (await session.execute(select(SystemConfig).where(SystemConfig.id == 1))).scalar_one_or_none()
        if config:
            config.netts_alert_threshold = val
            await session.commit()
            await message.answer(f"✅ <b>修改成功！</b> Netts 预警阈值已更新为 <code>{format_amount(val)}</code> TRX。", parse_mode="HTML")
        await state.clear()
    except Exception as e:
        await session.rollback()
        logging.error("❌ [Admin] 保存 Netts 预警阈值失败: %s", e, exc_info=True)
        await message.answer("❌ 数据库保存失败，已安全回滚。")

@admin_router.callback_query(F.data == "admin_edit_tenant_alert")
async def cb_edit_tenant_alert(call: CallbackQuery, state: FSMContext):
    await call.message.edit_text(
        "✏️ <b>请输入全新的【特价租户本金预警值】（TRX 数量，例如 15）：</b>\n"
        "<i>当特价子商铺的【充值本金】低于此数值时，系统将自动向租户发送催收通知。</i>\n\n"
        "(发送 /cancel 可退出配置)", parse_mode="HTML"
    )
    await state.set_state(AdminAlertSetupFSM.waiting_for_tenant_limit)
    await call.answer()

@admin_router.message(AdminAlertSetupFSM.waiting_for_tenant_limit)
async def process_tenant_alert(message: Message, state: FSMContext, session: AsyncSession):
    if not message.text:
        return await message.answer("❌ 格式错误！请输入有效的纯数字文本。")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await message.answer("✅ 已取消预警配置。")

    try:
        val = parse_money_2(message.text)
    except ValueError:
        return await message.answer("❌ 输入错误！请输入有效的非负数字（如 15 或 20.5）：")

    try:
        config = (await session.execute(select(SystemConfig).where(SystemConfig.id == 1))).scalar_one_or_none()
        if config:
            config.tenant_alert_threshold = val
            await session.commit()
            await message.answer(f"✅ <b>修改成功！</b> 特价租户预警阈值已更新为 <code>{format_amount(val)}</code> TRX。", parse_mode="HTML")
        await state.clear()
    except Exception as e:
        await session.rollback()
        logging.error("❌ [Admin] 保存租户预警阈值失败: %s", e, exc_info=True)
        await message.answer("❌ 数据库保存失败，已安全回滚。")

@admin_router.callback_query(F.data == "admin_set_markup_65k")
async def trigger_set_markup_65k(call: CallbackQuery, state: FSMContext):
    await state.set_state(AdminConfigFSM.wait_markup_65k)
    await call.message.answer("✏️ 请输入新的 <b>65K 能量固定加价</b> (TRX)，例如: 1.5\n<i>发送 /cancel 取消</i>", parse_mode="HTML")
    await call.answer()

@admin_router.message(AdminConfigFSM.wait_markup_65k)
async def save_markup_65k(message: Message, state: FSMContext, session: AsyncSession):
    if not message.text:
        return await message.answer("❌ 请输入有效数字金额，或发送 /cancel 取消。")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await admin_menu_pricing(message, session, state)

    try:
        new_price = parse_money(message.text, allow_zero=True, max_decimals=6, max_value=Decimal("10000"))
    except ValueError:
        return await message.answer("❌ 格式错误！金额必须是有效的大于等于 0 且最多 6 位小数的数字，请重新输入：")

    try:
        await session.execute(update(SystemConfig).where(SystemConfig.id == 1).values(base_cost_65k=new_price))
        await session.commit()
        await message.answer(f"✅ 修改成功！65K 平台加价已更新为 <b>{format_amount(new_price)} TRX</b>。", parse_mode="HTML")
        await state.clear()
        await admin_menu_pricing(message, session, state)
    except Exception as e:
        await session.rollback()
        logging.error("❌ [Admin] 保存 65K 平台加价失败: %s", e, exc_info=True)
        await message.answer("❌ 保存失败，数据库发生异常，已安全回滚。")
        await state.clear()

@admin_router.callback_query(F.data == "admin_set_markup_131k")
async def trigger_set_markup_131k(call: CallbackQuery, state: FSMContext):
    await state.set_state(AdminConfigFSM.wait_markup_131k)
    await call.message.answer("✏️ 请输入新的 <b>131K 能量固定加价</b> (TRX)，例如: 3.0\n<i>发送 /cancel 取消</i>", parse_mode="HTML")
    await call.answer()

@admin_router.message(AdminConfigFSM.wait_markup_131k)
async def save_markup_131k(message: Message, state: FSMContext, session: AsyncSession):
    if not message.text:
        return await message.answer("❌ 请输入有效数字金额，或发送 /cancel 取消。")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await admin_menu_pricing(message, session, state)

    try:
        new_price = parse_money(message.text, allow_zero=True, max_decimals=6, max_value=Decimal("10000"))
    except ValueError:
        return await message.answer("❌ 格式错误！金额必须是有效的大于等于 0 且最多 6 位小数的数字，请重新输入：")

    try:
        await session.execute(update(SystemConfig).where(SystemConfig.id == 1).values(base_cost_131k=new_price))
        await session.commit()
        await message.answer(f"✅ 修改成功！131K 平台加价已更新为 <b>{format_amount(new_price)} TRX</b>。", parse_mode="HTML")
        await state.clear()
        await admin_menu_pricing(message, session, state)
    except Exception as e:
        await session.rollback()
        logging.error("❌ [Admin] 保存 131K 平台加价失败: %s", e, exc_info=True)
        await message.answer("❌ 保存失败，数据库发生异常，已安全回滚。")
        await state.clear()

# --- 设 65K 特价底价 ---
@admin_router.callback_query(F.data == "admin_set_special_fee_65k")
async def trigger_set_special_fee_65k(call: CallbackQuery, state: FSMContext):
    await state.set_state(AdminConfigFSM.wait_special_fee_65k)
    text = (
        "✏️ 请输入新的 65K 全局特价售价 (TRX)\n"
        "💡 提示：输入 0 表示全局关闭/禁止下发此档位能量\n"
        "例如: 1.2\n"
        "发送 /cancel 取消操作"
    )
    await call.message.answer(text, parse_mode="HTML")
    await call.answer()

@admin_router.message(AdminConfigFSM.wait_special_fee_65k)
async def save_special_fee_65k(message: Message, state: FSMContext, session: AsyncSession):
    if not message.text:
        return await message.answer("❌ 请输入有效数字金额，或发送 /cancel 取消。")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await admin_menu_pricing(message, session, state)

    try:
        new_price = parse_money(message.text, allow_zero=True, max_decimals=6, max_value=Decimal("10000"))
    except ValueError:
        return await message.answer("❌ 格式错误！金额必须是有效的大于等于 0 且最多 6 位小数的数字，请重新输入：")

    try:
        await session.execute(update(SystemConfig).where(SystemConfig.id == 1).values(special_base_cost_65k=new_price))
        await session.commit()

        status_text = f"<b>{format_amount(new_price)} TRX</b>" if new_price > 0 else "<b>全局关闭（禁止下发）</b>"
        await message.answer(f"✅ 修改成功！65K 全局特价售价已更新为 {status_text}。", parse_mode="HTML")
        await state.clear()
        await admin_menu_pricing(message, session, state)
    except Exception as e:
        await session.rollback()
        logging.error("❌ [Admin] 保存 65K 全局特价售价失败: %s", e, exc_info=True)
        await message.answer("❌ 保存失败，数据库发生异常，已安全回滚。")
        await state.clear()

# --- 设 131K 特价底价 ---
@admin_router.callback_query(F.data == "admin_set_special_fee_131k")
async def trigger_set_special_fee_131k(call: CallbackQuery, state: FSMContext):
    await state.set_state(AdminConfigFSM.wait_special_fee_131k)
    text = (
        "✏️ 请输入新的 131K 全局特价售价 (TRX)\n"
        "💡 提示：输入 0 表示全局关闭/禁止下发此档位能量\n"
        "例如: 2.4\n"
        "发送 /cancel 取消操作"
    )
    await call.message.answer(text, parse_mode="HTML")
    await call.answer()

@admin_router.message(AdminConfigFSM.wait_special_fee_131k)
async def save_special_fee_131k(message: Message, state: FSMContext, session: AsyncSession):
    if not message.text:
        return await message.answer("❌ 请输入有效数字金额，或发送 /cancel 取消。")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await admin_menu_pricing(message, session, state)

    try:
        new_price = parse_money(message.text, allow_zero=True, max_decimals=6, max_value=Decimal("10000"))
    except ValueError:
        return await message.answer("❌ 格式错误！金额必须是有效的大于等于 0 且最多 6 位小数的数字，请重新输入：")

    try:
        await session.execute(update(SystemConfig).where(SystemConfig.id == 1).values(special_base_cost_131k=new_price))
        await session.commit()

        status_text = f"<b>{format_amount(new_price)} TRX</b>" if new_price > 0 else "<b>全局关闭（禁止下发）</b>"
        await message.answer(f"✅ 修改成功！131K 全局特价售价已更新为 {status_text}。", parse_mode="HTML")
        await state.clear()
        await admin_menu_pricing(message, session, state)
    except Exception as e:
        await session.rollback()
        logging.error("❌ [Admin] 保存 131K 全局特价售价失败: %s", e, exc_info=True)
        await message.answer("❌ 保存失败，数据库发生异常，已安全回滚。")
        await state.clear()


@admin_router.callback_query(F.data == "admin_set_unactivated_fee")
async def trigger_set_unactivated_fee(call: CallbackQuery, state: FSMContext):
    # D-06：当前未激活地址附加费在计费链路暂未启用，明确告知超管以免误解
    await state.set_state(AdminConfigFSM.wait_unactivated_fee)
    await call.message.answer(
        "ℹ️ <b>提示：未激活地址附加费当前版本暂未启用</b>（不会在用户下单时自动扣收，仅预留配置存储）。\n\n"
        "如需预先保存参数，请输入金额 (TRX)，或发送 /cancel 返回：",
        parse_mode="HTML",
    )
    await call.answer()

@admin_router.message(AdminConfigFSM.wait_unactivated_fee)
async def save_unactivated_fee(message: Message, state: FSMContext, session: AsyncSession):
    if not message.text:
        return await message.answer("❌ 请输入有效数字金额，或发送 /cancel 取消。")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await admin_menu_pricing(message, session, state)

    try:
        new_fee = parse_money(message.text, allow_zero=True, max_decimals=6, max_value=Decimal("10000"))
    except ValueError:
        return await message.answer("❌ 格式错误！金额必须是有效的大于等于 0 且最多 6 位小数的数字，请重新输入：")

    try:
        await session.execute(update(SystemConfig).where(SystemConfig.id == 1).values(unactivated_fee_trx=new_fee))
        await session.commit()
        await message.answer(
            f"✅ 预留配置已更新为 <b>{format_amount(new_fee)} TRX</b>（注：当前版本暂未启用计费）。",
            parse_mode="HTML",
        )
        await state.clear()
        await admin_menu_pricing(message, session, state)
    except Exception as e:
        await session.rollback()
        logging.error("❌ [Admin] 保存未激活附加费失败: %s", e, exc_info=True)
        await message.answer("❌ 保存失败，数据库发生异常，已安全回滚。")
        await state.clear()

@admin_router.callback_query(F.data == "admin_set_special_address")
async def trigger_set_special_address(call: CallbackQuery, state: FSMContext):
    await state.set_state(AdminConfigFSM.wait_special_address)
    await call.message.answer("✏️ 请输入新的 <b>全局特价能量兜底收款地址</b>\n⚠️ <i>必须是以大写 T 开头的 34 位波场地址！发送 /cancel 取消</i>", parse_mode="HTML")
    await call.answer()

@admin_router.message(AdminConfigFSM.wait_special_address)
async def save_special_address(message: Message, state: FSMContext, session: AsyncSession):
    from utils.address_guard import validate_platform_address_change

    if not message.text:
        return await message.answer("❌ 请输入有效的文本格式波场地址，或发送 /cancel 取消。")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await message.answer("✅ 操作已取消。")

    ok, err_msg, addr = await validate_platform_address_change(session, message.text, role="global_special")
    if not ok or not addr:
        return await message.answer(err_msg)

    await session.execute(update(SystemConfig).where(SystemConfig.id == 1).values(global_special_address=addr))
    await session.commit()
    await message.answer(f"✅ <b>修改成功！</b>兜底特价地址已更新为：\n<code>{addr}</code>", parse_mode="HTML")
    await state.clear()
    await admin_menu_pricing(message, session, state)

@admin_router.callback_query(F.data == "admin_set_master_wallet")
async def trigger_set_master_wallet(call: CallbackQuery, state: FSMContext):
    await state.set_state(AdminConfigFSM.wait_master_wallet)
    await call.message.answer("✏️ 请输入新的 <b>全站主收款地址</b>\n⚠️ <i>重要：这是您全站收钱的波场钱包，请务必核对大写 T 开头的 34 位字符！发送 /cancel 取消</i>", parse_mode="HTML")
    await call.answer()

@admin_router.message(AdminConfigFSM.wait_master_wallet)
async def save_master_wallet(message: Message, state: FSMContext, session: AsyncSession):
    from utils.address_guard import validate_platform_address_change

    if not message.text:
        return await message.answer("❌ 请输入有效的文本格式波场地址，或发送 /cancel 取消。")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await message.answer("✅ 操作已取消。")

    ok, err_msg, addr = await validate_platform_address_change(session, message.text, role="master")
    if not ok or not addr:
        return await message.answer(err_msg)

    await session.execute(update(SystemConfig).where(SystemConfig.id == 1).values(master_receive_address=addr))
    await session.commit()
    await message.answer(f"✅ <b>修改成功！</b>\n资金现已转入新主收款地址：\n<code>{addr}</code>", parse_mode="HTML")
    await state.clear()
    await admin_menu_settings(message, session, state)

@admin_router.callback_query(F.data == "admin_set_min_withdraw")
async def trigger_set_min_withdraw(call: CallbackQuery, state: FSMContext):
    await state.set_state(AdminConfigFSM.wait_min_withdraw)
    await call.message.answer("✏️ 请输入新的 <b>最低提现门槛</b> (TRX)，例如: 100\n<i>发送 /cancel 取消</i>", parse_mode="HTML")
    await call.answer()

# ----------------- 5. 保存最低提现门槛 -----------------
@admin_router.message(AdminConfigFSM.wait_min_withdraw)
async def save_min_withdraw(message: Message, state: FSMContext, session: AsyncSession):
    if not message.text:
        return await message.answer("❌ 请输入有效数字金额，或发送 /cancel 取消。")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await admin_menu_finance(message, session, state)

    try:
        new_threshold = parse_money(
            message.text,
            allow_zero=False,
            max_decimals=6,
            max_value=Decimal("1000000"),
            min_value=Decimal("0.01"),
        )
    except ValueError:
        return await message.answer("❌ 格式错误！最低提现门槛必须是大于等于 0.01 且最多 6 位小数的数字，请重新输入：")

    try:
        await session.execute(update(SystemConfig).where(SystemConfig.id == 1).values(min_withdraw_amount=new_threshold))
        await session.commit()
        await message.answer(f"✅ 修改成功！最低提现门槛已更新为 <b>{format_amount(new_threshold)} TRX</b>。", parse_mode="HTML")
        await state.clear()
        await admin_menu_finance(message, session, state)
    except Exception as e:
        await session.rollback()
        logging.error("❌ [Admin] 保存最低提现门槛失败: %s", e, exc_info=True)
        await message.answer("❌ 保存提现门槛失败，已安全回滚。")
        await state.clear()

@admin_router.callback_query(F.data == "admin_set_welcome_msg")
async def trigger_set_welcome_msg(call: CallbackQuery, state: FSMContext):
    # D-06：明确标注当前版本暂未在 /start 生效
    await state.set_state(AdminConfigFSM.wait_welcome_message)
    await call.message.answer(
        "ℹ️ <b>提示：全局默认欢迎语当前版本暂未启用</b>（当前 /start 使用内置标准化模板，此处仅预留配置存储）。\n\n"
        "如需预先保存模板，请发送文本内容，或发送 /cancel 取消：",
        parse_mode="HTML",
    )
    await call.answer()

@admin_router.message(AdminConfigFSM.wait_welcome_message)
async def save_welcome_msg(message: Message, state: FSMContext, session: AsyncSession):
    if not message.text:
        return await message.answer("❌ 请输入纯文本欢迎语内容，或发送 /cancel 取消。")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await admin_menu_settings(message, session, state)

    text = message.html_text or escape_html(message.text)
    if len(text) > 3500:
        return await message.answer("❌ 欢迎语内容过长（最多 3500 字符），请精简后重新发送。")

    await session.execute(update(SystemConfig).where(SystemConfig.id == 1).values(global_welcome_template=text))
    await session.commit()
    await message.answer("✅ 预留欢迎语已保存（注：当前版本暂未启用渲染）。")
    await state.clear()
    await admin_menu_settings(message, session, state)


# =====================================================================
# ==================== 6. 客服、节点管理与卡密生成 ====================
# =====================================================================

async def render_api_node_panel(target, session: AsyncSession):
    from utils.crypto import TokenDecryptionError, secret_manager

    stmt = select(TronApiNode).order_by(TronApiNode.id)
    nodes = (await session.execute(stmt)).scalars().all()

    text = "🌐 <b>Tron API 节点池管理</b>\n\n系统将自动轮询以下节点以保证高并发下的可用性：\n\n"
    kb = InlineKeyboardBuilder()
    if not nodes:
        text += "<i>⚠️ 当前暂无可用节点，请尽快追加！</i>\n"
    else:
        for idx, node in enumerate(nodes):
            try:
                plain_key = secret_manager.decrypt_secret(node.api_key)
                masked_key = secret_manager.mask_secret(plain_key)
            except TokenDecryptionError:
                masked_key = "<解密失败>"
            cooldown = getattr(node, "cooldown_until", None)
            if not node.is_active:
                status = "🔴 已停用"
            elif cooldown:
                status = "🟡 冷却中"
            else:
                status = "🟢 正常"
            rpc_display = escape_html(node.rpc_url or "https://api.trongrid.io")
            text += f"{idx + 1}. <code>{escape_html(masked_key)}</code> [{status} | 失败:{node.fail_count}次 | {rpc_display}]\n"
            kb.row(InlineKeyboardButton(text=f"🗑 删除节点 {idx + 1}", callback_data=f"admin_del_node:{node.id}"))

    kb.row(InlineKeyboardButton(text="➕ 追加新节点", callback_data="admin_add_api_node"))
    kb.row(InlineKeyboardButton(text="🔙 返回全局设置", callback_data="admin_menu_settings_back"))

    markup = kb.as_markup()
    if isinstance(target, CallbackQuery):
        await target.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    else:
        await target.answer(text, reply_markup=markup, parse_mode="HTML")

@admin_router.callback_query(F.data == "admin_set_tron_api")
async def trigger_api_node_panel(call: CallbackQuery, session: AsyncSession, state: FSMContext):
    await state.clear()
    await render_api_node_panel(call, session)

@admin_router.callback_query(F.data == "admin_menu_settings_back")
async def back_to_settings_menu(call: CallbackQuery, session: AsyncSession, state: FSMContext):
    try:
        await call.message.delete()
    except Exception:
        pass
    await admin_menu_settings(call.message, session, state)

@admin_router.callback_query(F.data == "admin_add_api_node")
async def add_api_start(call: CallbackQuery, state: FSMContext):
    await state.set_state(AdminConfigFSM.wait_api_nodes)
    await call.message.edit_text(
        "✏️ 请输入新的 <b>TronGrid API Key</b>（或使用 <code>https://公网节点域名|API_KEY</code> 指定自定义 HTTPS 节点）：\n"
        "<i>(发送 /cancel 取消)</i>",
        parse_mode="HTML",
    )
    await call.answer()

@admin_router.message(AdminConfigFSM.wait_api_nodes)
async def save_api_add(message: Message, state: FSMContext, session: AsyncSession):
    from utils.crypto import TokenDecryptionError, secret_manager

    if not message.text:
        return await message.answer("❌ 请发送纯文本 API Key，或发送 /cancel 取消。")
    raw_input = message.text.strip()
    if raw_input.lower() == "/cancel":
        await state.clear()
        return await render_api_node_panel(message, session)

    if "|" in raw_input:
        raw_rpc, new_key = [part.strip() for part in raw_input.split("|", 1)]
        ok_rpc, rpc_err, rpc_url = validate_rpc_url(raw_rpc)
        if not ok_rpc or not rpc_url:
            return await message.answer(rpc_err)
    else:
        rpc_url = "https://api.trongrid.io"
        new_key = raw_input

    if not new_key or len(new_key) > 128 or any(ch.isspace() for ch in new_key):
        return await message.answer("❌ API Key 格式无效（不能为空、不能包含空格且不超过 128 字符），请重新输入：")

    try:
        all_nodes = (await session.scalars(select(TronApiNode))).all()
        for existing in all_nodes:
            try:
                if secret_manager.decrypt_secret(existing.api_key) == new_key:
                    await message.answer("⚠️ 该 API Key 已存在于节点池中，请勿重复添加！")
                    await state.clear()
                    return await render_api_node_panel(message, session)
            except TokenDecryptionError:
                continue

        encrypted_key = secret_manager.encrypt_secret(new_key)
        new_node = TronApiNode(api_key=encrypted_key, rpc_url=rpc_url, is_active=True, fail_count=0)
        session.add(new_node)
        await session.commit()

        await message.answer("✅ 新节点追加成功（已安全加密落盘），扫块引擎将立即生效！")
        await state.clear()
        await render_api_node_panel(message, session)
    except Exception as e:
        await session.rollback()
        logging.error("❌ [Admin] 追加 Tron API 节点异常: %s", e, exc_info=True)
        await message.answer("❌ 追加节点失败，数据库发生异常，已安全回滚。")
        await state.clear()

@admin_router.callback_query(F.data.startswith("admin_del_node:"))
async def del_api_node(call: CallbackQuery, session: AsyncSession):
    parts = call.data.split(":")
    if len(parts) != 2 or not parts[1].isdigit():
        return await call.answer("❌ 节点参数非法", show_alert=True)
    node_id = int(parts[1])
    try:
        node_to_delete = await session.get(TronApiNode, node_id)
        if node_to_delete:
            await session.delete(node_to_delete)
            await session.commit()
            await call.answer("✅ 节点已成功删除！", show_alert=False)
        else:
            await call.answer("⚠️ 该节点不存在或已被删除", show_alert=True)

        await render_api_node_panel(call, session)
    except Exception as e:
        await session.rollback()
        logging.error("❌ [Admin] 删除节点 #%s 失败: %s", node_id, e, exc_info=True)
        await call.answer("❌ 删除失败，数据库异常", show_alert=True)

# --- 客服列表管理 ---
@admin_router.callback_query(F.data == "admin_set_customer_service")
async def menu_customer_service(call: CallbackQuery):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📋 显示当前客服列表", callback_data="admin_cs_list")],
        [InlineKeyboardButton(text="➕ 添加客服", callback_data="admin_cs_add"), InlineKeyboardButton(text="🗑 删除客服", callback_data="admin_cs_del")],
        [InlineKeyboardButton(text="🔙 返回全局设置", callback_data="admin_menu_settings_back")]
    ])
    await call.message.edit_text("💁 <b>客服配置管理</b>\n请选择操作：", reply_markup=kb, parse_mode="HTML")

@admin_router.callback_query(F.data == "admin_cs_list")
async def list_customer_service(call: CallbackQuery, session: AsyncSession):
    config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
    links = [x.strip() for x in (config.customer_service_link or "").split(",") if x.strip()]
    if not links:
        return await call.answer("暂无客服配置", show_alert=True)
    msg = "📋 <b>当前客服列表：</b>\n"
    for i, link in enumerate(links, 1):
        msg += f"{i}. <code>{escape_html(link)}</code>\n"
    await call.message.answer(msg, parse_mode="HTML")
    await call.answer()

@admin_router.callback_query(F.data == "admin_cs_add")
async def add_customer_service_start(call: CallbackQuery, state: FSMContext):
    await state.set_state(AdminConfigFSM.wait_customer_service)
    await call.message.answer("✏️ 请输入要添加的客服链接（支持 @用户名、t.me/用户名 或 https:// 链接，发送 /cancel 取消）：")
    await call.answer()

@admin_router.message(AdminConfigFSM.wait_customer_service)
async def save_customer_service_add(message: Message, state: FSMContext, session: AsyncSession):
    if not message.text:
        return await message.answer("❌ 请输入纯文本客服链接，或发送 /cancel 取消。")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await message.answer("✅ 已取消添加客服。")

    ok, err_msg, normalized = validate_customer_service_link(message.text)
    if not ok or not normalized:
        return await message.answer(err_msg)

    config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
    links = [x.strip() for x in (config.customer_service_link or "").split(",") if x.strip()]
    if normalized in links:
        return await message.answer("⚠️ 该客服联系方式已存在于列表中，请勿重复添加。")
    links.append(normalized)
    joined = ",".join(links)
    if len(joined) > 255:
        return await message.answer("❌ 客服列表总长度超过数据库 255 字符限制，请先删除旧客服后再添加。")

    await session.execute(update(SystemConfig).where(SystemConfig.id == 1).values(customer_service_link=joined))
    await session.commit()
    await message.answer(f"✅ 客服 <code>{escape_html(normalized)}</code> 添加成功！", parse_mode="HTML")
    await state.clear()

@admin_router.callback_query(F.data == "admin_cs_del")
async def del_customer_service_start(call: CallbackQuery, state: FSMContext):
    await state.set_state(AdminConfigFSM.wait_cs_del)
    await call.message.answer("✏️ 请输入要删除的客服序号（请先点击【显示当前客服列表】查看序号，发送 /cancel 取消）：")
    await call.answer()

@admin_router.message(AdminConfigFSM.wait_cs_del)
async def save_customer_service_del(message: Message, state: FSMContext, session: AsyncSession):
    if not message.text:
        return await message.answer("❌ 请输入纯数字序号，或发送 /cancel 取消。")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await message.answer("✅ 已取消删除操作。")

    try:
        idx = int(message.text.strip()) - 1
        config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
        links = [x.strip() for x in (config.customer_service_link or "").split(",") if x.strip()]
        if idx < 0 or idx >= len(links):
            raise ValueError
        removed = links.pop(idx)
        await session.execute(update(SystemConfig).where(SystemConfig.id == 1).values(customer_service_link=",".join(links)))
        await session.commit()
        await message.answer(f"✅ 客服 <code>{escape_html(removed)}</code> 已删除！", parse_mode="HTML")
        await state.clear()
    except ValueError:
        await message.answer("❌ 序号无效，请输入正确的数字！")

# --- 僵尸清理配置 ---
@admin_router.callback_query(F.data == "admin_tenant_zombie_set")
async def trigger_set_zombie_days(call: CallbackQuery, state: FSMContext, session: AsyncSession):
    config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
    await state.set_state(AdminConfigFSM.wait_zombie_days)
    text = (
        f"✏️ 当前僵尸阈值：<b>{config.zombie_tenant_days} 天</b>\n"
        "请输入新的 <b>僵尸租户清理阈值</b> (天数，发送 /cancel 取消)：\n\n"
        "⚠️ <i>说明：此操作仅用于修改清理阈值。有效付费期内租户受保护，不会被僵尸任务下线。</i>"
    )
    await call.message.answer(text, parse_mode="HTML")
    await call.answer()

@admin_router.message(AdminConfigFSM.wait_zombie_days)
async def save_zombie_days(message: Message, state: FSMContext, session: AsyncSession):
    if not message.text:
        return await message.answer("❌ 请输入大于 0 的纯数字天数，或发送 /cancel 取消。")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await message.answer("✅ 操作已取消。")
    try:
        days = int(message.text.strip())
        if days < 1 or days > 3650:
            raise ValueError
    except ValueError:
        return await message.answer("❌ 格式错误，请输入 1~3650 之间的纯数字天数！")
    await session.execute(update(SystemConfig).where(SystemConfig.id == 1).values(zombie_tenant_days=days))
    await session.commit()
    await message.answer(f"✅ 修改成功！僵尸租户清理阈值已更新为 <b>{days} 天</b>。", parse_mode="HTML")
    await state.clear()

# --- 生成卡密流程 ---
@admin_router.callback_query(F.data == "admin_tenant:gen_code")
async def generate_activation_code_start(call: CallbackQuery):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🤖 克隆机器人", callback_data="admin_gen_code:basic")],
        [InlineKeyboardButton(text="🔥 克隆 + 特价能量", callback_data="admin_gen_code:pro")]
    ])
    await call.message.edit_text("⚙️ <b>请选择您要生成的代理卡密套餐类型：</b>", reply_markup=kb, parse_mode="HTML")

@admin_router.callback_query(F.data.startswith("admin_gen_code:"))
async def generate_activation_code_type(call: CallbackQuery, state: FSMContext):
    code_type = call.data.split(":")[1]
    if code_type not in ("basic", "pro"):
        return await call.answer("❌ 非法卡密类型", show_alert=True)
    await state.update_data(code_type=code_type)
    await state.set_state(AdminConfigFSM.wait_activation_days)
    await call.message.edit_text("✍️ 请直接输入该激活码的有效天数（例如：30，发送 /cancel 取消）：")

@admin_router.message(AdminConfigFSM.wait_activation_days)
async def generate_activation_code_finish(message: Message, state: FSMContext, session: AsyncSession):
    if not message.text:
        return await message.answer("❌ 请输入大于 0 的纯数字天数，或发送 /cancel 取消。")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await message.answer("✅ 操作已取消。")
    try:
        duration_days = int(message.text.strip())
        if duration_days <= 0 or duration_days > 3650:
            raise ValueError
    except ValueError:
        return await message.answer("❌ 格式错误，请输入 1~3650 之间的纯数字天数！")

    data = await state.get_data()
    code_type = data.get("code_type", "basic")
    includes_special = (code_type == "pro")

    alphabet = string.ascii_uppercase + string.digits
    secure_random_str = ''.join(secrets.choice(alphabet) for _ in range(8))
    new_code_str = f"SAAS-VIP-{secure_random_str}"

    session.add(ActivationCode(code=new_code_str, duration_days=duration_days, includes_special_energy=includes_special))
    await session.commit()

    privilege_text = "克隆 + 特价能量" if includes_special else "仅克隆"
    text = (
        "✅ <b>生成成功！</b>\n"
        f"🔑 激活码：<code>{new_code_str}</code>\n"
        f"📦 包含特权：{privilege_text}\n"
        f"⏱️ 有效期：{duration_days} 天\n\n"
        "<i>请将此激活码发送给您的代理客户。\n向机器人发送 /activate 完成自助挂载。</i>"
    )
    await message.answer(text, parse_mode="HTML")
    await state.clear()

# --- 提现与财务管理附属 ---
# ----------------- 🏆 租户(代理)利润排行榜 (带封禁状态显示) -----------------
@admin_router.callback_query(F.data == "admin_tenant_list_profit")
async def list_tenant_profit(call: CallbackQuery, session: AsyncSession):
    stmt = select(Tenant).order_by(Tenant.profit_balance.desc()).limit(15)
    tenants = (await session.scalars(stmt)).all()
    
    if not tenants:
        return await call.message.answer("暂无代理数据。")
        
    msg = "🏆 <b>租户(代理)利润排行榜 (Top 15)</b>\n━━━━━━━━━━━━━━━━━━\n"
    for i, t in enumerate(tenants, 1):
        # 💡 优先判断是否被人工封禁
        if getattr(t, "is_banned", False):
            status = "🚫(封禁)"
        else:
            status = "🟢" if t.is_active else "🔴(冻结)"
            
        msg += f"{i}. <b>系统ID</b>: <code>{t.id}</code> (TG: <code>{t.owner_tg_id}</code>) {status} | 利润: <code>{format_amount(t.profit_balance)}</code> TRX\n"
    
    msg += "━━━━━━━━━━━━━━━━━━\n<i>提示：手工调账或封禁时，输入系统ID或TG ID均可识别。</i>"
    await call.message.answer(msg, parse_mode="HTML")
    await call.answer()
# ----------------- 🏦 租户充值本金排行榜 (带封禁状态显示) -----------------
@admin_router.callback_query(F.data == "admin_fin_tenant_ranks")
async def list_tenant_balance(call: CallbackQuery, session: AsyncSession):
    stmt = select(Tenant).order_by(Tenant.deposit_balance.desc()).limit(15)
    tenants = (await session.scalars(stmt)).all()
    
    if not tenants:
        return await call.message.answer("暂无代理数据。")
        
    msg = "🏦 <b>租户充值本金排行榜 (Top 15)</b>\n━━━━━━━━━━━━━━━━━━\n"
    for i, t in enumerate(tenants, 1):
        # 💡 优先判断是否被人工封禁
        if getattr(t, "is_banned", False):
            status = "🚫(封禁)"
        else:
            status = "🟢" if t.is_active else "🔴(冻结)"
            
        msg += f"{i}. <b>系统ID</b>: <code>{t.id}</code> (TG: <code>{t.owner_tg_id}</code>) {status} | 本金: <code>{format_amount(t.deposit_balance)}</code> TRX\n"
        
    msg += "━━━━━━━━━━━━━━━━━━\n<i>提示：手工调账或封禁时，输入系统ID或TG ID均可识别。</i>"
    await call.message.answer(msg, parse_mode="HTML")
    await call.answer()

# ----------------- ⏳ 待处理提现审核大厅 (前5条独立工单卡片) -----------------
@admin_router.callback_query(F.data == "admin_fin_pending_wd")
async def fetch_pending_withdraw(call: CallbackQuery, session: AsyncSession):
    # 批量查询前 5 条 PENDING 的工单，按时间升序（先申请先处理）
    stmt = select(WithdrawOrder).where(WithdrawOrder.status == 'PENDING').order_by(WithdrawOrder.created_at.asc()).limit(5)
    orders = (await session.scalars(stmt)).all()
    
    if not orders:
        return await call.answer("🎉 太棒了，当前没有任何待处理的提现工单！", show_alert=True)
    
    # 删掉上一级的菜单，使大厅显得更清爽
    try:
        await call.message.delete()
    except Exception:
        pass

    # 遍历生成独立的工单卡片
    for order in orders:
        text = (
            "⏳ <b>待处理提现审核</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"🔖 <b>订单 ID</b>：<code>{order.id}</code>\n"
            f"🏦 <b>申请租户</b>：Tenant ID <code>{order.tenant_id}</code>\n"
            f"💰 <b>提现金额</b>：<b>{format_amount(order.amount)} TRX</b>\n"
            f"📥 <b>目标地址</b>：\n<code>{order.target_address}</code>\n"
            f"📅 <b>申请时间</b>：{order.created_at.strftime('%Y-%m-%d %H:%M:%S')}\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "请线下转账后点击【确认已打款】；若信息有误请点击【驳回】（资金将退回）。"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ 确认已打款", callback_data=f"admin_wd_action:approve:{order.id}")],
            [InlineKeyboardButton(text="❌ 驳回并退回", callback_data=f"admin_wd_action:reject:{order.id}")]
        ])
        await call.message.answer(text, reply_markup=kb, parse_mode="HTML")

# ----------------- ⚖️ 提现审核与自动平账核心回调 (FOR UPDATE 行锁 + 原子退款，修复 F-10) -----------------
@admin_router.callback_query(F.data.startswith("admin_wd_action:"))
async def handle_withdraw_action(call: CallbackQuery, session: AsyncSession):
    from services.order_allocator import process_withdraw_decision_atomic

    parts = call.data.split(":")
    if len(parts) != 3 or not parts[2].isdigit():
        return await call.answer("❌ 参数非法。", show_alert=True)
    action = parts[1]
    order_id = int(parts[2])

    try:
        res = await process_withdraw_decision_atomic(
            session,
            order_id=order_id,
            action=action,
            operator_id=call.from_user.id,
        )
        if not res.get("ok"):
            await session.rollback()
            return await call.answer(res.get("error", "❌ 处理失败。"), show_alert=True)
        await session.commit()
    except Exception as e:
        await session.rollback()
        logging.error("❌ [Admin] 提现审核订单 #%s 提交异常: %s", order_id, e, exc_info=True)
        return await call.answer("❌ 数据库执行事务错误，已安全回滚。", show_alert=True)

    amount = res["amount"]
    owner_tg_id = res["owner_tg_id"]

    if action == "approve":
        try:
            await call.message.edit_text(
                f"✅ <b>工单 #{order_id} 已标记为打款完成。</b>\n"
                f"💸 已提现：<b>{format_amount(amount)}</b> TRX",
                parse_mode="HTML",
            )
        except Exception:
            pass
        notice = (
            f"🎉 <b>提现到账通知</b>\n\n"
            f"您提现的 <code>{format_amount(amount)}</code> TRX 已由财务打款至您的波场地址，请注意查收！"
        )
        try:
            await call.bot.send_message(chat_id=owner_tg_id, text=notice, parse_mode="HTML")
        except Exception:
            pass
    else:
        try:
            await call.message.edit_text(
                f"❌ <b>工单 #{order_id} 已驳回，资金已退回租户余额。</b>\n"
                f"💰 驳回金额：<b>{format_amount(amount)}</b> TRX",
                parse_mode="HTML",
            )
        except Exception:
            pass
        notice = (
            f"⚠️ <b>提现驳回通知</b>\n\n"
            f"您提现的 <code>{format_amount(amount)}</code> TRX 申请未通过。\n"
            f"<i>可能原因：提现地址存在风险、余额对账不平或网络异常。</i>\n\n"
            f"资金已全额原路退回至您的获利余额！"
        )
        try:
            await call.bot.send_message(chat_id=owner_tg_id, text=notice, parse_mode="HTML")
        except Exception:
            pass

    await call.answer()


# ----------------- 🧾 发货人工确认大厅 -----------------
@admin_router.callback_query(F.data == "admin_fin_manual_review")
async def fetch_manual_review_orders(call: CallbackQuery, session: AsyncSession):
    stmt = (
        select(EnergyOrder)
        .where(EnergyOrder.status == 'MANUAL_REVIEW')
        .order_by(EnergyOrder.created_at.asc())
        .limit(5)
    )
    orders = (await session.scalars(stmt)).all()

    if not orders:
        return await call.answer("当前没有需要人工确认的发货订单。", show_alert=True)

    try:
        await call.message.delete()
    except Exception:
        pass

    for order in orders:
        text = (
            "🧾 <b>发货人工确认</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"🔖 <b>订单 ID</b>：<code>{order.id}</code>\n"
            f"🏦 <b>租户 ID</b>：<code>{order.tenant_id}</code>\n"
            f"👤 <b>用户 ID</b>：<code>{order.user_id or '无'}</code>\n"
            f"📦 <b>订单类型</b>：<code>{order.order_type}</code>\n"
            f"💰 <b>扣款金额</b>：<b>{format_amount(order.total_user_deducted)} TRX</b>\n"
            f"📥 <b>目标地址</b>：\n<code>{order.target_address}</code>\n"
            f"📅 <b>创建时间</b>：{order.created_at.strftime('%Y-%m-%d %H:%M:%S') if order.created_at else '未知'}\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "请先到 Netts/链上核对真实发货结果，再选择处理动作。"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ 确认已成功", callback_data=f"admin_energy_review:success:{order.id}")],
            [InlineKeyboardButton(text="❌ 确认失败并退款", callback_data=f"admin_energy_review:refund:{order.id}")]
        ])
        await call.message.answer(text, reply_markup=kb, parse_mode="HTML")

    await call.answer()


@admin_router.callback_query(F.data.startswith("admin_energy_review:"))
async def handle_energy_review_action(call: CallbackQuery, session: AsyncSession):
    from services.energy_service import resolve_manual_review_order

    parts = call.data.split(":")
    if len(parts) != 3:
        return await call.answer("参数错误。", show_alert=True)

    action = parts[1]
    try:
        order_id = int(parts[2])
    except ValueError:
        return await call.answer("订单编号非法。", show_alert=True)

    try:
        result = await resolve_manual_review_order(
            session,
            order_id=order_id,
            action=action,
            operator_id=call.from_user.id,
        )
        if not result.get("ok"):
            await session.rollback()
            return await call.answer(result.get("error", "处理失败。"), show_alert=True)

        await session.commit()
    except Exception as e:
        await session.rollback()
        logging.error("❌ [Admin] 人工复核订单 #%s 提交失败: %s", order_id, e, exc_info=True)
        return await call.answer("处理失败，已回滚，请稍后重试。", show_alert=True)

    if action == "success":
        try:
            await call.message.edit_text(
                f"✅ <b>订单 #{order_id} ({result['order_type']}) 已确认成功。</b>\n"
                f"状态已更新为 <code>SUCCESS</code>。",
                parse_mode="HTML",
            )
        except Exception:
            pass
        await call.answer("已确认成功。")
        return

    refund_amount = result.get("refund_amount", Decimal("0"))
    refund_target = result.get("refund_target")
    if refund_target == "user_balance":
        summary_line = f"💰 已退回散客余额：<b>{format_amount(refund_amount)} TRX</b>"
    elif refund_target == "tenant_deposit":
        summary_line = f"💰 已退回代理进货本金：<b>{format_amount(refund_amount)} TRX</b>"
    else:
        summary_line = "ℹ️ 全局直营订单已标记为 <code>FAILED_SILENT</code>，如需退还链上买家请线下处理。"

    try:
        await call.message.edit_text(
            f"❌ <b>订单 #{order_id} ({result['order_type']}) 已确认失败并处理完成。</b>\n{summary_line}",
            parse_mode="HTML",
        )
    except Exception:
        pass

    notify = result.get("notify")
    if notify:
        try:
            if notify["channel"] == "sub_bot":
                from bot_manager import bot_manager
                sub_info = bot_manager._running_bots.get(notify["tenant_id"])
                if sub_info:
                    sub_bot = sub_info[0]
                    await sub_bot.send_message(
                        chat_id=notify["tg_user_id"],
                        text=(
                            "⚠️ <b>订单人工核对完成</b>\n\n"
                            f"您的能量订单 #{order_id} 已确认发货失败，"
                            f"<code>{format_amount(notify['amount'])}</code> TRX 已退回账户余额。"
                        ),
                        parse_mode="HTML",
                    )
                else:
                    logging.warning(
                        "⚠️ [Admin] 租户 #%s 子机器人未运行，无法向散客 %s 发送退款通知。",
                        notify["tenant_id"],
                        notify["tg_user_id"],
                    )
            elif notify["channel"] == "master_bot":
                await call.bot.send_message(
                    chat_id=notify["tg_user_id"],
                    text=(
                        "⚠️ <b>特价直转订单人工核对完成</b>\n\n"
                        f"订单 #{order_id} 已确认发货失败，扣除的进货本金 "
                        f"<code>{format_amount(notify['amount'])}</code> TRX 已退回您的本金账户。"
                    ),
                    parse_mode="HTML",
                )
        except Exception as notify_err:
            logging.warning("⚠️ [Admin] 人工退款通知发送失败 (order #%s): %s", order_id, notify_err)

    await call.answer("处理完成。")

# =====================================================================
# ==================== 5. 封禁、调账与底层成本动态调节 ====================
# =====================================================================

# ----------------- 🚫 租户封禁/解封闭环 -----------------
@admin_router.callback_query(F.data == "admin_toggle_ban_tenant")
async def trigger_toggle_ban_tenant(call: CallbackQuery, state: FSMContext):
    await state.set_state(AdminConfigFSM.wait_ban_tenant_id)
    await call.message.answer("✏️ 请输入需要 <b>封禁/解封</b> 的租户 Telegram ID：", parse_mode="HTML")
    await call.answer()

# ----------------- 🚫 租户封禁/解封步骤 1：输入校验与内存暂存 -----------------
@admin_router.message(AdminConfigFSM.wait_ban_tenant_id)
async def process_ban_tenant_id(message: Message, state: FSMContext, session: AsyncSession):
    if not message.text:
        return await message.answer("❌ 格式错误！请输入合法的纯数字 ID（系统ID 或 TG ID），或发送 /cancel 取消：")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await message.answer("✅ 操作已取消。")
    try:
        input_val = int(message.text.strip())
    except ValueError:
        return await message.answer("❌ 格式错误！请输入合法的纯数字 ID（系统ID 或 TG ID）：")

    try:
        tenant = await session.scalar(
            select(Tenant).where((Tenant.id == input_val) | (Tenant.owner_tg_id == input_val))
        )
        if not tenant:
            await message.answer("❌ 数据库中未找到该租户，请确认您输入的【系统 ID】或【Telegram ID】是否正确！")
            await state.clear()
            return

        await state.update_data(
            target_tenant_id=tenant.id,
            target_owner_tg_id=tenant.owner_tg_id,
        )

        status_text = "🔴 已封禁限制" if getattr(tenant, "is_banned", False) else "🟢 正常使用中"

        text = (
            "🎯 <b>已成功识别租户数据</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"🔹 <b>系统数据库 ID</b>：<code>{tenant.id}</code>\n"
            f"🔹 <b>Telegram 账号 ID</b>：<code>{tenant.owner_tg_id}</code>\n"
            f"🔹 <b>当前系统状态</b>：<b>{status_text}</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "⚠️ <b>请选择您要执行的风控意图：</b>"
        )

        kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="🚫 封禁此租户", callback_data=f"admin_exec_ban:ban:{tenant.id}"),
                InlineKeyboardButton(text="✅ 解禁此租户", callback_data=f"admin_exec_ban:unban:{tenant.id}")
            ],
            [InlineKeyboardButton(text="🗑️ 彻底删除此租户", callback_data=f"admin_exec_delete_ask:{tenant.id}")],
            [InlineKeyboardButton(text="↩️ 取消操作", callback_data=f"admin_exec_ban:cancel:{tenant.id}")]
        ])

        await message.answer(text, reply_markup=kb, parse_mode="HTML")

    except Exception as e:
        logging.error("❌ [Admin] 检索租户风控数据异常: %s", e, exc_info=True)
        await message.answer("❌ 系统检索异常，请稍后重试。")
        await state.clear()


# ----------------- 💸 手工资金调账 -----------------
@admin_router.callback_query(F.data == "admin_manual_adjust_balance")
async def trigger_adjust_balance(call: CallbackQuery, state: FSMContext):
    await state.set_state(AdminConfigFSM.wait_adjust_tg_id)
    await call.message.answer("✏️ 第一步：请输入需要调账的租户 Telegram ID（发送 /cancel 取消）：")
    await call.answer()


@admin_router.message(AdminConfigFSM.wait_adjust_tg_id)
async def process_adjust_tg_id(message: Message, state: FSMContext, session: AsyncSession):
    if not message.text:
        return await message.answer("❌ 格式错误！请输入合法的纯数字 ID（系统ID 或 TG ID），或发送 /cancel 取消：")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await message.answer("✅ 操作已取消。")
    try:
        input_val = int(message.text.strip())
    except ValueError:
        return await message.answer("❌ 格式错误！请输入合法的纯数字 ID（系统ID 或 TG ID）：")

    tenant = await session.scalar(
        select(Tenant).where((Tenant.id == input_val) | (Tenant.owner_tg_id == input_val))
    )
    if not tenant:
        await message.answer("❌ 数据库中未找到该租户，请确认您输入的【系统 ID】或【Telegram ID】是否正确！")
        await state.clear()
        return

    await state.update_data(adjust_tg_id=tenant.owner_tg_id, adjust_tenant_id=tenant.id)
    await state.set_state(AdminConfigFSM.wait_adjust_type)

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ 增加本金余额", callback_data="admin_adj_type:add"),
         InlineKeyboardButton(text="➖ 扣除本金余额", callback_data="admin_adj_type:sub")]
    ])
    await message.answer(
        f"⚙️ 租户 <code>{tenant.owner_tg_id}</code> (系统ID: {tenant.id}) 当前本金：<b>{format_amount(tenant.deposit_balance)} TRX</b>\n"
        "请选择调账类型：",
        reply_markup=kb,
        parse_mode="HTML",
    )


@admin_router.callback_query(F.data.startswith("admin_adj_type:"))
async def process_adjust_type(call: CallbackQuery, state: FSMContext):
    adj_type = call.data.split(":")[1]
    if adj_type not in ("add", "sub"):
        return await call.answer("❌ 非法调账类型。", show_alert=True)
    await state.update_data(adjust_type=adj_type)
    await state.set_state(AdminConfigFSM.wait_adjust_amount)

    type_text = "增加" if adj_type == "add" else "扣除"
    await call.message.edit_text(f"✏️ 请输入要<b>{type_text}</b>的本金金额 (TRX)，发送 /cancel 取消：", parse_mode="HTML")
    await call.answer()


@admin_router.message(AdminConfigFSM.wait_adjust_amount)
async def process_adjust_amount(message: Message, state: FSMContext, session: AsyncSession):
    from utils.audit import record_balance_audit

    if not message.text:
        return await message.answer("❌ 金额格式错误！请输入大于 0 的有效数字，或发送 /cancel 取消：")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await message.answer("✅ 操作已取消。")
    try:
        amount = parse_money(message.text, allow_zero=False, max_decimals=6, max_value=Decimal("100000000"))
    except ValueError:
        return await message.answer("❌ 金额格式错误！请输入大于 0 且最多 6 位小数的有效数字：")

    data = await state.get_data()
    tg_id = data.get("adjust_tg_id")
    adj_type = data.get("adjust_type")

    try:
        # 行锁锁定租户行并同事务写入不可篡改账变审计流水 (F-29 / M-05)
        tenant = await session.scalar(
            select(Tenant)
            .where(Tenant.owner_tg_id == tg_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if not tenant:
            await session.rollback()
            await message.answer("❌ 调账失败：租户不存在！")
            await state.clear()
            return

        before = Decimal(str(tenant.deposit_balance or 0))
        if adj_type == "add":
            delta = amount
            after = before + amount
            stmt = update(Tenant).where(Tenant.id == tenant.id).values(deposit_balance=Tenant.deposit_balance + amount)
            change_text = f"+{format_amount(amount)}"
        else:
            if before < amount:
                await session.rollback()
                await message.answer("❌ 调账失败：租户本金余额不足以完成扣款！")
                await state.clear()
                return
            delta = -amount
            after = before - amount
            stmt = update(Tenant).where(Tenant.id == tenant.id, Tenant.deposit_balance >= amount).values(deposit_balance=Tenant.deposit_balance - amount)
            change_text = f"-{format_amount(amount)}"

        result = await session.execute(stmt)
        if result.rowcount == 0:
            await session.rollback()
            await message.answer("❌ 调账失败：租户不存在或本金余额不足以完成扣款！")
            await state.clear()
            return

        record_balance_audit(
            session,
            operator_type="admin",
            operator_id=message.from_user.id if message.from_user else None,
            tenant_id=tenant.id,
            account_type="TENANT_DEPOSIT",
            delta_amount=delta,
            balance_before=before,
            balance_after=after,
            ref_order_type="MANUAL_ADJUST",
            ref_order_id=None,
            reason=f"超管手工调账 ({change_text} TRX)",
        )
        await session.commit()
        await state.clear()

        try:
            notification = f"🔔 <b>后台账目变动通知</b>\n\n系统管理员对您的账户进行了手工调账。\n🔹 资金变动：<code>{change_text}</code> TRX\n🔹 请知悉！"
            await message.bot.send_message(chat_id=tg_id, text=notification, parse_mode="HTML")
            notice_status = "且租户已成功收到变动提醒"
        except Exception:
            notice_status = "但由于其未启动母平台机器人导致通知未直接送达"

        await message.answer(f"✅ <b>手工调账成功！</b>\n\n租户: <code>{tg_id}</code>\n变动: <b>{change_text} TRX</b>\n{notice_status}。", parse_mode="HTML")
        await admin_menu_finance(message, session, state)

    except Exception as e:
        await session.rollback()
        logging.error("❌ [Admin] 手工调账异常: %s", e, exc_info=True)
        await message.answer("❌ 数据库操作异常，已安全回滚。")
        await state.clear()


# ----------------- 🔄 一键手动同步 Netts 底价 (释放连接池后再执行外部 HTTP，修复 F-18) -----------------
@admin_router.callback_query(F.data == "admin_sync_netts_price")
async def manual_sync_netts_price(call: CallbackQuery, session: AsyncSession, state: FSMContext):
    from models import AsyncSessionLocal
    from tasks import fetch_netts_prices

    # 先释放中间件持有的数据库连接，再发起上游 Netts HTTP 请求
    try:
        await session.close()
    except Exception:
        pass

    try:
        prices = await fetch_netts_prices()
        if prices is None:
            await call.answer("⚠️ 同步失败：请求上游数据异常，请查看日志。", show_alert=True)
            return

        netts_65k, netts_131k = prices
        async with AsyncSessionLocal() as write_session:
            await write_session.execute(
                update(SystemConfig)
                .where(SystemConfig.id == 1)
                .values(netts_cost_65k=netts_65k, netts_cost_131k=netts_131k)
            )
            await write_session.commit()

            config = await write_session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
            draw_65k = config.base_cost_65k or Decimal("0.00")
            draw_131k = config.base_cost_131k or Decimal("0.00")

            await call.answer(
                f"✅ 手动同步进货价成功(只进不舍)！\n\n"
                f"🔋 65K 能量财务链路：\n"
                f"├─ 进货成本: {netts_65k:.2f} TRX\n"
                f"├─ 平台抽水: {draw_65k:.2f} TRX\n"
                f"└─ 代理拿货价: {format_amount(netts_65k + draw_65k)} TRX\n\n"
                f"🔋 131K 能量财务链路：\n"
                f"├─ 进货成本: {netts_131k:.2f} TRX\n"
                f"├─ 平台抽水: {draw_131k:.2f} TRX\n"
                f"└─ 代理拿货价: {format_amount(netts_131k + draw_131k)} TRX",
                show_alert=True,
            )
            await admin_menu_pricing(call, write_session, state)
    except Exception as e:
        logging.error("❌ [Admin] 手动同步 Netts 底价异常: %s", e, exc_info=True)
        await call.answer("❌ 同步异常，请查看后台日志。", show_alert=True)


# ----------------- 🚫 租户封禁/解封步骤 2：按回调显式 tenant_id 原子流转 (修复 F-24) -----------------
@admin_router.callback_query(F.data.startswith("admin_exec_ban:"))
async def process_ban_confirmation(call: CallbackQuery, state: FSMContext, session: AsyncSession):
    from bot_manager import bot_manager
    from utils.crypto import TokenDecryptionError, secret_manager
    from utils.time_utils import utc_now

    parts = call.data.split(":")
    if len(parts) < 2:
        return await call.answer("❌ 参数错误。", show_alert=True)
    action = parts[1]

    if action == "cancel":
        await state.clear()
        await call.message.edit_text("↩️ <b>操作已取消</b>\n未对租户状态进行任何修改。", parse_mode="HTML")
        return await call.answer()

    if len(parts) != 3 or not parts[2].isdigit():
        return await call.answer("⚠️ 该风控卡片已过期，请重新检索目标租户。", show_alert=True)
    tenant_id = int(parts[2])

    try:
        tenant = await session.scalar(
            select(Tenant)
            .where(Tenant.id == tenant_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if not tenant:
            await state.clear()
            return await call.answer("❌ 操作失败：该租户数据已被删除！", show_alert=True)

        owner_tg_id = tenant.owner_tg_id

        if action == "ban":
            if getattr(tenant, "is_banned", False):
                await call.answer("⚠️ 该租户此前已处于封禁状态，无需重复封禁！", show_alert=True)
                await call.message.edit_text(f"⚠️ 租户 <code>{owner_tg_id}</code> (ID: {tenant_id}) 此前已是封禁状态。", parse_mode="HTML")
                await state.clear()
                return

            tenant.is_banned = True
            tenant.is_active = False
            await session.commit()
            await bot_manager.unmount_bot(tenant_id)
            msg_result = (
                f"❌ <b>强行封禁成功！</b>\n\n"
                f"租户 <code>{owner_tg_id}</code> (系统ID: {tenant_id}) 已被封禁，状态已冻结且子机器人已立即下线！"
            )

        elif action == "unban":
            if not getattr(tenant, "is_banned", False):
                await call.answer("⚠️ 该租户当前处于正常状态，无需重复解封！", show_alert=True)
                await call.message.edit_text(f"⚠️ 租户 <code>{owner_tg_id}</code> (ID: {tenant_id}) 当前状态正常。", parse_mode="HTML")
                await state.clear()
                return

            tenant.is_banned = False
            should_mount = bool(tenant.expire_time and tenant.expire_time > utc_now())
            if should_mount:
                tenant.is_active = True
            bot_token_to_mount = tenant.bot_token
            await session.commit()
            if should_mount and bot_token_to_mount:
                try:
                    plain_tok = secret_manager.decrypt_secret(bot_token_to_mount)
                    if plain_tok:
                        await bot_manager.mount_bot(tenant_id, plain_tok)
                except TokenDecryptionError as dec_err:
                    logging.critical("🚨 [Admin] 解封租户 #%s 时 Token 解密失败: %s", tenant_id, dec_err)
            msg_result = (
                f"🟢 <b>解除封禁成功！</b>\n\n"
                f"租户 <code>{owner_tg_id}</code> (系统ID: {tenant_id}) 限制已解除"
                f"{'，子机器人已重新上线。' if should_mount else '（当前套餐已过期，续费后将重新上线）。'}"
            )
        else:
            return await call.answer("❌ 未知风控动作。", show_alert=True)

        await state.clear()
        await call.message.edit_text(msg_result, parse_mode="HTML")
        await call.answer("风控意图执行完毕")

    except Exception as e:
        await session.rollback()
        logging.error("❌ [Admin] 封禁/解封租户 #%s 异常: %s", tenant_id, e, exc_info=True)
        await call.answer("❌ 事务提交异常，已安全回滚。", show_alert=True)
        await state.clear()


# =====================================================================
# 新增两步确认安全删除租户（防错删其他租户与未结清资金，修复 F-24）
# =====================================================================
@admin_router.callback_query(F.data.startswith("admin_exec_delete_ask:"))
async def ask_delete_tenant(call: CallbackQuery, session: AsyncSession):
    parts = call.data.split(":")
    if len(parts) != 2 or not parts[1].isdigit():
        return await call.answer("⚠️ 参数非法，请重新检索租户。", show_alert=True)
    tenant_id = int(parts[1])

    tenant = await session.get(Tenant, tenant_id)
    if not tenant:
        return await call.answer("❌ 该租户不存在或已被删除。", show_alert=True)

    user_bal_sum = await session.scalar(
        select(func.coalesce(func.sum(User.balance), 0)).where(User.tenant_id == tenant_id)
    ) or Decimal("0")
    pending_wd = await session.scalar(
        select(func.count(WithdrawOrder.id)).where(
            WithdrawOrder.tenant_id == tenant_id, WithdrawOrder.status == "PENDING"
        )
    ) or 0
    open_energy = await session.scalar(
        select(func.count(EnergyOrder.id)).where(
            EnergyOrder.tenant_id == tenant_id,
            EnergyOrder.status.in_(["PROCESSING", "MANUAL_REVIEW"]),
        )
    ) or 0

    blockers = []
    if Decimal(str(tenant.deposit_balance or 0)) > 0:
        blockers.append(f"进货本金余额 {format_amount(tenant.deposit_balance)} TRX")
    if Decimal(str(tenant.profit_balance or 0)) > 0:
        blockers.append(f"未提现利润 {format_amount(tenant.profit_balance)} TRX")
    if Decimal(str(user_bal_sum)) > 0:
        blockers.append(f"名下散客总余额 {format_amount(user_bal_sum)} TRX")
    if pending_wd > 0:
        blockers.append(f"{pending_wd} 笔待审核提现单")
    if open_energy > 0:
        blockers.append(f"{open_energy} 笔在途/待核对能量订单")

    if blockers:
        await call.message.edit_text(
            f"🚫 <b>禁止删除租户 #{tenant.id} (TG: <code>{tenant.owner_tg_id}</code>)</b>\n\n"
            f"检测到以下未结清资金或活跃工单，为防止账目丢失，请先清零/处理后再删除（可先封禁下线）：\n"
            + "\n".join(f"• {b}" for b in blockers),
            parse_mode="HTML",
        )
        return await call.answer("存在未结清资金/订单，已阻止删除", show_alert=True)

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⚠️ 确认永久删除此租户", callback_data=f"admin_exec_delete_confirm:{tenant.id}")],
        [InlineKeyboardButton(text="↩️ 取消操作", callback_data=f"admin_exec_ban:cancel:{tenant.id}")],
    ])
    await call.message.edit_text(
        f"⚠️ <b>二次确认：永久删除租户 #{tenant.id}</b>\n\n"
        f"🔹 Telegram ID：<code>{tenant.owner_tg_id}</code>\n"
        f"🔹 资金与在途订单核查：<b>全部已清零</b>\n\n"
        f"删除后不可恢复，其子机器人将立即下线。确认继续？",
        reply_markup=kb,
        parse_mode="HTML",
    )
    await call.answer()


@admin_router.callback_query(F.data.startswith("admin_exec_delete_confirm:"))
async def process_delete_tenant(call: CallbackQuery, state: FSMContext, session: AsyncSession):
    from bot_manager import bot_manager

    parts = call.data.split(":")
    if len(parts) != 2 or not parts[1].isdigit():
        return await call.answer("❌ 参数非法。", show_alert=True)
    tenant_id = int(parts[1])

    try:
        tenant = await session.scalar(
            select(Tenant)
            .where(Tenant.id == tenant_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if not tenant:
            await state.clear()
            return await call.answer("❌ 删除失败：该租户数据已被清理！", show_alert=True)

        # 再次在行锁内复核未结清资金与活跃订单，防止确认间隔期间出现新账
        user_bal_sum = await session.scalar(
            select(func.coalesce(func.sum(User.balance), 0)).where(User.tenant_id == tenant_id)
        ) or Decimal("0")
        pending_wd = await session.scalar(
            select(func.count(WithdrawOrder.id)).where(
                WithdrawOrder.tenant_id == tenant_id, WithdrawOrder.status == "PENDING"
            )
        ) or 0
        open_energy = await session.scalar(
            select(func.count(EnergyOrder.id)).where(
                EnergyOrder.tenant_id == tenant_id,
                EnergyOrder.status.in_(["PROCESSING", "MANUAL_REVIEW"]),
            )
        ) or 0
        if (
            Decimal(str(tenant.deposit_balance or 0)) > 0
            or Decimal(str(tenant.profit_balance or 0)) > 0
            or Decimal(str(user_bal_sum)) > 0
            or pending_wd > 0
            or open_energy > 0
        ):
            await session.rollback()
            return await call.answer("🚫 租户存在未结清余额或活跃订单，已拒绝删除！", show_alert=True)

        owner_tg_id = tenant.owner_tg_id
        # 仅失效该租户名下未支付微充挂单，不碰其他租户数据
        await session.execute(
            update(MicroDepositOrder)
            .where(MicroDepositOrder.tenant_id == tenant_id, MicroDepositOrder.status == "PENDING")
            .values(status="EXPIRED")
        )
        await session.delete(tenant)
        await session.commit()
        await bot_manager.unmount_bot(tenant_id)
        await state.clear()

        msg_result = f"✅ <b>删除成功！</b>\n\n租户 <code>{owner_tg_id}</code> (系统ID: {tenant_id}) 的数据已安全清除，绑定的机器人已下线。"
        await call.message.edit_text(msg_result, parse_mode="HTML")
        await call.answer("租户数据与机器人销毁完毕")

    except Exception as e:
        await session.rollback()
        logging.error("❌ [Admin] 删除租户 #%s 异常: %s", tenant_id, e, exc_info=True)
        await call.answer("❌ 删除异常，已安全回滚。", show_alert=True)
        await state.clear()
        
