"""True multi-coroutine concurrency & fault-injection tests against MariaDB."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from models import (
    ActivationCode,
    BalanceAuditLog,
    EnergyOrder,
    MicroDepositOrder,
    ProcessedTx,
    SaaSOrder,
    SystemConfig,
    Tenant,
    User,
    UserReceiveAddress,
    WithdrawOrder,
)
from routers.user import get_user_router
from services.cleanup_task import finalize_stale_special_orders
from services.energy_service import create_balance_energy_order, settle_balance_energy_order
from services.instance_lock import APP_LEADER_LOCK, SCANNER_LEADER_LOCK, MySQLNamedLock
from services.order_allocator import (
    allocate_micro_deposit_order,
    process_withdraw_decision_atomic,
    redeem_activation_code_atomic,
)
from tron_scanner import process_trx_transfer_atomic
from utils.time_utils import utc_now

MASTER_ADDR = "TLa2f6VPqDgRE67v1736s7bJ8Ray5wYjU7"
GLOBAL_SPEC_ADDR = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
BUYER_ADDR = "TVjsyZ7fYF3qLF6BQgPmTEZy1xrNNyVAAA"


async def _seed_base(session):
    now = utc_now()
    cfg = SystemConfig(
        id=1,
        master_receive_address=MASTER_ADDR,
        global_special_address=GLOBAL_SPEC_ADDR,
        netts_cost_65k=Decimal("1.50"),
        netts_cost_131k=Decimal("3.00"),
        base_cost_65k=Decimal("0.50"),
        base_cost_131k=Decimal("1.00"),
        special_base_cost_65k=Decimal("1.80"),
        special_base_cost_131k=Decimal("3.50"),
        min_withdraw_amount=Decimal("10.00"),
    )
    tenant = Tenant(
        id=1,
        owner_tg_id=30001,
        bot_token="300001:AAH_ConcurrencyTestToken_00000001",
        deposit_balance=Decimal("100.00"),
        profit_balance=Decimal("20.00"),
        is_active=True,
        is_banned=False,
        expire_time=now + timedelta(days=30),
        last_active_time=now,
        markup_65k=Decimal("1.00"),
        markup_131k=Decimal("2.00"),
    )
    session.add_all([cfg, tenant])
    await session.flush()
    return cfg, tenant


@pytest.mark.asyncio
async def test_concurrent_same_tx_hash_micro_deposit_credits_strictly_once(test_engine, db_session):
    """F-04: 5 concurrent claims of the same tx_hash credit balance strictly once."""
    Session = async_sessionmaker(test_engine, expire_on_commit=False)
    _, tenant = await _seed_base(db_session)
    user = User(tenant_id=tenant.id, tg_user_id=40001, balance=Decimal("0.00"), total_orders=0, total_spent_trx=Decimal("0"))
    db_session.add(user)
    await db_session.flush()

    now = utc_now()
    order = MicroDepositOrder(
        tenant_id=tenant.id,
        user_id=user.id,
        order_scope="USER_BALANCE",
        base_amount=50,
        fractional_amount=Decimal("0.123"),
        expected_amount=Decimal("50.123"),
        status="PENDING",
        created_at=now,
        expired_at=now + timedelta(minutes=10),
    )
    db_session.add(order)
    await db_session.commit()

    async def _worker():
        return await process_trx_transfer_atomic(
            Session,
            bot=None,
            current_addr=MASTER_ADDR,
            master_addr=MASTER_ADDR,
            global_special_addr=GLOBAL_SPEC_ADDR,
            tenant_addr_map={},
            tx_info={
                "tx_hash": "tx_concurrent_same_hash_001",
                "from_addr": BUYER_ADDR,
                "amount": Decimal("50.123"),
            },
        )

    results = await asyncio.gather(*[_worker() for _ in range(5)])
    processed_count = sum(1 for r in results if r["status"] == "processed")
    assert processed_count == 1

    async with Session() as check:
        u = await check.get(User, user.id)
        o = await check.get(MicroDepositOrder, order.id)
        ptx = await check.get(ProcessedTx, "tx_concurrent_same_hash_001")
        assert u.balance == Decimal("50.123000")
        assert o.status == "SUCCESS"
        assert o.tx_hash == "tx_concurrent_same_hash_001"
        assert ptx is not None


@pytest.mark.asyncio
async def test_concurrent_scanner_deposit_and_manual_adjustment_zero_lost_updates(test_engine, db_session):
    """NEW-01: Scanner deposit + concurrent manual SQL balance update lose zero updates."""
    Session = async_sessionmaker(test_engine, expire_on_commit=False)
    _, tenant = await _seed_base(db_session)
    now = utc_now()
    order = MicroDepositOrder(
        tenant_id=tenant.id,
        user_id=None,
        order_scope="TENANT_DEPOSIT",
        base_amount=100,
        fractional_amount=Decimal("0.045"),
        expected_amount=Decimal("100.045"),
        status="PENDING",
        created_at=now,
        expired_at=now + timedelta(minutes=10),
    )
    db_session.add(order)
    await db_session.commit()

    async def _scanner_credit():
        return await process_trx_transfer_atomic(
            Session,
            bot=None,
            current_addr=MASTER_ADDR,
            master_addr=MASTER_ADDR,
            global_special_addr=GLOBAL_SPEC_ADDR,
            tenant_addr_map={},
            tx_info={
                "tx_hash": "tx_concurrent_tenant_dep_001",
                "from_addr": BUYER_ADDR,
                "amount": Decimal("100.045"),
            },
        )

    async def _manual_admin_adjust():
        async with Session() as s:
            await s.execute(
                update(Tenant)
                .where(Tenant.id == tenant.id)
                .values(deposit_balance=Tenant.deposit_balance + Decimal("50.00"))
            )
            await s.commit()

    res, _ = await asyncio.gather(_scanner_credit(), _manual_admin_adjust())
    assert res["status"] == "processed"

    async with Session() as check:
        t = await check.get(Tenant, tenant.id)
        # Initial 100.00 + scanner 100.045 + admin 50.00 = 250.045
        assert t.deposit_balance == Decimal("250.045000")


@pytest.mark.asyncio
async def test_concurrent_energy_profit_and_tenant_withdraw_exact_balance(test_engine, db_session):
    """F-03: Concurrent profit credits and atomic withdraw deductions never overwrite profit_balance."""
    Session = async_sessionmaker(test_engine, expire_on_commit=False)
    _, tenant = await _seed_base(db_session)
    user = User(tenant_id=tenant.id, tg_user_id=40002, balance=Decimal("50.00"), total_orders=0, total_spent_trx=Decimal("0"))
    db_session.add(user)
    await db_session.flush()
    addr = UserReceiveAddress(user_id=user.id, address=BUYER_ADDR)
    db_session.add(addr)
    await db_session.flush()
    user.default_receive_address_id = addr.id
    await db_session.commit()

    order_ids = []
    for _ in range(5):
        p1 = await create_balance_energy_order(Session, tenant_id=tenant.id, tg_user_id=40002, energy_kind="rent_65k")
        assert p1["ok"] is True
        order_ids.append(p1["order_id"])

    async def _settle(oid: int):
        return await settle_balance_energy_order(
            Session,
            order_id=oid,
            dispatch_result={"success": True, "uncertain": False, "msg": "ok"},
        )

    async def _withdraw_once(amt: Decimal):
        async with Session() as s:
            res = await s.execute(
                update(Tenant)
                .where(Tenant.id == tenant.id, Tenant.profit_balance >= amt)
                .values(profit_balance=Tenant.profit_balance - amt)
            )
            await s.commit()
            return res.rowcount

    tasks = [_settle(oid) for oid in order_ids] + [_withdraw_once(Decimal("7.50")), _withdraw_once(Decimal("2.50"))]
    outcomes = await asyncio.gather(*tasks)
    assert all(o["outcome"] == "success" for o in outcomes[:5])
    assert outcomes[5] == 1 and outcomes[6] == 1

    async with Session() as check:
        t = await check.get(Tenant, tenant.id)
        # Initial 20.00 + 5 * 1.00 markup - 7.50 - 2.50 = 15.00
        assert t.profit_balance == Decimal("15.000000")


@pytest.mark.asyncio
async def test_concurrent_activation_code_redemption_single_winner(test_engine, db_session):
    """F-09: 5 concurrent redemptions of the same ActivationCode yield strictly 1 winner."""
    Session = async_sessionmaker(test_engine, expire_on_commit=False)
    await _seed_base(db_session)
    code = ActivationCode(code="RACE-CODE-2026", duration_days=30, includes_special_energy=True, is_used=False)
    db_session.add(code)
    await db_session.commit()

    async def _redeem(idx: int):
        async with Session() as s:
            res = await redeem_activation_code_atomic(
                s,
                code_str="RACE-CODE-2026",
                tg_user_id=50000 + idx,
                bot_token=f"{500000 + idx}:AAH_ConcurrentCodeBot_{idx:010d}",
            )
            if res["ok"]:
                await s.commit()
            else:
                await s.rollback()
            return res

    results = await asyncio.gather(*[_redeem(i) for i in range(5)])
    winners = [r for r in results if r["ok"]]
    assert len(winners) == 1

    async with Session() as check:
        c = await check.scalar(select(ActivationCode).where(ActivationCode.code == "RACE-CODE-2026"))
        assert c.is_used is True
        tenants = (await check.scalars(select(Tenant).where(Tenant.owner_tg_id >= 50000))).all()
        assert len(tenants) == 1


@pytest.mark.asyncio
async def test_concurrent_paid_clone_order_activation_single_winner(test_engine, db_session):
    """NEW-04: 5 concurrent claims of the same PAID clone SaaSOrder succeed strictly once."""
    Session = async_sessionmaker(test_engine, expire_on_commit=False)
    await _seed_base(db_session)
    order = SaaSOrder(
        tg_user_id=60001,
        order_type="clone",
        days="30",
        price=Decimal("19.99"),
        status="PAID",
        created_at=utc_now(),
    )
    db_session.add(order)
    await db_session.commit()

    async def _claim_clone(idx: int):
        async with Session() as s:
            stmt = (
                select(SaaSOrder)
                .where(
                    SaaSOrder.id == order.id,
                    SaaSOrder.tg_user_id == 60001,
                    SaaSOrder.order_type == "clone",
                    SaaSOrder.status == "PAID",
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            o = await s.scalar(stmt)
            if not o:
                await s.rollback()
                return False
            o.status = "ACTIVATED"
            s.add(
                Tenant(
                    owner_tg_id=60001,
                    bot_token=f"{600000 + idx}:AAH_CloneRaceBot_{idx:012d}",
                    expire_time=utc_now() + timedelta(days=30),
                    is_active=True,
                )
            )
            await s.commit()
            return True

    results = await asyncio.gather(*[_claim_clone(i) for i in range(5)])
    assert sum(1 for r in results if r) == 1

    async with Session() as check:
        o = await check.get(SaaSOrder, order.id)
        assert o.status == "ACTIVATED"
        tenants = (await check.scalars(select(Tenant).where(Tenant.owner_tg_id == 60001))).all()
        assert len(tenants) == 1


@pytest.mark.asyncio
async def test_concurrent_withdraw_reject_refunds_strictly_once_with_single_audit_log(test_engine, db_session):
    """F-10 & F-29: 5 concurrent admin rejections refund profit_balance strictly once + 1 BalanceAuditLog."""
    Session = async_sessionmaker(test_engine, expire_on_commit=False)
    _, tenant = await _seed_base(db_session)
    wd = WithdrawOrder(
        tenant_id=tenant.id,
        amount=Decimal("15.00"),
        target_address=BUYER_ADDR,
        status="PENDING",
    )
    db_session.add(wd)
    await db_session.commit()

    async def _reject():
        async with Session() as s:
            res = await process_withdraw_decision_atomic(s, order_id=wd.id, action="reject", operator_id=999)
            if res["ok"]:
                await s.commit()
            else:
                await s.rollback()
            return res

    results = await asyncio.gather(*[_reject() for _ in range(5)])
    assert sum(1 for r in results if r["ok"]) == 1

    async with Session() as check:
        t = await check.get(Tenant, tenant.id)
        w = await check.get(WithdrawOrder, wd.id)
        audits = (
            await check.scalars(
                select(BalanceAuditLog).where(BalanceAuditLog.idempotency_key == f"withdraw_reject:{wd.id}")
            )
        ).all()
        assert w.status == "REJECTED"
        assert t.profit_balance == Decimal("35.000000")  # 20.00 + 15.00 exactly once
        assert len(audits) == 1


@pytest.mark.asyncio
async def test_multi_instance_leader_locks_and_watchdog_loss_detection(test_engine):
    """F-30: App & scanner locks enforce mutual exclusion and watchdog detects lock loss."""
    lock_a = MySQLNamedLock(test_engine, APP_LEADER_LOCK, heartbeat_interval=0)
    lock_b = MySQLNamedLock(test_engine, APP_LEADER_LOCK, heartbeat_interval=0)
    scan_a = MySQLNamedLock(test_engine, SCANNER_LEADER_LOCK, heartbeat_interval=0)
    scan_b = MySQLNamedLock(test_engine, SCANNER_LEADER_LOCK, heartbeat_interval=0)

    try:
        assert await lock_a.acquire(timeout=0) is True
        assert await lock_b.acquire(timeout=0) is False
        assert await scan_a.acquire(timeout=0) is True
        assert await scan_b.acquire(timeout=0) is False
    finally:
        await scan_b.release()
        await scan_a.release()
        await lock_b.release()
        await lock_a.release()

    # Watchdog detects unexpected lock release / loss and triggers callback + lost_event
    lost_reasons = []

    async def _on_lost(reason: str):
        lost_reasons.append(reason)

    wd_lock = MySQLNamedLock(
        test_engine,
        "sssaas_trn2:test_watchdog_lock",
        heartbeat_interval=0.1,
        on_lock_lost=_on_lost,
    )
    try:
        assert await wd_lock.acquire(timeout=0) is True
        # Simulate external/unexpected lock release on the held connection
        await wd_lock._conn.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": wd_lock.lock_name})
        await asyncio.wait_for(wd_lock.lost_event.wait(), timeout=2.0)
        assert wd_lock.is_held is False
        assert len(lost_reasons) == 1
    finally:
        await wd_lock.release()


@pytest.mark.asyncio
async def test_concurrent_tail_order_allocation_zero_collisions_across_scopes(test_engine, db_session):
    """F-13 & F-15: 12 concurrent micro-deposit allocations across USER_BALANCE and TENANT_DEPOSIT never collide."""
    Session = async_sessionmaker(test_engine, expire_on_commit=False)
    await _seed_base(db_session)
    now = utc_now()
    # Create 6 tenants and 6 users so per-actor pending quota is respected while all share base_amount=100
    for tid in range(2, 7):
        db_session.add(
            Tenant(
                id=tid,
                owner_tg_id=30000 + tid,
                bot_token=f"{300000 + tid}:AAH_AllocTestToken_{tid:012d}",
                expire_time=now + timedelta(days=30),
                is_active=True,
            )
        )
    await db_session.flush()

    users = []
    for uidx in range(6):
        u = User(tenant_id=1, tg_user_id=70000 + uidx, balance=Decimal("0"), total_orders=0, total_spent_trx=Decimal("0"))
        db_session.add(u)
        users.append(u)
    await db_session.commit()

    tasks = []
    for u in users:
        tasks.append(
            allocate_micro_deposit_order(
                Session,
                tenant_id=1,
                user_id=u.id,
                order_scope="USER_BALANCE",
                base_amount=100,
                engine=test_engine,
            )
        )
    for tid in range(1, 7):
        tasks.append(
            allocate_micro_deposit_order(
                Session,
                tenant_id=tid,
                user_id=None,
                order_scope="TENANT_DEPOSIT",
                base_amount=100,
                engine=test_engine,
            )
        )

    results = await asyncio.gather(*tasks)
    assert all(r["ok"] is True for r in results)
    amounts = [r["expected_amount"] for r in results]
    assert len(set(amounts)) == 12


@pytest.mark.asyncio
async def test_fault_telegram_edit_text_error_after_phase1_still_delivers_energy(test_engine, db_session, monkeypatch):
    """F-03 / NEW-02: Telegram edit_text failure after Phase-1 debit commit must NOT abort Netts delivery."""
    import models as models_mod
    import routers.user as user_router_mod

    Session = async_sessionmaker(test_engine, expire_on_commit=False)
    _, tenant = await _seed_base(db_session)
    user = User(tenant_id=tenant.id, tg_user_id=80001, balance=Decimal("20.00"), total_orders=0, total_spent_trx=Decimal("0"))
    db_session.add(user)
    await db_session.flush()
    addr = UserReceiveAddress(user_id=user.id, address=BUYER_ADDR)
    db_session.add(addr)
    await db_session.flush()
    user.default_receive_address_id = addr.id
    await db_session.commit()

    monkeypatch.setattr(models_mod, "AsyncSessionLocal", Session)

    dispatch_calls = []

    async def _fake_delegate(target_address, amount, order_id=None):
        dispatch_calls.append((target_address, amount, order_id))
        return {"success": True, "uncertain": False, "msg": "delivered"}

    monkeypatch.setattr(user_router_mod, "delegate_energy", _fake_delegate)

    router = get_user_router()
    rent_handler = next(
        h.callback
        for h in router.callback_query.handlers
        if h.callback.__name__ == "cb_process_rent_energy"
    )

    edit_count = {"n": 0}
    final_texts = []

    class _FakeMessage:
        async def edit_reply_markup(self, reply_markup=None):
            return None

        async def edit_text(self, text, parse_mode=None, reply_markup=None):
            edit_count["n"] += 1
            if edit_count["n"] == 2:
                # 2nd edit_text happens right AFTER Phase-1 DB debit commit!
                raise RuntimeError("Simulated Telegram 429 Too Many Requests")
            final_texts.append(text)

    class _FakeCallback:
        data = "rent_65k"
        from_user = SimpleNamespace(id=80001)
        message = _FakeMessage()

        async def answer(self, text=None, show_alert=False):
            return None

    async with Session() as middleware_session:
        await rent_handler(
            _FakeCallback(),
            current_tenant=tenant,
            session=middleware_session,
            is_master_bot=False,
        )

    assert len(dispatch_calls) == 1
    assert any("能量派发成功" in txt for txt in final_texts)

    async with Session() as check:
        u = await check.get(User, user.id)
        t = await check.get(Tenant, tenant.id)
        order = await check.scalar(select(EnergyOrder).where(EnergyOrder.user_id == user.id))
        assert u.balance == Decimal("17.000000")
        assert t.profit_balance == Decimal("21.000000")
        assert order.status == "SUCCESS"


@pytest.mark.asyncio
async def test_fault_process_restart_moves_stale_balance_and_special_orders_to_manual_review(test_engine, db_session):
    """F-05 & F-17: After crash/restart, stale PROCESSING BALANCE_* and DIRECT_SPECIAL_* move to MANUAL_REVIEW without auto-refund."""
    _, tenant = await _seed_base(db_session)
    user = User(tenant_id=tenant.id, tg_user_id=80002, balance=Decimal("10.00"), total_orders=0, total_spent_trx=Decimal("0"))
    db_session.add(user)
    await db_session.flush()

    stale_ts = utc_now() - timedelta(minutes=5)
    o_bal = EnergyOrder(
        tenant_id=tenant.id,
        user_id=user.id,
        order_type="BALANCE_65K",
        target_address=BUYER_ADDR,
        admin_base_cost=Decimal("2.00"),
        tenant_markup=Decimal("1.00"),
        total_user_deducted=Decimal("3.00"),
        status="PROCESSING",
        created_at=stale_ts,
    )
    o_spec = EnergyOrder(
        tenant_id=tenant.id,
        user_id=None,
        order_type="DIRECT_SPECIAL_65K",
        target_address=BUYER_ADDR,
        admin_base_cost=Decimal("2.00"),
        tenant_markup=Decimal("0.20"),
        total_user_deducted=Decimal("2.20"),
        status="PROCESSING",
        created_at=stale_ts,
    )
    db_session.add_all([o_bal, o_spec])
    await db_session.commit()

    moved = await finalize_stale_special_orders(db_session)
    assert moved == 2

    await db_session.refresh(o_bal)
    await db_session.refresh(o_spec)
    await db_session.refresh(user)
    await db_session.refresh(tenant)
    assert o_bal.status == "MANUAL_REVIEW"
    assert o_spec.status == "MANUAL_REVIEW"
    assert user.balance == Decimal("10.000000")
    assert tenant.deposit_balance == Decimal("100.000000")
