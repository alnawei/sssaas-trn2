# routers/tenant.py
import json
import logging
from datetime import datetime
from decimal import Decimal
from aiogram import Router, F
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import update, select
from aiogram.exceptions import TelegramBadRequest
from filters.role import RoleFilter
from keyboards.reply import build_tenant_keyboard
from bot_manager import bot_manager
from aiogram.utils.keyboard import InlineKeyboardBuilder
from models import Tenant, WithdrawOrder, SystemConfig, ActivationCode, EnergyOrder
from tron_utils import is_valid_tron_address
from utils.validators import format_amount, parse_money, validate_bot_token


# ==================== 1. 租户管理路由 (给老租户用) ====================
tenant_router = Router(name="tenant_router")
tenant_router.message.filter(RoleFilter(["tenant"]))
tenant_router.callback_query.filter(RoleFilter(["tenant"]))

@tenant_router.message(StateFilter('*'), Command("cancel"))
async def tenant_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("✅ 当前操作已取消。")

@tenant_router.message(StateFilter('*'), Command("start"))
async def tenant_start(message: Message, current_tenant: Tenant, session: AsyncSession, state: FSMContext):
    await state.clear()
    sys_config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
    is_global_enabled = getattr(sys_config, "is_special_energy_global_enabled", True)
    is_active_vip = _tenant_has_active_vip(current_tenant)

    await message.answer(
        "🏠 欢迎来到管理中心：",
        reply_markup=build_tenant_keyboard(is_global_enabled, is_active_vip)
    )

class TenantWithdrawFSM(StatesGroup):
    waiting_for_amount = State()

class TenantDepositFSM(StatesGroup):
    waiting_for_amount = State()

class TenantSpecialFSM(StatesGroup):
    wait_special_address = State()
    wait_markup_special = State()
    wait_special_price_65k = State()
    wait_special_price_131k = State()

@tenant_router.message(StateFilter('*'), F.text == "🏠 个人中心")
async def tenant_dashboard(message: Message, current_tenant: Tenant, session: AsyncSession, state: FSMContext):
    await state.clear()

    is_active_vip = _tenant_has_active_vip(current_tenant)
    total_balance = current_tenant.deposit_balance + current_tenant.profit_balance

    text = (
        f"🏠 <b>代理控制台首页</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"💳 <b>系统 ID</b>: <code>{current_tenant.id}</code>\n"
        f"🤖 <b>机器人状态</b>: {'🟢 运行中' if current_tenant.is_active else '🔴 已冻结'}\n"
        f"⏱ <b>授权到期时间</b>: {current_tenant.expire_time.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"━━━━━━━━━━━━━━━━━━\n"
    )

    if is_active_vip:
        text += f"💰 <b>账户余额</b>：{format_amount(total_balance)} TRX\n(包含本金：{format_amount(current_tenant.deposit_balance)} | 利润：{format_amount(current_tenant.profit_balance)})\n"
    else:
        text += f"💰 <b>账户余额</b>：{format_amount(total_balance)} TRX\n"

    text += "━━━━━━━━━━━━━━━━━━\n📝 <i>提示：如需提现获利余额，请先在【机器设置】中绑定提现地址，然后点击下方按钮。</i>"

    kb_builder = InlineKeyboardBuilder()
    kb_builder.row(InlineKeyboardButton(text="💸 申请提现", callback_data="tenant_withdraw_apply"))
    if is_active_vip:
        kb_builder.row(InlineKeyboardButton(text="💳 账户充值", callback_data="tenant_recharge"))

    await message.answer(text, reply_markup=kb_builder.as_markup(), parse_mode="HTML")


# 💡 核心抽离：统一通过独立物理连接锁分配代理本金微充尾数订单 (修复 F-13、F-15)
async def _generate_tenant_tail_order(wait_msg: Message, base_amount: int, current_tenant: Tenant, session: AsyncSession, tg_user_id: int):
    from models import AsyncSessionLocal
    from services.order_allocator import allocate_micro_deposit_order

    alloc = await allocate_micro_deposit_order(
        AsyncSessionLocal,
        tenant_id=current_tenant.id,
        user_id=None,
        order_scope="TENANT_DEPOSIT",
        base_amount=base_amount,
    )
    if not alloc.get("ok"):
        await wait_msg.edit_text(alloc.get("error", "❌ 充值订单生成失败，请稍后重试。"))
        return

    final_amount = alloc["expected_amount"]
    is_three_digits = alloc["is_three_digits"]
    master_wallet = alloc["master_address"]
    amount_display = f"{final_amount:.2f}" if not is_three_digits else f"{final_amount:.3f}"
    reuse_tip = "\nℹ️ <i>已为您复用当前有效待支付订单。</i>" if alloc.get("reused") else ""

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
        f"<code>{master_wallet}</code> 👈 <i>(点击地址自动复制)</i>\n\n"
        "⏱ <i>本订单有效期仅 <b>10 分钟</b>，请抓紧时间支付。链上确认后约 1 分钟自动核销并增加进货本金。</i>"
        f"{reuse_tip}"
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔙 返回个人中心", callback_data="back_to_tenant_home")]
    ])
    await wait_msg.edit_text(invoice_text, reply_markup=kb, parse_mode="HTML")


# 1. 触发充值：隐藏地址，展示快捷金额矩阵
@tenant_router.callback_query(F.data == "tenant_recharge")
async def cb_tenant_recharge(call: CallbackQuery, current_tenant: Tenant, session: AsyncSession, state: FSMContext):
    await call.answer()
    await state.clear()  # 确保清理之前的闲杂状态
    
    if not _tenant_has_active_vip(current_tenant):
        return await call.message.answer("⚠️ 您当前未开通特价能量功能或特权已过期，无法使用该充值通道。")

    text = (
        "💳 <b>特价能量专属资金池</b>\n\n"
        "本账户余额专门用于扣除您的特价能量发货成本。\n"
        "为保障资金 100% 自动秒到账，系统已全面启用<b>【智能尾数匹配引擎】</b>。\n\n"
        "🛡 <b>安全充值步骤：</b>\n"
        "第一步：在下方选择快捷金额或点击自定义输入。\n"
        "第二步：获取系统为您分配的【带小数点的专属金额】与【收款地址】。\n"
        "第三步：严格按指定金额转账，系统光速入账。\n\n"
        "👇 <b>请选择下方快捷金额，或点击自定义输入：</b>\n"
        "<i>(随时发送 /cancel 可安全退出)</i>"
    )
    
    # 动态组装快捷 4 排矩阵 (⚠️ 使用了系统原有的 back_to_tenant_home 返回主页)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="50 TRX", callback_data="recharge_amt:50"),
            InlineKeyboardButton(text="100 TRX", callback_data="recharge_amt:100")
        ],
        [
            InlineKeyboardButton(text="200 TRX", callback_data="recharge_amt:200"),
            InlineKeyboardButton(text="500 TRX", callback_data="recharge_amt:500")
        ],
        [InlineKeyboardButton(text="✍️ 自定义金额", callback_data="recharge_custom")],
        [InlineKeyboardButton(text="❌ 取消充值", callback_data="back_to_tenant_home")]
    ])
    
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except TelegramBadRequest:
        pass


ALLOWED_TENANT_RECHARGE_PRESETS = {50, 100, 200, 500}


def _tenant_has_active_vip(tenant: Tenant, now: datetime | None = None) -> bool:
    from utils.time_utils import utc_now
    now = now or utc_now()
    if not tenant or not getattr(tenant, "has_special_energy_right", False):
        return False
    special_exp = getattr(tenant, "special_expire_time", None)
    if special_exp is not None:
        return special_exp > now
    return bool(tenant.expire_time and tenant.expire_time > now)


# 2. 响应：点击快捷金额按钮 (跳过输入，秒级出单)
@tenant_router.callback_query(F.data.startswith("recharge_amt:"))
async def cb_recharge_preset(call: CallbackQuery, current_tenant: Tenant, session: AsyncSession):
    if not _tenant_has_active_vip(current_tenant):
        return await call.answer("⚠️ 仅有效特价 VIP 租户可使用本金充值通道。", show_alert=True)

    parts = call.data.split(":")
    if len(parts) != 2 or not parts[1].isdigit():
        return await call.answer("❌ 参数非法，请重新选择。", show_alert=True)

    base_amount = int(parts[1])
    if base_amount not in ALLOWED_TENANT_RECHARGE_PRESETS:
        return await call.answer("❌ 非法的快捷充值档位，请从菜单重新选择。", show_alert=True)

    await call.answer()
    wait_msg = await call.message.edit_text("🔄 正在为您分配专属充值通道，请稍候...", parse_mode="HTML")
    await _generate_tenant_tail_order(wait_msg, base_amount, current_tenant, session, call.from_user.id)


# 3. 响应：点击自定义金额按钮 (进入输入等待状态)
@tenant_router.callback_query(F.data == "recharge_custom")
async def cb_recharge_custom(call: CallbackQuery, current_tenant: Tenant, state: FSMContext):
    if not _tenant_has_active_vip(current_tenant):
        return await call.answer("⚠️ 仅有效特价 VIP 租户可使用本金充值通道。", show_alert=True)

    await call.answer()
    await call.message.edit_text(
        "✏️ <b>请输入您要充值的本金金额（整数）：</b>\n\n"
        "💡 <i>建议充值 50 TRX 以上。发送 /cancel 可取消操作。</i>",
        parse_mode="HTML"
    )
    await state.set_state(TenantDepositFSM.waiting_for_amount)


# 4. 响应：处理自定义输入金额 (接住状态机)
@tenant_router.message(TenantDepositFSM.waiting_for_amount)
async def process_tenant_deposit_amount(message: Message, current_tenant: Tenant, session: AsyncSession, state: FSMContext):
    if not _tenant_has_active_vip(current_tenant):
        await state.clear()
        return await message.answer("⚠️ 您的特价 VIP 权限已失效，无法使用本金充值通道。")

    if not message.text:
        return await message.answer("❌ 请输入纯数字整数金额，或发送 /cancel 取消。")

    raw_text = message.text.strip()
    if raw_text.lower() == '/cancel':
        await state.clear()
        return await message.answer("✅ 已取消本金充值操作。")

    if len(raw_text) > 6 or not raw_text.isdigit():
        return await message.answer("❌ 格式错误！请输入有效的【1-6位纯数字整数】金额：")

    base_amount = int(raw_text)
    if base_amount < 10:
        return await message.answer("❌ 充值金额不可低于 10 TRX，请重新输入：")

    await state.clear()
    wait_msg = await message.answer("🔄 正在为您生成高精度安全防伪订单，请稍候...")
    await _generate_tenant_tail_order(wait_msg, base_amount, current_tenant, session, message.from_user.id)

# =========================================================
# 辅助逻辑：配合上述面板的返回动作
# =========================================================
@tenant_router.callback_query(F.data == "back_to_tenant_home")
async def back_to_tenant_home_handler(call: CallbackQuery, current_tenant: Tenant, session: AsyncSession, state: FSMContext):
    await call.answer()
    # 直接复用前面写好的 tenant_dashboard 处理函数，刷新出个人中心数据
    await tenant_dashboard(call.message, current_tenant, session, state)
# =========================================================
# 🐛 [Bug 1 修复]：所有 CallbackQuery 必须先 answer() 并用 try/except 包裹 edit_text
# =========================================================

@tenant_router.callback_query(F.data == "tenant_withdraw_apply")
async def trigger_withdraw(call: CallbackQuery, current_tenant: Tenant, state: FSMContext, session: AsyncSession):
    await call.answer() # 必须先响应防止转圈
    
    sys_config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
    min_withdraw = sys_config.min_withdraw_amount
    
    if not current_tenant.withdraw_address:
        return await call.message.answer("⚠️ 您尚未配置提现地址，请先在【机器人设置】中绑定！")
        
    if current_tenant.profit_balance < min_withdraw:
        return await call.message.answer(f"⚠️ 您的获利余额不足最低提现门槛（{format_amount(min_withdraw)} TRX）！")
        
    await state.set_state(TenantWithdrawFSM.waiting_for_amount)
    text = (
        f"💸 <b>申请利润提现</b>\n\n"
        f"可提现余额：<b>{format_amount(current_tenant.profit_balance)}</b> TRX\n"
        f"提现目标地址：<code>{current_tenant.withdraw_address}</code>\n"
        f"最低门槛：{format_amount(min_withdraw)} TRX\n\n"
        f"✏️ 请输入您要提现的金额：\n<i>发送 /cancel 取消操作</i>"
    )
    
    try:
        await call.message.edit_text(text, parse_mode="HTML")
    except TelegramBadRequest:
        pass


@tenant_router.message(TenantWithdrawFSM.waiting_for_amount)
async def process_withdraw_amount(message: Message, state: FSMContext, current_tenant: Tenant, session: AsyncSession):
    # 🛡️ 防呆 1：图片/贴纸拦截
    if not message.text:
        return await message.answer("❌ <b>格式错误！</b>\n请输入纯数字文本，或发送 /cancel 退出。", parse_mode="HTML")

    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await message.answer("✅ 操作已取消。")

    # 🛡️ 防呆 2：严防 NaN/Infinity/1e100/超精度零金额提现攻击 (修复 F-21、NEW-07)
    try:
        amount = parse_money(
            message.text,
            allow_zero=False,
            max_decimals=6,
            max_value=Decimal("100000000"),
            min_value=Decimal("0.01"),
        )
    except ValueError:
        return await message.answer("❌ 金额格式错误！请输入大于等于 0.01 且最多 6 位小数的有效正数：")

    sys_config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
    min_withdraw_cfg = Decimal(str(getattr(sys_config, "min_withdraw_amount", 100.0) or 0))
    effective_min = max(min_withdraw_cfg, Decimal("0.01"))

    if amount < effective_min:
        return await message.answer(f"❌ 提现金额不可低于 {format_amount(effective_min)} TRX，请重新输入：")

    try:
        # 实时行锁校验最新提现地址与可提现利润余额，防止提现地址被清空导致写入空地址 (NEW-07)
        fresh_tenant = await session.scalar(
            select(Tenant)
            .where(Tenant.id == current_tenant.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if not fresh_tenant:
            await session.rollback()
            await state.clear()
            return await message.answer("❌ 租户账户状态异常，请联系平台管理员。")

        withdraw_addr = (fresh_tenant.withdraw_address or "").strip()
        if not withdraw_addr or not is_valid_tron_address(withdraw_addr):
            await session.rollback()
            await state.clear()
            return await message.answer("⚠️ 您尚未绑定有效的波场提现地址，请先在【⚙️ 机器设置】中绑定后再申请提现。")

        if Decimal(str(fresh_tenant.profit_balance or 0)) < amount:
            await session.rollback()
            return await message.answer(
                f"❌ 您的可提现获利余额不足（仅有 {format_amount(fresh_tenant.profit_balance)} TRX），请重新输入："
            )

        stmt = (
            update(Tenant)
            .where(Tenant.id == current_tenant.id, Tenant.profit_balance >= amount)
            .values(profit_balance=Tenant.profit_balance - amount)
        )
        result = await session.execute(stmt)
        if result.rowcount == 0:
            await session.rollback()
            await state.clear()
            return await message.answer("❌ 提现失败：系统繁忙或您的余额已被变动，请稍后重试！")

        withdraw_order = WithdrawOrder(
            tenant_id=current_tenant.id,
            amount=amount,
            target_address=withdraw_addr,
            status="PENDING",
        )
        session.add(withdraw_order)
        await session.commit()
        await state.clear()

        await message.answer(
            "✅ <b>提现工单已成功提交！</b>\n\n"
            f"💸 申请金额：<b>{format_amount(amount)}</b> TRX\n"
            f"📥 收款地址：<code>{withdraw_addr}</code>\n"
            "⏳ 当前状态：<code>待系统审核打款</code>\n\n"
            "<i>财务人员将在 24 小时内完成链上核对与人工打款，请耐心等待。</i>",
            parse_mode="HTML",
        )

        admin_tg_id = getattr(sys_config, "super_admin_tg_id", None)
        if admin_tg_id:
            alert_msg = (
                "🚨 <b>【新的代理利润提现申请预警】</b>\n\n"
                f"🏢 <b>租户 ID</b>：#{current_tenant.id}\n"
                f"💰 <b>提现金额</b>：<code>{format_amount(amount)}</code> TRX\n"
                f"🔗 <b>收款地址</b>：<code>{withdraw_addr}</code>\n\n"
                "⚠️ 请大老板核对财务后，手动向该地址转账，并在超管面板标记为已打款！"
            )
            try:
                await message.bot.send_message(chat_id=admin_tg_id, text=alert_msg, parse_mode="HTML")
            except Exception:
                pass

    except Exception as e:
        await session.rollback()
        logging.error("❌ [Tenant] 提现提交异常 (tenant #%s): %s", current_tenant.id, e, exc_info=True)
        await message.answer("❌ 提现系统异常，资金已安全回滚，请稍后重试。")

# ----------------- 【第二阶段】机器人设置、加价设置与提现地址 -----------------

class TenantSettingsFSM(StatesGroup):
    wait_withdraw_address = State()
    wait_bot_token = State()
    wait_markup_65k = State()
    wait_markup_131k = State()

# 1. 拦截底部键盘的【⚙️机器设置】 (注意：文字必须和底部物理键盘严格对应)
@tenant_router.message(StateFilter('*'), F.text == "⚙️ 机器设置")
async def tenant_bot_settings(message: Message, current_tenant: Tenant, state: FSMContext):
    from utils.crypto import TokenDecryptionError, secret_manager

    await state.clear()
    if current_tenant.bot_token:
        try:
            plain_tok = secret_manager.decrypt_secret(current_tenant.bot_token)
            masked_token = secret_manager.mask_secret(plain_tok)
        except TokenDecryptionError:
            masked_token = "<解密异常，请重新更换 Token>"
    else:
        masked_token = "未设置"
    withdraw_addr = current_tenant.withdraw_address if current_tenant.withdraw_address else "未设置"

    text = (
        "⚙️ <b>子机器人参数与核心设置</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"🤖 <b>当前挂载 Token</b>：\n<code>{masked_token}</code>\n"
        f"📥 <b>当前利润提现地址</b>：\n<code>{withdraw_addr}</code>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "👇 请选择您要配置的项目："
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💳 设置/修改提现地址", callback_data="tenant_set_withdraw_addr")],
        [InlineKeyboardButton(text="🔄 更换专属机器人 Token", callback_data="tenant_change_bot_token")]
    ])

    await message.answer(text, reply_markup=kb, parse_mode="HTML")


# 2. 拦截修改提现地址的回调动作，进入 FSM 等待状态
@tenant_router.callback_query(F.data == "tenant_set_withdraw_addr")
async def trigger_set_withdraw_addr(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await state.set_state(TenantSettingsFSM.wait_withdraw_address)

    text = (
        "✏️ 请输入您的波场 TRX 提现地址\n"
        "⚠️ <i>必须是以大写 T 开头的 34 位有效波场地址！</i>\n"
        "<i>发送 /cancel 取消操作</i>"
    )
    try:
        await call.message.edit_text(text, parse_mode="HTML")
    except TelegramBadRequest:
        pass


# 3. 🌟【核心修复】拦截用户的地址输入，处理数据库逻辑与容错
@tenant_router.message(TenantSettingsFSM.wait_withdraw_address)
async def process_set_withdraw_addr(message: Message, current_tenant: Tenant, session: AsyncSession, state: FSMContext):
    if not message.text:
        return await message.answer("❌ 请输入有效的文本格式地址！")

    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await message.answer("✅ 操作已取消。")

    addr = message.text.strip()
    if not is_valid_tron_address(addr):
        return await message.answer("❌ 地址格式不正确！必须是以大写 T 开头的 34 位波场地址。请重新输入：")

    try:
        await session.execute(
            update(Tenant).where(Tenant.id == current_tenant.id).values(withdraw_address=addr)
        )
        await session.commit()
        current_tenant.withdraw_address = addr
        await state.clear()
        await message.answer(
            f"✅ <b>提现地址设置成功！</b>\n\n您当前的提现收款地址已更新为：\n<code>{addr}</code>",
            parse_mode="HTML",
        )
    except Exception as e:
        await session.rollback()
        logging.error("❌ [Tenant] 设置提现地址失败 (tenant #%s): %s", current_tenant.id, e, exc_info=True)
        await message.answer("❌ 设置失败，发生系统异常，请稍后重试或联系母平台超管。")
        await state.clear()


@tenant_router.callback_query(F.data == "tenant_change_bot_token")
async def trigger_change_bot_token(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await state.set_state(TenantSettingsFSM.wait_bot_token)
    text = "✏️ 请前往 @BotFather 获取新的 <code>HTTP API Token</code> 并发送给我：\n⚠️ <i>更换 Token 后系统会先校验可用性再无缝热切换，不会导致原机器人意外断服。</i>\n<i>发送 /cancel 取消操作</i>"
    try:
        await call.message.edit_text(text, parse_mode="HTML")
    except TelegramBadRequest:
        pass


@tenant_router.message(TenantSettingsFSM.wait_bot_token)
async def process_change_bot_token(message: Message, current_tenant: Tenant, session: AsyncSession, state: FSMContext):
    """零断服热换绑 Bot Token：先格式与在线 get_me() 校验，加密落库热切，失败自动回滚 (修复 F-18、F-22、F-23)"""
    from config import MASTER_BOT_TOKEN
    from models import AsyncSessionLocal
    from utils.crypto import TokenDecryptionError, secret_manager

    if not message.text:
        return await message.answer("❌ 请发送纯文本格式的 BotFather Token，或发送 /cancel 取消。")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await message.answer("✅ 操作已取消。")

    ok_fmt, err_fmt, new_token = validate_bot_token(message.text, master_bot_token=MASTER_BOT_TOKEN)
    if not ok_fmt or not new_token:
        return await message.answer(err_fmt, parse_mode="HTML")

    token_hashes = secret_manager.all_token_hashes(new_token)
    existing = await session.scalar(
        select(Tenant).where(
            ((Tenant.bot_token_hash.in_(token_hashes)) | (Tenant.bot_token == new_token)),
            Tenant.id != current_tenant.id,
        )
    )
    if existing:
        return await message.answer("❌ 该 Token 已被其他机器人使用，请重新获取全新的 Token！")

    old_stored_token = current_tenant.bot_token
    old_token_hash = getattr(current_tenant, "bot_token_hash", None)
    tenant_id = current_tenant.id

    try:
        await session.close()
    except Exception:
        pass

    wait_msg = await message.answer("⏳ 正在在线校验新 Token 可用性，请稍候（原机器人保持运行）...")
    ok_online, username, err_online = await bot_manager.validate_bot_token_online(new_token)
    if not ok_online:
        try:
            await wait_msg.edit_text(err_online)
        except Exception:
            await message.answer(err_online)
        return

    stored_new_token = secret_manager.encrypt_secret(new_token)
    new_token_hash = secret_manager.compute_token_hash(new_token)

    try:
        async with AsyncSessionLocal() as write_session:
            dup = await write_session.scalar(
                select(Tenant).where(
                    ((Tenant.bot_token_hash.in_(token_hashes)) | (Tenant.bot_token == new_token)),
                    Tenant.id != tenant_id,
                )
            )
            if dup:
                await wait_msg.edit_text("❌ 该 Token 刚刚已被其他账号绑定，请重新获取新 Token。")
                return
            await write_session.execute(
                update(Tenant)
                .where(Tenant.id == tenant_id)
                .values(bot_token=stored_new_token, bot_token_hash=new_token_hash)
            )
            await write_session.commit()
    except Exception as e:
        logging.error("❌ [Tenant] 换绑 Token 落库异常 (tenant #%s): %s", tenant_id, e, exc_info=True)
        await wait_msg.edit_text("❌ 更换失败，数据库写入异常，原机器人未受影响。")
        return

    await bot_manager.unmount_bot(tenant_id)
    is_success = await bot_manager.mount_bot(tenant_id, new_token)

    if is_success:
        current_tenant.bot_token = stored_new_token
        current_tenant.bot_token_hash = new_token_hash
        await state.clear()
        bot_label = f"@{username}" if username else "新机器人"
        await wait_msg.edit_text(
            f"🎉 <b>Token 更换成功！</b>您的 {bot_label} 现已无缝上线接客！",
            parse_mode="HTML",
        )
    else:
        try:
            async with AsyncSessionLocal() as rollback_session:
                await rollback_session.execute(
                    update(Tenant)
                    .where(Tenant.id == tenant_id)
                    .values(bot_token=old_stored_token, bot_token_hash=old_token_hash)
                )
                await rollback_session.commit()
            if old_stored_token:
                try:
                    plain_old = secret_manager.decrypt_secret(old_stored_token)
                    if plain_old:
                        await bot_manager.mount_bot(tenant_id, plain_old)
                except TokenDecryptionError:
                    logging.error("🚨 [Tenant] 换绑回滚时旧 Token 无法解密 (tenant #%s)", tenant_id)
        except Exception as rb_err:
            logging.error("🚨 [Tenant] 换绑失败后回滚旧 Token 异常 (tenant #%s): %s", tenant_id, rb_err)
        await state.clear()
        await wait_msg.edit_text(
            "⚠️ <b>新 Token 挂载失败，系统已自动尝试回滚至原机器人配置。</b>\n请核实新 Token 状态后重试。",
            parse_mode="HTML",
        )


@tenant_router.message(StateFilter('*'), F.text == "💰 加价设置")
async def tenant_markup_settings(message: Message, current_tenant: Tenant, session: AsyncSession, state: FSMContext):
    await state.clear()
    sys_config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
    
    netts_65k = Decimal(str(getattr(sys_config, 'netts_cost_65k', 0.0) or 0.0))
    netts_131k = Decimal(str(getattr(sys_config, 'netts_cost_131k', 0.0) or 0.0))
    draw_65k = Decimal(str(sys_config.base_cost_65k or 0.0))
    draw_131k = Decimal(str(sys_config.base_cost_131k or 0.0))
    
    agent_cost_65k = netts_65k + draw_65k
    agent_cost_131k = netts_131k + draw_131k
    markup_65k = Decimal(str(current_tenant.markup_65k or 0.0))
    markup_131k = Decimal(str(current_tenant.markup_131k or 0.0))
    user_price_65k = agent_cost_65k + markup_65k
    user_price_131k = agent_cost_131k + markup_131k
    
    text = (
        "📈 <b>销售价格与加价设置中心</b>\n━━━━━━━━━━━━━━━━━━\n"
        "🔋 <b>[65K 能量]</b>\n"
        f"├─ 平台给您的拿货价: <code>{format_amount(agent_cost_65k)}</code> TRX\n"
        f"├─ 您设定的加价利润: <code>{format_amount(markup_65k)}</code> TRX\n"
        f"└─ <b>最终展示给用户的售价: <code>{format_amount(user_price_65k)}</code> TRX</b>\n\n"
        "🔋 <b>[131K 能量]</b>\n"
        f"├─ 平台拿货价: <code>{format_amount(agent_cost_131k)}</code> TRX\n"
        f"├─ 您设定的利润: <code>{format_amount(markup_131k)}</code> TRX\n"
        f"└─ <b>最终展示售价: <code>{format_amount(user_price_131k)}</code> TRX</b>\n"
        "━━━━━━━━━━━━━━━━━━\n👇 请选择您要调整的利润部分："
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✏️ 修改 65K 能量加价", callback_data="tenant_edit_markup_65k")],
        [InlineKeyboardButton(text="✏️ 修改 131K 能量加价", callback_data="tenant_edit_markup_131k")]
    ])
    await message.answer(text, reply_markup=kb, parse_mode="HTML")

@tenant_router.callback_query(F.data == "tenant_edit_markup_65k")
async def trigger_markup_65k(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await state.set_state(TenantSettingsFSM.wait_markup_65k)
    text = "✏️ 请输入您想在 <b>65K 能量</b> 基础之上赚取的纯利润 (TRX) \n例如: 0.5\n<i>发送 /cancel 取消操作</i>"
    try:
        await call.message.edit_text(text, parse_mode="HTML")
    except TelegramBadRequest:
        pass

@tenant_router.message(TenantSettingsFSM.wait_markup_65k)
async def process_markup_65k(message: Message, current_tenant: Tenant, session: AsyncSession, state: FSMContext):
    if not message.text:
        return await message.answer("❌ 请输入有效的纯数字金额，或发送 /cancel 取消。")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await message.answer("✅ 操作已取消。")

    try:
        new_markup = parse_money(message.text, allow_zero=True, max_decimals=6, max_value=Decimal("10000"))
    except ValueError:
        return await message.answer("❌ 格式错误，请输入大于等于 0 且最多 6 位小数的有效数字：")

    await session.execute(update(Tenant).where(Tenant.id == current_tenant.id).values(markup_65k=new_markup))
    await session.commit()
    current_tenant.markup_65k = new_markup
    await state.clear()
    await message.answer(f"✅ <b>65K 加价修改成功！</b>\n当前 65K 纯利润设定为: <b>{format_amount(new_markup)} TRX</b>", parse_mode="HTML")

@tenant_router.callback_query(F.data == "tenant_edit_markup_131k")
async def trigger_markup_131k(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await state.set_state(TenantSettingsFSM.wait_markup_131k)
    text = "✏️ 请输入您想在 <b>131K 能量</b> 基础之上赚取的纯利润 (TRX) \n例如: 1.0\n<i>发送 /cancel 取消操作</i>"
    try:
        await call.message.edit_text(text, parse_mode="HTML")
    except TelegramBadRequest:
        pass

@tenant_router.message(TenantSettingsFSM.wait_markup_131k)
async def process_markup_131k(message: Message, current_tenant: Tenant, session: AsyncSession, state: FSMContext):
    if not message.text:
        return await message.answer("❌ 请输入有效的纯数字金额，或发送 /cancel 取消。")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await message.answer("✅ 操作已取消。")

    try:
        new_markup = parse_money(message.text, allow_zero=True, max_decimals=6, max_value=Decimal("10000"))
    except ValueError:
        return await message.answer("❌ 格式错误，请输入大于等于 0 且最多 6 位小数的有效数字：")

    await session.execute(update(Tenant).where(Tenant.id == current_tenant.id).values(markup_131k=new_markup))
    await session.commit()
    current_tenant.markup_131k = new_markup
    await state.clear()
    await message.answer(f"✅ <b>131K 加价修改成功！</b>\n当前 131K 纯利润设定为: <b>{format_amount(new_markup)} TRX</b>", parse_mode="HTML")


# ==================== 3. 租户激活专用路由 (给新客自助挂载用) ====================
# 【架构重点】：这个路由允许 guest(未购买) 或 user(普通散客) 访问，用于身份升级！
tenant_activation_router = Router(name="tenant_activation_router")
tenant_activation_router.message.filter(RoleFilter(["guest", "user"]))

class TenantActivationStates(StatesGroup):
    wait_code = State()
    wait_token = State()

@tenant_activation_router.message(Command("activate"))
async def start_activation(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("🚀 <b>欢迎激活 SaaS 代理机器人</b>\n\n🔑 请输入您购买的激活码（例如 SAAS-VIP-XXXX）：", parse_mode="HTML")
    await state.set_state(TenantActivationStates.wait_code)

@tenant_activation_router.message(TenantActivationStates.wait_code)
async def process_activation_code(message: Message, state: FSMContext, session: AsyncSession):
    if not message.text:
        return await message.answer("❌ 请输入有效的纯文本激活码，或发送 /cancel 取消。")
    code_input = message.text.strip()
    if code_input.lower() == "/cancel":
        await state.clear()
        return await message.answer("✅ 已取消激活操作。")

    stmt = select(ActivationCode).where(ActivationCode.code == code_input, ActivationCode.is_used == False)
    db_code = await session.scalar(stmt)

    if not db_code:
        return await message.answer("❌ 无效的激活码，或该激活码已被使用！请重新输入，或发 /cancel 取消。")

    await state.update_data(valid_code=code_input)
    await state.set_state(TenantActivationStates.wait_token)

    await message.answer(
        "✅ <b>激活码校验成功！</b>\n\n"
        "🤖 下一步：请前往 @BotFather 创建一个新机器人，并将获取到的 <code>HTTP API Token</code> 发送给我：",
        parse_mode="HTML",
    )

@tenant_activation_router.message(TenantActivationStates.wait_token)
async def process_bot_token(message: Message, state: FSMContext, session: AsyncSession):
    """处理用户提交的 Bot Token：先释放 DB 连接并在线校验 Token，再原子核销激活码并挂载 (修复 F-09、F-18、F-22、NEW-06)"""
    from sqlalchemy.exc import IntegrityError
    from config import MASTER_BOT_TOKEN
    from models import AsyncSessionLocal
    from services.order_allocator import redeem_activation_code_atomic

    if not message.text:
        return await message.answer("❌ 请发送纯文本格式的 Bot Token，或发送 /cancel 取消。")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await message.answer("✅ 已取消激活操作。")

    ok_fmt, err_fmt, token = validate_bot_token(message.text, master_bot_token=MASTER_BOT_TOKEN)
    if not ok_fmt or not token:
        return await message.answer(err_fmt, parse_mode="HTML")

    data = await state.get_data()
    valid_code = data.get("valid_code")
    if not valid_code:
        await state.clear()
        return await message.answer("❌ 激活会话已过期，请重新发送 /activate 开始。")

    user_id = message.from_user.id

    # 先释放数据库连接再进行在线 get_me() 校验，避免慢 I/O 占用连接池且避免坏 Token 消耗卡密
    try:
        await session.close()
    except Exception:
        pass

    ok_online, _username, err_online = await bot_manager.validate_bot_token_online(token)
    if not ok_online:
        return await message.answer(err_online)

    try:
        async with AsyncSessionLocal() as write_session:
            res = await redeem_activation_code_atomic(
                write_session,
                code_str=valid_code,
                tg_user_id=user_id,
                bot_token=token,
            )
            if not res.get("ok"):
                await write_session.rollback()
                await state.clear()
                if res.get("reason") == "already_tenant":
                    return await message.answer(res["error"], reply_markup=build_tenant_keyboard(True))
                return await message.answer(res.get("error", "❌ 激活失败，请联系管理员。"))

            await write_session.commit()
        await state.clear()

        tenant_id = res["tenant_id"]
        duration_days = res["duration_days"]
        includes_special = res["includes_special"]

        is_success = await bot_manager.mount_bot(tenant_id, token)
        if is_success:
            privilege_text = "【克隆版 + 特价能量权限】" if includes_special else "【基础克隆版】"
            await message.answer(
                f"🎉 <b>恭喜！您的代理专属机器人已激活并启动！</b>\n\n"
                f"🎁 <b>开通版本</b>：{privilege_text}\n"
                f"⏳ <b>有效期限</b>：{duration_days} 天\n\n"
                "您现在已获得代理权限，请点击下方 /start 刷新菜单，进入【个人中心】或【特价设置】配置参数！",
                parse_mode="HTML",
            )
        else:
            await message.answer("⚠️ 账号已激活，但机器人启动失败。请稍后在后台【机器设置】中重试更换 Token。")
    except IntegrityError:
        await message.answer("❌ 该 Bot Token 已被其他账号绑定或您已是代理，请核实后重试。")
    except Exception as e:
        logging.error("❌ [Tenant] 激活码绑定异常 (user %s): %s", user_id, e, exc_info=True)
        await message.answer("❌ 激活失败，系统发生错误，请稍后重试。")

# =====================================================================
# ✨ 新增模块 A：🛒 续费机器 (生成专业账单与去重偏移)
# =====================================================================
@tenant_router.message(StateFilter('*'), F.text == "🛒 续费机器")
async def tenant_renew_bot_handler(message: Message, current_tenant: Tenant, session: AsyncSession, state: FSMContext):
    await state.clear()

    sys_config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
    clone_fee_str = getattr(sys_config, "clone_fee_config", "{}")

    try:
        clone_data = json.loads(clone_fee_str)
    except Exception:
        clone_data = {"_is_open": True}

    is_open = clone_data.get("_is_open", True)
    if not is_open:
        return await message.answer("⚠️ <b>抱歉，目前系统暂停机器续费服务。</b>\n请稍后重试或联系母平台客服咨询。", parse_mode="HTML")

    from utils.time_utils import utc_now
    now = utc_now()
    expire_time = current_tenant.expire_time
    remaining_days = (expire_time - now).days if expire_time > now else 0

    clone_pkgs = {k: v for k, v in clone_data.items() if k != "_is_open"}
    sorted_clone = sorted(clone_pkgs.keys(), key=lambda x: int(x) if str(x).isdigit() else 0)

    if not sorted_clone:
        return await message.answer("⚠️ <b>当前暂无可用的续费套餐数据，请联系母平台客服。</b>", parse_mode="HTML")

    text = (
        "🛒 <b>机器人续费中心</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"⏱ <b>当前到期时间：</b> \n<code>{expire_time.strftime('%Y-%m-%d %H:%M:%S')}</code>\n"
        f"⏳ <b>剩余有效天数：</b> <b>{remaining_days}</b> 天\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "👇 <b>请点击下方按钮选择续费套餐：</b>"
    )

    kb_builder = InlineKeyboardBuilder()
    for day in sorted_clone:
        price = clone_pkgs[day]
        day_label = f"{day}天" if str(day).isdigit() else str(day)
        kb_builder.row(InlineKeyboardButton(text=f"💎 续费 {day_label} - {float(price):.1f} USDT", callback_data=f"tenant_renew:{day}"))

    await message.answer(text, reply_markup=kb_builder.as_markup(), parse_mode="HTML")

# 拦截续费套餐点击，通过统一分配器生成独立 renew 续费账单 (D-02, F-13, F-15)
@tenant_router.callback_query(F.data.startswith("tenant_renew:"))
async def tenant_renew_pkg_callback(call: CallbackQuery, current_tenant: Tenant, session: AsyncSession):
    from models import AsyncSessionLocal
    from services.order_allocator import allocate_saas_order

    parts = call.data.split(":")
    if len(parts) != 2:
        return await call.answer()
    day = parts[1].strip()
    if day == "_is_open" or not day.isdigit() or int(day) <= 0:
        return await call.answer("❌ 非法的套餐天数参数。", show_alert=True)

    sys_config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
    clone_fee_str = getattr(sys_config, "clone_fee_config", "{}")

    try:
        fee_data = json.loads(clone_fee_str)
    except Exception:
        fee_data = {}

    if not fee_data.get("_is_open", True):
        return await call.answer("⚠️ 目前系统暂停机器续费服务，请稍后再试。", show_alert=True)

    price = fee_data.get(day)
    if price is None:
        await call.answer()
        try:
            await call.message.edit_text("❌ 该续费套餐不存在或已下架，请重新选择。")
        except TelegramBadRequest:
            pass
        return

    try:
        base_price = Decimal(str(price))
        if not base_price.is_finite() or base_price <= 0:
            raise ValueError
    except Exception:
        return await call.answer("❌ 该续费套餐价格配置异常，请联系管理员。", show_alert=True)

    day_label = f"{day}天" if str(day).isdigit() else str(day)

    alloc = await allocate_saas_order(
        AsyncSessionLocal,
        tg_user_id=call.from_user.id,
        order_type="renew",
        days=str(day),
        base_price=base_price,
    )
    if not alloc.get("ok"):
        return await call.answer(alloc.get("error", "❌ 续费账单生成失败。"), show_alert=True)

    await call.answer()
    final_price = alloc["price"]
    master_wallet = alloc["master_address"]
    order_id = alloc["order_id"]

    text = (
        "🧾 <b>续费订单确认</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"🔖 <b>订单编号：</b> <code>#{order_id}</code>\n"
        f"📦 <b>续费服务：</b> 机器授权 ({day_label})\n"
        f"⏳ <b>有效时间：</b> 10 分钟\n\n"
        "💳 <b>收款地址 (TRC20)：</b>\n"
        f"<code>{master_wallet}</code>\n"
        "<i>(👆 点击上方地址可一键复制)</i>\n\n"
        "💰 <b>需支付精确金额 (仅支持 USDT-TRC20)：</b>\n"
        f"<code>{final_price:.2f}</code> <b>USDT</b>\n"
        "<i>(👆 点击上方数字可一键复制)</i>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "⚠️ <b>重要安全提醒：</b>\n"
        "必须使用 <b>USDT-TRC20</b>，并<b>务必、一分不差地</b>支付上方显示的带小数点的精确金额！多付或少付均无法自动核销！\n\n"
        "<i>链上确认后约 1 分钟自动为您延长主机器人授权天数。若订单超时请重新获取账单。</i>"
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ 关闭账单", callback_data="close_tenant_bill")]
    ])

    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except TelegramBadRequest:
        pass

@tenant_router.callback_query(F.data == "close_tenant_bill")
async def close_tenant_bill_handler(call: CallbackQuery):
    await call.answer()
    try:
        await call.message.delete()
    except TelegramBadRequest:
        pass


# =====================================================================
# ✨ 新增模块 B：📊 账户流水 (动态账本查询)
# =====================================================================
@tenant_router.message(StateFilter('*'), F.text == "📊 账户流水")
async def tenant_transactions_handler(message: Message, current_tenant: Tenant, session: AsyncSession, state: FSMContext):
    await state.clear()

    eo_stmt = select(EnergyOrder).where(
        EnergyOrder.tenant_id == current_tenant.id,
        EnergyOrder.status == 'SUCCESS',
        EnergyOrder.tenant_markup > 0
    ).order_by(EnergyOrder.created_at.desc()).limit(15)
    energy_orders = (await session.scalars(eo_stmt)).all()

    wo_stmt = select(WithdrawOrder).where(
        WithdrawOrder.tenant_id == current_tenant.id
    ).order_by(WithdrawOrder.created_at.desc()).limit(15)
    withdraw_orders = (await session.scalars(wo_stmt)).all()

    transactions = []
    for eo in energy_orders:
        transactions.append({
            "time": eo.created_at,
            "type": "💸 派单分润",
            "amount": f"+{format_amount(eo.tenant_markup)}",
            "status": "已入账",
            "detail": "散客购单抽水"
        })

    status_map = {"PENDING": "⏳审核中", "PAID": "✅已打款", "REJECTED": "❌已驳回"}
    for wo in withdraw_orders:
        transactions.append({
            "time": wo.created_at,
            "type": "🏦 利润提现",
            "amount": f"-{format_amount(wo.amount)}",
            "status": status_map.get(wo.status, wo.status),
            "detail": f"尾号 {wo.target_address[-4:] if wo.target_address else '未知'}"
        })

    transactions.sort(key=lambda x: x["time"], reverse=True)
    top_txs = transactions[:10]

    if not top_txs:
        return await message.answer("📊 <b>账户流水明细</b>\n━━━━━━━━━━━━━━━━━━\n📭 当前暂无任何资金变动流水记录。", parse_mode="HTML")

    text = "📊 <b>近期账户流水明细 (Top 10)</b>\n━━━━━━━━━━━━━━━━━━\n"
    for tx in top_txs:
        t_str = tx["time"].strftime("%m-%d %H:%M")
        text += f"▪️ <b>{tx['type']}</b> | <code>{tx['amount']}</code> TRX\n"
        text += f"   🕒 {t_str} | {tx['status']} | {tx['detail']}\n\n"

    text += "━━━━━━━━━━━━━━━━━━\n<i>注：账本仅按时间倒序展示最近发生的 10 笔重要资金变动。</i>"

    await message.answer(text, parse_mode="HTML")

# =====================================================================
# ✨ 新增模块 C：⚡ 开通特价 (增值功能插件购买流)
# =====================================================================
@tenant_router.message(StateFilter('*'), F.text == "⚡ 开通特价")
async def tenant_special_feature_handler(message: Message, current_tenant: Tenant, session: AsyncSession, state: FSMContext):
    await state.clear()

    sys_config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))

    is_global_enabled = getattr(sys_config, "is_special_energy_global_enabled", True)
    is_active_vip = _tenant_has_active_vip(current_tenant)

    if not is_global_enabled and not is_active_vip:
        return await message.answer("⚠️ <b>平台已关闭特价功能授权</b>\n您的专属特权已失效或未开通，无法访问此功能。", parse_mode="HTML")

    spec_fee_str = getattr(sys_config, "special_auth_config", "{}")

    try:
        spec_data = json.loads(spec_fee_str)
    except Exception:
        spec_data = {}

    sorted_spec = sorted(
        [k for k in spec_data.keys() if k != "_is_open"],
        key=lambda x: int(x) if str(x).isdigit() else 0,
    )

    if not sorted_spec:
        return await message.answer("⚠️ <b>当前暂无可用的特价插件套餐数据，请联系母平台客服。</b>", parse_mode="HTML")

    from utils.time_utils import utc_now
    now = utc_now()
    expire_time = getattr(current_tenant, "special_expire_time", None)
    if expire_time and expire_time > now:
        remaining_days = (expire_time - now).days
    else:
        remaining_days = 0

    if current_tenant.has_special_energy_right and expire_time:
        status_text = (
            "✅ <b>当前状态：已开通</b>\n"
            f"⏱ <b>特价插件到期时间：</b> \n<code>{expire_time.strftime('%Y-%m-%d %H:%M:%S')}</code>\n"
            f"⏳ <b>剩余有效天数：</b> <b>{remaining_days}</b> 天\n"
            "<i>(您可以继续购买以下套餐，延长或叠加您的特价特权服务)</i>"
        )
    elif current_tenant.has_special_energy_right:
        status_text = (
            "⏳ <b>当前状态：历史特权待核定</b>\n"
            "<i>(您的历史特价插件到期时间正在核对，或可购买套餐立即续期)</i>"
        )
    else:
        status_text = "🔴 <b>当前状态：未开通</b>\n<i>(开通后您将获得极低拿货底价以及绝对静默的发货特权)</i>"

    text = (
        "⚡ <b>特价功能增值插件中心</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{status_text}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "👇 <b>请点击下方按钮选择套餐：</b>"
    )

    kb_builder = InlineKeyboardBuilder()
    for day in sorted_spec:
        price = spec_data[day]
        day_label = f"{day}天" if str(day).isdigit() else str(day)
        kb_builder.row(InlineKeyboardButton(text=f"🔥 开通 {day_label} - {float(price):.1f} USDT", callback_data=f"tenant_buy_plugin:special:{day}"))

    await message.answer(text, reply_markup=kb_builder.as_markup(), parse_mode="HTML")

# 拦截插件购买套餐点击，通过统一分配器生成特价插件账单 (D-02, F-13, F-15)
@tenant_router.callback_query(F.data.startswith("tenant_buy_plugin:special:"))
async def tenant_buy_plugin_callback(call: CallbackQuery, current_tenant: Tenant, session: AsyncSession):
    from models import AsyncSessionLocal
    from services.order_allocator import allocate_saas_order

    parts = call.data.split(":")
    if len(parts) != 3:
        return await call.answer()
    day = parts[2].strip()
    if day == "_is_open" or not day.isdigit() or int(day) <= 0:
        return await call.answer("❌ 非法的套餐天数参数。", show_alert=True)

    sys_config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
    is_global_enabled = getattr(sys_config, "is_special_energy_global_enabled", True)
    if not is_global_enabled and not _tenant_has_active_vip(current_tenant):
        return await call.answer("⚠️ 平台已关闭特价功能授权，无法购买该套餐。", show_alert=True)

    spec_fee_str = getattr(sys_config, "special_auth_config", "{}")
    try:
        fee_data = json.loads(spec_fee_str)
    except Exception:
        fee_data = {}

    price = fee_data.get(day)
    if price is None:
        await call.answer()
        try:
            await call.message.edit_text("❌ 该增值套餐不存在或已下架，请重新选择。")
        except TelegramBadRequest:
            pass
        return

    try:
        base_price = Decimal(str(price))
        if not base_price.is_finite() or base_price <= 0:
            raise ValueError
    except Exception:
        return await call.answer("❌ 该增值套餐价格配置异常，请联系管理员。", show_alert=True)

    day_label = f"{day}天" if str(day).isdigit() else str(day)

    alloc = await allocate_saas_order(
        AsyncSessionLocal,
        tg_user_id=call.from_user.id,
        order_type="special",
        days=str(day),
        base_price=base_price,
    )
    if not alloc.get("ok"):
        return await call.answer(alloc.get("error", "❌ 插件账单生成失败。"), show_alert=True)

    await call.answer()
    final_price = alloc["price"]
    master_wallet = alloc["master_address"]
    order_id = alloc["order_id"]

    text = (
        "🧾 <b>特价插件订单确认</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"🔖 <b>订单编号：</b> <code>#{order_id}</code>\n"
        f"📦 <b>开通服务：</b> 增值功能插件 ({day_label})\n"
        f"⏳ <b>有效时间：</b> 10 分钟\n\n"
        "💳 <b>收款地址 (TRC20)：</b>\n"
        f"<code>{master_wallet}</code>\n"
        "<i>(👆 点击上方地址可一键复制)</i>\n\n"
        "💰 <b>需支付精确金额 (仅支持 USDT-TRC20)：</b>\n"
        f"<code>{final_price:.2f}</code> <b>USDT</b>\n"
        "<i>(👆 点击上方数字可一键复制)</i>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "⚠️ <b>重要安全提醒：</b>\n"
        "必须使用 <b>USDT-TRC20</b>，并<b>务必、一分不差地</b>支付上方显示的带小数点的精确金额！\n\n"
        "<i>链上确认后约 1 分钟自动为您激活/延长特价插件有效期。</i>"
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ 关闭账单", callback_data="close_tenant_bill")]
    ])

    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except TelegramBadRequest:
        pass


async def _ensure_special_settings_permission(session: AsyncSession, current_tenant: Tenant) -> tuple[bool, str]:
    sys_config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
    is_global_enabled = getattr(sys_config, "is_special_energy_global_enabled", True)
    is_active_vip = _tenant_has_active_vip(current_tenant)
    if not is_global_enabled and not is_active_vip:
        return False, "⚠️ 平台已关闭特价功能配置，且您的特权未激活或已过期。"
    if not current_tenant.has_special_energy_right or not is_active_vip:
        return False, "⚠️ 您尚未开通特价功能或特权已过期，请先续费特价插件。"
    return True, "OK"


# =====================================================================
# ✨ 模块 D：⚙️ 特价设置 (地址与双档位一口价管理)
# =====================================================================
@tenant_router.message(StateFilter('*'), F.text == "⚙️ 特价设置")
async def tenant_special_settings_handler(message: Message, current_tenant: Tenant, state: FSMContext, session: AsyncSession):
    await state.clear()

    ok, err_msg = await _ensure_special_settings_permission(session, current_tenant)
    if not ok:
        return await message.answer(err_msg, parse_mode="HTML")

    special_addr = current_tenant.special_energy_address if current_tenant.special_energy_address else "未设置"
    price_65k = float(getattr(current_tenant, 'special_price_65k', 0.0) or 0.0)
    price_131k = float(getattr(current_tenant, 'special_price_131k', 0.0) or 0.0)
    duration = getattr(current_tenant, 'special_energy_duration', '1h')

    is_fully_configured = current_tenant.special_energy_address and (price_65k > 0 or price_131k > 0)
    status_text = "🟢 <b>已启用生效</b>" if is_fully_configured else "🔴 <b>未启用 (缺少地址或价格配置)</b>"

    str_65k = f"{price_65k:.2f} TRX" if price_65k > 0 else "未开启"
    str_131k = f"{price_131k:.2f} TRX" if price_131k > 0 else "未开启"

    dur_5m_status = " 🟢 运行中" if duration == '5m' else ""
    dur_1h_status = " 🟢 运行中" if duration == '1h' else ""

    text = (
        "⚙️ <b>特价功能核心设置</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"🚥 <b>当前特价运行状态</b>：{status_text}\n"
        f"📥 <b>特价静默发货地址</b>：\n<code>{special_addr}</code>\n\n"
        f"💰 <b>65K 特价静默价格</b>：<code>{str_65k}</code>\n"
        f"💰 <b>131K 特价静默价格</b>：<code>{str_131k}</code>\n"
        f"⏱ <b>时效 5 分钟</b>：{dur_5m_status}\n"
        f"⏱ <b>时效 1 小时</b>：{dur_1h_status}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "👇 请选择您要配置的项目："
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📝 设置/修改特价地址", callback_data="tenant_set_special_addr")],
        [
            InlineKeyboardButton(text="💰 设 65K 价格", callback_data="tenant_set_special_65k"),
            InlineKeyboardButton(text="💰 设 131K 价格", callback_data="tenant_set_special_131k")
        ],
        [
            InlineKeyboardButton(text="⏳ 设为 5 分钟", callback_data="tenant_set_dur_5m"),
            InlineKeyboardButton(text="⏳ 设为 1 小时", callback_data="tenant_set_dur_1h")
        ]
    ])
    await message.answer(text, reply_markup=kb, parse_mode="HTML")

@tenant_router.callback_query(F.data.in_(["tenant_set_dur_5m", "tenant_set_dur_1h"]))
async def cb_set_special_duration(call: CallbackQuery, current_tenant: Tenant, session: AsyncSession, state: FSMContext):
    """处理租户动态修改特价能量时效（服务端复核特价权限，修复 F-12）"""
    ok, err_msg = await _ensure_special_settings_permission(session, current_tenant)
    if not ok:
        return await call.answer(err_msg, show_alert=True)

    new_dur = '5m' if call.data == "tenant_set_dur_5m" else '1h'
    await session.execute(
        update(Tenant).where(Tenant.id == current_tenant.id).values(special_energy_duration=new_dur)
    )
    await session.commit()
    current_tenant.special_energy_duration = new_dur

    try:
        await call.message.delete()
    except Exception:
        pass

    await tenant_special_settings_handler(call.message, current_tenant, state, session)
    await call.answer(f"✅ 时效已成功切换为 {'5 分钟' if new_dur == '5m' else '1 小时'}！", show_alert=False)

# --- 1. 设置特价发货地址 ---
@tenant_router.callback_query(F.data == "tenant_set_special_addr")
async def trigger_set_special_addr(call: CallbackQuery, current_tenant: Tenant, session: AsyncSession, state: FSMContext):
    ok, err_msg = await _ensure_special_settings_permission(session, current_tenant)
    if not ok:
        return await call.answer(err_msg, show_alert=True)

    await call.answer()
    await state.set_state(TenantSpecialFSM.wait_special_address)
    text = "✏️ 请输入您的特价能量【绝对静默】发货波场地址\n⚠️ <i>必须是以大写 T 开头的 34 位有效波场地址！</i>\n<i>发送 /cancel 取消操作</i>"
    try:
        await call.message.edit_text(text, parse_mode="HTML")
    except TelegramBadRequest:
        pass

@tenant_router.message(TenantSpecialFSM.wait_special_address)
async def process_set_special_addr(message: Message, current_tenant: Tenant, session: AsyncSession, state: FSMContext):
    from sqlalchemy.exc import IntegrityError
    from utils.address_guard import validate_tenant_special_address

    ok_perm, perm_msg = await _ensure_special_settings_permission(session, current_tenant)
    if not ok_perm:
        await state.clear()
        return await message.answer(perm_msg)

    if not message.text:
        return await message.answer("❌ 请输入有效的文本格式地址！")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await message.answer("✅ 操作已取消。")

    ok_addr, addr_msg, normalized_addr = await validate_tenant_special_address(
        session,
        message.text,
        current_tenant_id=current_tenant.id,
    )
    if not ok_addr or not normalized_addr:
        return await message.answer(addr_msg)

    try:
        await session.execute(
            update(Tenant)
            .where(Tenant.id == current_tenant.id)
            .values(special_energy_address=normalized_addr)
        )
        await session.commit()
        current_tenant.special_energy_address = normalized_addr
        await state.clear()
        await message.answer(
            f"✅ <b>特价发货地址设置成功！</b>\n\n您的专属绝对静默收货地址已更新为：\n<code>{normalized_addr}</code>",
            parse_mode="HTML",
        )
        await tenant_special_settings_handler(message, current_tenant, state, session)
    except IntegrityError:
        await session.rollback()
        await message.answer("❌ 该特价收款地址已被其他代理商绑定，请更换您专属的波场钱包地址。")
    except Exception:
        await session.rollback()
        await message.answer("❌ 设置失败，发生系统异常，请稍后重试。")
        await state.clear()

# --- 2. 设置特价静默出售价格 (一口价) ---
@tenant_router.callback_query(F.data == "tenant_set_special_65k")
async def trigger_set_special_65k(call: CallbackQuery, current_tenant: Tenant, session: AsyncSession, state: FSMContext):
    ok, err_msg = await _ensure_special_settings_permission(session, current_tenant)
    if not ok:
        return await call.answer(err_msg, show_alert=True)

    await call.answer()
    await state.set_state(TenantSpecialFSM.wait_special_price_65k)
    text = "✏️ 请输入您的 <b>65K 能量</b> 特价静默出售一口价 (TRX)\n<i>💡 提示：输入 0 表示关闭/不售卖此档位</i>\n例如: 0.5\n<i>发送 /cancel 取消操作</i>"
    try:
        await call.message.edit_text(text, parse_mode="HTML")
    except TelegramBadRequest:
        pass

@tenant_router.message(TenantSpecialFSM.wait_special_price_65k)
async def process_set_special_65k(message: Message, current_tenant: Tenant, session: AsyncSession, state: FSMContext):
    ok_perm, perm_msg = await _ensure_special_settings_permission(session, current_tenant)
    if not ok_perm:
        await state.clear()
        return await message.answer(perm_msg)

    if not message.text:
        return await message.answer("❌ 请输入有效的纯数字！")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await message.answer("✅ 操作已取消。")

    try:
        new_price = parse_money(message.text, allow_zero=True, max_decimals=6, max_value=Decimal("10000"))
    except ValueError:
        return await message.answer("❌ 格式错误，请输入大于等于 0 且最多 6 位小数的有效数字：")

    try:
        await session.execute(update(Tenant).where(Tenant.id == current_tenant.id).values(special_price_65k=new_price))
        await session.commit()
        current_tenant.special_price_65k = new_price
        await state.clear()
        status_text = f"<b>{format_amount(new_price)} TRX</b>" if new_price > 0 else "<b>已关闭</b>"
        await message.answer(f"✅ <b>65K 档位设置成功！</b>\n当前 65K 零售一口价设定为: {status_text}", parse_mode="HTML")
        await tenant_special_settings_handler(message, current_tenant, state, session)
    except Exception as e:
        await session.rollback()
        logging.error("❌ [Tenant] 设置 65K 特价失败 (tenant #%s): %s", current_tenant.id, e, exc_info=True)
        await message.answer("❌ 设置失败，发生系统异常，请稍后重试。")
        await state.clear()

# --- 3. 设置 131K 独立一口价 ---
@tenant_router.callback_query(F.data == "tenant_set_special_131k")
async def trigger_set_special_131k(call: CallbackQuery, current_tenant: Tenant, session: AsyncSession, state: FSMContext):
    ok, err_msg = await _ensure_special_settings_permission(session, current_tenant)
    if not ok:
        return await call.answer(err_msg, show_alert=True)

    await call.answer()
    await state.set_state(TenantSpecialFSM.wait_special_price_131k)
    text = "✏️ 请输入您的 <b>131K 能量</b> 特价静默出售一口价 (TRX)\n<i>💡 提示：输入 0 表示关闭/不售卖此档位</i>\n例如: 1.0\n<i>发送 /cancel 取消操作</i>"
    try:
        await call.message.edit_text(text, parse_mode="HTML")
    except TelegramBadRequest:
        pass

@tenant_router.message(TenantSpecialFSM.wait_special_price_131k)
async def process_set_special_131k(message: Message, current_tenant: Tenant, session: AsyncSession, state: FSMContext):
    ok_perm, perm_msg = await _ensure_special_settings_permission(session, current_tenant)
    if not ok_perm:
        await state.clear()
        return await message.answer(perm_msg)

    if not message.text:
        return await message.answer("❌ 请输入有效的纯数字！")
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        return await message.answer("✅ 操作已取消。")

    try:
        new_price = parse_money(message.text, allow_zero=True, max_decimals=6, max_value=Decimal("10000"))
    except ValueError:
        return await message.answer("❌ 格式错误，请输入大于等于 0 且最多 6 位小数的有效数字：")

    try:
        await session.execute(update(Tenant).where(Tenant.id == current_tenant.id).values(special_price_131k=new_price))
        await session.commit()
        current_tenant.special_price_131k = new_price
        await state.clear()
        status_text = f"<b>{format_amount(new_price)} TRX</b>" if new_price > 0 else "<b>已关闭</b>"
        await message.answer(f"✅ <b>131K 档位设置成功！</b>\n当前 131K 零售一口价设定为: {status_text}", parse_mode="HTML")
        await tenant_special_settings_handler(message, current_tenant, state, session)
    except Exception as e:
        await session.rollback()
        logging.error("❌ [Tenant] 设置 131K 特价失败 (tenant #%s): %s", current_tenant.id, e, exc_info=True)
        await message.answer("❌ 设置失败，发生系统异常，请稍后重试。")
        await state.clear()
