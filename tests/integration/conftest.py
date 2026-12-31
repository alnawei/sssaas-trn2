import os

import pytest
import pytest_asyncio
from sqlalchemy import delete
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from models import (
    ActivationCode,
    BalanceAuditLog,
    Base,
    BlockScanPointer,
    EnergyOrder,
    FinancialDailySummary,
    MicroDepositOrder,
    ProcessedTx,
    SaaSOrder,
    SystemConfig,
    Tenant,
    TronApiNode,
    User,
    UserReceiveAddress,
    WithdrawOrder,
)

ALLOWED_TEST_DB_HOSTS = {"127.0.0.1", "localhost", "::1"}


def validate_safe_test_database_url(raw_url: str) -> str:
    """
    严格校验测试库连接，防止仅靠 URL 中含 'test' 就误连生产库：
    1. 主机必须是本地回环地址（127.0.0.1 / localhost / ::1）
    2. 数据库名称必须包含 'test'
    3. 必须使用专用非 root 测试账号
    """
    parsed = make_url(raw_url)
    host = (parsed.host or "").strip().lower()
    database = (parsed.database or "").strip().lower()
    username = (parsed.username or "").strip().lower()

    if host not in ALLOWED_TEST_DB_HOSTS:
        raise ValueError(f"Refusing non-local test database host: {host!r}")
    if not database or "test" not in database:
        raise ValueError(f"Refusing database name without 'test': {database!r}")
    if not username or username == "root":
        raise ValueError("Refusing root account for integration tests; use a dedicated test user.")
    return raw_url


@pytest.fixture(scope="session")
def test_database_url():
    url = os.getenv("TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to run database integration tests.")
    try:
        return validate_safe_test_database_url(url)
    except ValueError as exc:
        pytest.skip(f"Unsafe TEST_DATABASE_URL rejected: {exc}")


@pytest_asyncio.fixture(loop_scope="function")
async def test_engine(test_database_url):
    engine = create_async_engine(
        test_database_url,
        pool_pre_ping=True,
        poolclass=NullPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture(loop_scope="function")
async def db_session(test_engine):
    Session = async_sessionmaker(test_engine, expire_on_commit=False)
    async with Session() as session:
        for model in [
            BalanceAuditLog,
            FinancialDailySummary,
            ProcessedTx,
            BlockScanPointer,
            TronApiNode,
            ActivationCode,
            EnergyOrder,
            MicroDepositOrder,
            SaaSOrder,
            WithdrawOrder,
            UserReceiveAddress,
            User,
            Tenant,
            SystemConfig,
        ]:
            await session.execute(delete(model))
        await session.commit()
        yield session
        await session.rollback()
