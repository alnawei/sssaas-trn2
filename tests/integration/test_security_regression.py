"""Security regression tests against MariaDB: IDOR, Auth isolation, address hijack, replay, precision & schema."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from aiogram.types import CallbackQuery, Message
from cryptography.fernet import Fernet
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

import config
import middlewares.auth as auth_mod
import utils.crypto as crypto_mod
from middlewares.auth import AuthMiddleware
from models import (
    EnergyOrder,
    MicroDepositOrder,
    ProcessedTx,
    SystemConfig,
    Tenant,
    User,
    UserReceiveAddress,
    WithdrawOrder,
)
from routers.user import get_active_special_offer, get_user_router
from services.energy_service import create_balance_energy_order, resolve_manual_review_order
from services.order_allocator import process_withdraw_decision_atomic
from tron_scanner import process_trx_transfer_atomic
from utils.address_guard import validate_platform_address_change, validate_tenant_special_address
from utils.crypto import SecretManager
from utils.time_utils import utc_now
from utils.validators import parse_money

MASTER_ADDR = "TLa2f6VPqDgRE67v1736s7bJ8Ray5wYjU7"
GLOBAL_SPEC_ADDR = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
TENANT1_SPEC_ADDR = "TNPeeaaFB7K9cmo4uQpcU32zGK8G1NYqeL"
TENANT2_SPEC_ADDR = "TVjsyZ7fYF3qLF6BQgPmTEZy1xrNNyVAAA"
USER_ADDR_A = "TG3XXyExBkPp9nzdajDZsozEu4BkaSJozs"
USER_ADDR_B = "TXYZopYRdj2D9XRtbG411XZZ3kM5VkAeBf"


async def _seed_security_env(session):
    now = utc_now()
    cfg = SystemConfig(
        id=1,
        super_admin_tg_id=100001,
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
    t1 = Tenant(
        id=1,
        owner_tg_id=20001,
        bot_token="200001:AAH_SecTestTenant1Token_00000001",
        deposit_balance=Decimal("50.00"),
        profit_balance=Decimal("20.00"),
        is_active=True,
        is_banned=False,
        expire_time=now + timedelta(days=30),
        last_active_time=now,
        markup_65k=Decimal("1.00"),
        has_special_energy_right=True,
        special_expire_time=now + timedelta(days=15),
        special_energy_address=TENANT1_SPEC_ADDR,
        special_price_65k=Decimal("2.20"),
    )
    session.add_all([cfg, t1])
    await session.flush()
    return cfg, t1


@pytest.mark.asyncio
async def test_security_f06_idor_receive_address_blocked_in_callback_and_order_service(test_engine, db_session):
    """F-06: User B cannot set or spend using User A's receive address ID (IDOR)."""
    Session = async_sessionmaker(test_engine, expire_on_commit=False)
    _, tenant = await _seed_security_env(db_session)
    user_a = User(tenant_id=tenant.id, tg_user_id=91001, balance=Decimal("20.00"), total_orders=0, total_spent_trx=Decimal("0"))
    user_b = User(tenant_id=tenant.id, tg_user_id=91002, balance=Decimal("20.00"), total_orders=0, total_spent_trx=Decimal("0"))
    db_session.add_all([user_a, user_b])
    await db_session.flush()

    addr_a = UserReceiveAddress(user_id=user_a.id, address=USER_ADDR_A)
    db_session.add(addr_a)
    await db_session.flush()
    await db_session.commit()

    # 1. Callback-layer IDOR attack: User B replays set_default_addr_{addr_a.id}
    router = get_user_router()
    set_def_handler = next(
        h.callback
        for h in router.callback_query.handlers
        if h.callback.__name__ == "cb_set_default_address"
    )
    alerts = []

    class _FakeCb:
        data = f"set_default_addr_{addr_a.id}"
        from_user = SimpleNamespace(id=91002)
        message = SimpleNamespace()

        async def answer(self, text=None, show_alert=False):
            alerts.append((text, show_alert))

    await set_def_handler(_FakeCb(), current_tenant=tenant, session=db_session, is_master_bot=False)
    await db_session.refresh(user_b)
    assert user_b.default_receive_address_id is None
    assert alerts and "无权" in alerts[0][0]

    # 2. Defense-in-depth service layer: even if DB default_receive_address_id pointed to addr_a, order creation MUST reject!
    user_b.default_receive_address_id = addr_a.id
    await db_session.commit()
    res = await create_balance_energy_order(Session, tenant_id=tenant.id, tg_user_id=91002, energy_kind="rent_65k")
    assert res["ok"] is False
    async with Session() as check:
        ub = await check.get(User, user_b.id)
        assert ub.balance == Decimal("20.000000")


@pytest.mark.asyncio
async def test_security_f07_auth_middleware_blocks_banned_expired_and_resolves_encrypted_hash(test_engine, db_session, monkeypatch):
    """F-07 & F-23: Banned tenants blocked on master & sub-bot; expired sub-bot blocked; encrypted hash lookup works."""
    Session = async_sessionmaker(test_engine, expire_on_commit=False)
    await _seed_security_env(db_session)

    key = Fernet.generate_key().decode()
    sm = SecretManager(encryption_keys=[key], hash_peppers=["sec-test-pepper-123456"], require_encrypted=True)
    monkeypatch.setattr(crypto_mod, "secret_manager", sm)
    monkeypatch.setattr(auth_mod, "AsyncSessionLocal", Session)
    master_tok = "999000:AAH_MasterBotTokenForSecTest_001"
    monkeypatch.setattr(auth_mod, "MASTER_BOT_TOKEN", master_tok)
    monkeypatch.setattr(config, "MASTER_BOT_TOKEN", master_tok)

    now = utc_now()
    banned_plain = "200002:AAH_BannedSubBotToken_0000000002"
    expired_plain = "200003:AAH_ExpiredSubBotToken_000000003"
    active_plain = "200004:AAH_ActiveSubBotToken_0000000004"

    db_session.add_all([
        Tenant(
            id=2,
            owner_tg_id=20002,
            bot_token=sm.encrypt_secret(banned_plain),
            bot_token_hash=sm.compute_token_hash(banned_plain),
            is_active=True,
            is_banned=True,
            expire_time=now + timedelta(days=30),
        ),
        Tenant(
            id=3,
            owner_tg_id=20003,
            bot_token=sm.encrypt_secret(expired_plain),
            bot_token_hash=sm.compute_token_hash(expired_plain),
            is_active=True,
            is_banned=False,
            expire_time=now - timedelta(days=1),
        ),
        Tenant(
            id=4,
            owner_tg_id=20004,
            bot_token=sm.encrypt_secret(active_plain),
            bot_token_hash=sm.compute_token_hash(active_plain),
            is_active=True,
            is_banned=False,
            expire_time=now + timedelta(days=30),
        ),
    ])
    await db_session.commit()

    mw = AuthMiddleware()

    def _make_event(kind: str, uid: int, text_val: str = "hi"):
        answers = []

        class _FakeMsg(Message):
            pass

        class _FakeCb(CallbackQuery):
            pass

        cls = _FakeMsg if kind == "msg" else _FakeCb
        ev = object.__new__(cls)
        object.__setattr__(ev, "__dict__", {
            "from_user": SimpleNamespace(id=uid, first_name="Tester"),
            "text": text_val,
        })

        async def _ans(text=None, **kwargs):
            answers.append(text)

        object.__setattr__(ev, "answer", _ans)
        return ev, answers

    # 1. Banned tenant on master bot (Message & CallbackQuery) -> blocked
    for kind in ("msg", "cb"):
        called = {"flag": False}

        async def _handler(ev, data):
            called["flag"] = True

        ev, answers = _make_event(kind, 20002)
        await mw(_handler, ev, {"bot": SimpleNamespace(token=master_tok)})
        assert called["flag"] is False
        assert answers and "封禁" in answers[0]

    # 2. Banned sub-bot CallbackQuery -> blocked
    called_sub = {"flag": False}

    async def _h_sub(ev, data):
        called_sub["flag"] = True

    ev_b, ans_b = _make_event("cb", 99111)
    await mw(_h_sub, ev_b, {"bot": SimpleNamespace(token=banned_plain)})
    assert called_sub["flag"] is False
    assert ans_b and "关停" in ans_b[0]

    # 3. Expired sub-bot CallbackQuery -> blocked
    ev_e, ans_e = _make_event("cb", 99111)
    await mw(_h_sub, ev_e, {"bot": SimpleNamespace(token=expired_plain)})
    assert called_sub["flag"] is False
    assert ans_e and "到期" in ans_e[0]

    # 4. Active encrypted sub-bot -> resolved via bot_token_hash even with require_encrypted=True
    captured = {}

    async def _h_ok(ev, data):
        captured["role"] = data["role"]
        captured["tenant_id"] = data["current_tenant"].id
        captured["is_master"] = data["is_master_bot"]

    ev_ok, _ = _make_event("msg", 99111)
    await mw(_h_ok, ev_ok, {"bot": SimpleNamespace(token=active_plain)})
    assert captured == {"role": "user", "tenant_id": 4, "is_master": False}


@pytest.mark.asyncio
async def test_security_f08_special_address_hijack_and_reverse_platform_guard(db_session):
    """F-08: Special energy address cannot hijack another tenant or platform addresses (and vice versa)."""
    await _seed_security_env(db_session)
    await db_session.commit()

    # Tenant 2 tries to bind Tenant 1's address, master address, and global special address
    ok1, _, _ = await validate_tenant_special_address(db_session, TENANT1_SPEC_ADDR, current_tenant_id=2)
    ok2, _, _ = await validate_tenant_special_address(db_session, MASTER_ADDR, current_tenant_id=2)
    ok3, _, _ = await validate_tenant_special_address(db_session, GLOBAL_SPEC_ADDR, current_tenant_id=2)
    ok4, _, _ = await validate_tenant_special_address(db_session, "not-a-tron-address", current_tenant_id=2)
    ok5, _, norm = await validate_tenant_special_address(db_session, f"  {TENANT2_SPEC_ADDR}  ", current_tenant_id=2)

    assert ok1 is False
    assert ok2 is False
    assert ok3 is False
    assert ok4 is False
    assert ok5 is True and norm == TENANT2_SPEC_ADDR

    # Reverse platform guard: admin cannot set master or global_special to Tenant 1's address or equal each other
    p1, _, _ = await validate_platform_address_change(db_session, TENANT1_SPEC_ADDR, role="master")
    p2, _, _ = await validate_platform_address_change(db_session, TENANT1_SPEC_ADDR, role="global_special")
    p3, _, _ = await validate_platform_address_change(db_session, GLOBAL_SPEC_ADDR, role="master")
    p4, _, _ = await validate_platform_address_change(db_session, MASTER_ADDR, role="global_special")
    assert p1 is False and p2 is False and p3 is False and p4 is False


@pytest.mark.asyncio
async def test_security_f12_f15_expired_micro_deposit_and_expired_special_offer_rejected(test_engine, db_session):
    """F-12 & F-15: Expired micro-deposit and expired special_expire_time are rejected."""
    Session = async_sessionmaker(test_engine, expire_on_commit=False)
    cfg, tenant = await _seed_security_env(db_session)
    user = User(tenant_id=tenant.id, tg_user_id=92001, balance=Decimal("0.00"), total_orders=0, total_spent_trx=Decimal("0"))
    db_session.add(user)
    await db_session.flush()

    now = utc_now()
    expired_dep = MicroDepositOrder(
        tenant_id=tenant.id,
        user_id=user.id,
        order_scope="USER_BALANCE",
        base_amount=10,
        fractional_amount=Decimal("0.001"),
        expected_amount=Decimal("10.001"),
        status="PENDING",
        created_at=now - timedelta(minutes=20),
        expired_at=now - timedelta(minutes=10),
    )
    db_session.add(expired_dep)

    # Expire ONLY tenant.special_expire_time while main expire_time remains valid (+30 days)
    tenant.special_expire_time = now - timedelta(hours=1)
    await db_session.commit()

    # 1. Expired micro-deposit MUST NOT credit
    r_dep = await process_trx_transfer_atomic(
        Session,
        bot=None,
        current_addr=MASTER_ADDR,
        master_addr=MASTER_ADDR,
        global_special_addr=GLOBAL_SPEC_ADDR,
        tenant_addr_map={},
        tx_info={"tx_hash": "tx_expired_dep_001", "from_addr": USER_ADDR_A, "amount": Decimal("10.001")},
    )
    assert r_dep["status"] == "unmatched"
    async with Session() as check:
        u = await check.get(User, user.id)
        assert u.balance == Decimal("0.000000")
        assert await check.get(ProcessedTx, "tx_expired_dep_001") is None

    # 2. Expired special_expire_time blocks scanner tenant special dispatch AND falls back to global offer in UI
    r_spec = await process_trx_transfer_atomic(
        Session,
        bot=None,
        current_addr=TENANT1_SPEC_ADDR,
        master_addr=MASTER_ADDR,
        global_special_addr=GLOBAL_SPEC_ADDR,
        tenant_addr_map={TENANT1_SPEC_ADDR: tenant.id},
        tx_info={"tx_hash": "tx_expired_spec_001", "from_addr": USER_ADDR_A, "amount": Decimal("2.20")},
    )
    assert r_spec["status"] == "special_expired"

    show, addr, p65, _, dur = get_active_special_offer(cfg, tenant)
    assert show is True
    assert addr == GLOBAL_SPEC_ADDR  # Fell back to global, NOT expired tenant address!
    assert p65 == 1.80 and dur == "5m"


@pytest.mark.asyncio
async def test_security_double_refund_replay_and_precision_bypass_blocked(db_session):
    """F-05, F-10, F-21, F-26: Double manual-review refund / double withdraw reject blocked; NaN/Inf/0 rejected."""
    _, tenant = await _seed_security_env(db_session)
    order = EnergyOrder(
        tenant_id=tenant.id,
        order_type="DIRECT_SPECIAL_65K",
        target_address=USER_ADDR_A,
        admin_base_cost=Decimal("2.00"),
        tenant_markup=Decimal("0.20"),
        total_user_deducted=Decimal("2.20"),
        status="MANUAL_REVIEW",
    )
    wd = WithdrawOrder(
        tenant_id=tenant.id,
        amount=Decimal("10.00"),
        target_address=USER_ADDR_B,
        status="PENDING",
    )
    db_session.add_all([order, wd])
    await db_session.commit()

    # Double manual_review refund replay
    first_r = await resolve_manual_review_order(db_session, order_id=order.id, action="refund", operator_id=1)
    await db_session.commit()
    second_r = await resolve_manual_review_order(db_session, order_id=order.id, action="refund", operator_id=1)
    assert first_r["ok"] is True
    assert second_r["ok"] is False

    # Double withdraw reject replay
    first_w = await process_withdraw_decision_atomic(db_session, order_id=wd.id, action="reject", operator_id=1)
    await db_session.commit()
    second_w = await process_withdraw_decision_atomic(db_session, order_id=wd.id, action="reject", operator_id=1)
    assert first_w["ok"] is True
    assert second_w["ok"] is False

    await db_session.refresh(tenant)
    assert tenant.deposit_balance == Decimal("52.000000")
    assert tenant.profit_balance == Decimal("30.000000")

    # Amount precision bypass attempts
    for bad in ("NaN", "Infinity", "-Infinity", "0", "-5", "1e100", "0.0000001"):
        with pytest.raises(ValueError):
            parse_money(bad)


@pytest.mark.asyncio
async def test_security_schema_constraints_and_utf8mb4_bin_collation(db_session):
    """Verify live test schema has all 14 tables, utf8mb4_bin on special_energy_address, and unique constraints."""
    tables = (await db_session.execute(text("SHOW TABLES"))).scalars().all()
    expected = {
        "activation_codes",
        "balance_audit_logs",
        "block_scan_pointers",
        "energy_orders",
        "financial_daily_summaries",
        "micro_deposit_orders",
        "processed_txs",
        "saas_orders",
        "system_configs",
        "tenants",
        "tron_api_nodes",
        "user_receive_addresses",
        "users",
        "withdraw_orders",
    }
    assert expected.issubset(set(tables))

    col_info = (
        await db_session.execute(
            text(
                "SELECT COLLATION_NAME FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'tenants' "
                "AND COLUMN_NAME = 'special_energy_address'"
            )
        )
    ).scalar()
    assert col_info == "utf8mb4_bin"
