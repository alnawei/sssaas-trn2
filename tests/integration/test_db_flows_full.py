"""Comprehensive DB integration tests against MariaDB covering Batches 1-7."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from cron_jobs import cleanup_zombie_tenants
from main import mount_active_tenants
from models import (
    BalanceAuditLog,
    EnergyOrder,
    FinancialDailySummary,
    MicroDepositOrder,
    ProcessedTx,
    SaaSOrder,
    SystemConfig,
    Tenant,
    User,
    UserReceiveAddress,
)
from services.cleanup_task import rollup_and_prune_financial_details
from services.energy_service import (
    create_balance_energy_order,
    resolve_manual_review_order,
    settle_balance_energy_order,
)
from services.order_allocator import allocate_micro_deposit_order
from tron_scanner import process_trx_transfer_atomic, process_usdt_transfer_atomic
from utils.crypto import SecretManager
from utils.time_utils import utc_now

MASTER_ADDR = "TLa2f6VPqDgRE67v1736s7bJ8Ray5wYjU7"
GLOBAL_SPEC_ADDR = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
TENANT_SPEC_ADDR = "TNPeeaaFB7K9cmo4uQpcU32zGK8G1NYqeL"
BUYER_ADDR = "TVjsyZ7fYF3qLF6BQgPmTEZy1xrNNyVAAA"


async def _seed_sys_config(session, **overrides):
    defaults = dict(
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
        zombie_tenant_days=30,
    )
    defaults.update(overrides)
    cfg = SystemConfig(**defaults)
    session.add(cfg)
    await session.flush()
    return cfg


async def _seed_tenant(session, tid: int = 1, **overrides):
    now = utc_now()
    defaults = dict(
        id=tid,
        owner_tg_id=20000 + tid,
        bot_token=f"{100000 + tid}:AAH_IntegrationTestToken_{tid:012d}",
        deposit_balance=Decimal("50.00"),
        profit_balance=Decimal("0.00"),
        is_active=True,
        is_banned=False,
        expire_time=now + timedelta(days=30),
        last_active_time=now,
        markup_65k=Decimal("1.00"),
        markup_131k=Decimal("2.00"),
        has_special_energy_right=True,
        special_expire_time=now + timedelta(days=15),
        special_energy_address=None,
        special_price_65k=Decimal("2.20"),
        special_price_131k=Decimal("4.20"),
        special_energy_duration="1h",
    )
    defaults.update(overrides)
    tenant = Tenant(**defaults)
    session.add(tenant)
    await session.flush()
    return tenant


@pytest.mark.asyncio
async def test_balance_energy_two_phase_lifecycle_and_zero_price_block(test_engine, db_session):
    Session = async_sessionmaker(test_engine, expire_on_commit=False)
    await _seed_sys_config(db_session, netts_cost_65k=Decimal("0.00"))
    tenant = await _seed_tenant(db_session, 1)
    user = User(tenant_id=tenant.id, tg_user_id=9001, balance=Decimal("20.00"), total_orders=0, total_spent_trx=Decimal("0"))
    db_session.add(user)
    await db_session.flush()
    addr = UserReceiveAddress(user_id=user.id, address=BUYER_ADDR)
    db_session.add(addr)
    await db_session.flush()
    user.default_receive_address_id = addr.id
    await db_session.commit()

    # F-11: netts_cost_65k == 0 MUST block order!
    blocked = await create_balance_energy_order(Session, tenant_id=tenant.id, tg_user_id=9001, energy_kind="rent_65k")
    assert blocked["ok"] is False

    # Restore valid netts_cost_65k and execute Phase 1 + Phase 2 success
    cfg = await db_session.get(SystemConfig, 1)
    cfg.netts_cost_65k = Decimal("1.50")
    await db_session.commit()

    p1 = await create_balance_energy_order(Session, tenant_id=tenant.id, tg_user_id=9001, energy_kind="rent_65k")
    assert p1["ok"] is True
    assert p1["price"] == Decimal("3.00")  # 1.50 + 0.50 + 1.00

    p2 = await settle_balance_energy_order(
        Session,
        order_id=p1["order_id"],
        dispatch_result={"success": True, "uncertain": False, "msg": "ok"},
    )
    assert p2["outcome"] == "success"

    async with Session() as check:
        u = await check.get(User, user.id)
        t = await check.get(Tenant, tenant.id)
        o = await check.get(EnergyOrder, p1["order_id"])
        assert u.balance == Decimal("17.000000")
        assert t.profit_balance == Decimal("1.000000")
        assert o.status == "SUCCESS"


@pytest.mark.asyncio
async def test_balance_energy_delivery_commit_failure_never_refunds(test_engine, db_session):
    Session = async_sessionmaker(test_engine, expire_on_commit=False)
    await _seed_sys_config(db_session)
    tenant = await _seed_tenant(db_session, 1)
    user = User(tenant_id=tenant.id, tg_user_id=9002, balance=Decimal("10.00"), total_orders=0, total_spent_trx=Decimal("0"))
    db_session.add(user)
    await db_session.flush()
    addr = UserReceiveAddress(user_id=user.id, address=BUYER_ADDR)
    db_session.add(addr)
    await db_session.flush()
    user.default_receive_address_id = addr.id
    await db_session.commit()

    p1 = await create_balance_energy_order(Session, tenant_id=tenant.id, tg_user_id=9002, energy_kind="rent_65k")
    assert p1["ok"] is True

    # Fault injection: first 3 commit attempts raise DB error; fallback session marks MANUAL_REVIEW
    attempts = {"n": 0}

    class _FlakySessionMaker:
        def __call__(self):
            attempts["n"] += 1
            real_cm = Session()
            if attempts["n"] <= 3:
                class _FailCommitCM:
                    async def __aenter__(self):
                        self._s = await real_cm.__aenter__()
                        self._orig_commit = self._s.commit

                        async def _boom():
                            raise RuntimeError("simulated DB commit drop after Netts delivery")

                        self._s.commit = _boom
                        return self._s

                    async def __aexit__(self, *args):
                        return await real_cm.__aexit__(*args)

                return _FailCommitCM()
            return real_cm

    p2 = await settle_balance_energy_order(
        _FlakySessionMaker(),
        order_id=p1["order_id"],
        dispatch_result={"success": True, "uncertain": False, "msg": "delivered"},
        max_commit_retries=3,
    )
    assert p2["outcome"] == "commit_failed_after_delivery"

    async with Session() as check:
        u = await check.get(User, user.id)
        o = await check.get(EnergyOrder, p1["order_id"])
        # User balance MUST stay debited (7.00), NEVER auto-refunded after delivery!
        assert u.balance == Decimal("7.000000")
        assert o.status == "MANUAL_REVIEW"


@pytest.mark.asyncio
async def test_direct_special_insufficient_deposit_global_real_cost_and_manual_review_audit(test_engine, db_session, monkeypatch):
    import tron_scanner as ts_mod

    spawned_tasks = []

    def _capture_task(coro, name=None):
        spawned_tasks.append(name)
        coro.close()
        return None

    monkeypatch.setattr(ts_mod.runtime_tasks, "create_task", _capture_task)

    Session = async_sessionmaker(test_engine, expire_on_commit=False)
    await _seed_sys_config(db_session)
    tenant = await _seed_tenant(
        db_session,
        1,
        deposit_balance=Decimal("0.50"),  # less than admin_base_cost (1.50 + 0.50 = 2.00)
        special_energy_address=TENANT_SPEC_ADDR,
    )
    await db_session.commit()

    # 1. Tenant insufficient deposit -> records FAILED_INSUFFICIENT_DEPOSIT & ProcessedTx (NEW-03)
    res_low = await process_trx_transfer_atomic(
        Session,
        bot=None,
        current_addr=TENANT_SPEC_ADDR,
        master_addr=MASTER_ADDR,
        global_special_addr=GLOBAL_SPEC_ADDR,
        tenant_addr_map={TENANT_SPEC_ADDR: tenant.id},
        tx_info={
            "tx_hash": "tx_low_deposit_001",
            "from_addr": BUYER_ADDR,
            "amount": Decimal("2.20"),
        },
    )
    assert res_low["status"] == "insufficient_deposit"
    async with Session() as check:
        failed_order = await check.scalar(select(EnergyOrder).where(EnergyOrder.tx_hash == "tx_low_deposit_001"))
        assert failed_order is not None
        assert failed_order.status == "FAILED_INSUFFICIENT_DEPOSIT"
        assert await check.get(ProcessedTx, "tx_low_deposit_001") is not None

    # 2. Global special records real netts_cost_65k (NOT hardcoded 0!) (NEW-03)
    res_global = await process_trx_transfer_atomic(
        Session,
        bot=None,
        current_addr=GLOBAL_SPEC_ADDR,
        master_addr=MASTER_ADDR,
        global_special_addr=GLOBAL_SPEC_ADDR,
        tenant_addr_map={TENANT_SPEC_ADDR: tenant.id},
        tx_info={
            "tx_hash": "tx_global_spec_001",
            "from_addr": BUYER_ADDR,
            "amount": Decimal("1.80"),
        },
    )
    assert res_global["status"] == "processed"
    assert len(spawned_tasks) == 1
    async with Session() as check:
        g_order = await check.scalar(select(EnergyOrder).where(EnergyOrder.tx_hash == "tx_global_spec_001"))
        assert g_order is not None
        assert g_order.admin_base_cost == Decimal("1.500000")
        assert g_order.tenant_id == 0

    # 3. DIRECT_SPECIAL_* MANUAL_REVIEW: success must NOT add profit_balance; refund restores deposit_balance + audit log!
    t = await db_session.get(Tenant, tenant.id)
    t.deposit_balance = Decimal("20.00")
    t.profit_balance = Decimal("5.00")
    order_s = EnergyOrder(
        tenant_id=tenant.id,
        order_type="DIRECT_SPECIAL_65K",
        target_address=BUYER_ADDR,
        admin_base_cost=Decimal("2.00"),
        tenant_markup=Decimal("0.20"),
        total_user_deducted=Decimal("2.20"),
        status="MANUAL_REVIEW",
    )
    order_r = EnergyOrder(
        tenant_id=tenant.id,
        order_type="DIRECT_SPECIAL_65K",
        target_address=BUYER_ADDR,
        admin_base_cost=Decimal("2.00"),
        tenant_markup=Decimal("0.20"),
        total_user_deducted=Decimal("2.20"),
        status="MANUAL_REVIEW",
    )
    db_session.add_all([order_s, order_r])
    await db_session.commit()

    r_ok = await resolve_manual_review_order(db_session, order_id=order_s.id, action="success", operator_id=1)
    assert r_ok["ok"] is True
    r_ref = await resolve_manual_review_order(db_session, order_id=order_r.id, action="refund", operator_id=1)
    assert r_ref["ok"] is True
    assert r_ref["refund_target"] == "tenant_deposit"
    await db_session.commit()

    refreshed_t = await db_session.get(Tenant, tenant.id)
    assert refreshed_t.profit_balance == Decimal("5.000000")  # Unchanged! NEW-02 enforced!
    assert refreshed_t.deposit_balance == Decimal("22.000000")  # Refunded 2.00!
    audit = await db_session.scalar(
        select(BalanceAuditLog).where(BalanceAuditLog.idempotency_key == f"manual_review:refund:{order_r.id}")
    )
    assert audit is not None
    assert audit.delta_amount == Decimal("2.000000")
    assert audit.balance_before == Decimal("20.000000")
    assert audit.balance_after == Decimal("22.000000")


@pytest.mark.asyncio
async def test_saas_renew_vs_special_independent_expiry_and_tx_hash(test_engine, db_session, monkeypatch):
    from bot_manager import bot_manager

    mounted_calls = []

    async def _fake_mount(tid, tok):
        mounted_calls.append(tid)
        return True

    monkeypatch.setattr(bot_manager, "mount_bot", _fake_mount)

    Session = async_sessionmaker(test_engine, expire_on_commit=False)
    await _seed_sys_config(db_session)
    now = utc_now()
    base_expire = now + timedelta(days=20)
    base_special = now + timedelta(days=5)
    tenant = await _seed_tenant(
        db_session,
        1,
        is_active=False,  # Stopped tenant: buying special/renew must auto-mount! (NEW-06)
        expire_time=base_expire,
        special_expire_time=base_special,
    )
    renew_order = SaaSOrder(
        tg_user_id=tenant.owner_tg_id,
        order_type="renew",
        days="30",
        price=Decimal("29.91"),
        status="PENDING",
        created_at=now,
    )
    special_order = SaaSOrder(
        tg_user_id=tenant.owner_tg_id,
        order_type="special",
        days="10",
        price=Decimal("9.92"),
        status="PENDING",
        created_at=now,
    )
    db_session.add_all([renew_order, special_order])
    await db_session.commit()

    # Pay renew order -> extends ONLY expire_time & hot-mounts stopped tenant
    r1 = await process_usdt_transfer_atomic(
        Session,
        bot=None,
        tx_info={"tx_hash": "tx_saas_renew_001", "amount": Decimal("29.91")},
    )
    assert r1["status"] == "processed"
    # Pay special order -> extends ONLY special_expire_time
    r2 = await process_usdt_transfer_atomic(
        Session,
        bot=None,
        tx_info={"tx_hash": "tx_saas_special_001", "amount": Decimal("9.92")},
    )
    assert r2["status"] == "processed"
    assert tenant.id in mounted_calls

    async with Session() as check:
        t = await check.get(Tenant, tenant.id)
        ro = await check.get(SaaSOrder, renew_order.id)
        so = await check.get(SaaSOrder, special_order.id)
        assert t.is_active is True
        assert ro.status == "PAID" and ro.tx_hash == "tx_saas_renew_001"
        assert so.status == "PAID" and so.tx_hash == "tx_saas_special_001"
        # expire_time extended by exactly 30 days (not 40!)
        assert abs((t.expire_time - (base_expire + timedelta(days=30))).total_seconds()) < 5
        # special_expire_time extended by exactly 10 days (independent!)
        assert abs((t.special_expire_time - (base_special + timedelta(days=10))).total_seconds()) < 5


@pytest.mark.asyncio
async def test_zombie_cleanup_protects_active_paid_tenant(test_engine, db_session, monkeypatch):
    Session = async_sessionmaker(test_engine, expire_on_commit=False)
    now = utc_now()
    paid_idle = await _seed_tenant(
        db_session,
        1,
        expire_time=now + timedelta(days=20),
        last_active_time=now - timedelta(days=90),
        is_active=True,
        is_banned=False,
    )
    expired_tenant = await _seed_tenant(
        db_session,
        2,
        expire_time=now - timedelta(days=1),
        last_active_time=now,
        is_active=True,
        is_banned=False,
    )
    await db_session.commit()

    import cron_jobs as cj_mod

    unmounted = []

    async def _fake_unmount(tid):
        unmounted.append(tid)

    monkeypatch.setattr(cj_mod, "AsyncSessionLocal", Session)
    monkeypatch.setattr(cj_mod.bot_manager, "unmount_bot", _fake_unmount)

    await cleanup_zombie_tenants()

    async with Session() as check:
        t1 = await check.get(Tenant, paid_idle.id)
        t2 = await check.get(Tenant, expired_tenant.id)
        assert t1.is_active is True  # Paid tenant NEVER killed!
        assert t2.is_active is False
        assert unmounted == [expired_tenant.id]


@pytest.mark.asyncio
async def test_exactly_once_financial_rollup_idempotent_and_accumulates_late_finalized(db_session):
    now = utc_now()
    old_time = now - timedelta(days=12)
    old_day = old_time.date()
    tenant = await _seed_tenant(db_session, 1)

    d1 = MicroDepositOrder(
        tenant_id=tenant.id,
        user_id=None,
        order_scope="TENANT_DEPOSIT",
        base_amount=100,
        fractional_amount=Decimal("0.010"),
        expected_amount=Decimal("100.010"),
        status="SUCCESS",
        created_at=old_time,
        expired_at=old_time + timedelta(minutes=10),
    )
    late_order = EnergyOrder(
        tenant_id=tenant.id,
        user_id=1,
        order_type="BALANCE_65K",
        target_address=BUYER_ADDR,
        admin_base_cost=Decimal("2.00"),
        tenant_markup=Decimal("1.00"),
        total_user_deducted=Decimal("3.00"),
        status="MANUAL_REVIEW",  # Not finalized yet during Run 1!
        created_at=old_time,
    )
    db_session.add_all([d1, late_order])
    await db_session.commit()

    # Run 1: rolls up d1, skips MANUAL_REVIEW late_order
    s1 = await rollup_and_prune_financial_details(db_session, now=now)
    assert s1["micro_deleted"] == 1
    assert s1["energy_deleted"] == 0

    # Run 2 (idempotency check): must change NOTHING
    s2 = await rollup_and_prune_financial_details(db_session, now=now)
    assert s2["micro_deleted"] == 0
    summary_after_r2 = await db_session.scalar(
        select(FinancialDailySummary).where(
            FinancialDailySummary.summary_date == old_day,
            FinancialDailySummary.tenant_id == tenant.id,
        )
    )
    assert summary_after_r2.deposit_success_count == 1
    assert summary_after_r2.deposit_trx == Decimal("100.010000")
    assert summary_after_r2.energy_success_count == 0

    # Now late_order gets finalized as SUCCESS -> Run 3 accumulates cleanly without losing d1!
    late_order.status = "SUCCESS"
    await db_session.commit()
    s3 = await rollup_and_prune_financial_details(db_session, now=now)
    assert s3["energy_deleted"] == 1

    await db_session.refresh(summary_after_r2)
    assert summary_after_r2.deposit_success_count == 1
    assert summary_after_r2.deposit_trx == Decimal("100.010000")
    assert summary_after_r2.energy_success_count == 1
    assert summary_after_r2.tenant_profit_trx == Decimal("1.000000")


@pytest.mark.asyncio
async def test_m01_base58_case_sensitive_unique_constraint_and_m02_tenant_null_uid(test_engine, db_session):
    Session = async_sessionmaker(test_engine, expire_on_commit=False)
    await _seed_sys_config(db_session)
    # Two strings differing ONLY in case must NOT collide under utf8mb4_bin
    t1 = await _seed_tenant(db_session, 1, special_energy_address="Taaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa1")
    t2 = await _seed_tenant(db_session, 2, special_energy_address="TAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA1")
    await db_session.commit()
    t1_id = t1.id
    assert t1.special_energy_address != t2.special_energy_address

    # Exact binary duplicate MUST raise IntegrityError
    t3 = Tenant(
        id=3,
        owner_tg_id=20003,
        bot_token="100003:AAH_IntegrationTestToken_000000000003",
        expire_time=utc_now() + timedelta(days=30),
        special_energy_address="Taaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa1",
    )
    db_session.add(t3)
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()

    # M-02: Tenant deposit with user_id=None succeeds cleanly with order_scope='TENANT_DEPOSIT'
    alloc = await allocate_micro_deposit_order(
        Session,
        tenant_id=t1_id,
        user_id=None,
        order_scope="TENANT_DEPOSIT",
        base_amount=100,
        engine=test_engine,
    )
    assert alloc["ok"] is True
    async with Session() as check:
        o = await check.get(MicroDepositOrder, alloc["order_id"])
        assert o.user_id is None
        assert o.order_scope == "TENANT_DEPOSIT"


@pytest.mark.asyncio
async def test_per_tenant_token_decryption_failure_isolation(test_engine, db_session):
    Session = async_sessionmaker(test_engine, expire_on_commit=False)
    key = Fernet.generate_key().decode()
    sm = SecretManager(encryption_keys=[key], hash_peppers=["test-pepper-0123456789"], require_encrypted=True)

    good_plain = "111111111:AAH_GoodTenantTokenExample_00000001"
    await _seed_tenant(
        db_session,
        1,
        bot_token=sm.encrypt_secret(good_plain),
        bot_token_hash=sm.compute_token_hash(good_plain),
        is_active=True,
        is_banned=False,
    )
    await _seed_tenant(
        db_session,
        2,
        bot_token="enc:v1:corrupted-ciphertext-cannot-decrypt",
        bot_token_hash="b" * 64,
        is_active=True,
        is_banned=False,
    )
    await db_session.commit()

    mounted = []

    class _FakeManager:
        async def mount_bot(self, tid, token):
            mounted.append((tid, token))
            return True

    report = await mount_active_tenants(Session, _FakeManager(), sm=sm)
    assert report["mounted_ids"] == [1]
    assert report["decrypt_failed_ids"] == [2]
    assert mounted == [(1, good_plain)]
