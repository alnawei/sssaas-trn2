import logging
import random
from datetime import timedelta
from decimal import Decimal
from typing import Optional

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from models import ActivationCode, MicroDepositOrder, SaaSOrder, SystemConfig, Tenant, WithdrawOrder
from models import engine as default_engine
from services.instance_lock import pinned_mysql_lock
from utils.time_utils import utc_now

MICRO_ORDER_VALID_MINUTES = 10
SAAS_ORDER_VALID_MINUTES = 10
MAX_PENDING_MICRO_PER_PAYER = 3
MAX_PENDING_SAAS_PER_USER = 3
MAX_SAAS_OFFSET_STEPS = 99


async def allocate_micro_deposit_order(
    session_maker,
    *,
    tenant_id: int,
    user_id: Optional[int],
    order_scope: str,
    base_amount: int,
    engine: Optional[AsyncEngine] = None,
    max_active_per_payer: int = MAX_PENDING_MICRO_PER_PAYER,
) -> dict:
    """
    统一微充尾数订单分配器（修复 F-13、F-15）：
    - 使用独立物理连接持有 MySQL 命名锁（pinned_mysql_lock），锁生命周期严格覆盖到 session.commit() 之后
    - 统一对 C 端 USER_BALANCE 与 B 端 TENANT_DEPOSIT 使用同一把基础金额锁，彻底消除跨端撞价
    - 支持同付款人同金额未过期挂单复用，并限制每人并发挂单配额（防资源耗尽）
    """
    if order_scope not in ("USER_BALANCE", "TENANT_DEPOSIT"):
        return {"ok": False, "error": "❌ 非法的充值订单类型。"}
    if order_scope == "USER_BALANCE" and not user_id:
        return {"ok": False, "error": "❌ 用户信息缺失，无法创建充值订单。"}
    if base_amount <= 0 or base_amount > 999999:
        return {"ok": False, "error": "❌ 充值金额超出允许范围。"}

    lock_engine = engine or default_engine
    lock_name = f"sssaas_trn2:micro_tail:{int(base_amount)}"

    async with pinned_mysql_lock(lock_engine, lock_name, timeout=3) as acquired:
        if not acquired:
            return {"ok": False, "error": "❌ 当前充值通道繁忙，请稍后重试。"}

        async with session_maker() as session:
            try:
                sys_config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
                if not sys_config or not sys_config.master_receive_address:
                    return {"ok": False, "error": "❌ 系统暂未配置全局收款地址，请联系管理员。"}
                master_address = str(sys_config.master_receive_address).strip()

                now = utc_now()
                expire_time = now + timedelta(minutes=MICRO_ORDER_VALID_MINUTES)

                # 1. 同付款人同金额未过期挂单直接复用
                payer_filter = [
                    MicroDepositOrder.tenant_id == tenant_id,
                    MicroDepositOrder.order_scope == order_scope,
                    MicroDepositOrder.status == "PENDING",
                    MicroDepositOrder.expired_at > now,
                ]
                if order_scope == "USER_BALANCE":
                    payer_filter.append(MicroDepositOrder.user_id == user_id)
                else:
                    payer_filter.append(MicroDepositOrder.user_id.is_(None))

                existing_same = await session.scalar(
                    select(MicroDepositOrder)
                    .where(*payer_filter, MicroDepositOrder.base_amount == int(base_amount))
                    .order_by(MicroDepositOrder.created_at.desc())
                )
                if existing_same is not None:
                    frac = Decimal(str(existing_same.fractional_amount))
                    is_three = (frac * Decimal("100")) != int(frac * Decimal("100"))
                    return {
                        "ok": True,
                        "reused": True,
                        "order_id": existing_same.id,
                        "expected_amount": Decimal(str(existing_same.expected_amount)),
                        "is_three_digits": is_three,
                        "master_address": master_address,
                    }

                # 2. 校验单个付款人活跃挂单配额（防恶意占满尾数池）
                active_count = await session.scalar(
                    select(func.count(MicroDepositOrder.id)).where(*payer_filter)
                ) or 0
                if active_count >= max_active_per_payer:
                    return {
                        "ok": False,
                        "error": f"❌ 您已有 {active_count} 笔待支付充值订单，请先完成支付或等待 10 分钟过期后再试。",
                    }

                # 3. 一次性拉取该 base_amount 区间所有未过期 PENDING 金额，避免盲猜冲突
                min_amt = Decimal(str(base_amount))
                max_amt = min_amt + Decimal("1")
                occupied_rows = (
                    await session.scalars(
                        select(MicroDepositOrder.expected_amount).where(
                            MicroDepositOrder.status == "PENDING",
                            MicroDepositOrder.expired_at > now,
                            MicroDepositOrder.expected_amount >= min_amt,
                            MicroDepositOrder.expected_amount < max_amt,
                        )
                    )
                ).all()
                occupied = {Decimal(str(a)).quantize(Decimal("0.001")) for a in occupied_rows}

                fractional_val: Optional[Decimal] = None
                expected_amount: Optional[Decimal] = None
                is_three_digits = False

                # 阶段一：2 位小数尾数 (0.01 .. 0.99)
                two_digit_candidates = list(range(1, 100))
                random.shuffle(two_digit_candidates)
                for tail_int in two_digit_candidates:
                    cand_frac = Decimal(f"0.{tail_int:02d}")
                    cand_exp = (min_amt + cand_frac).quantize(Decimal("0.001"))
                    if cand_exp not in occupied:
                        fractional_val = cand_frac
                        expected_amount = min_amt + cand_frac
                        break

                # 阶段二：3 位小数尾数 (0.001 .. 0.999, 排除末位 0)
                if fractional_val is None:
                    is_three_digits = True
                    three_digit_candidates = [i for i in range(1, 1000) if i % 10 != 0]
                    random.shuffle(three_digit_candidates)
                    for tail_int in three_digit_candidates:
                        cand_frac = Decimal(f"0.{tail_int:03d}")
                        cand_exp = (min_amt + cand_frac).quantize(Decimal("0.001"))
                        if cand_exp not in occupied:
                            fractional_val = cand_frac
                            expected_amount = min_amt + cand_frac
                            break

                if fractional_val is None or expected_amount is None:
                    return {"ok": False, "error": "❌ 当前充值通道极其繁忙，请稍后或更换金额重试。"}

                new_order = MicroDepositOrder(
                    tenant_id=tenant_id,
                    user_id=user_id if order_scope == "USER_BALANCE" else None,
                    order_scope=order_scope,
                    base_amount=int(base_amount),
                    fractional_amount=fractional_val,
                    expected_amount=expected_amount,
                    status="PENDING",
                    expired_at=expire_time,
                )
                session.add(new_order)
                await session.commit()
                await session.refresh(new_order)

                return {
                    "ok": True,
                    "reused": False,
                    "order_id": new_order.id,
                    "expected_amount": Decimal(str(new_order.expected_amount)),
                    "is_three_digits": is_three_digits,
                    "master_address": master_address,
                }
            except Exception as exc:
                await session.rollback()
                logging.error("❌ [OrderAllocator] 分配微充订单异常: %s", exc, exc_info=True)
                return {"ok": False, "error": "❌ 充值订单生成失败，请稍后重试或联系客服。"}


async def allocate_saas_order(
    session_maker,
    *,
    tg_user_id: int,
    order_type: str,
    days: str,
    base_price: Decimal,
    engine: Optional[AsyncEngine] = None,
    max_active_per_user: int = MAX_PENDING_SAAS_PER_USER,
    max_offset_steps: int = MAX_SAAS_OFFSET_STEPS,
) -> dict:
    """
    统一 SaaS USDT 尾数订单分配器（修复 F-13、F-15）：
    - 使用全局独立物理连接锁 sssaas_trn2:saas_usdt_tail，覆盖 clone / renew / special 全部类型
    - 跨 order_type 全量去重 10 分钟内未过期 PENDING 金额，防止跨类型撞价
    - 复用同一用户同一商品的未过期 PENDING 订单，限制每用户活跃挂单数，并设偏移上限 <= +0.99 USDT
    """
    if order_type not in ("clone", "renew", "special"):
        return {"ok": False, "error": "❌ 非法的订单类型。"}
    base_q = Decimal(str(base_price)).quantize(Decimal("0.01"))
    if not base_q.is_finite() or base_q <= 0:
        return {"ok": False, "error": "❌ 套餐价格异常，请联系管理员。"}

    lock_engine = engine or default_engine
    lock_name = "sssaas_trn2:saas_usdt_tail"

    async with pinned_mysql_lock(lock_engine, lock_name, timeout=3) as acquired:
        if not acquired:
            return {"ok": False, "error": "❌ 当前收银台繁忙，请稍后重试。"}

        async with session_maker() as session:
            try:
                sys_config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
                if not sys_config or not sys_config.master_receive_address:
                    return {"ok": False, "error": "❌ 平台未配置收款地址，请联系管理员！"}
                master_address = str(sys_config.master_receive_address).strip()

                now = utc_now()
                valid_since = now - timedelta(minutes=SAAS_ORDER_VALID_MINUTES)

                # 1. 复用同用户同套餐同天数未过期 PENDING 订单
                existing_same = await session.scalar(
                    select(SaaSOrder)
                    .where(
                        SaaSOrder.tg_user_id == tg_user_id,
                        SaaSOrder.order_type == order_type,
                        SaaSOrder.days == str(days),
                        SaaSOrder.status == "PENDING",
                        SaaSOrder.created_at >= valid_since,
                    )
                    .order_by(SaaSOrder.created_at.desc())
                )
                if existing_same is not None:
                    return {
                        "ok": True,
                        "reused": True,
                        "order_id": existing_same.id,
                        "price": Decimal(str(existing_same.price)).quantize(Decimal("0.01")),
                        "master_address": master_address,
                    }

                # 2. 限制每用户活跃待支付挂单配额
                active_count = await session.scalar(
                    select(func.count(SaaSOrder.id)).where(
                        SaaSOrder.tg_user_id == tg_user_id,
                        SaaSOrder.status == "PENDING",
                        SaaSOrder.created_at >= valid_since,
                    )
                ) or 0
                if active_count >= max_active_per_user:
                    return {
                        "ok": False,
                        "error": f"❌ 您已有 {active_count} 笔待支付授权订单，请先完成支付或等待 10 分钟过期后再试。",
                    }

                # 3. 跨全部 order_type 查重 10 分钟内有效 PENDING 价格
                occupied_rows = (
                    await session.scalars(
                        select(SaaSOrder.price).where(
                            SaaSOrder.status == "PENDING",
                            SaaSOrder.created_at >= valid_since,
                        )
                    )
                ).all()
                occupied = {Decimal(str(p)).quantize(Decimal("0.01")) for p in occupied_rows}

                final_price: Optional[Decimal] = None
                for step in range(0, max_offset_steps + 1):
                    cand = (base_q + Decimal("0.01") * step).quantize(Decimal("0.01"))
                    if cand not in occupied:
                        final_price = cand
                        break

                if final_price is None:
                    return {"ok": False, "error": "❌ 当前支付通道拥挤，请 1 分钟后重试。"}

                new_order = SaaSOrder(
                    tg_user_id=tg_user_id,
                    order_type=order_type,
                    days=str(days),
                    price=final_price,
                    status="PENDING",
                )
                session.add(new_order)
                await session.commit()
                await session.refresh(new_order)

                return {
                    "ok": True,
                    "reused": False,
                    "order_id": new_order.id,
                    "price": Decimal(str(new_order.price)).quantize(Decimal("0.01")),
                    "master_address": master_address,
                }
            except Exception as exc:
                await session.rollback()
                logging.error("❌ [OrderAllocator] 分配 SaaS 订单异常: %s", exc, exc_info=True)
                return {"ok": False, "error": "❌ 订单生成失败，请稍后重试。"}


async def redeem_activation_code_atomic(
    session: AsyncSession,
    *,
    code_str: str,
    tg_user_id: int,
    bot_token: str,
    bot_token_hash: Optional[str] = None,
) -> dict:
    """
    原子核销激活码并创建租户（修复 F-09 并发重复激活 & F-23 加密落盘与独立 HMAC 去重）：
    - 使用 FOR UPDATE 行锁 + 条件 UPDATE WHERE is_used = False 双重保障单次核销
    - 支持 Batch 5 special_expire_time 字段与 Batch 7 加密 bot_token + bot_token_hash 字段
    """
    from utils.crypto import secret_manager

    code_obj = await session.scalar(
        select(ActivationCode)
        .where(ActivationCode.code == code_str)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not code_obj or code_obj.is_used:
        return {"ok": False, "reason": "code_invalid", "error": "❌ 激活码无效或已被他人使用，请联系管理员。"}

    existing_tenant = await session.scalar(
        select(Tenant.id).where(Tenant.owner_tg_id == tg_user_id)
    )
    if existing_tenant is not None:
        return {"ok": False, "reason": "already_tenant", "error": "⚠️ 您当前已经是代理，无需重复激活！"}

    candidate_hashes = secret_manager.all_token_hashes(bot_token)
    dup_token_tenant = await session.scalar(
        select(Tenant.id).where(
            (Tenant.bot_token_hash.in_(candidate_hashes)) | (Tenant.bot_token == bot_token)
        )
    )
    if dup_token_tenant is not None:
        return {"ok": False, "reason": "token_in_use", "error": "❌ 该 Bot Token 已被其他账号绑定，请更换全新 Token。"}

    now = utc_now()
    claim_res = await session.execute(
        update(ActivationCode)
        .where(ActivationCode.id == code_obj.id, ActivationCode.is_used == False)
        .values(is_used=True, used_by_tg_id=str(tg_user_id), used_at=now)
    )
    if claim_res.rowcount != 1:
        return {"ok": False, "reason": "code_race", "error": "❌ 激活码刚刚已被核销，无法重复使用。"}

    duration_days = int(code_obj.duration_days)
    includes_special = bool(code_obj.includes_special_energy)
    expire_date = now + timedelta(days=duration_days)

    stored_token = secret_manager.encrypt_secret(bot_token)
    computed_hash = bot_token_hash or secret_manager.compute_token_hash(bot_token)

    tenant_kwargs = dict(
        owner_tg_id=tg_user_id,
        bot_token=stored_token,
        bot_token_hash=computed_hash,
        is_active=True,
        expire_time=expire_date,
        last_active_time=now,
        has_special_energy_right=includes_special,
        special_expire_time=expire_date if includes_special else None,
    )

    new_tenant = Tenant(**tenant_kwargs)
    session.add(new_tenant)
    try:
        await session.flush()
    except IntegrityError:
        return {"ok": False, "reason": "tenant_or_token_conflict", "error": "❌ 账号或 Bot Token 已绑定，请勿重复激活。"}

    return {
        "ok": True,
        "tenant_id": new_tenant.id,
        "duration_days": duration_days,
        "includes_special": includes_special,
        "expire_time": expire_date,
    }


async def process_withdraw_decision_atomic(
    session: AsyncSession,
    *,
    order_id: int,
    action: str,
    operator_id: Optional[int] = None,
) -> dict:
    """
    提现工单原子审批/驳回（修复 F-10 并发重复驳回与余额覆盖 & F-29 账变审计流水）：
    - 使用 FOR UPDATE 行锁锁定 WithdrawOrder，校验 status == 'PENDING'
    - 驳回时采用 SQL 原子增量 UPDATE tenants SET profit_balance = profit_balance + :amt 并同事务写入 BalanceAuditLog
    """
    from utils.audit import record_balance_audit

    if action not in ("approve", "reject"):
        return {"ok": False, "error": "❌ 非法的审核动作。"}

    order = await session.scalar(
        select(WithdrawOrder)
        .where(WithdrawOrder.id == order_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not order:
        return {"ok": False, "error": "❌ 找不到该提现工单，可能已被删除。"}
    if order.status != "PENDING":
        return {"ok": False, "error": f"⚠️ 拦截操作：该工单已被处理 (当前状态: {order.status})，请勿重复点击！"}

    tenant = await session.scalar(
        select(Tenant)
        .where(Tenant.id == order.tenant_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not tenant:
        return {"ok": False, "error": "❌ 数据异常：找不到申请该提现的代理账户记录。"}

    now = utc_now()
    amount = Decimal(str(order.amount))
    if action == "approve":
        order.status = "PAID"
        order.handled_at = now
    else:
        order.status = "REJECTED"
        order.handled_at = now
        before = Decimal(str(tenant.profit_balance or 0))
        after = before + amount
        await session.execute(
            update(Tenant)
            .where(Tenant.id == tenant.id)
            .values(profit_balance=Tenant.profit_balance + amount)
        )
        record_balance_audit(
            session,
            operator_type="admin",
            operator_id=operator_id,
            tenant_id=tenant.id,
            account_type="TENANT_PROFIT",
            delta_amount=amount,
            balance_before=before,
            balance_after=after,
            ref_order_type="WITHDRAW",
            ref_order_id=order.id,
            reason=f"提现工单 #{order.id} 审核驳回原路退回利润",
            idempotency_key=f"withdraw_reject:{order.id}",
        )

    return {
        "ok": True,
        "action": action,
        "order_id": order.id,
        "tenant_id": tenant.id,
        "owner_tg_id": int(tenant.owner_tg_id),
        "amount": amount,
    }
