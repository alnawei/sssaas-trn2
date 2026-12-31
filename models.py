# models.py
from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import declarative_base

from config import DATABASE_URL
from utils.time_utils import utc_now

# ==================== 初始化数据库连接与会话池 ====================
# 🛡️ SRE 加固：扩容高并发连接池，开启 pool_pre_ping 防断联假死
engine = create_async_engine(
    DATABASE_URL,
    pool_size=10,
    max_overflow=20,
    pool_timeout=30,
    pool_pre_ping=True,
    pool_recycle=1800,
    echo=False,
)

# 🛡️ 核心修复：使用 async_sessionmaker 替代旧版的 sessionmaker，彻底消除 MissingGreenlet 懒加载冲突
AsyncSessionLocal = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
Base = declarative_base()


# ==================== 1. 系统全局配置表 ====================
class SystemConfig(Base):
    __tablename__ = 'system_configs'
    id = Column(Integer, primary_key=True, default=1)

    # --- 基础与收款配置 ---
    master_receive_address = Column(String(34), nullable=False)
    global_special_address = Column(String(34))

    # --- 定价与底价配置 ---
    clone_bot_price_usdt = Column(Numeric(10, 2), default=0)
    base_cost_65k = Column(Numeric(18, 6), default=0)
    base_cost_131k = Column(Numeric(18, 6), default=0)
    netts_cost_65k = Column(Numeric(18, 6), default=0)
    netts_cost_131k = Column(Numeric(18, 6), default=0)
    special_base_cost_65k = Column(Numeric(18, 6), default=0)
    special_base_cost_131k = Column(Numeric(18, 6), default=0)
    unactivated_fee_trx = Column(Numeric(18, 6), default=2.0)

    clone_fee_config = Column(String(255), default="30-29.9,365-299")
    is_special_energy_global_enabled = Column(Boolean, default=True)
    # --- 其他全局设置 ---
    show_customer_service = Column(Boolean, default=True)
    customer_service_link = Column(String(255))
    global_welcome_template = Column(Text)
    min_withdraw_amount = Column(Numeric(18, 6), default=100.0)
    zombie_tenant_days = Column(Integer, default=30)
    tron_api_keys = Column(String(1024), default="")
    special_auth_config = Column(String(1024), default="{}")

    # --- 超管财务预警与身份同步配置 ---
    super_admin_tg_id = Column(String(50), nullable=True)
    netts_alert_threshold = Column(Numeric(18, 2), default=50.0)
    tenant_alert_threshold = Column(Numeric(18, 2), default=15.0)


# ==================== 2. 波场 API 高可用节点池 ====================
class TronApiNode(Base):
    __tablename__ = 'tron_api_nodes'
    id = Column(Integer, primary_key=True, autoincrement=True)
    api_key = Column(String(512), nullable=False)
    rpc_url = Column(String(255), default='https://api.trongrid.io')
    weight = Column(Integer, default=10)
    is_active = Column(Boolean, default=True)
    fail_count = Column(Integer, default=0)
    last_used_at = Column(DateTime)
    cooldown_until = Column(DateTime, nullable=True)


# ==================== 3. 链上扫块指针表 ====================
class BlockScanPointer(Base):
    __tablename__ = 'block_scan_pointers'
    job_name = Column(String(64), primary_key=True)
    last_scanned_block = Column(BigInteger, nullable=False)
    address = Column(String(64))
    asset_type = Column(String(16))
    next_fingerprint = Column(String(255), nullable=True)
    snapshot_max_ts = Column(BigInteger, nullable=True)
    checkpoint_node_id = Column(Integer, nullable=True)
    updated_at = Column(DateTime, default=utc_now, onupdate=utc_now)


# ==================== 4. 核心租户表 ====================
class Tenant(Base):
    __tablename__ = 'tenants'
    id = Column(Integer, primary_key=True, autoincrement=True)
    owner_tg_id = Column(BigInteger, unique=True, nullable=False)
    bot_token = Column(String(512), nullable=False)
    bot_token_hash = Column(String(64), unique=True, nullable=True)
    deposit_balance = Column(Numeric(18, 6), default=0)
    profit_balance = Column(Numeric(18, 6), default=0)
    withdraw_address = Column(String(34))
    is_active = Column(Boolean, default=True)
    expire_time = Column(DateTime, nullable=False)
    last_active_time = Column(DateTime, default=utc_now)
    markup_65k = Column(Numeric(18, 6), default=0)
    markup_131k = Column(Numeric(18, 6), default=0)
    has_special_energy_right = Column(Boolean, default=False)
    special_expire_time = Column(DateTime, nullable=True)
    show_special_energy = Column(Boolean, default=True)
    special_energy_address = Column(String(34, collation='utf8mb4_bin'), unique=True, nullable=True)
    markup_special = Column(Numeric(18, 6), default=0)
    created_at = Column(DateTime, default=utc_now)
    is_banned = Column(Boolean, default=False)
    special_price_65k = Column(Numeric(18, 6), default=0)
    special_price_131k = Column(Numeric(18, 6), default=0)
    special_energy_duration = Column(String(10), nullable=False, default='1h')


# ==================== 5. C端消费者表 ====================
class User(Base):
    __tablename__ = 'users'
    __table_args__ = (
        UniqueConstraint('tenant_id', 'tg_user_id', name='uq_users_tenant_tg_user'),
    )
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    tenant_id = Column(Integer, ForeignKey('tenants.id', ondelete='CASCADE'), nullable=False)
    tg_user_id = Column(BigInteger, nullable=False)
    tg_first_name = Column(String(128))
    balance = Column(Numeric(18, 6), default=0)
    withdraw_address = Column(String(34))
    total_orders = Column(Integer, default=0)
    total_spent_trx = Column(Numeric(18, 6), default=0)
    default_receive_address_id = Column(BigInteger)
    created_at = Column(DateTime, default=utc_now)


# ==================== 6. 消费者能量接收地址表 ====================
class UserReceiveAddress(Base):
    __tablename__ = 'user_receive_addresses'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    user_id = Column(BigInteger, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    address = Column(String(34), nullable=False)
    created_at = Column(DateTime, default=utc_now)


# ==================== 7. 微小尾数充值订单表 ====================
class MicroDepositOrder(Base):
    __tablename__ = 'micro_deposit_orders'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    tenant_id = Column(Integer, nullable=False)
    user_id = Column(BigInteger, nullable=True)
    order_scope = Column(String(24), nullable=False, default='USER_BALANCE')
    base_amount = Column(Integer, nullable=False)
    fractional_amount = Column(Numeric(4, 3), nullable=False)
    expected_amount = Column(Numeric(10, 3), nullable=False)
    status = Column(String(32), default='PENDING')
    tx_hash = Column(String(64))
    created_at = Column(DateTime, default=utc_now)
    expired_at = Column(DateTime, nullable=False)


# ==================== 8. 提现审核订单表 ====================
class WithdrawOrder(Base):
    __tablename__ = 'withdraw_orders'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    tenant_id = Column(Integer, nullable=False)
    amount = Column(Numeric(18, 6), nullable=False)
    target_address = Column(String(34), nullable=False)
    status = Column(String(32), default='PENDING')
    tx_hash = Column(String(64))
    reject_reason = Column(String(255))
    created_at = Column(DateTime, default=utc_now)
    handled_at = Column(DateTime)


# ==================== 9. 核心交易能量派发订单表 ====================
class EnergyOrder(Base):
    __tablename__ = 'energy_orders'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    tenant_id = Column(Integer, nullable=False)
    user_id = Column(BigInteger)
    order_type = Column(String(32), nullable=False)
    target_address = Column(String(34), nullable=False)
    admin_base_cost = Column(Numeric(18, 6), default=0)
    tenant_markup = Column(Numeric(18, 6), default=0)
    is_unactivated_fee_charged = Column(Boolean, default=False)
    total_user_deducted = Column(Numeric(18, 6), default=0)
    status = Column(String(32), nullable=False, default='PENDING')
    tx_hash = Column(String(64))
    created_at = Column(DateTime, default=utc_now)
    updated_at = Column(DateTime, default=utc_now, onupdate=utc_now)


# ==================== 10. 防双花交易记录表 ====================
class ProcessedTx(Base):
    __tablename__ = 'processed_txs'
    tx_hash = Column(String(64), primary_key=True)
    created_at = Column(DateTime, default=utc_now, index=True)


# ==================== 11. 财务日报汇总表 ====================
class FinancialDailySummary(Base):
    __tablename__ = 'financial_daily_summaries'
    __table_args__ = (
        UniqueConstraint('summary_date', 'tenant_id', name='uq_financial_daily_summary_date_tenant'),
    )
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    summary_date = Column(Date, nullable=False)
    tenant_id = Column(Integer, nullable=False, default=0)
    deposit_success_count = Column(Integer, default=0)
    deposit_trx = Column(Numeric(18, 6), default=0)
    energy_success_count = Column(Integer, default=0)
    energy_refund_count = Column(Integer, default=0)
    energy_failed_count = Column(Integer, default=0)
    energy_user_paid_trx = Column(Numeric(18, 6), default=0)
    energy_refund_trx = Column(Numeric(18, 6), default=0)
    admin_cost_trx = Column(Numeric(18, 6), default=0)
    tenant_profit_trx = Column(Numeric(18, 6), default=0)
    withdraw_paid_count = Column(Integer, default=0)
    withdraw_paid_trx = Column(Numeric(18, 6), default=0)
    withdraw_rejected_count = Column(Integer, default=0)
    withdraw_rejected_trx = Column(Numeric(18, 6), default=0)
    saas_paid_count = Column(Integer, default=0)
    saas_paid_usdt = Column(Numeric(18, 6), default=0)
    created_at = Column(DateTime, default=utc_now)
    updated_at = Column(DateTime, default=utc_now, onupdate=utc_now)


# ==================== 12. 代理激活码表 ====================
class ActivationCode(Base):
    __tablename__ = 'activation_codes'
    id = Column(Integer, primary_key=True, autoincrement=True)
    code = Column(String(32), unique=True, nullable=False)
    duration_days = Column(Integer, nullable=False, default=30)
    includes_special_energy = Column(Boolean, default=False)
    is_used = Column(Boolean, default=False)
    used_by_tg_id = Column(String(50), nullable=True)
    created_at = Column(DateTime, default=utc_now)
    used_at = Column(DateTime, nullable=True)


# ==================== 13. SaaS 订阅开通订单表 ====================
class SaaSOrder(Base):
    __tablename__ = 'saas_orders'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    tg_user_id = Column(BigInteger, nullable=False)
    order_type = Column(String(32), nullable=False)
    days = Column(String(32), nullable=False)
    price = Column(Numeric(10, 2), nullable=False)
    status = Column(String(32), default='PENDING')
    tx_hash = Column(String(64), nullable=True)
    created_at = Column(DateTime, default=utc_now)


# ==================== 14. 资金变更审计流水表 (M-05 / F-29) ====================
class BalanceAuditLog(Base):
    __tablename__ = 'balance_audit_logs'
    __table_args__ = (
        Index('idx_balance_audit_tenant_created', 'tenant_id', 'created_at'),
        Index('idx_balance_audit_ref', 'ref_order_type', 'ref_order_id'),
    )
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    idempotency_key = Column(String(128), unique=True, nullable=False)
    operator_type = Column(String(24), nullable=False)
    operator_id = Column(BigInteger, nullable=True)
    tenant_id = Column(Integer, nullable=False, default=0)
    user_id = Column(BigInteger, nullable=True)
    account_type = Column(String(32), nullable=False)
    delta_amount = Column(Numeric(18, 6), nullable=False)
    balance_before = Column(Numeric(18, 6), nullable=False)
    balance_after = Column(Numeric(18, 6), nullable=False)
    ref_order_type = Column(String(32), nullable=True)
    ref_order_id = Column(BigInteger, nullable=True)
    reason = Column(String(255), nullable=False)
    created_at = Column(DateTime, nullable=False, default=utc_now)
