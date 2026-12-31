"""Unified input, money, HTML, link, Bot Token, and SSRF RPC URL validators (Batch 6)."""

from __future__ import annotations

import html
import ipaddress
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Optional
from urllib.parse import urlparse


_PLAIN_DECIMAL_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
_TG_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{4,31}$")
_BOT_TOKEN_RE = re.compile(r"^\d{5,15}:[A-Za-z0-9_-]{20,100}$")
_HTML_TAG_RE = re.compile(r"<[^>]+>")

_BLOCKED_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "metadata.google.internal",
    "metadata",
    "instance-data",
    "instance-data.ec2.internal",
}
_BLOCKED_HOST_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".home.arpa",
    ".lan",
)


def parse_money(
    raw: Optional[str],
    *,
    allow_zero: bool = False,
    max_decimals: int = 6,
    max_value: Decimal = Decimal("1000000000"),
    min_value: Optional[Decimal] = None,
    quantize_exp: Optional[Decimal] = None,
) -> Decimal:
    """
    Strictly parse monetary amounts:
    - Rejects None, blank strings, NaN, sNaN, Infinity, scientific notation (e.g. 1e100),
      negative numbers, excess decimal places (e.g. 0.0000001 -> silent DB truncation),
      zero when allow_zero=False, and values above max_value.
    """
    if raw is None or not isinstance(raw, str):
        raise ValueError("amount must be a string")

    text = raw.strip()
    if not text or len(text) > 32:
        raise ValueError("amount string empty or too long")

    # Reject scientific notation, NaN, Inf, underscores, signs other than plain decimal
    if not _PLAIN_DECIMAL_RE.match(text):
        raise ValueError("invalid decimal format")

    try:
        value = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError("invalid decimal") from exc

    if not value.is_finite():
        raise ValueError("non-finite decimal")

    if value < 0:
        raise ValueError("negative amount not allowed")
    if not allow_zero and value == 0:
        raise ValueError("zero amount not allowed")

    # Check fractional digit count directly on normalized string to avoid silent truncation
    if "." in text:
        frac = text.split(".", 1)[1]
        if len(frac) > max_decimals:
            raise ValueError(f"too many decimal places (max {max_decimals})")

    if value > max_value:
        raise ValueError("amount exceeds maximum limit")

    if quantize_exp is not None:
        value = value.quantize(quantize_exp, rounding=ROUND_HALF_UP)
        if not allow_zero and value <= 0:
            raise ValueError("quantized amount is zero")

    if min_value is not None and value < min_value:
        raise ValueError(f"amount below minimum {min_value}")

    return value


def format_amount(amount, decimals: int = 2) -> str:
    """Pure-Decimal amount formatter eliminating trailing zeros without float precision loss."""
    if amount is None:
        return "0"
    try:
        dec = amount if isinstance(amount, Decimal) else Decimal(str(amount))
        if not dec.is_finite():
            return "0"
    except (InvalidOperation, ValueError, TypeError):
        return "0"

    exp = Decimal("1").scaleb(-decimals) if decimals > 0 else Decimal("1")
    quantized = dec.quantize(exp, rounding=ROUND_HALF_UP)
    rendered = format(quantized, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return rendered or "0"


def escape_html(text: Optional[str]) -> str:
    """Escape untrusted user/config text for Telegram HTML parse_mode."""
    if text is None:
        return ""
    return html.escape(str(text), quote=True)


def safe_html_preview(html_text: Optional[str], max_len: int = 40) -> str:
    """Strip HTML tags before truncating and escape result so Telegram HTML never breaks."""
    if not html_text:
        return "未设置"
    plain = _HTML_TAG_RE.sub("", str(html_text)).strip()
    if not plain:
        return "未设置"
    if len(plain) > max_len:
        plain = plain[:max_len] + "..."
    return html.escape(plain, quote=True)


def validate_customer_service_link(raw: Optional[str]) -> tuple[bool, str, Optional[str]]:
    """
    Validate and normalize a customer service contact entry (NEW-08):
    Accepts:
      - @telegram_username (5-32 alphanumeric/underscore)
      - t.me/<username> or telegram.me/<username>
      - https://<valid-host>/...
    Rejects spaces, commas, malformed strings, or javascript:/http: schemes.
    """
    if not raw or not isinstance(raw, str):
        return False, "❌ 请输入有效的客服联系方式（如 @kefu123 或 https://t.me/kefu123）。", None

    cleaned = raw.strip()
    if not cleaned or len(cleaned) > 120:
        return False, "❌ 客服链接不能为空且长度不能超过 120 字符。", None
    if any(ch.isspace() or ch in ",;<>\"'" for ch in cleaned):
        return False, "❌ 客服链接不能包含空格、逗号或特殊符号。", None

    if cleaned.startswith("@"):
        username = cleaned[1:]
        if not _TG_USERNAME_RE.match(username):
            return False, "❌ Telegram 用户名格式无效（需 5-32 位字母/数字/下划线，且以字母开头）。", None
        return True, "OK", f"@{username}"

    lower = cleaned.lower()
    if lower.startswith("t.me/") or lower.startswith("telegram.me/"):
        cleaned = f"https://{cleaned}"
        lower = cleaned.lower()

    if lower.startswith("https://"):
        parsed = urlparse(cleaned)
        host = (parsed.hostname or "").lower()
        if not host or "." not in host or parsed.username or parsed.password:
            return False, "❌ 客服链接域名格式无效，请使用 https://t.me/用户名 或 @用户名。", None
        if host in _BLOCKED_HOSTNAMES or host.endswith(_BLOCKED_HOST_SUFFIXES):
            return False, "❌ 不允许将内网或本机地址设为客服链接。", None
        try:
            ip = ipaddress.ip_address(host)
            if not ip.is_global:
                return False, "❌ 不允许将内网 IP 设为客服链接。", None
        except ValueError:
            pass
        return True, "OK", cleaned

    return False, "❌ 客服格式无效！请填写 @用户名、t.me/用户名 或 https:// 开头的有效链接。", None


def to_telegram_button_url(raw: Optional[str]) -> Optional[str]:
    """Convert a stored customer service link into a Telegram-safe HTTPS URL, or None if invalid."""
    ok, _, normalized = validate_customer_service_link(raw)
    if not ok or not normalized:
        return None
    if normalized.startswith("@"):
        return f"https://t.me/{normalized[1:]}"
    return normalized


def validate_rpc_url(raw: Optional[str]) -> tuple[bool, str, Optional[str]]:
    """
    Validate a Tron RPC endpoint URL to prevent SSRF:
    - Must be https://
    - No embedded credentials (user:pass@)
    - Rejects localhost, internal domain suffixes, cloud metadata endpoints, and non-global IPs
    """
    if not raw or not isinstance(raw, str):
        return False, "❌ RPC URL 不能为空。", None

    cleaned = raw.strip().rstrip("/")
    if not cleaned or len(cleaned) > 255 or any(ch.isspace() for ch in cleaned):
        return False, "❌ RPC URL 长度或格式无效。", None

    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https":
        return False, "❌ 出于安全限制，RPC URL 必须使用 https:// 协议。", None
    if parsed.username or parsed.password:
        return False, "❌ RPC URL 不允许包含用户名或密码。", None

    host = (parsed.hostname or "").lower()
    if not host:
        return False, "❌ RPC URL 缺少有效主机名。", None
    if host in _BLOCKED_HOSTNAMES or host.endswith(_BLOCKED_HOST_SUFFIXES):
        return False, "❌ 禁止配置本机或内网 RPC 地址（防 SSRF）。", None

    try:
        ip = ipaddress.ip_address(host)
        if (
            not ip.is_global
            or ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return False, "❌ 禁止配置私有/环回/链路本地 IP 作为 RPC 节点（防 SSRF）。", None
    except ValueError:
        if "." not in host:
            return False, "❌ RPC URL 必须包含合法公网域名。", None

    return True, "OK", cleaned


def validate_bot_token(
    raw: Optional[str],
    *,
    master_bot_token: Optional[str] = None,
) -> tuple[bool, str, Optional[str]]:
    """Validate Telegram BotFather token format and reject master bot token reuse."""
    if not raw or not isinstance(raw, str):
        return False, "❌ 请发送纯文本格式的 BotFather Token。", None

    token = raw.strip()
    if not _BOT_TOKEN_RE.match(token):
        return (
            False,
            "❌ <b>Token 格式错误！</b>\n请确保是从 @BotFather 复制的完整 API Token（如 <code>123456789:AAH...</code>）。",
            None,
        )
    if master_bot_token and token == master_bot_token.strip():
        return False, "❌ 禁止使用母平台主机器人 Token！", None

    return True, "OK", token
