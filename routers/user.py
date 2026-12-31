# routers/user.py

import json
import random
import asyncio
from decimal import Decimal
from datetime import datetime, timedelta
from aiogram import Router, F
from aiogram.types import Message, CallbackQuery, KeyboardButton, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.utils.keyboard import ReplyKeyboardBuilder, InlineKeyboardBuilder
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from sqlalchemy.ext.asyncio import AsyncSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.state import State, StatesGroup
from filters.role import RoleFilter
from netts_api import delegate_energy
# 必须确保导入了 SaasOrder 和 SystemConfig
from models import SystemConfig, Tenant, User, UserReceiveAddress, MicroDepositOrder, EnergyOrder, SaaSOrder
# 导入您项目对应的模型与统一的主回复键盘构建器
from config import SAAS_BOT_URL
from keyboards.reply import build_user_main_keyboard
from sqlalchemy import select, desc, text
from tron_scanner import handle_balance_purchase
from tron_utils import is_valid_tron_address
import re  # 👈 追加这行：导入正则表达式模块
import logging
from sqlalchemy import text
import traceback

async def acquire_mysql_lock(session: AsyncSession, lock_name: str, timeout: int = 3) -> bool:
    """
    高并发 MySQL 悲观锁获取引擎 (SRE 级防抖版)
    """
    try:
        result = await session.execute(
            text("SELECT GET_LOCK(:name, :timeout)"), 
            {"name": lock_name, "timeout": timeout}
        )
        is_acquired = result.scalar() == 1
        if is_acquired:
            logging.info(f"🔒 [MySQL Lock] 成功获取底层防撞锁: {lock_name}")
        else:
            logging.warning(f"⚠️ [MySQL Lock] 获取锁失败(被其他排队进程占用): {lock_name}")
        return is_acquired
    except Exception as e:
        logging.error(f"❌ [MySQL Lock] 获取锁时发生致命异常: {e}")
        return False


async def release_mysql_lock(session: AsyncSession, lock_name: str) -> None:
    """
    高并发 MySQL 悲观锁释放引擎 (SRE 级探针版)
    """
    try:
        result = await session.execute(
            text("SELECT RELEASE_LOCK(:name)"), 
            {"name": lock_name}
        )
        res = result.scalar()
        if res == 1:
            logging.info(f"🔓 [MySQL Lock] 成功释放底层防撞锁: {lock_name}")
        elif res == 0:
            logging.error(f"🚨 [MySQL Lock 严重泄漏] 释放失败：当前连接未持有该锁！(大概率是因为在 commit/rollback 后调用导致连接回池): {lock_name}")
        else:
            logging.warning(f"⚠️ [MySQL Lock] 释放失败：该锁不存在: {lock_name}")
    except Exception as e:
        logging.error(f"❌ [MySQL Lock] 释放锁时发生异常: {e}")


# =========================================================
# 散客充值业务状态机定义
# =========================================================
class UserDepositFSM(StatesGroup):
    waiting_for_amount = State()
class UserAddressFSM(StatesGroup):
    waiting_for_address = State()
# =========================================================
# 散客充值 FSM 状态机 (10分钟尾数排重版)
# =========================================================
class TopUpFSM(StatesGroup):
    waiting_for_amount = State()
# =========================================================
# 克隆机器人 FSM 状态机
# =========================================================
class CloneBotFSM(StatesGroup):
    waiting_for_token = State()
# =========================================================
# 辅助函数：构建地址管理的内联键盘 (追加至 user.py 全局作用域中)
# =========================================================
def build_address_manage_keyboard(addresses: list, default_addr_id: int = None) -> InlineKeyboardMarkup:
    """构建地址管理的内联键盘 (悬浮按钮交互版)"""
    builder = InlineKeyboardBuilder()
    
    for addr in addresses:
        # 为了防止手机端按钮文字溢出难看，将 34 位地址缩略显示
        short_addr = f"{addr.address[:10]}...{addr.address[-6:]}"
        
        # 使用传入的 default_addr_id 进行比对，而不是 addr.is_default
        mark = "✅ " if addr.id == default_addr_id else ""
        btn_text = f"{mark}{short_addr}"
        
        # 将地址按钮和删除按钮放在同一排
        builder.row(
            InlineKeyboardButton(text=btn_text, callback_data=f"set_default_addr_{addr.id}"),
            InlineKeyboardButton(text="🗑️ 删除", callback_data=f"del_addr_{addr.id}")
        )
        
    # 如果地址不满 5 个，则在最下方显示添加按钮
    if len(addresses) < 5:
        builder.row(InlineKeyboardButton(text="➕ 添加新地址", callback_data="add_new_address"))
        
    return builder.as_markup()
# =========================================================
# 辅助函数：构建充值快捷金额内联键盘 (追加至 user.py 全局作用域)
# =========================================================
def build_topup_keyboard() -> InlineKeyboardMarkup:
    """构建充值金额选择键盘"""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="10 TRX", callback_data="topup_10"),
        InlineKeyboardButton(text="50 TRX", callback_data="topup_50"),
        InlineKeyboardButton(text="100 TRX", callback_data="topup_100")
    )
    builder.row(InlineKeyboardButton(text="✏️ 自定义金额", callback_data="topup_custom"))
    return builder.as_markup()
# =========================================================
# 辅助函数：特价能量多级继承与覆盖逻辑 (单一事实来源)
# =========================================================
def get_active_special_offer(sys_config, current_tenant):
    """
    返回: (show_special, special_address, price_65k, price_131k, duration_val)
    """
    show_special = False
    special_address = ""
    price_65k = 0.0
    price_131k = 0.0
    duration_val = "5m" # 默认/兜底均为 5分钟

    # 1. 超管全局兜底（💡 修复：剔除全局授权开关的误伤限制）
    g_65k = float(getattr(sys_config, 'special_base_cost_65k', 0.0) or 0.0)
    g_131k = float(getattr(sys_config, 'special_base_cost_131k', 0.0) or 0.0)
    g_addr = getattr(sys_config, 'global_special_address', "")

    # 只要超管设置了价格(>0)且填写了收款地址，全局特价即为开启状态！
    if (g_65k > 0 or g_131k > 0) and g_addr:
        show_special = True
        special_address = g_addr
        price_65k = g_65k
        price_131k = g_131k

    # 2. 租户自定义覆盖 (Override)
    if current_tenant and getattr(current_tenant, 'has_special_energy_right', False):
        t_65k = float(getattr(current_tenant, 'special_price_65k', 0.0) or 0.0)
        t_131k = float(getattr(current_tenant, 'special_price_131k', 0.0) or 0.0)
        t_addr = getattr(current_tenant, 'special_energy_address', "")

        # 只有当 VIP 租户真真切切地设置了自己的价格和地址时，才覆盖超管的兜底数据
        if (t_65k > 0 or t_131k > 0) and t_addr:
            show_special = True
            special_address = t_addr
            price_65k = t_65k
            price_131k = t_131k
            duration_val = getattr(current_tenant, "special_energy_duration", "1h")

    return show_special, special_address, price_65k, price_131k, duration_val
# =========================================================
# 核心工厂函数：生成独立 Router 实例，防止多 Bot 挂载冲突
# =========================================================
def get_user_router() -> Router:
    router = Router(name="user_router")

    # 放行所有权限，确保代理老板和超管测试时也能走通 C 端页面
    router.message.filter(RoleFilter(["user", "guest", "tenant", "admin"]))
    router.callback_query.filter(RoleFilter(["user", "guest", "tenant", "admin"]))

    # =========================================================
    # 模块 A：全局入口 (/start) 自动分流与伪卡片排版
    # =========================================================
    @router.message(StateFilter('*'), Command("start"))
    async def user_start(message: Message, current_tenant, state: FSMContext, session: AsyncSession, current_user=None):
        await state.clear()
        
        sys_config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
        
        # 场景 A - 访问的是【SaaS 母平台】 (没有命中子机器人租户数据)
        if not current_tenant:
            show_cs = getattr(sys_config, "show_customer_service", True)
            
            # 动态构建底部物理键盘
            reply_builder = ReplyKeyboardBuilder()
            reply_builder.row(KeyboardButton(text="🚀 立即开通/克隆我的机器人"))
            
            if show_cs:
                reply_builder.row(
                    KeyboardButton(text="📖 商业赚钱模式介绍"),
                    KeyboardButton(text="💁 联系官方客服")
                )
            else:
                reply_builder.row(KeyboardButton(text="📖 商业赚钱模式介绍"))
            
            reply_markup = reply_builder.as_markup(resize_keyboard=True, is_persistent=True)

            await message.answer(
                "👋 <b>欢迎来到波场能量全自动分销平台！</b>\n\n"
                "无需任何技术基础，一键克隆拥有属于您自己的全自动能量售卖机器人，轻松开启被动收入！\n\n"
                "👇 请使用下方菜单栏选择您需要的服务：",
                reply_markup=reply_markup, 
                parse_mode="HTML"
            )
            return

        # 场景 B - 访问的是【代理的克隆子机器人】 (展示 C 端消费菜单)
        tg_user = message.from_user
        
        # 自动注册：检测并初始化 C 端用户记录，保证账本数据完整
        if not current_user:
            current_user = await session.scalar(
                select(User).where(User.tenant_id == current_tenant.id, User.tg_user_id == tg_user.id)
            )
            if not current_user:
                current_user = User(
                    tenant_id=current_tenant.id,
                    tg_user_id=tg_user.id,
                    tg_first_name=tg_user.first_name,
                    balance=Decimal('0.00'),
                    total_orders=0,
                    total_spent_trx=Decimal('0.00')
                )
                session.add(current_user)
                await session.commit()
                await session.refresh(current_user)

        # 动态计算普通能量实时销售零售价
        netts_65k = Decimal(str(getattr(sys_config, 'netts_cost_65k', 0.0) or 0.0))
        netts_131k = Decimal(str(getattr(sys_config, 'netts_cost_131k', 0.0) or 0.0))
        draw_65k = Decimal(str(sys_config.base_cost_65k or 0.0))
        draw_131k = Decimal(str(sys_config.base_cost_131k or 0.0))
        
        agent_cost_65k = netts_65k + draw_65k
        agent_cost_131k = netts_131k + draw_131k
        markup_65k = Decimal(str(current_tenant.markup_65k or 0.0))
        markup_131k = Decimal(str(current_tenant.markup_131k or 0.0))
        
        price_65k_val_raw = agent_cost_65k + markup_65k
        price_131k_val_raw = agent_cost_131k + markup_131k
        
        # 双轨制特价隔离与兜底决策逻辑
        show_special = False
        special_address = ""
        show_65k = False
        show_131k = False
        
        if getattr(current_tenant, "has_special_energy_right", False):
            # 租户已开通特价功能
            show_65k = float(getattr(current_tenant, "special_price_65k", 0) or 0) > 0
            show_131k = float(getattr(current_tenant, "special_price_131k", 0) or 0) > 0
            if show_65k or show_131k:
                show_special = True
                special_address = getattr(current_tenant, "special_energy_address", "")
        else:
            # 租户未开通特价功能，由超管全局售价兜底
            is_global_enabled = getattr(sys_config, "is_special_energy_global_enabled", True)
            if is_global_enabled:
                show_65k = float(getattr(sys_config, "special_base_cost_65k", 0) or 0) > 0
                show_131k = float(getattr(sys_config, "special_base_cost_131k", 0) or 0) > 0
                if show_65k or show_131k:
                    show_special = True
                    special_address = getattr(sys_config, "global_special_address", "")

        # 提取账户与基准价格数据，保证显示没有多余的小数点和零
        user_balance = f"{float(getattr(current_user, 'balance', 0.0) or 0.0):g}"
        total_orders = int(getattr(current_user, "total_orders", 0) or 0)
        total_spent = f"{float(getattr(current_user, 'total_spent_trx', 0.0) or 0.0):g}"
        price_65k_val = f"{float(price_65k_val_raw):g}"
        price_131k_val = f"{float(price_131k_val_raw):g}"

        # 1. 动态构建特价费率的树状线条
        # =====================================================================
        # 🎯 核心逻辑：调用统一特价判断接口
        # =====================================================================
        show_special, special_address, spec_65k, spec_131k, dur_val = get_active_special_offer(sys_config, current_tenant)
        
        special_price_text = ""
        dur_cn = "5分钟" if dur_val == "5m" else "1小时"
        
        if show_special:
            if spec_65k > 0 and spec_131k > 0:
                special_price_text = (
                    f"\n├ 1️⃣ <b>免费转 1 笔 U (65K)</b>：{spec_65k:g} TRX"
                    f"\n├ 2️⃣ <b>免费转 2 笔 U (131K)</b>：{spec_131k:g} TRX"
                )
            elif spec_65k > 0:
                special_price_text = f"\n├ 1️⃣ <b>免费转 1 笔 U (65K)</b>：{spec_65k:g} TRX"
            elif spec_131k > 0:
                special_price_text = f"\n├ 2️⃣ <b>免费转 2 笔 U (131K)</b>：{spec_131k:g} TRX"

        # 2. 拼接 /start 完整欢迎语上半部分
        welcome_text = (
            "⚡️ <b>波场全自动能量分销系统</b>\n\n"
            "<b>👤 我的账户</b>\n"
            f"├ 昵称：{tg_user.first_name}\n"
            f"├ 编号：<code>{tg_user.id}</code>\n"
            f"├ 余额：{user_balance} TRX\n"
            f"└ 数据：{total_orders} 笔 | 共消费 {total_spent} TRX\n\n"
            
            "<b>💡 平台实时基准价</b>\n"
            f"├ 🟢 对方有 U：{float(price_65k_val):.2f} TRX / 笔\n"
            f"└ 🟡 对方无 U：{float(price_131k_val):.2f} TRX / 笔\n\n"
        )
        
        # 🥉 优先级 3：动态追加特价卡片区域 (如果 show_special 为 False，直接跳过不显示)
        if show_special and special_address:
            welcome_text += (
                "<b>💥 特价能量：</b>"
                f"{special_price_text}\n"
                "├ 📥 <b>使用教程</b>：转账对应数量的 TRX 到下面地址，链上确认后约 1 分钟自动派发能量，再转 U 不扣 TRX 手续费！\n"
                f"├ ⏱ <b>时效说明</b>：能量 <b>{dur_cn}</b> 内有效，到期自动收回。\n"
                "└ ✅ <b>能量租用地址 (点击自动复制)</b>：\n"
                f"<code>{special_address}</code>\n"
                "   <i>(链上固化确认后自动生效，约 1 分钟到账，静默下发不另提醒)</i>\n\n"
                "👇 💡 强烈建议您将此地址<b>【点击复制】</b>并保存至您的收藏夹，随时转账，确认后自动派发！\n\n"
            )
        # 获取用户默认绑定的接收地址 (同时严格校验 user_id 归属，防 IDOR)
        default_address = None
        if current_user and current_user.default_receive_address_id:
            default_address = await session.scalar(
                select(UserReceiveAddress).where(
                    UserReceiveAddress.id == current_user.default_receive_address_id,
                    UserReceiveAddress.user_id == current_user.id,
                )
            )
        
        # 收尾部分：地址与提示 (自动兼容绑定状态，无地址时不加 code 复制标签)
        if default_address:
            welcome_text += (
                "<b>📍 默认接收地址</b>\n"
                f"<code>{default_address.address}</code>\n\n"
            )
        else:
            welcome_text += (
                "<b>📍 默认接收地址</b>\n"
                "⚠️ 暂未绑定(请先点击下方📍 地址管理添加)\n\n"
            )
            
        welcome_text += "👇 请使用底部键盘选择所需服务："

        reply_markup = build_user_main_keyboard(show_special=show_special)
        await message.answer(welcome_text, reply_markup=reply_markup, parse_mode="HTML")

    # =========================================================
    # 模块 A2：“特价能量”底部回复菜单点击监听器 (独立展示特价面板)
    # =========================================================
    @router.message(StateFilter('*'), F.text == "🔥 特价能量")
    async def cmd_special_energy_handler(message: Message, current_tenant, state: FSMContext, session: AsyncSession, is_master_bot: bool = False):
        """
        独立响应“特价能量”按钮，仅展示纯净且对齐的特价卡片排版
        """
        await state.clear()
        
        if is_master_bot or not current_tenant:
            return  # 仅限子机器人调用，防御跨机器人越权
            
        sys_config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
        
        # 1. 统一调用核心判断逻辑
        show_special, special_address, spec_65k, spec_131k, dur_val = get_active_special_offer(sys_config, current_tenant)

        # 2. 拦截判定：如果当前环境该隐藏特价
        if not show_special or not special_address:
            await message.answer("❌ 抱歉，当前暂无正在进行的限时特价活动。")
            return

        # 3. 动态构建树状费率线条与时效文案 (已清理旧代码冗余)
        dur_cn = "5分钟" if dur_val == "5m" else "1小时"
        special_price_text = ""
        
        if spec_65k > 0 and spec_131k > 0:
            special_price_text = (
                f"\n├ 1️⃣ <b>免费转 1 笔 U (65K)</b>：{spec_65k:g} TRX"
                f"\n└ 2️⃣ <b>免费转 2 笔 U (131K)</b>：{spec_131k:g} TRX"
            )
        elif spec_65k > 0:
            special_price_text = f"\n└ 1️⃣ <b>免费转 1 笔 U (65K)</b>：{spec_65k:g} TRX"
        elif spec_131k > 0:
            special_price_text = f"\n└ 2️⃣ <b>免费转 2 笔 U (131K)</b>：{spec_131k:g} TRX"

        # 4. 组装并回复纯净特价卡片文案
        special_card_text = (
            "⚡️ <b>专属限时特价能量供应</b>\n\n"
            "<b>💥 特价能量：</b>"
            f"{special_price_text}\n"
            "├ 📥 <b>使用教程</b>：转账对应数量的 TRX 到下面地址，链上确认后约 1 分钟自动派发能量，再转 U 不扣 TRX 手续费！\n"
            f"├ ⏱ <b>时效说明</b>：能量 <b>{dur_cn}</b> 内有效，到期自动收回。\n"
            "└ ✅ <b>能量租用地址 (点击自动复制)</b>：\n"
            f"<code>{special_address}</code>\n"
            "   <i>(链上固化确认后自动生效，约 1 分钟到账，静默下发不另提醒)</i>\n\n"
            "👇 💡 强烈建议您将此地址<b>【点击复制】</b>并保存至您的收藏夹，随时转账，确认后自动派发！"
        )

        await message.answer(special_card_text, parse_mode="HTML")

    # =========================================================
    # 模块 B：母平台 - SaaS 购买流直接渲染（跳过中间分流菜单）
    # =========================================================
    @router.message(StateFilter('*'), F.text == "🚀 立即开通/克隆我的机器人")
    async def saas_clone_bot_handler(message: Message, current_tenant, session: AsyncSession):
        if current_tenant: 
            return # 仅限母平台触发
            
        sys_config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
        clone_fee_str = getattr(sys_config, "clone_fee_config", "{}")

        try:
            clone_data = json.loads(clone_fee_str)
        except Exception:
            clone_data = {"_is_open": True}

        # 1. 检查总平台克隆套餐开启状态
        is_open = clone_data.get("_is_open", True)
        if not is_open:
            return await message.answer("⚠️ 该克隆机器人套餐购买暂时暂停开放。")

        clone_pkgs = {k: v for k, v in clone_data.items() if k != "_is_open"}
        sorted_clone = sorted(clone_pkgs.keys(), key=lambda x: int(x) if str(x).isdigit() else 0)

        if not sorted_clone:
            return await message.answer("⚠️ <b>当前暂无可用的套餐数据，请联系客服。</b>", parse_mode="HTML")

        text = (
            "🛒 <b>请选择您要开通的商铺套餐：</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "✅ 独立专属数字分销商铺\n"
            "✅ 自定义高溢价，纯利 100% 归你\n"
            "✅ 对接全网极速低价能量池\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "👇 <b>请点击下方按钮选择：</b>"
        )
        
        kb_builder = InlineKeyboardBuilder()
        for day in sorted_clone:
            price = clone_pkgs[day]
            day_label = f"{day}天" if str(day).isdigit() else str(day)
            kb_builder.row(InlineKeyboardButton(
                text=f"💎 {day_label} 授权版 - {float(price):.1f} USDT", 
                callback_data=f"buy_pkg:clone:{day}"
            ))
        
        kb_builder.row(InlineKeyboardButton(text="❌ 关闭菜单", callback_data="close_saas_menu"))

        await message.answer(text, reply_markup=kb_builder.as_markup(), parse_mode="HTML")

    # 辅助拦截：处理 [❌ 关闭菜单] 动作
    @router.callback_query(F.data == "close_saas_menu")
    async def close_saas_menu_handler(call: CallbackQuery):
        await call.answer()
        try:
            await call.message.delete()
        except TelegramBadRequest:
            pass

    # 辅助拦截：返回套餐列表的回调逻辑
    # 🌟 修复：收银台一键平滑退回到最新极简套餐卡片
    @router.callback_query(F.data.startswith("saas_menu:"))
    async def saas_menu_category_handler(call: CallbackQuery, session: AsyncSession):
        await call.answer()  # 必须先响应，消除转圈状态
        
        parts = call.data.split(":")
        if len(parts) != 2:
            return
            
        pkg_type = parts[1]
        
        # 🛡️ 强制防越权拦截：若非克隆机器套餐，则直接关闭卡片（母平台C端不直接兜售特价插件）
        if pkg_type != "clone":
            try:
                await call.message.delete()
            except TelegramBadRequest:
                pass
            return

        sys_config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
        clone_fee_str = getattr(sys_config, "clone_fee_config", "{}")

        try:
            clone_data = json.loads(clone_fee_str)
        except Exception:
            clone_data = {"_is_open": True}

        # 检查开放购买状态
        is_open = clone_data.get("_is_open", True)
        if not is_open:
            return await call.answer("⚠️ 该克隆机器人套餐购买暂时暂停开放", show_alert=True)

        clone_pkgs = {k: v for k, v in clone_data.items() if k != "_is_open"}
        sorted_clone = sorted(clone_pkgs.keys(), key=lambda x: int(x) if str(x).isdigit() else 0)

        if not sorted_clone:
            try:
                await call.message.edit_text("⚠️ <b>当前暂无可用的套餐数据，请联系客服。</b>", parse_mode="HTML")
            except TelegramBadRequest:
                pass
            return

        # 100% 对齐主入口文本
        text = (
            "🛒 <b>请选择您要开通的商铺套餐：</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "✅ 独立专属数字分销商铺\n"
            "✅ 自定义高溢价，纯利 100% 归你\n"
            "✅ 对接全网极速低价能量池\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "👇 <b>请点击下方按钮选择：</b>"
        )
        
        kb_builder = InlineKeyboardBuilder()
        for day in sorted_clone:
            price = clone_pkgs[day]
            day_label = f"{day}天" if str(day).isdigit() else str(day)
            kb_builder.row(InlineKeyboardButton(
                text=f"💎 {day_label} 授权版 - {float(price):.1f} USDT", 
                callback_data=f"buy_pkg:clone:{day}"
            ))
        
        # 底部返回链路中，仅保留该关闭按钮，彻底抹除多余的旧版中间层分类提示
        kb_builder.row(InlineKeyboardButton(text="❌ 关闭菜单", callback_data="close_saas_menu"))

        try:
            # 采用 edit_text 和 edit_reply_markup 在原消息卡片上实现无缝平滑回退
            await call.message.edit_text(text, reply_markup=kb_builder.as_markup(), parse_mode="HTML")
        except TelegramBadRequest:
            pass

    # 3. 点击具体套餐购买，创建独立 SaaSOrder 订单并渲染收银台
    @router.callback_query(F.data.startswith("buy_pkg:"))
    async def saas_buy_pkg_callback(call: CallbackQuery, session: AsyncSession, is_master_bot: bool = False):
        if not is_master_bot:
            return await call.answer("❌ 仅可在母平台机器人中购买商铺授权。", show_alert=True)

        parts = call.data.split(":")
        if len(parts) != 3:
            return await call.answer()

        pkg_type = parts[1].strip()
        day = parts[2].strip()

        # 🛡️ 修复 F-12：buy_pkg 回调仅允许购买 clone 套餐；禁止非租户伪造 special 回调
        if pkg_type != "clone":
            return await call.answer("❌ 该入口仅支持克隆商铺授权，增值插件请从代理控制台购买。", show_alert=True)
        if day == "_is_open" or not day.isdigit() or int(day) <= 0:
            return await call.answer("❌ 非法的套餐参数。", show_alert=True)

        sys_config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
        config_str = getattr(sys_config, "clone_fee_config", "{}")
        pkg_name = "独立专属子机器人授权"

        try:
            fee_data = json.loads(config_str)
        except Exception:
            fee_data = {}

        if not fee_data.get("_is_open", True):
            return await call.answer("⚠️ 克隆机器人套餐购买暂时暂停开放。", show_alert=True)

        price = fee_data.get(day)
        if price is None:
            await call.answer("❌ 该套餐不存在或已下架，请重新选择。", show_alert=True)
            return

        try:
            base_usdt_price = Decimal(str(price))
            if not base_usdt_price.is_finite() or base_usdt_price <= 0:
                raise ValueError
        except Exception:
            return await call.answer("❌ 套餐价格配置异常，请联系管理员。", show_alert=True)

        day_label = f"{day}天" if str(day).isdigit() else str(day)

        try:
            if not sys_config or not sys_config.master_receive_address:
                await call.answer("❌ 平台未配置收款地址，请联系管理员！", show_alert=True)
                return

            master_address = sys_config.master_receive_address

            # 高并发防撞单：USDT 尾数碰撞拦截 (Batch 4 将升级为统一加锁分配器)
            pending_stmt = select(SaaSOrder.price).where(
                SaaSOrder.status == "PENDING",
                SaaSOrder.created_at >= datetime.utcnow() - timedelta(minutes=10),
            )
            pending_res = await session.execute(pending_stmt)
            used_prices = {Decimal(str(row[0])).quantize(Decimal("0.01")) for row in pending_res.all()}

            final_usdt_amount = base_usdt_price.quantize(Decimal("0.01"))
            for i in range(0, 100):
                step_amount = (base_usdt_price + Decimal("0.01") * i).quantize(Decimal("0.01"))
                if step_amount not in used_prices:
                    final_usdt_amount = step_amount
                    break

            new_saas_order = SaaSOrder(
                tg_user_id=call.from_user.id,
                order_type=pkg_type,
                days=str(day),
                price=final_usdt_amount,
                status="PENDING",
            )
            session.add(new_saas_order)
            await session.commit()

            cashier_text = (
                f"💵 <b>授权开通收银台 (USDT-TRC20)</b>\n\n"
                f"📋 <b>订单商品</b>：🤖 {pkg_name} ({day_label})\n"
                f"➖➖➖➖➖➖➖➖➖➖\n"
                f"💰 <b>请转账确切的 USDT 金额（必须包含尾数）：</b>\n"
                f"👉 <code>{final_usdt_amount}</code> <b>USDT</b>\n\n"
                f"📥 <b>官方 TRC20 收款地址：</b>\n"
                f"👉 <code>{master_address}</code>\n"
                f"➖➖➖➖➖➖➖➖➖➖\n"
                f"⚠️ <b>防掉单警告：</b>\n"
                f"必须使用 <b>TRC20</b> 网络，且必须转入带有小数点后的<b>精确金额</b>！转错金额将无法自动到账！\n\n"
                f"<i>⚡️ 链上确认入账后，系统将为您下发激活授权凭证，您即可一键兑换开通机器人！</i>"
            )

            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔙 返回套餐列表", callback_data=f"saas_menu:{pkg_type}")]
            ])

            await call.message.edit_text(cashier_text, reply_markup=kb, parse_mode="HTML")
            await call.answer()

        except Exception as err:
            await session.rollback()
            logging.error("❌ [User] 创建 SaaS 订单失败: %s", err, exc_info=True)
            await call.answer("❌ 系统异常，订单创建失败，请稍后重试。", show_alert=True)

    # 4. 底部键盘：商业赚钱模式介绍
    @router.message(StateFilter('*'), F.text == "📖 商业赚钱模式介绍")
    async def saas_business_intro_handler(message: Message, current_tenant):
        if current_tenant: return 

        intro_text = (
            "🌟 <b>【2026 蓝海暴利：全自动能量分销商铺】</b> 🌟\n\n"
            "还在苦苦寻找没有风险、躺着赚钱的副业吗？\n"
            "无需囤货、无需客服、无需技术代码，<b>一部手机即可轻松掌控属于你的 Web3 自动提款机！</b>\n\n"
            "⚙️ <b>核心赚钱逻辑揭秘：</b>\n\n"
            "🔸 <b>【全网超低拿货底价】</b>\n"
            "无缝对接 SaaS 母平台庞大的超级能量池，享有近乎成本的绝密批发价！\n\n"
            "🔸 <b>【自定义高溢价利润空间】</b>\n"
            "在您自己的独立机器人后台，您可以随意设定面向散户的“零售价”。<b>每一笔成交的中间差价，100% 全部进入您绑定的波场钱包，秒结秒到账！</b>\n\n"
            "🔸 <b>【一键无痕克隆，沉淀私域】</b>\n"
            "开通后，只需前往官方 @BotFather 申请一个机器人名字发给系统。瞬间为您克隆出一个<b>跟本平台一模一样的全功能机器人！</b> 客户只会认为这是您自己花重金开发的大型平台，完美建立个人 IP！\n\n"
            "🔸 <b>【24小时无人值守全自动发货】</b>\n"
            "您只需要发发朋友圈、向群里引流推广您的机器人链接。剩下的繁琐流程：<b>用户充值 ➡️ 购买能量 ➡️ 链上秒派发 ➡️ 利润分账</b>，全部由服务器 24 小时全自动处理！\n\n"
            "🚀 <b>早一步克隆，早一天霸占市场！立即点击底部的 [开通克隆] 开启您的躺赚之旅！</b>"
        )
        await message.answer(intro_text, parse_mode="HTML")

    # 5. 底部键盘：联系官方客服
    @router.message(StateFilter('*'), F.text == "💁 联系官方客服")
    async def saas_contact_cs_handler(message: Message, current_tenant, session: AsyncSession):
        if current_tenant: return 
        
        sys_config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
        raw_link = sys_config.customer_service_link.split(',')[0].strip() if sys_config.customer_service_link else ""
        
        if raw_link.startswith("@"):
            cs_link = f"https://t.me/{raw_link[1:]}"
        elif raw_link and not raw_link.startswith("http"):
            cs_link = f"https://{raw_link}"
        else:
            cs_link = raw_link or "https://t.me/"
            
        cs_kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💬 点击联系客服", url=cs_link)]
        ])
        
        await message.answer(
            "👨‍💻 <b>官方客服中心</b>\n\n"
            "点击下方按钮与我们的客服人员取得联系：",
            reply_markup=cs_kb,
            parse_mode="HTML"
        )
    # =========================================================
    # 模块 C：子机器人 - “👤 个人中心”与充值账户回流
    # =========================================================

    # 1. 响应散客点击底部“👤 个人中心”回复菜单
    @router.message(StateFilter('*'), F.text == "👤 个人中心")
    async def show_personal_center(message: Message, current_tenant, session: AsyncSession, is_master_bot: bool = False):
        """展示 C 端散户的个人中心：积分余额与最近 3 笔消费明细"""
        if is_master_bot or not current_tenant:
            return
            
        tg_user = message.from_user
        
        # A. 获取该散客记录
        current_user = await session.scalar(
            select(User).where(User.tenant_id == current_tenant.id, User.tg_user_id == tg_user.id)
        )
        if not current_user:
            return await message.answer("❌ 校验失败：未找到您的账户记录，请发送 /start 激活账户！")
            
        # B. 查询最近 3 笔能量消费订单 (严格对齐 EnergyOrder 模型)
        recent_orders_stmt = select(EnergyOrder).where(
            EnergyOrder.user_id == current_user.id
        ).order_by(desc(EnergyOrder.created_at)).limit(3)
        
        recent_orders = (await session.execute(recent_orders_stmt)).scalars().all()
        
        # C. 拼装账单文本
        orders_text = ""
        if not recent_orders:
            orders_text = "<i>暂无消费记录</i>\n"
        else:
            for order in recent_orders:
                time_str = order.created_at.strftime("%m-%d %H:%M") if order.created_at else "未知时间"
                status_map = {
                    "SUCCESS": "✅ 成功",
                    "PENDING": "⏳ 处理中",
                    "PROCESSING": "⏳ 派发中",
                    "MANUAL_REVIEW": "🧾 人工核对中",
                    "FAILED_REFUNDED": "🔄 退款",
                    "FAILED_SILENT": "❌ 失败",
                }
                status_cn = status_map.get(order.status, order.status)
                cost_amt = f"{float(order.total_user_deducted):g}" if order.total_user_deducted else "0"
                orders_text += f"▪️ <code>{time_str}</code> | 消费 <code>{cost_amt}</code> TRX | {status_cn}\n"

        # D. 构建个人中心面板文本
        user_balance = f"{float(current_user.balance):g}" if current_user.balance else "0"
        panel_text = (
            f"👤 <b>我的个人中心</b>\n\n"
            f"💰 <b>当前可用余额</b>：<code>{user_balance}</code> TRX\n"
            f"➖➖➖➖➖➖➖➖➖\n"
            f"📝 <b>最近 3 笔消费记录</b>：\n"
            f"{orders_text}\n"
            f"<i>💡 提示：余额可直接用于极速租用能量，全网最快到达！</i>"
        )
        
        # E. 构建底部的悬浮充值按钮
        markup = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💰 立即充值帐户", callback_data="open_recharge_menu")]
        ])
        
        await message.answer(panel_text, reply_markup=markup, parse_mode="HTML")

    # 1.5 响应个人中心内联按钮的点击，平滑展示充值面板
    @router.callback_query(F.data == "open_recharge_menu")
    async def cb_open_recharge_menu(callback: CallbackQuery, current_tenant, is_master_bot: bool = False):
        if is_master_bot or not current_tenant:
            return await callback.answer("❌ 仅限子机器人内操作。", show_alert=True)
            
        text = (
            "💰 <b>账户余额充值</b>\n\n"
            "系统采用先进的【微小尾数识别技术】，无需绑定付款地址，链上确认后自动到账！\n\n"
            "👇 <i>请选择或输入您要充值的 TRX 基础金额：</i>"
        )
        await callback.message.edit_text(text, reply_markup=build_topup_keyboard(), parse_mode="HTML")
        await callback.answer()

    # 2. 响应点击“✏️ 自定义金额” Inline 按钮
    @router.callback_query(F.data == "topup_custom")
    async def cb_topup_custom(callback: CallbackQuery, state: FSMContext, current_tenant, is_master_bot: bool = False):
        """响应自定义金额按钮"""
        if is_master_bot or not current_tenant:
            return await callback.answer("❌ 仅限子机器人内操作。", show_alert=True)
        await callback.message.edit_text(
            "✏️ <b>请输入您要充值的 TRX 基础金额（整数）：</b>\n\n"
            "💡 <i>建议充值 5 TRX 以上。发送 /cancel 可取消操作。</i>",
            parse_mode="HTML"
        )
        await state.set_state(TopUpFSM.waiting_for_amount)
        await callback.answer()

    ALLOWED_USER_TOPUP_PRESETS = {10, 50, 100}

    # 3. 响应快捷金额按钮 (10, 50, 100) 并带入租户数据与白名单校验 (修复 F-12)
    @router.callback_query(F.data.startswith("topup_"))
    async def cb_topup_preset(callback: CallbackQuery, current_tenant, session: AsyncSession, is_master_bot: bool = False):
        """响应快捷金额按钮 (10, 50, 100)"""
        if callback.data == "topup_custom":
            return
        if is_master_bot or not current_tenant:
            return await callback.answer("❌ 仅限子机器人内操作。", show_alert=True)

        parts = callback.data.split("_")
        if len(parts) != 2 or not parts[1].isdigit():
            return await callback.answer("❌ 非法金额参数。", show_alert=True)
        base_amount = int(parts[1])
        if base_amount not in ALLOWED_USER_TOPUP_PRESETS:
            return await callback.answer("❌ 非法的快捷充值档位，请重新选择。", show_alert=True)

        wait_msg = await callback.message.edit_text("🔄 正在为您分配专属充值通道，请稍候...")
        await callback.answer()
        await generate_tail_order(wait_msg, callback.from_user, base_amount, current_tenant, session)

    # 4. 处理散客在输入框发送的自定义充值金额 (全量防呆防御版)
    @router.message(TopUpFSM.waiting_for_amount)
    async def process_custom_topup(message: Message, state: FSMContext, current_tenant, session: AsyncSession, is_master_bot: bool = False):
        """处理用户在输入框发送的自定义充值金额"""
        if is_master_bot or not current_tenant:
            await state.clear()
            return
        if not message.text:
            return await message.answer("❌ <b>格式错误！</b>\n请输入纯数字文本，或发送 /cancel 退出。", parse_mode="HTML")
            
        raw_text = message.text.strip()
        if raw_text.lower() == '/cancel':
            await state.clear()
            return await message.answer("✅ 已取消充值操作。")
            
        if len(raw_text) > 6:
            return await message.answer("❌ <b>金额过大！</b>\n单笔充值最多支持 6 位数。请分批充值或重新输入：", parse_mode="HTML")
            
        if not raw_text.isdigit():
            return await message.answer("❌ 请输入有效的正整数金额！或发送 /cancel 取消：")
            
        base_amount = int(raw_text)
        if base_amount < 5:
            return await message.answer("❌ 充值金额不能低于 5 TRX，请重新输入：")
            
        await state.clear()
        wait_msg = await message.answer("🔄 正在为您分配专属充值通道，请稍候...")
        await generate_tail_order(wait_msg, message.from_user, base_amount, current_tenant, session)


    # =========================================================
    # 模块 D：C端“⚡️ 立即租用”余额消费与能量派发模块
    # =========================================================

    # 1. 触发界面：响应“⚡️ 立即租用”回复菜单点击 (兼容之前的表情符号)
    @router.message(StateFilter('*'), F.text.in_(["⚡️ 立即租用", "🛒 立即租用"]))
    async def sub_bot_rent_energy_handler(message: Message, current_tenant, state: FSMContext, session: AsyncSession, is_master_bot: bool = False):
        if is_master_bot or not current_tenant:
            return  # 仅限子机器人调用，防御跨机器人越权
            
        tg_user = message.from_user
        sys_config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
        
        # A. 查询并获取该租户下的独立用户记录
        user = await session.scalar(
            select(User).where(User.tenant_id == current_tenant.id, User.tg_user_id == tg_user.id)
        )
        user_balance = f"{float(getattr(user, 'balance', 0.0) or 0.0):g}" if user else "0"

        # B. 获取用户默认地址 (校验 user_id 归属，修复 F-06)
        default_addr_obj = None
        if user and user.default_receive_address_id:
            default_addr_obj = await session.scalar(
                select(UserReceiveAddress).where(
                    UserReceiveAddress.id == user.default_receive_address_id,
                    UserReceiveAddress.user_id == user.id,
                )
            )
        default_address_str = default_addr_obj.address if default_addr_obj else "⚠️ 暂未绑定 (请先前往地址管理添加)"

        # C. 计算实时零售基准价 (Netts 进价 + 平台抽水 + 租户自设利润)
        netts_65k = Decimal(str(getattr(sys_config, 'netts_cost_65k', 0.0) or 0.0))
        netts_131k = Decimal(str(getattr(sys_config, 'netts_cost_131k', 0.0) or 0.0))
        draw_65k = Decimal(str(sys_config.base_cost_65k or 0.0))
        draw_131k = Decimal(str(sys_config.base_cost_131k or 0.0))
        
        price_65k_val = f"{(netts_65k + draw_65k + Decimal(str(current_tenant.markup_65k or 0.0))):g}"
        price_131k_val = f"{(netts_131k + draw_131k + Decimal(str(current_tenant.markup_131k or 0.0))):g}"
        
        # D. 拼接租用引导卡片
        rent_text = (
            "⚡️ <b>请选择您需要租用的能量类型：</b>\n\n"
            "💳 <b>您的账户余额：</b>\n"
            f"└ <b>{user_balance} TRX</b>\n\n"
            "💡 <b>平台实时基准价</b>\n"
            f"├ 🟢 对方有 U：{float(price_65k_val):.2f} TRX / 笔\n"
            f"└ 🟡 对方无 U：{float(price_131k_val):.2f} TRX / 笔\n\n"
            "📍 <b>当前默认接收地址：</b>\n"
            f"<code>{default_address_str}</code>\n\n"
            "💡 <i>提示：购买将直接扣除您的账户余额，并向您的【默认接收地址】派发能量。</i>"
        )

        builder = InlineKeyboardBuilder()
        builder.row(
            InlineKeyboardButton(text="🟢 对方有 U (65K)", callback_data="rent_65k"),
            InlineKeyboardButton(text="🟡 对方无 U (131K)", callback_data="rent_131k")
        )
        kb = builder.as_markup()

        await message.answer(rent_text, reply_markup=kb, parse_mode="HTML")

    # 2. 核心业务逻辑：处理租用回调 (两阶段短事务 + 隔离 UI 异常 + 原子分润与三态发货)
    @router.callback_query(F.data.in_(["rent_65k", "rent_131k"]))
    async def cb_process_rent_energy(call: CallbackQuery, current_tenant, session: AsyncSession, is_master_bot: bool = False):
        from models import AsyncSessionLocal
        from services.energy_service import create_balance_energy_order, settle_balance_energy_order

        if is_master_bot or not current_tenant:
            await call.answer("❌ 操作失败：仅能在子机器人中进行租用。", show_alert=True)
            return

        tg_user = call.from_user

        # 🛡️ UI 层并发锁：接管点击后立刻销毁内联键盘，防止连点重复下单
        try:
            await call.message.edit_reply_markup(reply_markup=None)
            await call.message.edit_text("🔄 <b>正在锁定库存与校验安全环境，请稍候...</b>", parse_mode="HTML")
        except TelegramBadRequest:
            return

        # 立即释放中间件可能持有的空闲数据库连接，避免外部 Netts HTTP 期间占用连接池 (F-18)
        try:
            await session.close()
        except Exception:
            pass

        # Phase 1 短事务：校验定价 > 0、地址归属、原子扣款并落盘 PROCESSING 订单
        phase1 = await create_balance_energy_order(
            AsyncSessionLocal,
            tenant_id=current_tenant.id,
            tg_user_id=tg_user.id,
            energy_kind=call.data,
        )
        if not phase1.get("ok"):
            err_text = phase1.get("error", "❌ 下单失败，请稍后重试。")
            try:
                await call.message.edit_text(err_text, parse_mode="HTML")
            except Exception:
                pass
            try:
                await call.answer(err_text[:180], show_alert=True)
            except Exception:
                pass
            return

        order_id = phase1["order_id"]
        target_address = phase1["target_address"]
        energy_amount = phase1["energy_amount"]
        price = phase1["price"]

        # 🛡️ 隔离 UI 过渡提示：Telegram 限流或消息编辑异常绝不中断后续真实发货 (F-03)
        try:
            await call.message.edit_text("⏳ <b>订单生成完毕，正在向波场主网下发能量，请稍候约 3-10 秒...</b>", parse_mode="HTML")
        except Exception as ui_err:
            logging.warning("⚠️ [User] 订单 #%s 过渡文案 edit_text 失败（不影响继续发货）: %s", order_id, ui_err)
        try:
            await call.answer()
        except Exception:
            pass

        # 外部 Netts 三态请求（零数据库事务占用，附带官方文档 X-Idempotency-Key）
        dispatch_result = await delegate_energy(
            target_address=target_address,
            amount=energy_amount,
            order_id=order_id,
        )

        # Phase 2 短事务：原子分润 / MANUAL_REVIEW / 明确失败退款
        settlement = await settle_balance_energy_order(
            AsyncSessionLocal,
            order_id=order_id,
            dispatch_result=dispatch_result,
        )
        outcome = settlement.get("outcome")

        if outcome == "success":
            final_text = (
                "✅ <b>能量派发成功！</b>\n\n"
                f"🎯 <b>接收地址</b>：<code>{target_address}</code>\n"
                f"⚡ <b>到账额度</b>：{energy_amount} 能量\n"
                "<i>您的能量已极速到账，快去体验免手续费转账吧！</i>"
            )
        elif outcome == "commit_failed_after_delivery":
            final_text = (
                "✅ <b>能量已向波场主网派发！</b>\n\n"
                f"🎯 <b>接收地址</b>：<code>{target_address}</code>\n"
                f"⚡ <b>到账额度</b>：{energy_amount} 能量\n"
                f"ℹ️ <i>账单同步稍有延迟（单号 #{order_id}），无需重复下单，系统将自动或人工核对入账。</i>"
            )
        elif outcome in ("manual_review", "manual_review_error"):
            final_text = (
                "⚠️ <b>订单进入人工确认</b>\n\n"
                f"🔖 订单号：<code>#{order_id}</code>\n"
                "原因：上游网络超时或响应不确定。\n\n"
                "为避免上游已发货但系统误退款，资金暂时冻结在本订单中。请联系平台客服核对，确认失败后再退款。"
            )
        elif outcome == "refunded":
            final_text = (
                "❌ <b>能量派发失败，已为您全额退款！</b>\n\n"
                f"💰 <b>退回金额</b>：{float(price):g} TRX 已安全返回您的账户余额。\n\n"
                "<i>上游能量池可能暂时拥堵或无库存，请稍后重新尝试租用。</i>"
            )
        elif outcome == "already_settled":
            final_text = f"⚠️ <b>订单 #{order_id} 状态已更新，请前往个人中心查看最新结果。</b>"
        else:
            final_text = (
                f"⚠️ <b>订单 #{order_id} 结算出现异常，请联系客服核实账单，请勿重复下单。</b>"
            )

        try:
            await call.message.edit_text(final_text, parse_mode="HTML")
        except Exception:
            try:
                await call.message.answer(final_text, parse_mode="HTML")
            except Exception:
                pass
    # 3. 地址管理：响应底部菜单的 F.text == "📍 地址管理" (严格对齐 models.py 字段)
    @router.message(StateFilter('*'), F.text == "📍 地址管理")
    async def cmd_address_manage_handler(message: Message, current_tenant, session: AsyncSession, is_master_bot: bool = False):
        if is_master_bot or not current_tenant:
            return  # 仅限子机器人调用，防御跨机器人越权
            
        tg_user = message.from_user
        
        user = await session.scalar(
            select(User).where(User.tenant_id == current_tenant.id, User.tg_user_id == tg_user.id)
        )
        if not user:
            user = User(
                tenant_id=current_tenant.id,
                tg_user_id=tg_user.id,
                tg_first_name=tg_user.first_name,
                balance=Decimal('0.00'),
                total_orders=0,
                total_spent_trx=Decimal('0.00')
            )
            session.add(user)
            await session.commit()
            await session.refresh(user)
            
        stmt = select(UserReceiveAddress).where(UserReceiveAddress.user_id == user.id).order_by(UserReceiveAddress.id)
        result = await session.execute(stmt)
        addresses = result.scalars().all()
        
        if not addresses:
            text = (
                "📍 <b>地址管理中心</b>\n\n"
                "您当前尚未绑定任何能量接收地址。\n"
                "⚠️ <i>必须绑定至少 1 个地址才能进行能量租用！</i>\n\n"
                "💡 (每位用户最多可绑定 5 个接收地址)"
            )
        else:
            text = (
                "📍 <b>地址管理中心</b>\n\n"
                "👇 <b>请点击下方悬浮按钮将其设为默认，或点击垃圾桶删除。</b>\n"
                f"💡 已绑定 {len(addresses)}/5 个地址。"
            )

        reply_markup = build_address_manage_keyboard(addresses, user.default_receive_address_id)
        await message.answer(text, reply_markup=reply_markup, parse_mode="HTML")

    # =========================================================
    # 模块 E：C端“📍 地址管理”增量 FSM 绑定与“🤖 克隆机器人”拉新
    # =========================================================

    # 1. 响应点击“➕ 添加新地址”的 Callback 动作
    @router.callback_query(F.data == "add_new_address")
    async def cb_add_address(callback: CallbackQuery, state: FSMContext, current_tenant, is_master_bot: bool = False):
        """响应点击添加新地址按钮"""
        if is_master_bot or not current_tenant:
            return await callback.answer("❌ 仅限子机器人内操作。", show_alert=True)
        await callback.message.answer(
            "✏️ <b>请输入您的波场 (TRC20) 接收地址：</b>\n\n"
            "💡 <i>提示：地址必须以大写 T 开头，且为 34 位字符。</i>\n"
            "发送 /cancel 可取消本次操作。",
            parse_mode="HTML"
        )
        await state.set_state(UserAddressFSM.waiting_for_address)
        await callback.answer()

    # 2. 拦截并处理用户在地址录入状态机下发送的文本消息 (完美对齐 models.py)
    @router.message(UserAddressFSM.waiting_for_address)
    async def process_new_address(message: Message, state: FSMContext, current_tenant, session: AsyncSession, is_master_bot: bool = False):
        """处理用户发送的新地址"""
        if is_master_bot or not current_tenant:
            await state.clear()
            return
        if not message.text:
            return await message.answer("❌ 请输入有效的文本格式波场地址，或发送 /cancel 取消。")
        if message.text.strip().lower() == '/cancel':
            await state.clear()
            await message.answer("✅ 已取消添加操作。")
            return

        address = message.text.strip()
        
        if not is_valid_tron_address(address):
            await message.answer(
                "❌ <b>地址格式不正确！</b>\n波场 TRC20 地址必须以 <b>T</b> 开头且为 34 位字符。\n"
                "请重新输入，或发送 /cancel 取消：",
                parse_mode="HTML"
            )
            return

        tg_user = message.from_user
        
        user = await session.scalar(
            select(User).where(User.tenant_id == current_tenant.id, User.tg_user_id == tg_user.id)
        )
        if not user:
            await message.answer("❌ 校验失败：未找到您的账户记录！")
            await state.clear()
            return

        stmt = select(UserReceiveAddress).where(UserReceiveAddress.user_id == user.id)
        result = await session.execute(stmt)
        existing_addresses = result.scalars().all()

        if len(existing_addresses) >= 5:
            await message.answer("❌ 您的地址数量已达上限 (5个)，无法继续添加。")
            await state.clear()
            return

        if any(a.address == address for a in existing_addresses):
            await message.answer("❌ 该地址已存在，请勿重复添加！请重新输入或发送 /cancel：")
            return

        try:
            is_default = (len(existing_addresses) == 0)
            new_addr = UserReceiveAddress(user_id=user.id, address=address)
            session.add(new_addr)
            await session.flush()
            if is_default:
                user.default_receive_address_id = new_addr.id
            await session.commit()
            await state.clear()
            
            default_tips = "\n(由于这是您的首个地址，已自动设为默认接收地址)" if is_default else ""
            await message.answer(
                f"✅ <b>成功添加地址！</b>\n<code>{address}</code>{default_tips}\n\n"
                "您现在可以随时去租用能量了！",
                parse_mode="HTML"
            )
        except Exception as e:
            await session.rollback()
            logging.error("❌ [User] 添加接收地址异常: %s", e, exc_info=True)
            await message.answer("❌ 系统保存失败，请稍后重试或联系客服。")
            await state.clear()

    # =========================================================
    # 模块 G：克隆机器人“购后绑定”授权核销交互流
    # =========================================================
    
    # 1. 触发入口：拦截并检查是否有可用的“已付款授权”
    @router.message(StateFilter('*'), F.text == "🤖 克隆机器人")
    async def start_clone_bot(message: Message, state: FSMContext, session: AsyncSession):
        """触发克隆流程：前置核查付费授权"""
        tg_user = message.from_user
        
        paid_order_stmt = select(SaaSOrder).where(
            SaaSOrder.tg_user_id == tg_user.id,
            SaaSOrder.order_type == "clone",
            SaaSOrder.status == "PAID"
        )
        paid_order = (await session.execute(paid_order_stmt)).scalars().first()

        if not paid_order:
            sales_text = (
                "⚙️ <b>独立部署 ｜ 极速克隆您的专属波场能量机器人</b>\n\n"
                "无需技术背景，一键接入全网顶级的全自动核销系统。开通授权后，您将解锁以下权限：\n\n"
                "• <b>[品牌隔离]</b> 独立 Bot 载体，客户资源 100% 留存本地。\n"
                "• <b>[绝对定价]</b> 享受核心代理进货价，支持自定义全盘阶梯售价。\n"
                "• <b>[免级运维]</b> 官方云端高可用集群托管，自动容灾与节点无缝轮换。\n"
                "• <b>[智能结算]</b> 链上确认后自动派发能量，财务流水清晰可查。\n\n"
                "👇 <i>点击下方入口获取「独立商铺授权」，即刻启动您的专属底层系统。</i>"
            )
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🚀 前往获取独立部署授权", url=SAAS_BOT_URL)]
            ])
            await message.answer(sales_text, reply_markup=kb, parse_mode="HTML")
            return
        intro_text = (
            f"🎉 <b>检测到您有一笔已支付的克隆授权订单 (#{paid_order.id} / {paid_order.days}天)！</b>\n\n"
            "👉 请直接发送您在 @BotFather 申请的 <code>HTTP API Token</code> 以激活专属子机器人：\n"
            "<i>(发送 /cancel 可退出绑定)</i>"
        )
        await message.answer(intro_text, parse_mode="HTML")
        await state.set_state(CloneBotFSM.waiting_for_token)
        await state.update_data(order_id=paid_order.id, days=int(paid_order.days))

    # 2. Token 接收、排重、核销与动态点火
    @router.message(CloneBotFSM.waiting_for_token)
    async def process_clone_token(message: Message, state: FSMContext, session: AsyncSession):
        """处理 Token、核销订单并创建/更新租户，最后拉起子机器人"""
        if not message.text:
            return await message.answer("❌ 请发送纯文本格式的 BotFather Token，或发送 /cancel 取消。")
        if message.text.strip().lower() == '/cancel':
            await state.clear()
            await message.answer("✅ 已退出绑定操作。")
            return

        token = message.text.strip()
        if not re.match(r'^\d+:[A-Za-z0-9_-]+$', token):
            await message.answer("❌ <b>Token 格式错误！</b>\n请确保是从 @BotFather 复制的完整 API Token，请重新发送：\n(如 123456:ABC-DEF1234ghIkl-zyx57W2v...)", parse_mode="HTML")
            return

        exist_tenant = (await session.execute(select(Tenant).where(Tenant.bot_token == token))).scalars().first()
        if exist_tenant:
            await message.answer("❌ <b>绑定失败！</b>\n该机器人 Token 已经被绑定过，请去 @BotFather 重新生成一个全新的机器人 Token。")
            return

        state_data = await state.get_data()
        order_id = state_data.get("order_id")
        days = state_data.get("days", 30)
        if not order_id:
            await state.clear()
            return await message.answer("❌ 订单凭证已过期或关联丢失，请联系管理员核实。")

        tg_user = message.from_user

        try:
            order_stmt = (
                select(SaaSOrder)
                .where(
                    SaaSOrder.id == order_id,
                    SaaSOrder.tg_user_id == tg_user.id,
                    SaaSOrder.order_type == "clone",
                    SaaSOrder.status == "PAID",
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            order = (await session.execute(order_stmt)).scalar_one_or_none()
            if not order:
                await session.rollback()
                await state.clear()
                return await message.answer("❌ 该授权订单不存在、未完成支付或已被核销激活，无法重复绑定。")

            order.status = "ACTIVATED"
            days = int(str(order.days))

            tenant_stmt = select(Tenant).where(Tenant.owner_tg_id == tg_user.id).with_for_update()
            tenant = (await session.execute(tenant_stmt)).scalar_one_or_none()

            now = datetime.utcnow()
            had_existing_tenant = tenant is not None
            if tenant:
                tenant.bot_token = token
                tenant.is_active = True
                if tenant.expire_time < now:
                    tenant.expire_time = now + timedelta(days=days)
                else:
                    tenant.expire_time = tenant.expire_time + timedelta(days=days)
            else:
                expire_time = now + timedelta(days=days)
                tenant = Tenant(
                    owner_tg_id=tg_user.id,
                    bot_token=token,
                    expire_time=expire_time,
                    deposit_balance=Decimal("0.00"),
                    profit_balance=Decimal("0.00"),
                    is_active=True
                )
                session.add(tenant)

            await session.commit()
            await session.refresh(tenant)
            await state.clear()

            from bot_manager import bot_manager
            try:
                if had_existing_tenant:
                    await bot_manager.unmount_bot(tenant.id)
                is_success = await bot_manager.mount_bot(tenant.id, token)
                if is_success:
                    await message.answer(
                        f"🎉 <b>点火成功！您的专属机器人已上线！</b>\n\n"
                        f"🆔 租户 ID：#{tenant.id}\n"
                        f"⏳ 到期时间：<code>{tenant.expire_time.strftime('%Y-%m-%d %H:%M')}</code>\n\n"
                        f"🚀 请前往您的新机器人发送 /start，即可进入您的专属超管后台配置利润率与收款地址！",
                        parse_mode="HTML"
                    )
                else:
                    await message.answer("⚠️ <b>数据库记录已生成，但机器人进程拉起失败！</b>\n您的 Token 可能已被其他系统占用或失效，请前往【⚙️ 机器设置】尝试更换。")
            except Exception as bot_err:
                logging.error("⚠️ [User] 克隆机器人挂载异常: %s", bot_err, exc_info=True)
                await message.answer("⚠️ 机器人拉起异常，请联系总管检查网络或前往【⚙️ 机器设置】重试。")

        except Exception as e:
            await session.rollback()
            logging.error("❌ [User] 克隆订单核销失败: %s", e, exc_info=True)
            await message.answer("❌ 系统异常，核销失败，请稍后重试或联系客服。")

    # 1. 响应散客点击“设为默认”动作 (严格校验地址归属，彻底修复 F-06 IDOR)
    @router.callback_query(F.data.startswith("set_default_addr_"))
    async def cb_set_default_address(callback: CallbackQuery, current_tenant, session: AsyncSession, is_master_bot: bool = False):
        """处理点击设置默认地址"""
        if is_master_bot or not current_tenant:
            await callback.answer("❌ 操作失败：无效的租户环境", show_alert=True)
            return

        raw_id = callback.data.split("_")[-1]
        if not raw_id.isdigit():
            await callback.answer("❌ 参数错误", show_alert=True)
            return
        addr_id = int(raw_id)
        tg_user = callback.from_user

        stmt = select(User).where(User.tenant_id == current_tenant.id, User.tg_user_id == tg_user.id)
        user = (await session.execute(stmt)).scalar_one_or_none()
        if not user:
            await callback.answer("❌ 用户不存在", show_alert=True)
            return

        # 🛡️ 修复 F-06：严格校验目标地址归属于当前租户下的当前用户，防止跨用户/跨租户 IDOR
        owned_addr = await session.scalar(
            select(UserReceiveAddress).where(
                UserReceiveAddress.id == addr_id,
                UserReceiveAddress.user_id == user.id,
            )
        )
        if not owned_addr:
            await callback.answer("❌ 无权操作该地址或地址不存在！", show_alert=True)
            return

        user.default_receive_address_id = owned_addr.id
        await session.commit()

        addr_stmt = select(UserReceiveAddress).where(UserReceiveAddress.user_id == user.id).order_by(UserReceiveAddress.id)
        addresses = (await session.execute(addr_stmt)).scalars().all()

        kb = build_address_manage_keyboard(addresses, user.default_receive_address_id)
        try:
            await callback.message.edit_reply_markup(reply_markup=kb)
        except TelegramBadRequest:
            pass

        await callback.answer("✅ 已成功切换默认接收地址！")

    # 2. 响应散客点击“🗑️ 删除地址”动作 (严格对齐 models.py.UserReceiveAddress)
    @router.callback_query(F.data.startswith("del_addr_"))
    async def cb_delete_address(callback: CallbackQuery, current_tenant, session: AsyncSession, is_master_bot: bool = False):
        """处理点击删除地址"""
        if is_master_bot or not current_tenant:
            await callback.answer("❌ 操作失败：无效的租户环境", show_alert=True)
            return

        raw_id = callback.data.split("_")[-1]
        if not raw_id.isdigit():
            await callback.answer("❌ 参数错误", show_alert=True)
            return
        addr_id = int(raw_id)
        tg_user = callback.from_user

        user_stmt = select(User).where(User.tenant_id == current_tenant.id, User.tg_user_id == tg_user.id)
        user = (await session.execute(user_stmt)).scalar_one_or_none()
        if not user:
            await callback.answer("❌ 用户不存在", show_alert=True)
            return

        addr_stmt = select(UserReceiveAddress).where(UserReceiveAddress.id == addr_id, UserReceiveAddress.user_id == user.id)
        addr_to_delete = (await session.execute(addr_stmt)).scalar_one_or_none()
        if not addr_to_delete:
            await callback.answer("❌ 地址不存在或已被删除", show_alert=True)
            return

        if user.default_receive_address_id == addr_id:
            user.default_receive_address_id = None

        await session.delete(addr_to_delete)
        await session.commit()

        remain_stmt = select(UserReceiveAddress).where(UserReceiveAddress.user_id == user.id).order_by(UserReceiveAddress.id)
        addresses = (await session.execute(remain_stmt)).scalars().all()

        if not addresses:
            text = (
                "📍 <b>地址管理中心</b>\n\n"
                "您当前尚未绑定任何能量接收地址。\n"
                "⚠️ <i>必须绑定至少 1 个地址才能进行能量租用！</i>\n\n"
                "💡 (每位用户最多可绑定 5 个接收地址)"
            )
            kb = build_address_manage_keyboard([], None)
            await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
        else:
            if user.default_receive_address_id is None:
                user.default_receive_address_id = addresses[0].id
                await session.commit()
            kb = build_address_manage_keyboard(addresses, user.default_receive_address_id)
            await callback.message.edit_reply_markup(reply_markup=kb)
            
        await callback.answer("🗑️ 地址已成功删除！")
        # 5. 智能尾数生成算法：支持高并发下 2位 到 3位 精度无缝切换 (严格对齐 models.py.MicroDepositOrder)
    async def generate_tail_order(message: Message, tg_user, base_amount: int, current_tenant, session: AsyncSession):
        """核心机制：生成带微小尾数的充值订单"""
        lock_name = f"micro_deposit_tail:{base_amount}"
        lock_acquired = await acquire_mysql_lock(session, lock_name)
        if not lock_acquired:
            await message.edit_text("❌ 当前充值通道繁忙，请稍后重试。")
            return

        try:
            # 1. 检查系统配置
            config_stmt = select(SystemConfig).where(SystemConfig.id == 1)
            system_config = (await session.execute(config_stmt)).scalar_one_or_none()
            if not system_config or not system_config.master_receive_address:
                await message.edit_text("❌ 系统暂未配置全局收款地址，请联系管理员。")
                return
            master_address = system_config.master_receive_address

            now_time = datetime.utcnow()
            expire_time = now_time + timedelta(minutes=10)
            fractional_val = None
            expected_amount = None
            is_three_digits = False

            # 2. 尝试生成 2 位小数尾数 (最高并发 99)
            for _ in range(40):
                tail_int = random.randint(1, 99)
                test_fractional = Decimal(f"0.{tail_int:02d}")
                test_expected = Decimal(str(base_amount)) + test_fractional
                stmt = select(MicroDepositOrder).where(
                    MicroDepositOrder.expected_amount == test_expected,
                    MicroDepositOrder.status == "PENDING",
                    MicroDepositOrder.expired_at > now_time
                )
                existing = (await session.execute(stmt)).scalar_one_or_none()
                if not existing:
                    fractional_val = test_fractional
                    expected_amount = test_expected
                    break

            # 3. 降级：尝试生成 3 位小数尾数 (最高并发 900)
            if not fractional_val:
                is_three_digits = True
                for _ in range(50):
                    tail_int = random.randint(1, 999)
                    if tail_int % 10 == 0:  # 排除末尾是0的，防止和2位小数混淆
                        continue
                    test_fractional = Decimal(f"0.{tail_int:03d}")
                    test_expected = Decimal(str(base_amount)) + test_fractional
                    stmt = select(MicroDepositOrder).where(
                        MicroDepositOrder.expected_amount == test_expected,
                        MicroDepositOrder.status == "PENDING",
                        MicroDepositOrder.expired_at > now_time
                    )
                    existing = (await session.execute(stmt)).scalar_one_or_none()
                    if not existing:
                        fractional_val = test_fractional
                        expected_amount = test_expected
                        break

            if not fractional_val:
                await message.edit_text("❌ 当前充值通道极其繁忙，请稍后或更换金额重试。")
                return

            # 4. 精准锁定并建立散客档案
            user_record = await session.scalar(
                select(User).where(User.tenant_id == current_tenant.id, User.tg_user_id == tg_user.id)
            )
            if not user_record:
                # 极端情况兜底：防空指针，强制建档
                user_record = User(
                    tenant_id=current_tenant.id,
                    tg_user_id=tg_user.id,
                    tg_first_name=tg_user.first_name[:120] if tg_user.first_name else "Unknown",
                    balance=Decimal('0.00'),
                    total_orders=0,
                    total_spent_trx=Decimal('0.00')
                )
                session.add(user_record)
                await session.flush()  # 强行刷盘，提前拿到自增主键
            
            real_user_id = user_record.id

            # 5. 组装并落库带有真实散户 ID 的充值订单
            new_order = MicroDepositOrder(
                tenant_id=current_tenant.id,
                user_id=real_user_id,     # 👈 绝对不为空！精准绑定
                base_amount=Decimal(str(base_amount)),
                fractional_amount=fractional_val,
                expected_amount=expected_amount,
                status="PENDING",
                expired_at=expire_time
            )
            session.add(new_order)
            await release_mysql_lock(session, lock_name)
            await session.commit()
            
            # 6. 渲染标准收银台卡片
            amount_display = f"{expected_amount:.2f}" if not is_three_digits else f"{expected_amount:.3f}"
            invoice_text = (
                "✅ <b>专属充值订单已生成！</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "🚨 <b>⚠️ 核心安全警告（非常重要）：</b>\n"
                "系统采用智能尾数识别记账，请务必<b>【一分不差】</b>地转账下方带有小数点的精确金额！\n"
                "多付、少付、抹零、或者自行凑整均会导致资金丢失且无法自动到账！\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "💰 <b>需转账精确金额：</b>\n"
                f"<code>{amount_display}</code> TRX 👈 <i>(点击数字自动复制)</i>\n\n"
                "📥 <b>充值收款地址：</b>\n"
                f"<code>{master_address}</code> 👈 <i>(点击地址自动复制)</i>\n\n"
                "⏱ <i>本订单有效期仅 <b>10 分钟</b>，请抓紧时间支付。转账后 1-3 分钟内智能合约自动为您核销并增加余额。</i>"
            )
            await message.edit_text(invoice_text, parse_mode="HTML")

        except Exception as e:
            # 🛡️ 终极全局异常兜底：无论哪一步报错，全额回滚，并且不吞没报错信息
            await release_mysql_lock(session, lock_name)
            await session.rollback()
            import traceback
            traceback.print_exc()  # 打印报错到后台终端，方便查 Bug
            await message.edit_text("❌ 充值订单生成失败，请联系客服。")
            return
            
    return router