"""Credential encryption (MultiFernet), independent HMAC-SHA256 token hashing, and log redaction (F-23 / M-06)."""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
from typing import Iterable, Optional

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

ENC_PREFIX = "enc:v1:"


class CryptoConfigError(RuntimeError):
    """Raised on startup when encryption/pepper key configuration is invalid or missing under strict mode."""


class TokenDecryptionError(RuntimeError):
    """Raised when an encrypted credential cannot be decrypted or plaintext is forbidden."""


def _split_csv(raw: Optional[str]) -> list[str]:
    if not raw:
        return []
    return [part.strip() for part in str(raw).split(",") if part.strip()]


class SecretManager:
    """
    凭据加解密与独立 HMAC-SHA256 哈希管理器（修复 F-23，支持 M-06 三阶段灰度与零停机轮换）：
    - Fernet 加密密钥 (DATA_ENCRYPTION_KEYS) 与 HMAC Pepper (TOKEN_HASH_PEPPERS) 严格分离，支持各自独立轮换
    - 双读灰度期（require_encrypted=False）：兼容明文与 enc:v1: 密文
    - 强制密文期（require_encrypted=True）：拒绝任何未加密明文与缺失密钥启动（fail-fast）
    - 解密失败抛出 TokenDecryptionError，供调用方按单租户/单节点隔离，绝不拖垮其他租户
    """

    def __init__(
        self,
        *,
        encryption_keys: Optional[Iterable[str]] = None,
        hash_peppers: Optional[Iterable[str]] = None,
        require_encrypted: bool = False,
    ):
        self._raw_keys = [k.strip() for k in (encryption_keys or []) if k and k.strip()]
        self._peppers = [p.strip() for p in (hash_peppers or []) if p and p.strip()]
        self.require_encrypted = bool(require_encrypted)
        self._multi_fernet: Optional[MultiFernet] = None
        if self._raw_keys:
            self._multi_fernet = self._build_multi_fernet(self._raw_keys)

    @staticmethod
    def _build_multi_fernet(keys: list[str]) -> MultiFernet:
        fernets: list[Fernet] = []
        for idx, raw_key in enumerate(keys):
            try:
                fernets.append(Fernet(raw_key.encode("utf-8")))
            except Exception as exc:
                raise CryptoConfigError(
                    f"Invalid Fernet key at DATA_ENCRYPTION_KEYS[{idx}]: {type(exc).__name__}"
                ) from exc
        return MultiFernet(fernets)

    @classmethod
    def from_config(cls) -> "SecretManager":
        import config

        return cls(
            encryption_keys=_split_csv(getattr(config, "DATA_ENCRYPTION_KEYS", "")),
            hash_peppers=_split_csv(getattr(config, "TOKEN_HASH_PEPPERS", "")),
            require_encrypted=bool(getattr(config, "REQUIRE_ENCRYPTED_SECRETS", False)),
        )

    @property
    def encryption_enabled(self) -> bool:
        return self._multi_fernet is not None

    @property
    def pepper_enabled(self) -> bool:
        return len(self._peppers) > 0

    def validate_on_startup(self) -> None:
        """启动自检 fail-fast：校验密钥合法性、强制密文模式配置完整性以及加解密回环。"""
        if self.require_encrypted:
            if not self.encryption_enabled:
                raise CryptoConfigError(
                    "REQUIRE_ENCRYPTED_SECRETS=true requires non-empty DATA_ENCRYPTION_KEYS."
                )
            if not self.pepper_enabled:
                raise CryptoConfigError(
                    "REQUIRE_ENCRYPTED_SECRETS=true requires independent non-empty TOKEN_HASH_PEPPERS."
                )

        if self._raw_keys and self._peppers:
            if set(self._raw_keys) & set(self._peppers):
                raise CryptoConfigError(
                    "TOKEN_HASH_PEPPERS must be cryptographically independent from DATA_ENCRYPTION_KEYS."
                )

        if self._multi_fernet is not None:
            probe = "startup-self-test-probe"
            token = self._multi_fernet.encrypt(probe.encode("utf-8"))
            recovered = self._multi_fernet.decrypt(token).decode("utf-8")
            if recovered != probe:
                raise CryptoConfigError("Fernet encryption roundtrip self-test failed.")
            logging.info(
                "🔐 [Crypto] 凭据加密自检通过 (Fernet密钥数=%d, 独立HMAC Pepper数=%d, 强加密=%s)",
                len(self._raw_keys),
                len(self._peppers),
                self.require_encrypted,
            )
        else:
            logging.warning(
                "⚠️ [Crypto] DATA_ENCRYPTION_KEYS 未配置，当前处于 M-06 灰度明文兼容模式。"
                "生产完成离线密钥备份演练后请配置独立 Fernet 密钥与 HMAC Pepper 并运行 scripts/rotate_secrets.py。"
            )

    @staticmethod
    def is_encrypted(value: Optional[str]) -> bool:
        return isinstance(value, str) and value.startswith(ENC_PREFIX)

    def encrypt_secret(self, plaintext: str) -> str:
        if not isinstance(plaintext, str) or not plaintext:
            raise ValueError("Secret plaintext must be a non-empty string")
        if self.is_encrypted(plaintext):
            # 确保已是合法可解密密文，避免重复封装
            self.decrypt_secret(plaintext)
            return plaintext
        if self._multi_fernet is None:
            if self.require_encrypted:
                raise CryptoConfigError("Cannot store plaintext secret when REQUIRE_ENCRYPTED_SECRETS=true")
            return plaintext
        cipher = self._multi_fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")
        return f"{ENC_PREFIX}{cipher}"

    def decrypt_secret(self, stored: Optional[str]) -> Optional[str]:
        if stored is None or stored == "":
            return stored
        if self.is_encrypted(stored):
            if self._multi_fernet is None:
                raise TokenDecryptionError("Encrypted secret encountered but DATA_ENCRYPTION_KEYS is not configured")
            raw_token = stored[len(ENC_PREFIX):].encode("ascii")
            try:
                return self._multi_fernet.decrypt(raw_token).decode("utf-8")
            except InvalidToken as exc:
                raise TokenDecryptionError("Failed to decrypt secret with configured DATA_ENCRYPTION_KEYS") from exc
            except Exception as exc:
                raise TokenDecryptionError(f"Secret decryption error: {type(exc).__name__}") from exc

        if self.require_encrypted:
            raise TokenDecryptionError("Plaintext secret rejected under REQUIRE_ENCRYPTED_SECRETS=true")
        return stored

    def rotate_ciphertext(self, stored: str) -> str:
        """使用 MultiFernet 主密钥轮换密文（若是灰度明文则直接加密为密文）。"""
        if self._multi_fernet is None:
            raise CryptoConfigError("DATA_ENCRYPTION_KEYS must be configured to rotate ciphertext")
        if self.is_encrypted(stored):
            raw_token = stored[len(ENC_PREFIX):].encode("ascii")
            try:
                rotated = self._multi_fernet.rotate(raw_token).decode("ascii")
                return f"{ENC_PREFIX}{rotated}"
            except InvalidToken as exc:
                raise TokenDecryptionError("Cannot rotate ciphertext: decryption failed") from exc
        return self.encrypt_secret(stored)

    @staticmethod
    def _hmac_hex(pepper: str, plaintext: str) -> str:
        return hmac.new(
            pepper.encode("utf-8"),
            plaintext.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    def compute_token_hash(self, plaintext_token: str) -> str:
        """使用主 HMAC Pepper 计算 64 位十六进制 bot_token_hash（独立于 Fernet 密钥）。"""
        token = plaintext_token.strip()
        if not token:
            raise ValueError("Token must be non-empty")
        if self._peppers:
            return self._hmac_hex(self._peppers[0], token)
        if self.require_encrypted:
            raise CryptoConfigError("TOKEN_HASH_PEPPERS must be configured when REQUIRE_ENCRYPTED_SECRETS=true")
        # 灰度兼容期未配 Pepper 时采用带域分离前缀的 SHA-256，启用 Pepper 后由 rotate_secrets.py 重算
        return hashlib.sha256(f"sssaas-compat-token-hash:{token}".encode("utf-8")).hexdigest()

    def all_token_hashes(self, plaintext_token: str) -> list[str]:
        """返回全部有效 Pepper 对应的哈希列表（支持 Pepper 轮换期双读查询）。"""
        token = plaintext_token.strip()
        if not token:
            return []
        hashes = [self._hmac_hex(p, token) for p in self._peppers]
        if not self.require_encrypted:
            compat_hash = hashlib.sha256(f"sssaas-compat-token-hash:{token}".encode("utf-8")).hexdigest()
            if compat_hash not in hashes:
                hashes.append(compat_hash)
        return hashes

    @staticmethod
    def mask_secret(plaintext: Optional[str]) -> str:
        if not plaintext:
            return "未设置"
        if len(plaintext) > 12:
            return f"{plaintext[:6]}****{plaintext[-4:]}"
        return "****"


# 全局默认实例（由 config.py 环境变量驱动）
secret_manager = SecretManager.from_config()


def reload_secret_manager() -> SecretManager:
    global secret_manager
    secret_manager = SecretManager.from_config()
    return secret_manager


# ==================== 全局敏感日志脱敏过滤器 (F-23) ====================
_BOT_TOKEN_RE = re.compile(r"\b\d{6,15}:[A-Za-z0-9_-]{20,100}\b")
_FERNET_BLOB_RE = re.compile(r"enc:v1:[A-Za-z0-9_=-]{20,}")
_URI_CRED_RE = re.compile(r"((?:mysql\+aiomysql|mysql|redis|rediss|https?)://[^:\s/@]*:)([^@\s/]+)(@)", re.IGNORECASE)
_KV_SECRET_RE = re.compile(
    r"((?:api[_-]?key|tron-pro-api-key|x-api-key|db_password|password|netts_api_key|"
    r"master_bot_token|bot_token|data_encryption_keys|token_hash_peppers|authorization)"
    r"\s*[=:]\s*['\"]?)([^\s'\",;}{&]+)",
    re.IGNORECASE,
)


def sanitize_log_text(text: str) -> str:
    if not text:
        return text
    cleaned = _BOT_TOKEN_RE.sub("<REDACTED_BOT_TOKEN>", text)
    cleaned = _FERNET_BLOB_RE.sub("<REDACTED_CIPHERTEXT>", cleaned)
    cleaned = _URI_CRED_RE.sub(r"\1<REDACTED>\3", cleaned)
    cleaned = _KV_SECRET_RE.sub(r"\1<REDACTED>", cleaned)
    return cleaned


class SensitiveLogFilter(logging.Filter):
    """拦截并脱敏所有日志消息中的 Telegram Bot Token、API Key、Fernet 密文及数据库/Redis 密码。"""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            sanitized = sanitize_log_text(rendered)
            if sanitized != rendered:
                record.msg = sanitized
                record.args = ()
        except Exception:
            pass
        return True


def install_sensitive_log_filter() -> SensitiveLogFilter:
    """将 SensitiveLogFilter 幂等安装到 root logger 及其所有 handler 上。"""
    root_logger = logging.getLogger()
    existing = [f for f in root_logger.filters if isinstance(f, SensitiveLogFilter)]
    flt = existing[0] if existing else SensitiveLogFilter()
    if not existing:
        root_logger.addFilter(flt)
    for handler in root_logger.handlers:
        if not any(isinstance(f, SensitiveLogFilter) for f in handler.filters):
            handler.addFilter(flt)
    return flt
