"""Comprehensive unit, fault-injection, and security tests (Batches 1, 2, 6, 7)."""

from __future__ import annotations

import logging
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cryptography.fernet import Fernet
from redis.exceptions import ConnectionError as RedisConnectionError

import config
import netts_api
from bot_manager import SaaSBotManager
from middlewares.throttle import ThrottlingMiddleware
from tests.integration.conftest import validate_safe_test_database_url
from tron_scanner import (
    USDT_CONTRACT_ADDRESS,
    fetch_tron_paginated,
    is_valid_usdt_transfer,
    parse_valid_trx_transfer,
)
from utils.crypto import (
    CryptoConfigError,
    SecretManager,
    SensitiveLogFilter,
    TokenDecryptionError,
    sanitize_log_text,
)
from utils.time_utils import shanghai_day_utc_bounds, utc_now
from utils.validators import (
    escape_html,
    format_amount,
    parse_money,
    safe_html_preview,
    to_telegram_button_url,
    validate_bot_token,
    validate_customer_service_link,
    validate_rpc_url,
)


# ==================== 1. 金额精度与异常输入拦截 (F-21, NEW-07) ====================
@pytest.mark.parametrize(
    "bad_input",
    [
        "",
        "   ",
        None,
        "NaN",
        "nan",
        "sNaN",
        "Infinity",
        "-Infinity",
        "inf",
        "1e100",
        "1E-5",
        "-1",
        "-0.01",
        "0",
        "0.0000001",  # > 6 decimal places (silent MySQL truncation risk)
        "1000000001",  # exceeds max_value
        "12.34.56",
        "1_000",
        "abc",
    ],
)
def test_parse_money_rejects_dangerous_inputs(bad_input):
    with pytest.raises(ValueError):
        parse_money(bad_input, allow_zero=False, max_decimals=6, max_value=Decimal("1000000000"))


def test_parse_money_accepts_valid_and_enforces_min_value():
    assert parse_money("12.345678", max_decimals=6) == Decimal("12.345678")
    assert parse_money("0", allow_zero=True) == Decimal("0")
    assert parse_money("0.01", allow_zero=False, min_value=Decimal("0.01")) == Decimal("0.01")
    with pytest.raises(ValueError):
        parse_money("0.001", allow_zero=False, min_value=Decimal("0.01"))
    assert format_amount(Decimal("12.500000")) == "12.5"
    assert format_amount(Decimal("10.00")) == "10"


# ==================== 2. TRON TRC20 Transfer vs Approval & TRX contractRet (F-01, F-02) ====================
def test_usdt_filter_rejects_approval_and_wrong_contract():
    target = "TLa2f6VPqDgRE67v1736s7bJ8Ray5wYjU7"
    sender = "TNPeeaaFB7K9cmo4uQpcU32zGK8G1NYqeL"

    valid_tx = {
        "transaction_id": "a" * 64,
        "type": "Transfer",
        "block_timestamp": 1700000000000,
        "from": sender,
        "to": target,
        "value": "29900000",
        "token_info": {"address": USDT_CONTRACT_ADDRESS, "decimals": 6},
    }
    parsed = is_valid_usdt_transfer(valid_tx, target)
    assert parsed is not None
    assert parsed["amount"] == Decimal("29.9")

    # F-01: Approval event MUST be rejected!
    approval_tx = dict(valid_tx, type="Approval")
    assert is_valid_usdt_transfer(approval_tx, target) is None

    # Fake token contract MUST be rejected!
    fake_contract_tx = dict(valid_tx, token_info={"address": "TFakeContract111111111111111111111", "decimals": 6})
    assert is_valid_usdt_transfer(fake_contract_tx, target) is None

    # Outgoing transfer (from == target) MUST be rejected!
    outgoing_tx = dict(valid_tx, **{"from": target, "to": sender})
    assert is_valid_usdt_transfer(outgoing_tx, target) is None


def test_trx_filter_checks_contract_ret_and_empty_ret():
    target = "TLa2f6VPqDgRE67v1736s7bJ8Ray5wYjU7"
    sender = "TNPeeaaFB7K9cmo4uQpcU32zGK8G1NYqeL"

    valid_tx = {
        "txID": "b" * 64,
        "block_timestamp": 1700000005000,
        "ret": [{"contractRet": "SUCCESS"}],
        "raw_data": {
            "contract": [
                {
                    "type": "TransferContract",
                    "parameter": {"value": {"owner_address": sender, "to_address": target, "amount": 10_120_000}},
                }
            ]
        },
    }
    parsed = parse_valid_trx_transfer(valid_tx, target)
    assert parsed is not None
    assert parsed["amount"] == Decimal("10.12")

    # F-02: Empty ret list or REVERT / OUT_OF_ENERGY MUST be rejected!
    assert parse_valid_trx_transfer(dict(valid_tx, ret=[]), target) is None
    assert parse_valid_trx_transfer(dict(valid_tx, ret=[{"contractRet": "OUT_OF_ENERGY"}]), target) is None
    assert parse_valid_trx_transfer(dict(valid_tx, ret=[{"contractRet": "REVERT"}]), target) is None


# ==================== 3. TronGrid 分页、Page 2 429 故障、1200 同毫秒粉尘、节点冷却恢复 (F-04, F-27) ====================
class _FakeHTTPResponse:
    def __init__(self, status: int, payload: dict | None = None):
        self.status = status
        self._payload = payload or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self):
        return self._payload

    async def text(self):
        return str(self._payload)


class _FakeSession:
    def __init__(self, nodes):
        self._nodes = nodes
        self.commits = 0

    async def execute(self, _stmt):
        nodes = self._nodes

        class _Res:
            def scalars(self):
                return SimpleNamespace(all=lambda: nodes)

        return _Res()

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        pass


@pytest.mark.asyncio
async def test_fetch_tron_paginated_page2_429_does_not_treat_partial_as_success():
    node = SimpleNamespace(
        id=1,
        api_key="test-key-1",
        rpc_url="https://api.trongrid.io",
        is_active=True,
        fail_count=0,
        last_used_at=None,
        cooldown_until=None,
    )
    fake_db = _FakeSession([node])
    calls = []

    class _Client:
        def get(self, url, headers=None, params=None, timeout=10):
            calls.append(dict(params or {}))
            if "fingerprint" not in (params or {}):
                return _FakeHTTPResponse(
                    200,
                    {"data": [{"txID": "tx1", "block_timestamp": 1700000001000}], "meta": {"fingerprint": "fp_page2"}},
                )
            return _FakeHTTPResponse(429, {"error": "rate limit"})

    res = await fetch_tron_paginated(
        address="TLa2f6VPqDgRE67v1736s7bJ8Ray5wYjU7",
        session=fake_db,
        endpoint="transactions",
        base_params={},
        min_timestamp=1700000000000,
        max_timestamp=1700000010000,
        client=_Client(),
    )
    assert res["success"] is False
    assert res["data"] == []
    assert node.fail_count == 1
    assert calls[0]["only_confirmed"] == "true"
    assert calls[0]["only_to"] == "true"
    assert calls[0]["order_by"] == "block_timestamp,asc"
    assert calls[0]["max_timestamp"] == "1700000010000"


@pytest.mark.asyncio
async def test_fetch_tron_paginated_drains_1200_same_millisecond_dust_txs():
    node = SimpleNamespace(
        id=2,
        api_key="test-key-2",
        rpc_url="https://api.trongrid.io",
        is_active=True,
        fail_count=0,
        last_used_at=None,
        cooldown_until=None,
    )
    fake_db = _FakeSession([node])
    same_ts = 1700000050000

    class _DustClient:
        def __init__(self):
            self.page = 0

        def get(self, url, headers=None, params=None, timeout=10):
            self.page += 1
            rows = [{"txID": f"dust_{self.page}_{i}", "block_timestamp": same_ts} for i in range(200)]
            meta = {"fingerprint": f"fp_{self.page + 1}"} if self.page < 6 else {}
            return _FakeHTTPResponse(200, {"data": rows, "meta": meta})

    res = await fetch_tron_paginated(
        address="TLa2f6VPqDgRE67v1736s7bJ8Ray5wYjU7",
        session=fake_db,
        endpoint="transactions",
        base_params={},
        min_timestamp=same_ts,
        max_timestamp=same_ts + 1000,
        max_pages=5,
        same_ms_max_pages=20,
        client=_DustClient(),
    )
    assert res["success"] is True
    assert res["complete"] is True
    assert len(res["data"]) == 1200


@pytest.mark.asyncio
async def test_fetch_tron_paginated_node_cooldown_and_recovery_plus_ssrf_skip():
    # Node 1 has private IP (SSRF) -> must be skipped; Node 2 is in cooldown -> skipped; Node 3 is recovered -> used!
    bad_ssrf_node = SimpleNamespace(
        id=10,
        api_key="k1",
        rpc_url="https://169.254.169.254",
        is_active=True,
        fail_count=0,
        last_used_at=None,
        cooldown_until=None,
    )
    cooling_node = SimpleNamespace(
        id=11,
        api_key="k2",
        rpc_url="https://api.trongrid.io",
        is_active=True,
        fail_count=0,
        last_used_at=None,
        cooldown_until=utc_now() + timedelta(minutes=4),
    )
    recovered_node = SimpleNamespace(
        id=12,
        api_key="k3",
        rpc_url="https://api.trongrid.io",
        is_active=True,
        fail_count=9,
        last_used_at=None,
        cooldown_until=utc_now() - timedelta(seconds=5),
    )
    fake_db = _FakeSession([bad_ssrf_node, cooling_node, recovered_node])
    requested_urls = []

    class _Client:
        def get(self, url, headers=None, params=None, timeout=10):
            requested_urls.append((url, headers.get("TRON-PRO-API-KEY")))
            return _FakeHTTPResponse(500, {"error": "upstream error"})

    res = await fetch_tron_paginated(
        address="TLa2f6VPqDgRE67v1736s7bJ8Ray5wYjU7",
        session=fake_db,
        endpoint="transactions",
        base_params={},
        client=_Client(),
    )
    assert res["success"] is False
    # SSRF node and cooling node were NEVER called; recovered node reached 10 failures -> cooled down (NOT permanently disabled!)
    assert len(requested_urls) == 1
    assert requested_urls[0][1] == "k3"
    assert recovered_node.is_active is True
    assert recovered_node.cooldown_until is not None
    assert recovered_node.cooldown_until > utc_now()
    assert recovered_node.fail_count == 0


# ==================== 4. Netts 三态、X-Idempotency-Key 与 get_balance 返回 None (F-05, F-26, F-31) ====================
def test_netts_idempotency_key_deterministic_64_hex():
    k1 = netts_api.build_idempotency_key("TLa2f6VPqDgRE67v1736s7bJ8Ray5wYjU7", 65000, 42)
    k2 = netts_api.build_idempotency_key("TLa2f6VPqDgRE67v1736s7bJ8Ray5wYjU7", 65000, 42)
    k3 = netts_api.build_idempotency_key("TLa2f6VPqDgRE67v1736s7bJ8Ray5wYjU7", 65000, 43)
    assert k1 == k2
    assert k1 != k3
    assert len(k1) == 64


@pytest.mark.asyncio
async def test_netts_get_balance_returns_none_on_http_error_or_timeout(monkeypatch):
    class _ErrResp:
        status = 401

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def text(self):
            return "unauthorized"

    class _ErrClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def get(self, *args, **kwargs):
            return _ErrResp()

    monkeypatch.setattr(netts_api.aiohttp, "ClientSession", _ErrClient)
    bal = await netts_api.get_balance()
    assert bal is None  # NEVER 0.0 on error!


@pytest.mark.asyncio
async def test_netts_delegate_energy_disconnect_is_uncertain_and_sends_idempotency_key(monkeypatch):
    captured_headers = {}

    class _DisconnectClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def post(self, url, headers=None, json=None, data=None, timeout=None):
            captured_headers.update(headers or {})
            raise netts_api.aiohttp.ClientConnectionError("connection reset by peer")

    monkeypatch.setattr(netts_api.aiohttp, "ClientSession", _DisconnectClient)
    res = await netts_api.delegate_energy("TLa2f6VPqDgRE67v1736s7bJ8Ray5wYjU7", 65000, "1h", order_id=999)
    assert res["success"] is False
    assert res["uncertain"] is True
    assert "X-Idempotency-Key" in captured_headers
    assert len(captured_headers["X-Idempotency-Key"]) == 64


# ==================== 5. Redis 故障分层降级 (F-19) ====================
@pytest.mark.asyncio
async def test_throttle_middleware_degrades_to_bounded_local_cache_on_redis_outage():
    broken_redis = AsyncMock()
    broken_redis.set.side_effect = RedisConnectionError("redis down")
    mw = ThrottlingMiddleware(broken_redis, rate_limit=2, max_local_keys=100)

    handler = AsyncMock(return_value="ok")
    from aiogram.types import Message

    # Construct lightweight mock that passes isinstance(event, Message) via subclass or patch?
    # Use MagicMock(spec=Message) so isinstance(event, Message) is True!
    from unittest.mock import MagicMock

    msg = MagicMock(spec=Message)
    msg.from_user = SimpleNamespace(id=555)
    data = {"bot": SimpleNamespace(id=1)}

    # First call passes (Fail-Open via local bucket)
    r1 = await mw(handler, msg, data)
    assert r1 == "ok"
    assert handler.await_count == 1

    # Immediate second call within 2s is rate-limited locally
    r2 = await mw(handler, msg, data)
    assert r2 is None
    assert handler.await_count == 1

    # Flooding 250 distinct users keeps local dict strictly bounded <= max_local_keys
    for uid in range(1000, 1250):
        m = MagicMock(spec=Message)
        m.from_user = SimpleNamespace(id=uid)
        await mw(handler, m, data)
    assert len(mw._local_buckets) <= mw.max_local_keys


# ==================== 6. 凭据加密、多密钥/独立 Pepper 轮换与日志脱敏 (F-23) ====================
def test_secret_manager_encryption_rotation_and_independent_pepper():
    k1 = Fernet.generate_key().decode()
    k2 = Fernet.generate_key().decode()
    p1 = "independent-pepper-one-abcdef0123456789"
    p2 = "independent-pepper-two-9876543210fedcba"

    # Must reject pepper reusing Fernet key
    bad_sm = SecretManager(encryption_keys=[k1], hash_peppers=[k1], require_encrypted=True)
    with pytest.raises(CryptoConfigError):
        bad_sm.validate_on_startup()

    # Must fail-fast when strict mode lacks keys
    empty_strict = SecretManager(encryption_keys=[], hash_peppers=[], require_encrypted=True)
    with pytest.raises(CryptoConfigError):
        empty_strict.validate_on_startup()

    # Normal encrypt/decrypt + hash
    sm1 = SecretManager(encryption_keys=[k1], hash_peppers=[p1], require_encrypted=True)
    sm1.validate_on_startup()
    raw_tok = "123456789:AAH_SecretBotTokenExample_987654321"
    enc1 = sm1.encrypt_secret(raw_tok)
    assert enc1.startswith("enc:v1:")
    assert raw_tok not in enc1
    assert sm1.decrypt_secret(enc1) == raw_tok
    h1 = sm1.compute_token_hash(raw_tok)
    assert len(h1) == 64

    # Plaintext rejected under require_encrypted=True
    with pytest.raises(TokenDecryptionError):
        sm1.decrypt_secret(raw_tok)

    # Corrupted ciphertext raises TokenDecryptionError
    with pytest.raises(TokenDecryptionError):
        sm1.decrypt_secret("enc:v1:corrupted-invalid-fernet-token")

    # MultiFernet rotation: [k2, k1] decrypts k1 & rotates to k2
    sm_rot = SecretManager(encryption_keys=[k2, k1], hash_peppers=[p2, p1], require_encrypted=True)
    assert sm_rot.decrypt_secret(enc1) == raw_tok
    enc2 = sm_rot.rotate_ciphertext(enc1)
    assert enc2 != enc1
    # Pure k2 decrypts enc2 cleanly
    sm2 = SecretManager(encryption_keys=[k2], hash_peppers=[p2], require_encrypted=True)
    assert sm2.decrypt_secret(enc2) == raw_tok
    # Multi-pepper lookup matches both old h1 and new h2 during rotation window
    h2 = sm2.compute_token_hash(raw_tok)
    assert h1 != h2
    assert h1 in sm_rot.all_token_hashes(raw_tok)
    assert h2 in sm_rot.all_token_hashes(raw_tok)


def test_sensitive_log_filter_redacts_tokens_keys_and_passwords():
    raw = (
        "Bot 123456789:AAH_VerySecretBotToken_0011223344 failed "
        "mysql+aiomysql://bot:P@ss#123@127.0.0.1:3306/nlbot "
        "redis://:RedisSec!@127.0.0.1:6379/0 "
        "TRON-PRO-API-KEY=my-secret-trongrid-key "
        "cipher=enc:v1:gAAAAABlFakeCiphertextBlob1234567890=="
    )
    sanitized = sanitize_log_text(raw)
    assert "AAH_VerySecretBotToken" not in sanitized
    assert "P@ss#123" not in sanitized
    assert "RedisSec!" not in sanitized
    assert "my-secret-trongrid-key" not in sanitized
    assert "gAAAAABlFakeCiphertextBlob" not in sanitized

    flt = SensitiveLogFilter()
    rec = logging.LogRecord("test", logging.ERROR, __file__, 1, "Token=%s", ("123456789:AAH_VerySecretBotToken_0011223344",), None)
    assert flt.filter(rec) is True
    assert "AAH_VerySecretBotToken" not in rec.getMessage()


# ==================== 7. 配置、HTML 转义、客服链接、SSRF、时区、Token 在线校验与测试库护栏 ====================
def test_config_empty_fallback_and_special_char_password_encoding(monkeypatch):
    monkeypatch.setenv("TEST_EMPTY_VAR", "   ")
    assert config.get_env_or_default("TEST_EMPTY_VAR", "fallback_val") == "fallback_val"
    url = config.build_database_url(
        user="bot",
        password="p@ss#:/%?word",
        host="127.0.0.1",
        port=3306,
        database="nlbot",
    )
    assert "p%40ss%23%3A%2F%25%3Fword" in url


def test_html_escape_and_safe_preview():
    assert escape_html("<script>alert('x') & <b>bold</b></script>") == "&lt;script&gt;alert(&#x27;x&#x27;) &amp; &lt;b&gt;bold&lt;/b&gt;&lt;/script&gt;"
    preview = safe_html_preview("<b>Welcome to <i>TRON Energy</i></b> " + "A" * 50, max_len=20)
    assert "<b>" not in preview and "<i>" not in preview
    assert preview.endswith("...")


def test_customer_service_link_validation_and_normalization():
    ok, _, norm = validate_customer_service_link("@kefu_support01")
    assert ok and norm == "@kefu_support01"
    assert to_telegram_button_url("@kefu_support01") == "https://t.me/kefu_support01"
    assert to_telegram_button_url("t.me/kefu_support01") == "https://t.me/kefu_support01"

    for bad in ["kefu with spaces", "javascript:alert(1)", "http://example.com", "https://127.0.0.1/cs", "@ab"]:
        ok_bad, _, _ = validate_customer_service_link(bad)
        assert ok_bad is False
        assert to_telegram_button_url(bad) is None


@pytest.mark.parametrize(
    "unsafe_url",
    [
        "http://api.trongrid.io",
        "https://127.0.0.1",
        "https://localhost:8080",
        "https://169.254.169.254/latest/meta-data",
        "https://10.0.0.5",
        "https://192.168.1.10",
        "https://[::1]/v1",
        "https://metadata.google.internal",
        "https://user:pass@api.trongrid.io",
        "file:///etc/passwd",
        "gopher://127.0.0.1:6379",
    ],
)
def test_validate_rpc_url_blocks_ssrf(unsafe_url):
    ok, _, _ = validate_rpc_url(unsafe_url)
    assert ok is False


def test_validate_rpc_url_allows_public_https():
    ok, _, cleaned = validate_rpc_url("https://api.trongrid.io/")
    assert ok is True
    assert cleaned == "https://api.trongrid.io"


def test_validate_bot_token_rejects_master_and_bad_format():
    master = "999999999:AAH_MasterBotTokenExample_0123456789"
    assert validate_bot_token(master, master_bot_token=master)[0] is False
    assert validate_bot_token("not-a-token", master_bot_token=master)[0] is False
    assert validate_bot_token("123456789:AAH_ValidSubBotTokenExample_012345", master_bot_token=master)[0] is True


def test_shanghai_calendar_day_utc_bounds():
    start_utc, end_utc = shanghai_day_utc_bounds(date(2026, 6, 15))
    assert start_utc.isoformat() == "2026-06-14T16:00:00"
    assert end_utc.isoformat() == "2026-06-15T16:00:00"


@pytest.mark.asyncio
async def test_validate_bot_token_online_always_closes_session(monkeypatch):
    closed = {"flag": False}

    class _FakeBot:
        def __init__(self, *args, **kwargs):
            self.session = SimpleNamespace(close=self._close)

        async def _close(self):
            closed["flag"] = True

        async def get_me(self):
            raise RuntimeError("401 Unauthorized")

    import bot_manager as bm_mod

    monkeypatch.setattr(bm_mod, "Bot", _FakeBot)
    mgr = SaaSBotManager(redis_client=AsyncMock())
    ok, username, msg = await mgr.validate_bot_token_online("123456789:AAH_InvalidTokenExample_0123456789")
    assert ok is False
    assert username is None
    assert "原机器人" in msg
    assert closed["flag"] is True


def test_safe_test_db_guard_rejects_remote_non_test_or_root():
    assert validate_safe_test_database_url("mysql+aiomysql://nlbot_test:pw@127.0.0.1:13306/nlbot_audit_test")
    with pytest.raises(ValueError):
        validate_safe_test_database_url("mysql+aiomysql://nlbot_test:pw@10.0.0.5:3306/nlbot_test")
    with pytest.raises(ValueError):
        validate_safe_test_database_url("mysql+aiomysql://nlbot_test:pw@127.0.0.1:3306/nlbot_prod")
    with pytest.raises(ValueError):
        validate_safe_test_database_url("mysql+aiomysql://root:pw@127.0.0.1:3306/nlbot_test")
