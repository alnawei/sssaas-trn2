import asyncio
import logging
from decimal import Decimal
from typing import Optional

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from accounting_utils import (
    is_balance_energy_order,
    mark_manual_review_success,
    mark_order_refunded,
    refund_user_balance,
    to_decimal,
)
from models import EnergyOrder, SystemConfig, Tenant, User, UserReceiveAddress


async def create_balance_energy_order(
    session_maker,
    *,
    tenant_id: int,
    tg_user_id: int,
    energy_kind: str,
) -> dict:
    """
    Phase 1 短事务（绝不在事务内做任何 Telegram UI 或 Netts HTTP I/O）：
    - 校验租户存活、用户存在、默认接收地址归属（防 IDOR）
    - 校验上游成本 netts_cost > 0、admin_cost > 0、售价 price > 0（修复 F-11 零价白嫖）
    - 原子条件扣减用户余额并创建 PROCESSING 订单后立即 commit 释放连接（修复 F-03、F-18）
    """
    if energy_kind not in ("rent_65k", "rent_131k"):
        return {"ok": False, "error": "❌ 非法的套餐类型！"}

    async with session_maker() as session:
        try:
            tenant = await session.scalar(
                select(Tenant)
                .where(Tenant.id == tenant_id)
                .execution_options(populate_existing=True)
            )
            if not tenant or not tenant.is_active or tenant.is_banned:
                return {"ok": False, "error": "❌ 当前商铺已暂停服务，无法下单。"}

            user = await session.scalar(
                select(User)
                .where(User.tenant_id == tenant_id, User.tg_user_id == tg_user_id)
                .execution_options(populate_existing=True)
            )
            if not user:
                return {"ok": False, "error": "❌ 校验失败：未找到您的账户记录！"}

            default_address = None
            if user.default_receive_address_id:
                default_address = await session.scalar(
                    select(UserReceiveAddress).where(
                        UserReceiveAddress.id == user.default_receive_address_id,
                        UserReceiveAddress.user_id == user.id,
                    )
                )
            if not default_address:
                return {
                    "ok": False,
                    "error": "❌ 操作失败：您尚未绑定默认接收地址。\n\n请先点击菜单栏【📍 地址管理】进行添加！",
                }

            sys_config = await session.scalar(
                select(SystemConfig)
                .where(SystemConfig.id == 1)
                .execution_options(populate_existing=True)
            )
            if not sys_config:
                return {"ok": False, "error": "❌ 系统定价尚未初始化，请稍后重试。"}

            if energy_kind == "rent_65k":
                netts_cost = to_decimal(getattr(sys_config, "netts_cost_65k", 0))
                base_cost = to_decimal(getattr(sys_config, "base_cost_65k", 0))
                markup = to_decimal(getattr(tenant, "markup_65k", 0))
                order_type = "BALANCE_65K"
                energy_amount = 65000
            else:
                netts_cost = to_decimal(getattr(sys_config, "netts_cost_131k", 0))
                base_cost = to_decimal(getattr(sys_config, "base_cost_131k", 0))
                markup = to_decimal(getattr(tenant, "markup_131k", 0))
                order_type = "BALANCE_131K"
                energy_amount = 131000

            admin_cost = netts_cost + base_cost
            price = admin_cost + markup

            if netts_cost <= 0 or admin_cost <= 0 or markup < 0 or price <= 0:
                logging.error(
                    "🚫 [EnergyService] 拦截零价/负价下单: tenant=%s kind=%s netts=%s base=%s markup=%s price=%s",
                    tenant_id,
                    energy_kind,
                    netts_cost,
                    base_cost,
                    markup,
                    price,
                )
                return {
                    "ok": False,
                    "error": "❌ 上游定价同步中或暂未就绪，请稍后再试！",
                }

            if to_decimal(user.balance) < price:
                return {
                    "ok": False,
                    "error": (
                        f"❌ 余额不足！\n\n本次需要：{float(price):g} TRX\n"
                        f"当前余额：{float(user.balance):g} TRX\n\n请先点击【💰 充值帐户】充值！"
                    ),
                }

            deduct_stmt = (
                update(User)
                .where(User.id == user.id, User.balance >= price)
                .values(
                    balance=User.balance - price,
                    total_orders=User.total_orders + 1,
                    total_spent_trx=User.total_spent_trx + price,
                )
            )
            res = await session.execute(deduct_stmt)
            if res.rowcount == 0:
                await session.rollback()
                return {"ok": False, "error": "❌ 扣费失败：账户余额不足或系统拥堵！"}

            new_order = EnergyOrder(
                tenant_id=tenant_id,
                user_id=user.id,
                order_type=order_type,
                target_address=default_address.address,
                admin_base_cost=admin_cost,
                tenant_markup=markup,
                total_user_deducted=price,
                status="PROCESSING",
            )
            session.add(new_order)
            await session.flush()
            order_id = new_order.id
            await session.commit()

            return {
                "ok": True,
                "order_id": order_id,
                "user_id": user.id,
                "tenant_id": tenant_id,
                "order_type": order_type,
                "target_address": default_address.address,
                "energy_amount": energy_amount,
                "price": price,
                "markup": markup,
                "admin_cost": admin_cost,
            }
        except Exception as exc:
            await session.rollback()
            logging.error("❌ [EnergyService] Phase 1 创建扣款订单失败: %s", exc, exc_info=True)
            return {"ok": False, "error": "❌ 系统结算繁忙，未扣除您的余额，请稍后重试。"}


async def settle_balance_energy_order(
    session_maker,
    *,
    order_id: int,
    dispatch_result: dict,
    max_commit_retries: int = 3,
) -> dict:
    """
    Phase 2 短事务结算（Netts 请求已结束且不占用长事务连接）：
    - 明确成功：同一事务内更新订单为 SUCCESS 并使用 SQL 原子增量更新 Tenant.profit_balance；
      绝不吞掉分润失败，也绝不在提交重试失败后误退款（修复 F-03）
    - 结果未知 (uncertain=True)：落盘 MANUAL_REVIEW，冻结资金待人工核查（修复 F-05）
    - 明确失败 (uncertain=False)：锁单 + 锁用户原子退款，状态更新为 FAILED_REFUNDED
    """
    if dispatch_result.get("success"):
        last_err: Optional[Exception] = None
        for attempt in range(1, max_commit_retries + 1):
            async with session_maker() as session:
                try:
                    order = await session.scalar(
                        select(EnergyOrder)
                        .where(EnergyOrder.id == order_id, EnergyOrder.status == "PROCESSING")
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                    if not order:
                        existing = await session.scalar(
                            select(EnergyOrder)
                            .where(EnergyOrder.id == order_id)
                            .execution_options(populate_existing=True)
                        )
                        return {
                            "outcome": "already_settled",
                            "status": existing.status if existing else "NOT_FOUND",
                        }

                    order.status = "SUCCESS"
                    ref = dispatch_result.get("tx_hash") or dispatch_result.get("upstream_order_id")
                    if ref:
                        order.tx_hash = str(ref)[:64]

                    markup = to_decimal(order.tenant_markup)
                    if markup > 0:
                        profit_res = await session.execute(
                            update(Tenant)
                            .where(Tenant.id == order.tenant_id)
                            .values(profit_balance=Tenant.profit_balance + markup)
                        )
                        if profit_res.rowcount != 1:
                            raise RuntimeError(f"Tenant #{order.tenant_id} not found for profit booking")

                    await session.commit()
                    return {"outcome": "success", "status": "SUCCESS"}
                except Exception as exc:
                    await session.rollback()
                    last_err = exc
                    logging.error(
                        "🚨 [EnergyService] 订单 #%s 上游已发货成功但落盘失败 (第 %d/%d 次): %s",
                        order_id,
                        attempt,
                        max_commit_retries,
                        exc,
                        exc_info=True,
                    )
                    if attempt < max_commit_retries:
                        await asyncio.sleep(0.3 * attempt)

        # 上游已经成功发货，落盘连续失败时绝不可自动退款！尝试转入 MANUAL_REVIEW 以便人工补录分润
        try:
            async with session_maker() as fallback_session:
                await fallback_session.execute(
                    update(EnergyOrder)
                    .where(EnergyOrder.id == order_id, EnergyOrder.status == "PROCESSING")
                    .values(status="MANUAL_REVIEW")
                )
                await fallback_session.commit()
        except Exception as mark_err:
            logging.critical(
                "🚨 [EnergyService] 订单 #%s 上游已成功但回退标记 MANUAL_REVIEW 也失败: %s",
                order_id,
                mark_err,
            )
        return {
            "outcome": "commit_failed_after_delivery",
            "status": "MANUAL_REVIEW",
            "error": str(last_err) if last_err else "db_commit_failed",
        }

    if dispatch_result.get("uncertain"):
        async with session_maker() as session:
            try:
                order = await session.scalar(
                    select(EnergyOrder)
                    .where(EnergyOrder.id == order_id, EnergyOrder.status == "PROCESSING")
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                if not order:
                    return {"outcome": "already_settled"}
                order.status = "MANUAL_REVIEW"
                await session.commit()
                return {"outcome": "manual_review", "status": "MANUAL_REVIEW", "msg": dispatch_result.get("msg", "")}
            except Exception as exc:
                await session.rollback()
                logging.error("❌ [EnergyService] 订单 #%s 标记 MANUAL_REVIEW 失败: %s", order_id, exc, exc_info=True)
                return {"outcome": "manual_review_error", "error": str(exc)}

    # 明确失败：执行原子退款
    async with session_maker() as session:
        try:
            order = await session.scalar(
                select(EnergyOrder)
                .where(EnergyOrder.id == order_id, EnergyOrder.status == "PROCESSING")
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if not order:
                return {"outcome": "already_settled"}

            refund_amount = mark_order_refunded(order)
            user = await session.scalar(
                select(User)
                .where(User.id == order.user_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if not user:
                await session.rollback()
                return {"outcome": "refund_user_missing"}

            refund_user_balance(user, refund_amount)
            await session.commit()
            return {
                "outcome": "refunded",
                "status": "FAILED_REFUNDED",
                "refund_amount": refund_amount,
                "msg": dispatch_result.get("msg", "上游拒绝"),
            }
        except Exception as exc:
            await session.rollback()
            logging.error("❌ [EnergyService] 订单 #%s 明确失败退款落盘异常: %s", order_id, exc, exc_info=True)
            return {"outcome": "refund_db_error", "error": str(exc)}


async def resolve_manual_review_order(
    session: AsyncSession,
    *,
    order_id: int,
    action: str,
    operator_id: Optional[int] = None,
) -> dict:
    """
    统一人工审核裁决器（完整覆盖 BALANCE_*、租户 DIRECT_SPECIAL_* 与超管直营 tenant_id=0，并写入账变审计流水）：
    - BALANCE_* + success: 仅此处给租户 profit_balance 原子加分润
    - BALANCE_* + refund: 原子退还 C 端用户 balance，并返回 sub_bot 通知目标
    - DIRECT_SPECIAL_* (tenant_id > 0) + success: 仅标记 SUCCESS，严禁再加 profit_balance（修复 NEW-02）
    - DIRECT_SPECIAL_* (tenant_id > 0) + refund: 原子退还租户 deposit_balance (admin_base_cost)
    - DIRECT_SPECIAL_* (tenant_id == 0) + success/refund: 更新状态（不误改租户账户）
    """
    from utils.audit import record_balance_audit

    if action not in ("success", "refund"):
        return {"ok": False, "error": "未知操作。"}

    order = await session.scalar(
        select(EnergyOrder)
        .where(EnergyOrder.id == order_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not order:
        return {"ok": False, "error": "找不到该订单。"}

    if order.status != "MANUAL_REVIEW":
        return {"ok": False, "error": f"该订单已被处理，当前状态：{order.status}"}

    is_balance = is_balance_energy_order(order)

    if action == "success":
        if is_balance:
            markup = to_decimal(order.tenant_markup)
            if markup > 0:
                tenant = await session.scalar(
                    select(Tenant)
                    .where(Tenant.id == order.tenant_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                if not tenant:
                    return {"ok": False, "error": f"找不到租户 #{order.tenant_id}，无法入账分润。"}
                before = to_decimal(tenant.profit_balance)
                after = before + markup
                await session.execute(
                    update(Tenant)
                    .where(Tenant.id == order.tenant_id)
                    .values(profit_balance=Tenant.profit_balance + markup)
                )
                record_balance_audit(
                    session,
                    operator_type="admin",
                    operator_id=operator_id,
                    tenant_id=tenant.id,
                    account_type="TENANT_PROFIT",
                    delta_amount=markup,
                    balance_before=before,
                    balance_after=after,
                    ref_order_type=order.order_type,
                    ref_order_id=order.id,
                    reason=f"人工确认能量订单 #{order.id} 成功并补记分润",
                    idempotency_key=f"manual_review:success:{order.id}",
                )
            order.status = "SUCCESS"
        else:
            # DIRECT_SPECIAL_*：租户已在自己的特价收款地址直接收到用户付款，绝不向 profit_balance 重复入账！
            mark_manual_review_success(order, tenant=None)

        return {
            "ok": True,
            "action": "success",
            "order_id": order.id,
            "order_type": order.order_type,
            "status": order.status,
            "notify": None,
        }

    # action == "refund"
    if is_balance:
        if not order.user_id:
            return {"ok": False, "error": "该余额订单缺少 user_id，请核查数据库后手工处理。"}
        user = await session.scalar(
            select(User)
            .where(User.id == order.user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if not user:
            return {"ok": False, "error": "找不到用户记录，无法自动退款。"}

        before = to_decimal(user.balance)
        refund_amount = mark_order_refunded(order)
        refund_user_balance(user, refund_amount)
        after = to_decimal(user.balance)
        record_balance_audit(
            session,
            operator_type="admin",
            operator_id=operator_id,
            tenant_id=order.tenant_id,
            user_id=user.id,
            account_type="USER_BALANCE",
            delta_amount=refund_amount,
            balance_before=before,
            balance_after=after,
            ref_order_type=order.order_type,
            ref_order_id=order.id,
            reason=f"人工确认余额购能订单 #{order.id} 失败并退还散客余额",
            idempotency_key=f"manual_review:refund:{order.id}",
        )
        return {
            "ok": True,
            "action": "refund",
            "order_id": order.id,
            "order_type": order.order_type,
            "status": order.status,
            "refund_amount": refund_amount,
            "refund_target": "user_balance",
            "notify": {
                "channel": "sub_bot",
                "tenant_id": order.tenant_id,
                "tg_user_id": int(user.tg_user_id),
                "amount": refund_amount,
            },
        }

    # DIRECT_SPECIAL_* 人工确认失败退款
    if order.tenant_id and order.tenant_id > 0:
        tenant = await session.scalar(
            select(Tenant)
            .where(Tenant.id == order.tenant_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if not tenant:
            return {"ok": False, "error": f"找不到租户 #{order.tenant_id}，无法退还本金。"}

        refund_amount = to_decimal(order.admin_base_cost)
        order.status = "FAILED_REFUNDED"
        if refund_amount > 0:
            before = to_decimal(tenant.deposit_balance)
            after = before + refund_amount
            await session.execute(
                update(Tenant)
                .where(Tenant.id == tenant.id)
                .values(deposit_balance=Tenant.deposit_balance + refund_amount)
            )
            record_balance_audit(
                session,
                operator_type="admin",
                operator_id=operator_id,
                tenant_id=tenant.id,
                account_type="TENANT_DEPOSIT",
                delta_amount=refund_amount,
                balance_before=before,
                balance_after=after,
                ref_order_type=order.order_type,
                ref_order_id=order.id,
                reason=f"人工确认特价直转订单 #{order.id} 失败并退还代理本金",
                idempotency_key=f"manual_review:refund:{order.id}",
            )
        return {
            "ok": True,
            "action": "refund",
            "order_id": order.id,
            "order_type": order.order_type,
            "status": order.status,
            "refund_amount": refund_amount,
            "refund_target": "tenant_deposit",
            "notify": {
                "channel": "master_bot",
                "tenant_id": tenant.id,
                "tg_user_id": int(tenant.owner_tg_id),
                "amount": refund_amount,
            },
        }

    # tenant_id == 0 全局超管直营特价订单
    order.status = "FAILED_SILENT"
    return {
        "ok": True,
        "action": "refund",
        "order_id": order.id,
        "order_type": order.order_type,
        "status": order.status,
        "refund_amount": Decimal("0"),
        "refund_target": "global_manual_onchain",
        "notify": None,
    }
