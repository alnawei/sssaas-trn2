import os
from pathlib import Path
from typing import Optional
from sqlalchemy.engine import URL

PROJECT_ROOT = Path(__file__).resolve().parent


def load_env_file(path: Optional[str | Path] = None) -> None:
    """读取项目根目录 .env；系统环境变量优先，不会被 .env 覆盖。"""
    env_path = Path(path) if path is not None else (PROJECT_ROOT / ".env")
    if not env_path.exists():
        return

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        clean_key = key.strip()
        clean_val = value.strip().strip('"').strip("'")
        if clean_key:
            os.environ.setdefault(clean_key, clean_val)


load_env_file()


def get_required_env(name: str) -> str:
    """读取必填配置；缺少或为空白时直接报错，避免机器人带空密钥启动。"""
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def get_env_or_default(name: str, default: str) -> str:
    """读取可选配置；未设置或仅空白字符串时回退到默认值（修复 F-28）。"""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip()


def get_int_env(name: str, default: int, *, min_value: int = 1) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        parsed = int(raw.strip())
    except ValueError as exc:
        raise RuntimeError(f"Invalid integer environment variable {name}") from exc
    if parsed < min_value:
        raise RuntimeError(f"Environment variable {name} must be >= {min_value}")
    return parsed


def build_database_url(
    *,
    user: str,
    password: str,
    host: str,
    port: int,
    database: str,
) -> str:
    """使用 SQLAlchemy URL.create 安全编码密码中的 @#:/%? 等特殊字符（修复 F-28）。"""
    url = URL.create(
        drivername="mysql+aiomysql",
        username=user,
        password=password,
        host=host,
        port=port,
        database=database,
        query={"charset": "utf8mb4"},
    )
    return url.render_as_string(hide_password=False)


# ================= 1. 基础与数据库配置 =================
DB_HOST = get_env_or_default("DB_HOST", "127.0.0.1")
DB_PORT = get_int_env("DB_PORT", 3306, min_value=1)
DB_USER = get_env_or_default("DB_USER", "bot")
DB_PASSWORD = get_required_env("DB_PASSWORD")
DB_NAME = get_env_or_default("DB_NAME", "bot")

# Redis 高可用与限流配置（空字符串同样安全回退默认值）
REDIS_URL = get_env_or_default("REDIS_URL", "redis://127.0.0.1:6379/0")

# 安全编码后的异步数据库 URI，供 AsyncSessionLocal 使用
DATABASE_URL = build_database_url(
    user=DB_USER,
    password=DB_PASSWORD,
    host=DB_HOST,
    port=DB_PORT,
    database=DB_NAME,
)

SCAN_INTERVAL = get_int_env("SCAN_INTERVAL", 5, min_value=1)  # 波场节点扫块轮询间隔 (秒)
MONITOR_INTERVAL_SECONDS = get_int_env("MONITOR_INTERVAL_SECONDS", 1800, min_value=30)
APP_LOCK_FILE = get_env_or_default("APP_LOCK_FILE", "")

# ================= 2. SaaS 母平台核心配置 =================
SUPER_ADMIN_ID = int(get_required_env("SUPER_ADMIN_ID"))
MASTER_BOT_TOKEN = get_required_env("MASTER_BOT_TOKEN")
SAAS_BOT_URL = get_env_or_default("SAAS_BOT_URL", "https://t.me/YourSaaSBotUsername")

# ================= 3. 供应链与发货配置 (Netts API) =================
SERVER_IP = get_required_env("SERVER_IP")  # 绑定 Netts 的白名单公网 IP
NETTS_API_KEY = get_required_env("NETTS_API_KEY")
NETTS_ORDER_URL_1H = get_env_or_default("NETTS_ORDER_URL_1H", "https://netts.io/apiv2/order1h")
NETTS_ORDER_URL_5M = get_env_or_default("NETTS_ORDER_URL_5M", "https://netts.io/apiv2/order5m")
NETTS_PRICING_URL = get_env_or_default("NETTS_PRICING_URL", "https://netts.io/apiv2/pricing")
NETTS_USERINFO_URL = get_env_or_default("NETTS_USERINFO_URL", "https://netts.io/apiv2/userinfo")
NETTS_ORDER_CHECK_URL = get_env_or_default("NETTS_ORDER_CHECK_URL", "https://netts.io/apiv2/order_check")

# ================= 4. 敏感凭据加密与密钥轮换配置 (Batch 7 / M-06) =================
# 逗号分隔的 Fernet 主密钥列表（首位用于加密，全部用于解密轮换）；未配置时处于灰度明文兼容期
DATA_ENCRYPTION_KEYS = get_env_or_default("DATA_ENCRYPTION_KEYS", "")
# 独立于 Fernet 的 HMAC-SHA256 Pepper 列表（用于计算 tenants.bot_token_hash 唯一索引）
TOKEN_HASH_PEPPERS = get_env_or_default("TOKEN_HASH_PEPPERS", "")
# 设为 true 时拒绝读取未加密的明文凭据（仅应在 M-06 全量加密回刷验证完成后开启）
REQUIRE_ENCRYPTED_SECRETS = get_env_or_default("REQUIRE_ENCRYPTED_SECRETS", "false").lower() in ("1", "true", "yes")
