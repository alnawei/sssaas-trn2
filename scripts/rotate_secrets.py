#!/usr/bin/env python3
"""
离线凭据加密回刷、Fernet 密钥轮换、独立 HMAC Pepper 轮换与完整性校验工具 (M-06 / F-23)。

用法示例：
  python scripts/rotate_secrets.py --mode backfill         # M-06 阶段 1 -> 2：加密明文并填充 bot_token_hash
  python scripts/rotate_secrets.py --mode verify           # 校验全部租户与节点均已加密、可解密且 hash 一致
  python scripts/rotate_secrets.py --mode rotate-fernet    # 使用 DATA_ENCRYPTION_KEYS 首位主密钥重加密全部密文
  python scripts/rotate_secrets.py --mode rotate-pepper    # 使用 TOKEN_HASH_PEPPERS 首位主 Pepper 重算 bot_token_hash
  python scripts/rotate_secrets.py --mode decrypt-rollback # 仅限双读灰度窗口内紧急解密回滚明文

安全守则：
  1. 执行前必须先备份数据库，并对 DATA_ENCRYPTION_KEYS 与 TOKEN_HASH_PEPPERS 完成双份离线备份与恢复演练！
  2. 严禁在命令行参数中明文传入密钥，所有密钥均通过环境变量读取。
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

# 确保作为独立脚本执行时可导入项目根目录模块
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from models import Tenant, TronApiNode
from utils.crypto import (
    SecretManager,
    TokenDecryptionError,
    install_sensitive_log_filter,
)


async def run_operation(
    session_maker: async_sessionmaker[AsyncSession],
    sm: SecretManager,
    mode: str,
) -> dict:
    stats = {
        "mode": mode,
        "tenants_checked": 0,
        "tenants_updated": 0,
        "nodes_checked": 0,
        "nodes_updated": 0,
        "errors": [],
    }

    async with session_maker() as session:
        tenants = (await session.scalars(select(Tenant).order_by(Tenant.id))).all()
        nodes = (await session.scalars(select(TronApiNode).order_by(TronApiNode.id))).all()

        if mode == "verify":
            for t in tenants:
                stats["tenants_checked"] += 1
                if not sm.is_encrypted(t.bot_token):
                    stats["errors"].append(f"tenant#{t.id}: bot_token is still plaintext")
                    continue
                try:
                    plain = sm.decrypt_secret(t.bot_token)
                except TokenDecryptionError as exc:
                    stats["errors"].append(f"tenant#{t.id}: decrypt failed ({exc})")
                    continue
                expected_hash = sm.compute_token_hash(plain)
                if t.bot_token_hash != expected_hash:
                    stats["errors"].append(f"tenant#{t.id}: bot_token_hash mismatch or missing")

            for n in nodes:
                stats["nodes_checked"] += 1
                if not sm.is_encrypted(n.api_key):
                    stats["errors"].append(f"tron_api_node#{n.id}: api_key is still plaintext")
                    continue
                try:
                    sm.decrypt_secret(n.api_key)
                except TokenDecryptionError as exc:
                    stats["errors"].append(f"tron_api_node#{n.id}: decrypt failed ({exc})")
            return stats

        if mode == "backfill":
            if not sm.encryption_enabled or not sm.pepper_enabled:
                raise RuntimeError("backfill requires both DATA_ENCRYPTION_KEYS and TOKEN_HASH_PEPPERS")
            for t in tenants:
                stats["tenants_checked"] += 1
                plain = sm.decrypt_secret(t.bot_token)
                expected_hash = sm.compute_token_hash(plain)
                changed = False
                if not sm.is_encrypted(t.bot_token):
                    t.bot_token = sm.encrypt_secret(plain)
                    changed = True
                if t.bot_token_hash != expected_hash:
                    t.bot_token_hash = expected_hash
                    changed = True
                if changed:
                    stats["tenants_updated"] += 1

            for n in nodes:
                stats["nodes_checked"] += 1
                if not sm.is_encrypted(n.api_key):
                    n.api_key = sm.encrypt_secret(n.api_key)
                    stats["nodes_updated"] += 1

            await session.commit()
            return stats

        if mode == "rotate-fernet":
            if not sm.encryption_enabled:
                raise RuntimeError("rotate-fernet requires DATA_ENCRYPTION_KEYS")
            for t in tenants:
                stats["tenants_checked"] += 1
                t.bot_token = sm.rotate_ciphertext(t.bot_token)
                stats["tenants_updated"] += 1
            for n in nodes:
                stats["nodes_checked"] += 1
                n.api_key = sm.rotate_ciphertext(n.api_key)
                stats["nodes_updated"] += 1
            await session.commit()
            return stats

        if mode == "rotate-pepper":
            if not sm.pepper_enabled:
                raise RuntimeError("rotate-pepper requires TOKEN_HASH_PEPPERS")
            for t in tenants:
                stats["tenants_checked"] += 1
                plain = sm.decrypt_secret(t.bot_token)
                new_hash = sm.compute_token_hash(plain)
                if t.bot_token_hash != new_hash:
                    t.bot_token_hash = new_hash
                    stats["tenants_updated"] += 1
            await session.commit()
            return stats

        if mode == "decrypt-rollback":
            if not sm.encryption_enabled:
                raise RuntimeError("decrypt-rollback requires DATA_ENCRYPTION_KEYS")
            for t in tenants:
                stats["tenants_checked"] += 1
                if sm.is_encrypted(t.bot_token):
                    t.bot_token = sm.decrypt_secret(t.bot_token)
                    stats["tenants_updated"] += 1
            for n in nodes:
                stats["nodes_checked"] += 1
                if sm.is_encrypted(n.api_key):
                    n.api_key = sm.decrypt_secret(n.api_key)
                    stats["nodes_updated"] += 1
            await session.commit()
            return stats

        raise ValueError(f"Unsupported mode: {mode}")


async def _main_async(args) -> int:
    from config import DATABASE_URL

    db_url = args.database_url or DATABASE_URL
    sm = SecretManager.from_config()
    sm.validate_on_startup()

    engine = create_async_engine(db_url, pool_pre_ping=True)
    session_maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        result = await run_operation(session_maker, sm, args.mode)
        logging.info("✅ [rotate_secrets] 完成: %s", result)
        if result["errors"]:
            for err in result["errors"]:
                logging.error("❌ [verify] %s", err)
            return 2
        return 0
    finally:
        await engine.dispose()


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    install_sensitive_log_filter()

    parser = argparse.ArgumentParser(description="M-06 Credential encryption backfill & key rotation CLI")
    parser.add_argument(
        "--mode",
        required=True,
        choices=["backfill", "verify", "rotate-fernet", "rotate-pepper", "decrypt-rollback"],
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="Optional SQLAlchemy async database URL override (defaults to config.DATABASE_URL)",
    )
    args = parser.parse_args()
    return asyncio.run(_main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
