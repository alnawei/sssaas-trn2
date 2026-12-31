# tron_scanner.py

import asyncio
import hashlib
import logging
import time
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Optional

import aiohttp
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from config import MASTER_BOT_TOKEN
from models import (
    AsyncSessionLocal,
    BlockScanPointer,
    EnergyOrder,
    MicroDepositOrder,
    ProcessedTx,
    SaaSOrder,
    SystemConfig,
    Tenant,
    TronApiNode,
    User,
    engine as default_engine,
)
from netts_api import delegate_energy, fire_netts_silent
from services.instance_lock import MySQLNamedLock, SCANNER_LEADER_LOCK
from services.runtime_tasks import runtime_tasks
from utils.time_utils import utc_now

# 🛡️ 官方 USDT (TRC20) 智能合约地址，绝对防假币！
USDT_CONTRACT_ADDRESS = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
TRX_PRECISION = Decimal("0.000001")
# 新地址首次启动时的回溯窗口：10 分钟（与订单有效期对齐，重启补扫不漏单）
INITIAL_LOOKBACK_MS = 10 * 60 * 1000
# 无新确认交易时游标保守推进滞后：3 分钟（远大于 TRON ~57 秒固化延迟，防止跳过尚未固化区块）
IDLE_CURSOR_LAG_MS = 3 * 60 * 1000

GLOBAL_CURSOR_TRX: dict[str, int] = {}
GLOBAL_CURSOR_USDT: dict[str, int] = {}

_scanner_http_session: Optional[aiohttp.ClientSession] = None


async def _get_scanner_http_session() -> aiohttp.ClientSession:
    global _scanner_http_session
    if _scanner_http_session is None or _scanner_http_session.closed:
        timeout = aiohttp.ClientTimeout(total=10)
        _scanner_http_session = aiohttp.ClientSession(timeout=timeout)
    return _scanner_http_session


async def close_scanner_http_session() -> None:
    global _scanner_http_session
    if _scanner_http_session is not None and not _scanner_http_session.closed:
        await _scanner_http_session.close()
    _scanner_http_session = None


def rotate_nodes_by_hour(nodes: list) -> list:
    """按小时轮换 Tron API 节点；当前节点失败时，后续循环会继续尝试下一个。"""
    if len(nodes) <= 1:
        return nodes

    # 先按数据库 ID 固定顺序排列，避免每次查询顺序变化导致轮换不稳定。
    sorted_nodes = sorted(nodes, key=lambda node: node.id or 0)
    current_hour = int(time.time() // 3600)
    start_index = current_hour % len(sorted_nodes)
    return sorted_nodes[start_index:] + sorted_nodes[:start_index]


def as_trx_decimal(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(TRX_PRECISION)


def pointer_name(asset_type: str, address: str) -> str:
    digest = hashlib.sha1(address.encode("utf-8")).hexdigest()[:24]
    return f"{asset_type.lower()}:{digest}"


def _parse_positive_int(raw_val) -> Optional[int]:
    if isinstance(raw_val, bool) or raw_val is None:
        return None
    if isinstance(raw_val, int):
        return raw_val if raw_val > 0 else None
    if isinstance(raw_val, str):
        text = raw_val.strip()
        if not text.isdigit():
            return None
        val = int(text)
        return val if val > 0 else None
    return None


def is_valid_usdt_transfer(tx: dict, master_addr: str) -> Optional[dict]:
    """
    严格校验 TronGrid /transactions/trc20 返回的事件：
    - 仅接受 type == 'Transfer'（彻底拦截 Approval 伪造入账，修复 F-01）
    - 严格校验官方 USDT 合约地址与 decimals == 6
    - 严格校验收款方向 (to == master_addr, from != master_addr)
    - 严格校验正整数金额与合法时间戳/交易哈希
    """
    if not isinstance(tx, dict):
        return None
    if tx.get("type") != "Transfer":
        return None

    token_info = tx.get("token_info")
    if not isinstance(token_info, dict):
        return None
    if str(token_info.get("address") or "").strip() != USDT_CONTRACT_ADDRESS:
        return None
    try:
        decimals = int(token_info.get("decimals"))
    except (TypeError, ValueError):
        return None
    if decimals != 6:
        return None

    target_addr = str(master_addr).strip()
    to_addr = str(tx.get("to") or "").strip()
    from_addr = str(tx.get("from") or "").strip()
    if to_addr != target_addr or from_addr == target_addr:
        return None

    tx_hash = str(tx.get("transaction_id") or tx.get("txID") or "").strip()
    if not tx_hash or tx_hash == "Unknown":
        return None

    block_ts = _parse_positive_int(tx.get("block_timestamp"))
    if block_ts is None:
        return None

    raw_amount = _parse_positive_int(tx.get("value"))
    if raw_amount is None:
        return None

    amount = Decimal(raw_amount) / Decimal("1000000")
    if amount <= 0:
        return None

    return {
        "tx_hash": tx_hash,
        "block_ts": block_ts,
        "from_addr": from_addr,
        "to_addr": to_addr,
        "amount": amount,
    }


def parse_valid_trx_transfer(tx: dict, target_addr: str) -> Optional[dict]:
    """
    严格校验 TronGrid /transactions 返回的原生 TRX 交易：
    - 校验 ret 非空且 ret[0].contractRet == 'SUCCESS'（修复 F-02）
    - 校验仅含单条 TransferContract 合约调用
    - 校验收款地址精确匹配且非自转，金额为正整数
    """
    if not isinstance(tx, dict):
        return None

    ret_list = tx.get("ret")
    if not isinstance(ret_list, list) or not ret_list:
        return None
    first_ret = ret_list[0]
    if not isinstance(first_ret, dict) or first_ret.get("contractRet") != "SUCCESS":
        return None

    raw_data = tx.get("raw_data")
    if not isinstance(raw_data, dict):
        return None
    contracts = raw_data.get("contract")
    if not isinstance(contracts, list) or len(contracts) != 1:
        return None

    contract = contracts[0]
    if not isinstance(contract, dict) or contract.get("type") != "TransferContract":
        return None

    param = (contract.get("parameter") or {}).get("value")
    if not isinstance(param, dict):
        return None

    raw_to_address = str(param.get("to_address") or "").strip()
    raw_from_address = str(param.get("owner_address") or "").strip()
    to_addr = str(hex_to_base58(raw_to_address)).strip()
    from_addr = str(hex_to_base58(raw_from_address)).strip()
    expected_to = str(target_addr).strip()

    if not to_addr or not from_addr or to_addr != expected_to or from_addr == expected_to:
        return None

    tx_hash = str(tx.get("txID") or tx.get("transaction_id") or "").strip()
    if not tx_hash or tx_hash == "Unknown":
        return None

    block_ts = _parse_positive_int(tx.get("block_timestamp"))
    if block_ts is None:
        return None

    raw_amount = _parse_positive_int(param.get("amount"))
    if raw_amount is None:
        return None

    amount = Decimal(raw_amount) / Decimal("1000000")
    if amount <= 0:
        return None

    return {
        "tx_hash": tx_hash,
        "block_ts": block_ts,
        "from_addr": from_addr,
        "to_addr": to_addr,
        "amount": amount,
    }


async def get_scan_checkpoint(
    session: AsyncSession,
    asset_type: str,
    address: str,
    fallback_ts: int,
) -> dict:
    """从数据库读取持久化扫块检查点（包含官方游标与未完结分页指纹）。"""
    job_name = pointer_name(asset_type, address)
    pointer = await session.scalar(
        select(BlockScanPointer)
        .where(BlockScanPointer.job_name == job_name)
        .execution_options(populate_existing=True)
    )
    if pointer is not None:
        committed_ts = int(pointer.last_scanned_block)
        cached = GLOBAL_CURSOR_TRX if asset_type == "TRX" else GLOBAL_CURSOR_USDT
        cached[address] = committed_ts
        return {
            "committed_ts": committed_ts,
            "next_fingerprint": pointer.next_fingerprint,
            "snapshot_max_ts": int(pointer.snapshot_max_ts) if pointer.snapshot_max_ts is not None else None,
            "checkpoint_node_id": pointer.checkpoint_node_id,
        }

    cached = GLOBAL_CURSOR_TRX if asset_type == "TRX" else GLOBAL_CURSOR_USDT
    if address in cached:
        return {
            "committed_ts": cached[address],
            "next_fingerprint": None,
            "snapshot_max_ts": None,
            "checkpoint_node_id": None,
        }

    return {
        "committed_ts": fallback_ts,
        "next_fingerprint": None,
        "snapshot_max_ts": None,
        "checkpoint_node_id": None,
    }


async def get_scan_pointer(session: AsyncSession, asset_type: str, address: str, fallback_ts: int) -> int:
    checkpoint = await get_scan_checkpoint(session, asset_type, address, fallback_ts)
    return int(checkpoint["committed_ts"])


async def save_scan_checkpoint(
    session: AsyncSession,
    asset_type: str,
    address: str,
    timestamp_ms: int,
    *,
    next_fingerprint: Optional[str] = None,
    snapshot_max_ts: Optional[int] = None,
    checkpoint_node_id: Optional[int] = None,
) -> None:
    """
    仅写入 Session；调用方必须在 `await session.commit()` 成功后再调用
    `update_in_memory_cursor()`，避免事务回滚后内存游标提前推进。
    """
    if timestamp_ms <= 0:
        return

    job_name = pointer_name(asset_type, address)
    pointer = await session.scalar(
        select(BlockScanPointer)
        .where(BlockScanPointer.job_name == job_name)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if pointer:
        pointer.last_scanned_block = max(int(pointer.last_scanned_block), int(timestamp_ms))
        pointer.address = address
        pointer.asset_type = asset_type
        pointer.next_fingerprint = next_fingerprint
        pointer.snapshot_max_ts = snapshot_max_ts
        pointer.checkpoint_node_id = checkpoint_node_id
    else:
        session.add(
            BlockScanPointer(
                job_name=job_name,
                last_scanned_block=int(timestamp_ms),
                address=address,
                asset_type=asset_type,
                next_fingerprint=next_fingerprint,
                snapshot_max_ts=snapshot_max_ts,
                checkpoint_node_id=checkpoint_node_id,
            )
        )


def update_in_memory_cursor(asset_type: str, address: str, timestamp_ms: int) -> None:
    if timestamp_ms <= 0:
        return
    cached = GLOBAL_CURSOR_TRX if asset_type == "TRX" else GLOBAL_CURSOR_USDT
    cached[address] = max(int(cached.get(address, 0)), int(timestamp_ms))


async def save_scan_pointer(session: AsyncSession, asset_type: str, address: str, timestamp_ms: int) -> None:
    await save_scan_checkpoint(
        session,
        asset_type,
        address,
        timestamp_ms,
        next_fingerprint=None,
        snapshot_max_ts=None,
        checkpoint_node_id=None,
    )


# ==================== 1. 独立工具库 ====================
def hex_to_base58(hex_addr: str) -> str:
    if not hex_addr or not hex_addr.startswith("41") or len(hex_addr) != 42:
        return hex_addr

    try:
        addr_bytes = bytes.fromhex(hex_addr)
        hash1 = hashlib.sha256(addr_bytes).digest()
        hash2 = hashlib.sha256(hash1).digest()
        full_payload = addr_bytes + hash2[:4]

        ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
        num = int.from_bytes(full_payload, "big")

        res = []
        while num > 0:
            num, rem = divmod(num, 58)
            res.append(ALPHABET[rem])

        return "".join(reversed(res))
    except Exception:
        return hex_addr


async def send_tg_message(user_id: int, text: str):
    url = f"https://api.telegram.org/bot{MASTER_BOT_TOKEN}/sendMessage"
    payload = {"chat_id": user_id, "text": text, "parse_mode": "HTML"}
    try:
        client = await _get_scanner_http_session()
        async with client.post(url, json=payload, timeout=5) as resp:
            await resp.read()
    except Exception as e:
        logging.error(f"推送TG消息失败: {e}")


# ==================== 2. 外部业务发货接口 ====================

async def handle_balance_purchase(user_id: int, address: str, amount_type: str, cost: Decimal, order_id: int, tenant_id: int, tenant_profit: Decimal):
    amount = 65000 if "65K" in amount_type else 131000

    async with AsyncSessionLocal() as session:
        success = await fire_netts_silent(address, amount)

        if success:
            logging.info(f"✅ [余额购买] Netts 真实发货成功: {address}")
            await session.execute(
                update(EnergyOrder).where(EnergyOrder.id == order_id).values(status='SUCCESS')
            )
            if tenant_profit > 0:
                await session.execute(
                    update(Tenant).where(Tenant.id == tenant_id).values(profit_balance=Tenant.profit_balance + tenant_profit)
                )
            await session.commit()
            await send_tg_message(user_id, f"✅ <b>能量派发成功！</b>\n\n🎯 目标地址：<code>{address}</code>\n⚡ 额度已就绪，请尽情转账！")

        else:
            logging.error(f"❌ [余额购买] Netts 发货失败，执行原子级退款回滚: {address}")
            await session.execute(
                update(EnergyOrder).where(EnergyOrder.id == order_id).values(status='FAILED_REFUNDED')
            )
            stmt = update(User).where(User.tg_user_id == user_id).values(
                balance=User.balance + cost,
                total_spent_trx=User.total_spent_trx - cost,
                total_orders=User.total_orders - 1
            )
            await session.execute(stmt)
            await session.commit()
            await send_tg_message(user_id, "❌ <b>能量派发失败</b>\n\n上游网络波动或库存不足，派发中断。<b>扣除的 TRX 已全额安全退回至您的账户</b>，请稍后重试！")


async def _notify_super_admin(bot, text: str) -> None:
    if bot is None:
        return
    try:
        from config import SUPER_ADMIN_ID
        await bot.send_message(chat_id=SUPER_ADMIN_ID, text=text, parse_mode="HTML")
    except Exception:
        pass


async def dispatch_special_energy(
    target_address: str,
    amount: int,
    order_id: int,
    session_maker,
    duration: str = "1h",
    bot=None,
):
    result = await delegate_energy(target_address, amount, duration, order_id=order_id)

    if result.get("success"):
        for attempt in range(1, 4):
            async with session_maker() as session:
                try:
                    order = await session.scalar(
                        select(EnergyOrder)
                        .where(EnergyOrder.id == order_id)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                    if not order:
                        logging.error(f"❌ [发货回执] 致命异常：找不到订单 #{order_id}，无法更新状态！")
                        return
                    if order.status != "PROCESSING":
                        logging.info(f"ℹ️ [发货回执] 订单 #{order_id} 当前状态为 {order.status}，跳过迟到回执。")
                        return
                    order.status = "SUCCESS"
                    await session.commit()
                    logging.info(f"🎉 [发货回执] 订单 #{order_id} 能量下发成功({duration})，资金流转闭环完成！")
                    return
                except Exception as e:
                    await session.rollback()
                    logging.error(
                        f"🚨 [发货回执] 订单 #{order_id} 上游已发货但落盘失败 (第 {attempt}/3 次): {e}",
                        exc_info=True,
                    )
                    if attempt < 3:
                        await asyncio.sleep(0.3 * attempt)
        # 落盘重试失败绝不自动退款，留待人工核对
        try:
            async with session_maker() as fallback_session:
                await fallback_session.execute(
                    update(EnergyOrder)
                    .where(EnergyOrder.id == order_id, EnergyOrder.status == "PROCESSING")
                    .values(status="MANUAL_REVIEW")
                )
                await fallback_session.commit()
        except Exception:
            pass
        await _notify_super_admin(
            bot,
            f"🚨 <b>【特价订单落盘异常】</b>\n订单 #{order_id} 上游 Netts 已返回成功，但数据库落盘失败，已转入 <code>MANUAL_REVIEW</code>，请核对后点击确认成功（切勿退款）。",
        )
        return

    if result.get("uncertain"):
        async with session_maker() as session:
            try:
                order = await session.scalar(
                    select(EnergyOrder)
                    .where(EnergyOrder.id == order_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                if not order or order.status != "PROCESSING":
                    return
                order.status = "MANUAL_REVIEW"
                await session.commit()
                logging.warning(
                    f"⚠️ [发货回执] 订单 #{order_id} Netts 结果未知 ({result.get('msg')})，已转 MANUAL_REVIEW（未自动退款）。"
                )
            except Exception as e:
                await session.rollback()
                logging.error(f"❌ [发货回执] 订单 #{order_id} 标记 MANUAL_REVIEW 失败: {e}", exc_info=True)
        await _notify_super_admin(
            bot,
            f"⚠️ <b>【特价订单待人工核对】</b>\n订单 #{order_id} 上游发货结果不确定：{result.get('msg', '未知原因')}\n"
            f"已冻结本金并转入 <code>MANUAL_REVIEW</code>，请在 Netts 后台核实后再裁决。",
        )
        return

    # 明确失败 (uncertain=False)：安全退回代理本金
    async with session_maker() as session:
        try:
            order = await session.scalar(
                select(EnergyOrder)
                .where(EnergyOrder.id == order_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if not order:
                logging.error(f"❌ [发货回执] 致命异常：找不到订单 #{order_id}，无法退款！")
                return
            if order.status != "PROCESSING":
                logging.info(f"ℹ️ [发货回执] 订单 #{order_id} 当前状态为 {order.status}，跳过迟到回执。")
                return

            logging.warning(f"⚠️ [发货回执] 订单 #{order_id} 上游明确拒绝 ({result.get('msg')})，退还代理本金...")
            order.status = "FAILED_REFUNDED"
            refund_amount = Decimal(str(order.admin_base_cost or 0))
            if refund_amount > 0 and order.tenant_id and order.tenant_id > 0:
                res = await session.execute(
                    update(Tenant)
                    .where(Tenant.id == order.tenant_id)
                    .values(deposit_balance=Tenant.deposit_balance + refund_amount)
                )
                if res.rowcount != 1:
                    logging.error(f"❌ [发货回执] 找不到租户 #{order.tenant_id}，本金退还失败！")
            await session.commit()
            logging.info(f"✅ [发货回执] 订单 #{order_id} 明确失败退款完成：已向租户 #{order.tenant_id} 退回 {refund_amount} TRX。")
        except Exception as e:
            await session.rollback()
            logging.error(f"❌ [发货回执] 状态流转或退款落盘发生严重异常: {e}", exc_info=True)


async def dispatch_global_special_energy(
    target_address: str,
    amount: int,
    order_id: int,
    session_maker,
    duration: str = "5m",
    bot=None,
):
    result = await delegate_energy(target_address, amount, duration, order_id=order_id)

    async with session_maker() as session:
        try:
            order = await session.scalar(
                select(EnergyOrder)
                .where(EnergyOrder.id == order_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if not order:
                logging.error(f"❌ [全局直营回执] 找不到订单 #{order_id}，无法更新状态。")
                return
            if order.status != "PROCESSING":
                logging.info(f"ℹ️ [全局直营回执] 订单 #{order_id} 当前状态为 {order.status}，跳过迟到回执。")
                return

            if result.get("success"):
                order.status = "SUCCESS"
            elif result.get("uncertain"):
                order.status = "MANUAL_REVIEW"
            else:
                order.status = "FAILED_SILENT"
            await session.commit()
            logging.info(f"{'✅' if result.get('success') else '⚠️'} [全局直营回执] 订单 #{order_id} 状态已更新为 {order.status}。")
        except Exception as e:
            await session.rollback()
            logging.error(f"❌ [全局直营回执] 状态落盘失败: {e}", exc_info=True)
            return

    if not result.get("success"):
        await _notify_super_admin(
            bot,
            f"⚠️ <b>【全局直营特价异常】</b>\n订单 #{order_id} | 目标：<code>{target_address}</code>\n"
            f"状态：<code>{'MANUAL_REVIEW' if result.get('uncertain') else 'FAILED_SILENT'}</code>\n"
            f"原因：{result.get('msg', '未知原因')}",
        )


# ==================== 3. 动态节点池与链上数据请求 ====================

def _same_millisecond_page(rows: list) -> bool:
    if not rows:
        return False
    first_ts = rows[0].get("block_timestamp")
    last_ts = rows[-1].get("block_timestamp")
    return first_ts is not None and first_ts == last_ts


async def fetch_tron_paginated(
    address: str,
    session: AsyncSession,
    endpoint: str,
    base_params: dict,
    min_timestamp: Optional[int] = None,
    max_timestamp: Optional[int] = None,
    start_fingerprint: Optional[str] = None,
    pinned_node_id: Optional[int] = None,
    max_pages: int = 5,
    same_ms_max_pages: int = 20,
    client: Optional[aiohttp.ClientSession] = None,
) -> dict:
    """
    可靠分页拉取 TronGrid 交易：
    - 强制 only_confirmed=true, only_to=true, order_by=block_timestamp,asc
    - 固定 max_timestamp 边界，防止翻页期间新交易涌入导致分页漂移
    - 支持持久化 fingerprint 续页，且绝不跨节点混用 fingerprint
    - 同毫秒大批量交易（如 1200 笔粉尘）自动续页拉完，最多 same_ms_max_pages 页，超出则返回持久化 checkpoint
    - 任意一页遇到 429/5xx/4xx/超时/异常时，绝不把残页当成成功，也不重置 fail_count
    """
    now = utc_now()
    stmt = select(TronApiNode).where(TronApiNode.is_active == True)
    nodes = list((await session.execute(stmt)).scalars().all())
    # 兼容后续 M-04 cooldown_until 字段（跳过冷却期中的节点）
    nodes = [
        n for n in nodes
        if getattr(n, "cooldown_until", None) is None or getattr(n, "cooldown_until") <= now
    ]

    class _DummyNode:
        id = None
        api_key = None
        rpc_url = "https://api.trongrid.io"
        fail_count = 0

    if not nodes:
        nodes = [_DummyNode()]
    else:
        nodes = rotate_nodes_by_hour(nodes)

    if start_fingerprint is not None:
        if pinned_node_id is not None:
            matched = [n for n in nodes if n.id == pinned_node_id]
            if not matched:
                return {
                    "data": [],
                    "success": False,
                    "complete": False,
                    "reset_checkpoint": True,
                    "error": "pinned_node_unavailable",
                }
            nodes = matched
        else:
            nodes = [nodes[0]]

    params = dict(base_params)
    params["limit"] = "200"
    params["visible"] = "true"
    params["only_confirmed"] = "true"
    params["only_to"] = "true"
    params["order_by"] = "block_timestamp,asc"
    if min_timestamp is not None:
        params["min_timestamp"] = str(int(min_timestamp))
    if max_timestamp is not None:
        params["max_timestamp"] = str(int(max_timestamp))

    active_client = client if client is not None else await _get_scanner_http_session()
    last_error = "all_nodes_failed"

    from utils.validators import validate_rpc_url

    for node in nodes:
        current_key = node.api_key
        raw_rpc_url = node.rpc_url.rstrip("/") if node.rpc_url else "https://api.trongrid.io"
        ok_rpc, rpc_err, base_url = validate_rpc_url(raw_rpc_url)
        if not ok_rpc or not base_url:
            logging.error("🚫 [TronScanner] 跳过非法/存在 SSRF 风险的节点 #%s (%s): %s", node.id, raw_rpc_url, rpc_err)
            last_error = f"unsafe_rpc_url_node_{node.id}"
            continue
        url = f"{base_url}/v1/accounts/{address}/{endpoint}"

        headers = {"Accept": "application/json"}
        if current_key:
            headers["TRON-PRO-API-KEY"] = str(current_key).strip()

        all_rows: list = []
        next_fingerprint: Optional[str] = start_fingerprint
        page_idx = 0
        node_failed = False

        try:
            while True:
                page_params = dict(params)
                if next_fingerprint:
                    page_params["fingerprint"] = next_fingerprint

                async with active_client.get(url, headers=headers, params=page_params, timeout=10) as response:
                    if response.status == 200:
                        data = await response.json()
                        if not isinstance(data, dict) or not isinstance(data.get("data"), list) or data.get("success") is False:
                            node_failed = True
                            last_error = f"invalid_payload_node_{node.id}"
                            break

                        page_rows = data.get("data", [])
                        all_rows.extend(page_rows)
                        meta = data.get("meta", {}) or {}
                        next_fingerprint = meta.get("fingerprint") or None
                        page_idx += 1

                        if not next_fingerprint:
                            if node.id is not None:
                                node.fail_count = 0
                                node.last_used_at = utc_now()
                                if hasattr(node, "cooldown_until"):
                                    node.cooldown_until = None
                                await session.commit()
                            return {
                                "data": all_rows,
                                "success": True,
                                "complete": True,
                                "truncated": False,
                                "next_fingerprint": None,
                                "snapshot_max_ts": max_timestamp,
                                "node_id": node.id,
                                "meta": meta,
                            }

                        if page_idx >= max_pages:
                            # 同毫秒粉尘交易场景：若当前批次全落在同一毫秒且未超出安全上限，则继续拉完该毫秒边界
                            if _same_millisecond_page(all_rows) and page_idx < same_ms_max_pages:
                                continue
                            if node.id is not None:
                                node.fail_count = 0
                                node.last_used_at = utc_now()
                                if hasattr(node, "cooldown_until"):
                                    node.cooldown_until = None
                                await session.commit()
                            return {
                                "data": all_rows,
                                "success": True,
                                "complete": False,
                                "truncated": True,
                                "next_fingerprint": next_fingerprint,
                                "snapshot_max_ts": max_timestamp,
                                "node_id": node.id,
                                "meta": {"truncated": True, "fingerprint": next_fingerprint},
                            }
                        continue

                    # 续页指纹过期或非法（HTTP 400）时通知调用方重置 checkpoint
                    if start_fingerprint is not None and response.status == 400:
                        return {
                            "data": [],
                            "success": False,
                            "complete": False,
                            "reset_checkpoint": True,
                            "error": "fingerprint_rejected_400",
                        }

                    node_failed = True
                    last_error = f"http_{response.status}"
                    if node.id is not None:
                        node.fail_count = int(node.fail_count or 0) + 1
                        if node.fail_count >= 10:
                            if hasattr(node, "cooldown_until"):
                                node.cooldown_until = utc_now() + timedelta(minutes=5)
                                node.fail_count = 0
                            else:
                                node.is_active = False
                        await session.commit()
                    break

        except Exception as exc:
            node_failed = True
            last_error = f"exception:{type(exc).__name__}"
            if node.id is not None:
                try:
                    node.fail_count = int(node.fail_count or 0) + 1
                    if node.fail_count >= 10:
                        if hasattr(node, "cooldown_until"):
                            node.cooldown_until = utc_now() + timedelta(minutes=5)
                            node.fail_count = 0
                        else:
                            node.is_active = False
                    await session.commit()
                except Exception:
                    await session.rollback()

        if node_failed:
            # 续页模式下绝不将 A 节点的 fingerprint 传给 B 节点
            if start_fingerprint is not None:
                return {
                    "data": [],
                    "success": False,
                    "complete": False,
                    "next_fingerprint": start_fingerprint,
                    "snapshot_max_ts": max_timestamp,
                    "error": last_error,
                }
            continue

    return {
        "data": [],
        "success": False,
        "complete": False,
        "next_fingerprint": start_fingerprint,
        "snapshot_max_ts": max_timestamp,
        "error": last_error,
    }


async def fetch_tron_transactions(
    address: str,
    session: AsyncSession,
    min_timestamp: Optional[int] = None,
    max_timestamp: Optional[int] = None,
    start_fingerprint: Optional[str] = None,
    pinned_node_id: Optional[int] = None,
    max_pages: int = 5,
    client: Optional[aiohttp.ClientSession] = None,
) -> dict:
    return await fetch_tron_paginated(
        address=address,
        session=session,
        endpoint="transactions",
        base_params={},
        min_timestamp=min_timestamp,
        max_timestamp=max_timestamp,
        start_fingerprint=start_fingerprint,
        pinned_node_id=pinned_node_id,
        max_pages=max_pages,
        client=client,
    )


async def fetch_usdt_transactions(
    address: str,
    session: AsyncSession,
    min_timestamp: Optional[int] = None,
    max_timestamp: Optional[int] = None,
    start_fingerprint: Optional[str] = None,
    pinned_node_id: Optional[int] = None,
    max_pages: int = 5,
    client: Optional[aiohttp.ClientSession] = None,
) -> dict:
    return await fetch_tron_paginated(
        address=address,
        session=session,
        endpoint="transactions/trc20",
        base_params={
            "contract_address": USDT_CONTRACT_ADDRESS,
        },
        min_timestamp=min_timestamp,
        max_timestamp=max_timestamp,
        start_fingerprint=start_fingerprint,
        pinned_node_id=pinned_node_id,
        max_pages=max_pages,
        client=client,
    )


# ==================== 4. 单笔交易原子处理引擎 ====================

async def process_trx_transfer_atomic(
    session_maker,
    bot,
    *,
    current_addr: str,
    master_addr: str,
    global_special_addr: Optional[str],
    tenant_addr_map: dict[str, int],
    tx_info: dict,
) -> dict:
    """
    在完全独立的 AsyncSession 中原子处理单笔已校验 TRX 入账：
    - 彻底消除 Identity Map 陈旧对象风险（NEW-01）
    - ProcessedTx + 订单状态 + 余额变动位于同一数据库事务，依靠主键约束 + IntegrityError 防重复核销
    - 仅在 commit() 成功后发送通知或触发异步发货任务
    """
    tx_hash = tx_info["tx_hash"]
    from_address = tx_info["from_addr"]
    actual_trx_amount: Decimal = tx_info["amount"]

    post_commit_action = None

    async with session_maker() as tx_session:
        try:
            exist_tx = await tx_session.scalar(
                select(ProcessedTx.tx_hash).where(ProcessedTx.tx_hash == tx_hash)
            )
            if exist_tx:
                return {"status": "duplicate"}

            # 🔀 分流 1：主钱包微小尾数充值
            if current_addr == master_addr:
                now = utc_now()
                order_stmt = (
                    select(MicroDepositOrder)
                    .where(
                        MicroDepositOrder.expected_amount == actual_trx_amount,
                        MicroDepositOrder.status == "PENDING",
                        MicroDepositOrder.expired_at > now,
                    )
                    .order_by(MicroDepositOrder.created_at.asc(), MicroDepositOrder.id.asc())
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                matched_orders = (await tx_session.execute(order_stmt)).scalars().all()
                if not matched_orders:
                    logging.warning(f"🚫 [拦截] 充值盲配失败: 未找到有效金额 {actual_trx_amount} 的 PENDING 订单。")
                    await tx_session.rollback()
                    return {"status": "unmatched"}

                if len(matched_orders) > 1:
                    logging.warning(
                        f"⚠️ [防撞击警告] 监听到金额 {actual_trx_amount} 存在多笔并发 PENDING 订单！将自动匹配最早的订单 #{matched_orders[0].id}。"
                    )
                matched_order = matched_orders[0]
                tenant = await tx_session.scalar(
                    select(Tenant)
                    .where(Tenant.id == matched_order.tenant_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                if not tenant:
                    await tx_session.rollback()
                    return {"status": "tenant_missing"}

                is_tenant_deposit = (
                    getattr(matched_order, "order_scope", None) == "TENANT_DEPOSIT"
                    or matched_order.user_id is None
                )
                matched_order.status = "SUCCESS"
                matched_order.tx_hash = tx_hash

                if is_tenant_deposit:
                    new_deposit_balance = Decimal(str(tenant.deposit_balance or 0)) + matched_order.expected_amount
                    tenant.deposit_balance = new_deposit_balance
                    tx_session.add(ProcessedTx(tx_hash=tx_hash))
                    await tx_session.flush()
                    await tx_session.commit()
                    post_commit_action = (
                        "tenant_deposit",
                        int(tenant.owner_tg_id),
                        actual_trx_amount,
                        new_deposit_balance,
                        tx_hash,
                    )
                else:
                    user = await tx_session.scalar(
                        select(User)
                        .where(User.id == matched_order.user_id)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                    if not user:
                        await tx_session.rollback()
                        return {"status": "user_missing"}
                    new_user_balance = Decimal(str(user.balance or 0)) + matched_order.expected_amount
                    user.balance = new_user_balance
                    tx_session.add(ProcessedTx(tx_hash=tx_hash))
                    await tx_session.flush()
                    await tx_session.commit()
                    post_commit_action = (
                        "user_deposit",
                        tenant.id,
                        int(user.tg_user_id),
                        actual_trx_amount,
                        new_user_balance,
                        tx_hash,
                    )

            # 🔀 分流 2：租户专属特价静默直转
            elif current_addr in tenant_addr_map:
                target_tenant_id = tenant_addr_map[current_addr]
                tenant = await tx_session.scalar(
                    select(Tenant)
                    .where(Tenant.id == target_tenant_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                sys_config = await tx_session.scalar(
                    select(SystemConfig)
                    .where(SystemConfig.id == 1)
                    .execution_options(populate_existing=True)
                )
                now = utc_now()
                if not tenant or not sys_config or not tenant.is_active or tenant.is_banned:
                    await tx_session.rollback()
                    return {"status": "tenant_inactive"}
                if not tenant.has_special_energy_right:
                    await tx_session.rollback()
                    return {"status": "special_disabled"}
                special_exp = getattr(tenant, "special_expire_time", None)
                vip_valid = (
                    (special_exp > now)
                    if special_exp is not None
                    else bool(tenant.expire_time and tenant.expire_time > now)
                )
                if not vip_valid:
                    await tx_session.rollback()
                    return {"status": "special_expired"}
                tenant.last_active_time = now

                exact_actual = as_trx_decimal(actual_trx_amount)
                price_65k = as_trx_decimal(tenant.special_price_65k)
                price_131k = as_trx_decimal(tenant.special_price_131k)

                order_type = None
                energy_amount = 0
                if price_65k > 0 and exact_actual == price_65k:
                    order_type = "DIRECT_SPECIAL_65K"
                    energy_amount = 65000
                elif price_131k > 0 and exact_actual == price_131k:
                    order_type = "DIRECT_SPECIAL_131K"
                    energy_amount = 131000

                if not order_type:
                    await tx_session.rollback()
                    return {"status": "unmatched"}

                netts_cost = Decimal(str(sys_config.netts_cost_65k or 0)) if "65K" in order_type else Decimal(str(sys_config.netts_cost_131k or 0))
                draw_cost = Decimal(str(sys_config.base_cost_65k or 0)) if "65K" in order_type else Decimal(str(sys_config.base_cost_131k or 0))
                deduction_cost = netts_cost + draw_cost

                if deduction_cost > 0 and Decimal(str(tenant.deposit_balance or 0)) >= deduction_cost:
                    tenant.deposit_balance = Decimal(str(tenant.deposit_balance or 0)) - deduction_cost
                    tenant_dur = getattr(tenant, "special_energy_duration", "1h") or "1h"

                    new_order = EnergyOrder(
                        tenant_id=tenant.id,
                        order_type=order_type,
                        target_address=from_address,
                        admin_base_cost=deduction_cost,
                        tenant_markup=Decimal(str(actual_trx_amount)) - deduction_cost,
                        total_user_deducted=actual_trx_amount,
                        status="PROCESSING",
                        tx_hash=tx_hash,
                    )
                    tx_session.add(new_order)
                    tx_session.add(ProcessedTx(tx_hash=tx_hash))
                    await tx_session.flush()
                    order_id = new_order.id
                    await tx_session.commit()
                    post_commit_action = (
                        "dispatch_special",
                        from_address,
                        energy_amount,
                        order_id,
                        tenant_dur,
                    )
                else:
                    # NEW-03: 代理本金不足或成本异常时禁止静默回滚，明确记账 FAILED_INSUFFICIENT_DEPOSIT 并通知租户与超管
                    fail_order = EnergyOrder(
                        tenant_id=tenant.id,
                        order_type=order_type,
                        target_address=from_address,
                        admin_base_cost=deduction_cost,
                        tenant_markup=Decimal("0"),
                        total_user_deducted=actual_trx_amount,
                        status="FAILED_INSUFFICIENT_DEPOSIT",
                        tx_hash=tx_hash,
                    )
                    tx_session.add(fail_order)
                    tx_session.add(ProcessedTx(tx_hash=tx_hash))
                    await tx_session.flush()
                    fail_order_id = fail_order.id
                    current_dep = Decimal(str(tenant.deposit_balance or 0))
                    owner_tg_id = int(tenant.owner_tg_id)
                    tid = tenant.id
                    await tx_session.commit()
                    post_commit_action = (
                        "insufficient_deposit",
                        tid,
                        owner_tg_id,
                        fail_order_id,
                        from_address,
                        actual_trx_amount,
                        deduction_cost,
                        current_dep,
                        tx_hash,
                    )

            # 🔀 分流 3：全局超管兜底特价直转
            elif global_special_addr and current_addr == global_special_addr:
                sys_config = await tx_session.scalar(
                    select(SystemConfig)
                    .where(SystemConfig.id == 1)
                    .execution_options(populate_existing=True)
                )
                if not sys_config:
                    await tx_session.rollback()
                    return {"status": "config_missing"}

                exact_actual = as_trx_decimal(actual_trx_amount)
                price_65k = as_trx_decimal(sys_config.special_base_cost_65k)
                price_131k = as_trx_decimal(sys_config.special_base_cost_131k)

                order_type = None
                energy_amount = 0
                if price_65k > 0 and exact_actual == price_65k:
                    order_type = "DIRECT_SPECIAL_65K"
                    energy_amount = 65000
                elif price_131k > 0 and exact_actual == price_131k:
                    order_type = "DIRECT_SPECIAL_131K"
                    energy_amount = 131000

                if energy_amount > 0:
                    real_netts_cost = (
                        Decimal(str(sys_config.netts_cost_65k or 0))
                        if "65K" in order_type
                        else Decimal(str(sys_config.netts_cost_131k or 0))
                    )
                    new_order = EnergyOrder(
                        tenant_id=0,
                        order_type=order_type,
                        target_address=from_address,
                        admin_base_cost=real_netts_cost,
                        tenant_markup=actual_trx_amount - real_netts_cost,
                        total_user_deducted=actual_trx_amount,
                        status="PROCESSING",
                        tx_hash=tx_hash,
                    )
                    tx_session.add(new_order)
                    tx_session.add(ProcessedTx(tx_hash=tx_hash))
                    await tx_session.flush()
                    order_id = new_order.id
                    await tx_session.commit()
                    post_commit_action = (
                        "dispatch_global_special",
                        from_address,
                        energy_amount,
                        order_id,
                    )
                else:
                    await tx_session.rollback()
                    return {"status": "unmatched"}
            else:
                await tx_session.rollback()
                return {"status": "ignored"}

        except IntegrityError:
            await tx_session.rollback()
            logging.info(f"🛡️ [防重放] TRX 交易 {tx_hash} 已被其他协程/实例原子核销，安全跳过。")
            return {"status": "duplicate"}
        except Exception as db_err:
            await tx_session.rollback()
            logging.error(f"❌ [Scanner] 处理 TRX 交易 {tx_hash} 发生数据库异常: {db_err}", exc_info=True)
            return {"status": "db_error", "error": str(db_err)}

    # ==================== 仅在事务成功落盘后执行外部副作用 ====================
    if post_commit_action is not None:
        kind = post_commit_action[0]
        if kind == "tenant_deposit":
            _, owner_tg_id, amt, bal, txid = post_commit_action
            success_msg = (
                f"🎉 <b>代理本金充值成功！</b>\n\n"
                f"💰 <b>入账金额</b>：<code>{amt:g}</code> TRX\n"
                f"💳 <b>当前进货本金</b>：<code>{float(bal):g}</code> TRX\n"
                f"🔗 <b>交易凭证</b>：<code>{txid}</code>"
            )
            if bot is not None:
                try:
                    await bot.send_message(chat_id=owner_tg_id, text=success_msg, parse_mode="HTML")
                except Exception:
                    pass
            logging.info(f"✅ [Scanner] 代理本金充值成功入账: {amt} TRX")
        elif kind == "user_deposit":
            _, tenant_id, user_tg_id, amt, bal, txid = post_commit_action
            success_msg = (
                f"🎉 <b>充值成功极速到账！</b>\n\n"
                f"💰 <b>充值金额</b>：<code>{amt:g}</code> TRX\n"
                f"💳 <b>当前可用余额</b>：<code>{float(bal):g}</code> TRX\n"
                f"🔗 <b>交易凭证</b>：<code>{txid}</code>\n\n"
                f"<i>⚡ 资金已就绪，祝您使用愉快！</i>"
            )
            from bot_manager import bot_manager
            sub_bot_info = bot_manager._running_bots.get(tenant_id)
            if sub_bot_info:
                sub_bot = sub_bot_info[0]
                try:
                    await sub_bot.send_message(chat_id=user_tg_id, text=success_msg, parse_mode="HTML")
                except Exception:
                    pass
            else:
                logging.warning(f"⚠️ 子机器人 #{tenant_id} 未运行，无法向散客 {user_tg_id} 发送通知。")
            logging.info(f"✅ [Scanner] 散客余额充值成功入账: {amt} TRX")
        elif kind == "dispatch_special":
            _, to_addr, energy_amount, order_id, tenant_dur = post_commit_action
            logging.info(f"🎉 [特价派发] 代理本金暗扣成功！已拉起 Netts 发货任务 (订单 #{order_id}, 时效: {tenant_dur})。")
            runtime_tasks.create_task(
                dispatch_special_energy(to_addr, energy_amount, order_id, session_maker, duration=tenant_dur, bot=bot),
                name=f"dispatch-special-{order_id}",
            )
        elif kind == "insufficient_deposit":
            _, tid, owner_tg_id, fail_oid, buyer_addr, paid_amt, need_cost, cur_dep, txid = post_commit_action
            logging.warning(
                f"🚨 [特价拦截] 租户 #{tid} 本金不足 (需 {need_cost}, 现 {cur_dep})，订单 #{fail_oid} 已记账 FAILED_INSUFFICIENT_DEPOSIT。"
            )
            tenant_alert = (
                f"🚨 <b>【特价订单派发失败：进货本金不足】</b>\n\n"
                f"🔖 订单号：<code>#{fail_oid}</code>\n"
                f"👤 客户付款地址：<code>{buyer_addr}</code>\n"
                f"💰 客户已付金额：<code>{paid_amt:g}</code> TRX\n"
                f"📉 所需本金：<code>{need_cost:g}</code> TRX | 当前本金：<code>{cur_dep:g}</code> TRX\n"
                f"🔗 链上哈希：<code>{txid}</code>\n\n"
                f"⚠️ <i>请立即充值本金并手工补发或联系客户退款！</i>"
            )
            if bot is not None:
                try:
                    await bot.send_message(chat_id=owner_tg_id, text=tenant_alert, parse_mode="HTML")
                except Exception:
                    pass
                await _notify_super_admin(
                    bot,
                    f"⚠️ <b>【租户特价本金不足预警】</b>\n租户 #{tid} (TG: <code>{owner_tg_id}</code>) 订单 #{fail_oid} 未发货（需 {need_cost:g}, 余 {cur_dep:g} TRX）。",
                )
            return {"status": "insufficient_deposit"}
        elif kind == "dispatch_global_special":
            _, to_addr, energy_amount, order_id = post_commit_action
            logging.info(f"🎉 [特价派发] 💰 超管直营订单 #{order_id} 落盘！强制时效: 5m。")
            runtime_tasks.create_task(
                dispatch_global_special_energy(to_addr, energy_amount, order_id, session_maker, "5m", bot=bot),
                name=f"dispatch-global-special-{order_id}",
            )

    return {"status": "processed"}


async def process_usdt_transfer_atomic(
    session_maker,
    bot,
    *,
    tx_info: dict,
) -> dict:
    """在完全独立的 AsyncSession 中原子处理单笔已校验 USDT-TRC20 入账。"""
    tx_hash = tx_info["tx_hash"]
    actual_usdt: Decimal = tx_info["amount"]
    post_commit = None

    async with session_maker() as tx_session:
        try:
            exist_usdt_tx = await tx_session.scalar(
                select(ProcessedTx.tx_hash).where(ProcessedTx.tx_hash == tx_hash)
            )
            if exist_usdt_tx:
                return {"status": "duplicate"}

            valid_saas_time = utc_now() - timedelta(minutes=10)
            saas_stmt = (
                select(SaaSOrder)
                .where(
                    SaaSOrder.status == "PENDING",
                    SaaSOrder.price == actual_usdt,
                    SaaSOrder.created_at >= valid_saas_time,
                )
                .order_by(SaaSOrder.created_at.asc(), SaaSOrder.id.asc())
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            matched_saas_list = (await tx_session.execute(saas_stmt)).scalars().all()
            if not matched_saas_list:
                await tx_session.rollback()
                return {"status": "unmatched"}

            matched_saas = matched_saas_list[0]
            try:
                paid_days = int(str(matched_saas.days))
                if paid_days <= 0:
                    raise ValueError("non-positive days")
            except (TypeError, ValueError):
                logging.error(f"❌ [Scanner] SaaS 订单 #{matched_saas.id} days 非法: {matched_saas.days}")
                await tx_session.rollback()
                return {"status": "invalid_order"}

            matched_saas.status = "PAID"
            if hasattr(matched_saas, "tx_hash"):
                matched_saas.tx_hash = tx_hash

            mount_after_commit: Optional[tuple[int, str]] = None
            new_expire_display: Optional[datetime] = None

            if matched_saas.order_type == "clone":
                logging.info(
                    f"🎉 [授权到账] 用户 {matched_saas.tg_user_id} 已付款 {paid_days} 天克隆授权，等待提交 Bot Token 激活。"
                )
            elif matched_saas.order_type == "renew":
                # D-02: 独立 renew 续费类型，仅延长主机器人 expire_time 并自动恢复未封禁子机器人挂载
                existing_tenant = await tx_session.scalar(
                    select(Tenant)
                    .where(Tenant.owner_tg_id == matched_saas.tg_user_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                if not existing_tenant:
                    logging.error(f"❌ [Scanner] 用户 {matched_saas.tg_user_id} 没有租户，无法续费主机器人。")
                    await tx_session.rollback()
                    return {"status": "tenant_missing"}

                now = utc_now()
                if existing_tenant.expire_time and existing_tenant.expire_time > now:
                    existing_tenant.expire_time += timedelta(days=paid_days)
                else:
                    existing_tenant.expire_time = now + timedelta(days=paid_days)
                existing_tenant.last_active_time = now
                if not getattr(existing_tenant, "is_banned", False):
                    existing_tenant.is_active = True
                    if existing_tenant.bot_token:
                        mount_after_commit = (existing_tenant.id, existing_tenant.bot_token)
                new_expire_display = existing_tenant.expire_time
                logging.info(f"🎉 [续费到账] 租户 #{existing_tenant.id} 主机器人续期 {paid_days} 天，新到期: {new_expire_display}。")

            elif matched_saas.order_type == "special":
                # D-02 + NEW-06: 特价插件仅延长独立 special_expire_time，绝不误延主 expire_time；若主机器人有效未封禁则自动挂载
                existing_tenant = await tx_session.scalar(
                    select(Tenant)
                    .where(Tenant.owner_tg_id == matched_saas.tg_user_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                if not existing_tenant:
                    logging.error(f"❌ [Scanner] 用户 {matched_saas.tg_user_id} 没有租户，无法发放特价插件权限。")
                    await tx_session.rollback()
                    return {"status": "tenant_missing"}

                now = utc_now()
                existing_tenant.has_special_energy_right = True
                existing_tenant.last_active_time = now
                current_special_exp = getattr(existing_tenant, "special_expire_time", None)
                if current_special_exp and current_special_exp > now:
                    existing_tenant.special_expire_time = current_special_exp + timedelta(days=paid_days)
                else:
                    existing_tenant.special_expire_time = now + timedelta(days=paid_days)
                new_expire_display = existing_tenant.special_expire_time

                if (
                    not getattr(existing_tenant, "is_banned", False)
                    and existing_tenant.expire_time
                    and existing_tenant.expire_time > now
                ):
                    existing_tenant.is_active = True
                    if existing_tenant.bot_token:
                        mount_after_commit = (existing_tenant.id, existing_tenant.bot_token)

                logging.info(
                    f"🎉 [授权下发] 租户 #{existing_tenant.id} 特价插件续期 {paid_days} 天，独立到期: {new_expire_display}。"
                )

            tx_session.add(ProcessedTx(tx_hash=tx_hash))
            await tx_session.flush()
            post_commit = (
                matched_saas.id,
                matched_saas.order_type,
                int(matched_saas.tg_user_id),
                paid_days,
                actual_usdt,
                tx_hash,
                new_expire_display,
                mount_after_commit,
            )
            await tx_session.commit()

        except IntegrityError:
            await tx_session.rollback()
            logging.info(f"🛡️ [防重放] USDT 交易 {tx_hash} 已被原子核销，安全跳过。")
            return {"status": "duplicate"}
        except Exception as db_err:
            await tx_session.rollback()
            logging.error(f"❌ [Scanner] SaaS USDT 持久化失败: {db_err}", exc_info=True)
            return {"status": "db_error", "error": str(db_err)}

    if post_commit is not None:
        order_id, order_type, tg_id_int, paid_days, amount_usdt, txid, exp_dt, mount_info = post_commit

        # 若租户此前停机且已满足挂载条件，尝试热挂载子机器人（NEW-06）
        if mount_info is not None:
            try:
                from bot_manager import bot_manager
                tid, tok = mount_info
                if tid not in bot_manager._running_bots:
                    await bot_manager.mount_bot(tid, tok)
            except Exception as mount_err:
                logging.warning("⚠️ [Scanner] 续费/开通后热挂载子机器人失败: %s", mount_err)

        if bot is not None:
            reply_markup = None
            if order_type == "clone":
                from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
                reply_markup = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text="🤖 立即绑定我的 Bot Token", callback_data=f"bind_paid_clone:{order_id}")]
                    ]
                )
                success_text = (
                    f"🎉 <b>支付成功，您的商铺授权已到账！</b>\n\n"
                    f"🛍️ <b>开通服务</b>：独立专属子机器人 ({paid_days}天)\n"
                    f"💵 <b>核销金额</b>：<code>{amount_usdt:g}</code> USDT\n"
                    f"🔗 <b>交易凭证</b>：<code>{txid}</code>\n\n"
                    f"👉 <b>请点击下方按钮或直接粘贴您的 BotFather Token 以立刻启动机器人：</b>\n"
                    f"<i>(例如: 123456:ABC-DEF1234ghIkl-zyx57W2v...)</i>\n"
                    f"(发送 /cancel 可退出绑定)"
                )
                try:
                    from aiogram.fsm.storage.base import StorageKey
                    from aiogram.fsm.storage.redis import DefaultKeyBuilder, RedisStorage
                    from redis.asyncio import Redis
                    from config import REDIS_URL

                    r_client = Redis.from_url(REDIS_URL, decode_responses=True)
                    try:
                        r_storage = RedisStorage(r_client, key_builder=DefaultKeyBuilder(with_bot_id=True))
                        s_key = StorageKey(bot_id=bot.id, chat_id=tg_id_int, user_id=tg_id_int, dest_bot_id=bot.id)
                        await r_storage.set_state(key=s_key, state="CloneBotFSM:waiting_for_token")
                        await r_storage.set_data(key=s_key, data={"order_id": order_id, "days": paid_days})
                        logging.info(f"✅ [Scanner] FSM 状态跨进程注入成功！(User: {tg_id_int})")
                    finally:
                        await r_client.aclose()
                except Exception as fsm_err:
                    logging.warning(f"⚠️ [Scanner] 跨进程注入 FSM 失败（已提供数据库按钮兜底）: {fsm_err}")
            elif order_type == "renew":
                exp_str = exp_dt.strftime("%Y-%m-%d %H:%M") if exp_dt else "-"
                success_text = (
                    f"🎉 <b>主机器人续费成功！</b>\n\n"
                    f"🛍️ <b>续期时长</b>：{paid_days} 天\n"
                    f"⏳ <b>最新到期时间</b>：<code>{exp_str}</code> (UTC)\n"
                    f"💵 <b>核销金额</b>：<code>{amount_usdt:g}</code> USDT\n"
                    f"🔗 <b>交易凭证</b>：<code>{txid}</code>"
                )
            else:
                exp_str = exp_dt.strftime("%Y-%m-%d %H:%M") if exp_dt else "-"
                success_text = (
                    f"🎉 <b>支付成功，您的特价插件特权已到账！</b>\n\n"
                    f"🛍️ <b>开通服务</b>：增值功能插件 ({paid_days}天)\n"
                    f"⏳ <b>特价插件到期时间</b>：<code>{exp_str}</code> (UTC)\n"
                    f"💵 <b>核销金额</b>：<code>{amount_usdt:g}</code> USDT\n"
                    f"🔗 <b>交易凭证</b>：<code>{txid}</code>\n\n"
                    f"🚀 <b>下一步：请前往主菜单点击【⚙️ 特价设置】配置您的专属特价参数！</b>"
                )
            try:
                await bot.send_message(
                    chat_id=tg_id_int,
                    text=success_text,
                    reply_markup=reply_markup,
                    parse_mode="HTML",
                )
            except Exception:
                pass

    return {"status": "processed"}


async def scan_trx_address_once(
    session_maker,
    bot,
    *,
    current_addr: str,
    master_addr: str,
    global_special_addr: Optional[str],
    tenant_addr_map: dict[str, int],
    fallback_ts: Optional[int] = None,
    now_ms: Optional[int] = None,
    max_pages: int = 5,
    client: Optional[aiohttp.ClientSession] = None,
) -> dict:
    """对单个地址执行一轮可靠的 TRX 增量扫描与持久化检查点推进。"""
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    fallback_ts = int(fallback_ts if fallback_ts is not None else now_ms - INITIAL_LOOKBACK_MS)

    async with session_maker() as meta_session:
        checkpoint = await get_scan_checkpoint(meta_session, "TRX", current_addr, fallback_ts)
        committed_ts = checkpoint["committed_ts"]
        resume_fp = checkpoint["next_fingerprint"]
        snapshot_max_ts = checkpoint["snapshot_max_ts"] if resume_fp and checkpoint["snapshot_max_ts"] else now_ms
        pinned_node_id = checkpoint["checkpoint_node_id"] if resume_fp else None

        trx_response = await fetch_tron_transactions(
            current_addr,
            meta_session,
            min_timestamp=committed_ts,
            max_timestamp=snapshot_max_ts,
            start_fingerprint=resume_fp,
            pinned_node_id=pinned_node_id,
            max_pages=max_pages,
            client=client,
        )

    if trx_response.get("reset_checkpoint"):
        async with session_maker() as ptr_session:
            await save_scan_checkpoint(
                ptr_session,
                "TRX",
                current_addr,
                committed_ts,
                next_fingerprint=None,
                snapshot_max_ts=None,
                checkpoint_node_id=None,
            )
            await ptr_session.commit()
        return {"success": False, "reset_checkpoint": True, "processed": 0}

    if not trx_response.get("success"):
        return {"success": False, "processed": 0, "error": trx_response.get("error")}

    trx_txs = trx_response.get("data", [])
    batch_processed_hashes: set[str] = set()
    max_ts_in_batch = committed_ts
    processed_count = 0
    batch_had_db_error = False

    for tx in trx_txs:
        tx_block_ts = _parse_positive_int(tx.get("block_timestamp")) if isinstance(tx, dict) else None
        if tx_block_ts is not None and tx_block_ts > max_ts_in_batch:
            max_ts_in_batch = tx_block_ts

        tx_info = parse_valid_trx_transfer(tx, current_addr)
        if not tx_info:
            continue
        if tx_info["tx_hash"] in batch_processed_hashes:
            continue
        batch_processed_hashes.add(tx_info["tx_hash"])

        logging.info(f"✅ [初筛通过] 发现有效原生入账: TXID={tx_info['tx_hash']}, 金额={tx_info['amount']} TRX")
        res = await process_trx_transfer_atomic(
            session_maker,
            bot,
            current_addr=current_addr,
            master_addr=master_addr,
            global_special_addr=global_special_addr,
            tenant_addr_map=tenant_addr_map,
            tx_info=tx_info,
        )
        if res["status"] == "processed":
            processed_count += 1
        elif res["status"] == "db_error":
            batch_had_db_error = True

    if batch_had_db_error:
        logging.warning(f"⚠️ [Scanner-TRX] 地址 {current_addr} 批次内存在数据库异常，暂不推进游标以待重试。")
        return {"success": False, "processed": processed_count, "error": "db_error"}

    async with session_maker() as ptr_session:
        if trx_response.get("complete"):
            if max_ts_in_batch > committed_ts:
                new_cursor_ts = min(max_ts_in_batch, snapshot_max_ts)
            else:
                new_cursor_ts = max(committed_ts, snapshot_max_ts - IDLE_CURSOR_LAG_MS)
            await save_scan_checkpoint(
                ptr_session,
                "TRX",
                current_addr,
                new_cursor_ts,
                next_fingerprint=None,
                snapshot_max_ts=None,
                checkpoint_node_id=None,
            )
            await ptr_session.commit()
            update_in_memory_cursor("TRX", current_addr, new_cursor_ts)
            return {"success": True, "complete": True, "processed": processed_count, "cursor": new_cursor_ts}

        # 未完结但已成功拉取本批页面：落盘 fingerprint 检查点，下轮沿同一 snapshot_max_ts 续页
        await save_scan_checkpoint(
            ptr_session,
            "TRX",
            current_addr,
            committed_ts,
            next_fingerprint=trx_response.get("next_fingerprint"),
            snapshot_max_ts=snapshot_max_ts,
            checkpoint_node_id=trx_response.get("node_id"),
        )
        await ptr_session.commit()
        return {
            "success": True,
            "complete": False,
            "processed": processed_count,
            "next_fingerprint": trx_response.get("next_fingerprint"),
        }


async def scan_usdt_address_once(
    session_maker,
    bot,
    *,
    master_addr: str,
    fallback_ts: Optional[int] = None,
    now_ms: Optional[int] = None,
    max_pages: int = 5,
    client: Optional[aiohttp.ClientSession] = None,
) -> dict:
    """对主收款地址执行一轮可靠的 USDT-TRC20 增量扫描与持久化检查点推进。"""
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    fallback_ts = int(fallback_ts if fallback_ts is not None else now_ms - INITIAL_LOOKBACK_MS)

    async with session_maker() as meta_session:
        checkpoint = await get_scan_checkpoint(meta_session, "USDT", master_addr, fallback_ts)
        committed_ts = checkpoint["committed_ts"]
        resume_fp = checkpoint["next_fingerprint"]
        snapshot_max_ts = checkpoint["snapshot_max_ts"] if resume_fp and checkpoint["snapshot_max_ts"] else now_ms
        pinned_node_id = checkpoint["checkpoint_node_id"] if resume_fp else None

        usdt_response = await fetch_usdt_transactions(
            master_addr,
            meta_session,
            min_timestamp=committed_ts,
            max_timestamp=snapshot_max_ts,
            start_fingerprint=resume_fp,
            pinned_node_id=pinned_node_id,
            max_pages=max_pages,
            client=client,
        )

    if usdt_response.get("reset_checkpoint"):
        async with session_maker() as ptr_session:
            await save_scan_checkpoint(
                ptr_session,
                "USDT",
                master_addr,
                committed_ts,
                next_fingerprint=None,
                snapshot_max_ts=None,
                checkpoint_node_id=None,
            )
            await ptr_session.commit()
        return {"success": False, "reset_checkpoint": True, "processed": 0}

    if not usdt_response.get("success"):
        return {"success": False, "processed": 0, "error": usdt_response.get("error")}

    usdt_txs = usdt_response.get("data", [])
    usdt_batch_hashes: set[str] = set()
    max_ts_usdt_batch = committed_ts
    processed_count = 0
    batch_had_db_error = False

    for tx in usdt_txs:
        tx_block_ts = _parse_positive_int(tx.get("block_timestamp")) if isinstance(tx, dict) else None
        if tx_block_ts is not None and tx_block_ts > max_ts_usdt_batch:
            max_ts_usdt_batch = tx_block_ts

        tx_info = is_valid_usdt_transfer(tx, master_addr)
        if not tx_info:
            continue
        if tx_info["tx_hash"] in usdt_batch_hashes:
            continue
        usdt_batch_hashes.add(tx_info["tx_hash"])

        logging.info(f"🔍 [追踪-USDT] 解析到新入账: TXID={tx_info['tx_hash']}, 金额={tx_info['amount']}")
        res = await process_usdt_transfer_atomic(
            session_maker,
            bot,
            tx_info=tx_info,
        )
        if res["status"] == "processed":
            processed_count += 1
        elif res["status"] == "db_error":
            batch_had_db_error = True

    if batch_had_db_error:
        logging.warning(f"⚠️ [Scanner-USDT] 地址 {master_addr} 批次内存在数据库异常，暂不推进游标以待重试。")
        return {"success": False, "processed": processed_count, "error": "db_error"}

    async with session_maker() as ptr_session:
        if usdt_response.get("complete"):
            if max_ts_usdt_batch > committed_ts:
                new_cursor_ts = min(max_ts_usdt_batch, snapshot_max_ts)
            else:
                new_cursor_ts = max(committed_ts, snapshot_max_ts - IDLE_CURSOR_LAG_MS)
            await save_scan_checkpoint(
                ptr_session,
                "USDT",
                master_addr,
                new_cursor_ts,
                next_fingerprint=None,
                snapshot_max_ts=None,
                checkpoint_node_id=None,
            )
            await ptr_session.commit()
            update_in_memory_cursor("USDT", master_addr, new_cursor_ts)
            return {"success": True, "complete": True, "processed": processed_count, "cursor": new_cursor_ts}

        await save_scan_checkpoint(
            ptr_session,
            "USDT",
            master_addr,
            committed_ts,
            next_fingerprint=usdt_response.get("next_fingerprint"),
            snapshot_max_ts=snapshot_max_ts,
            checkpoint_node_id=usdt_response.get("node_id"),
        )
        await ptr_session.commit()
        return {
            "success": True,
            "complete": False,
            "processed": processed_count,
            "next_fingerprint": usdt_response.get("next_fingerprint"),
        }


# ==================== 5. 后台全自动扫块主循环 ====================

async def run_scanner(
    bot,
    session_maker,
    *,
    engine: Optional[AsyncEngine] = None,
    acquire_lock: bool = True,
    stop_event: Optional[asyncio.Event] = None,
):
    logging.info("🚀 [Scanner] 波场全自动多地址阵列游标扫块引擎已启动...")
    lock_engine = engine or default_engine
    scanner_lock: Optional[MySQLNamedLock] = None
    loop_count = 0

    try:
        while stop_event is None or not stop_event.is_set():
            if acquire_lock:
                if scanner_lock is None or not scanner_lock.is_held:
                    if scanner_lock is not None:
                        await scanner_lock.release()
                    scanner_lock = MySQLNamedLock(lock_engine, SCANNER_LEADER_LOCK, heartbeat_interval=15.0)
                    got_lock = await scanner_lock.acquire(timeout=0)
                    if not got_lock:
                        logging.warning("⚠️ [Scanner] 已有其他实例持有扫块锁，本实例进入待命状态，10秒后重试...")
                        await asyncio.sleep(10)
                        continue

            loop_count += 1
            try:
                now_ms = int(time.time() * 1000)
                fallback_ts = now_ms - INITIAL_LOOKBACK_MS

                async with session_maker() as meta_session:
                    sys_config = await meta_session.scalar(
                        select(SystemConfig)
                        .where(SystemConfig.id == 1)
                        .execution_options(populate_existing=True)
                    )
                    if not sys_config or not sys_config.master_receive_address:
                        if loop_count % 10 == 1:
                            logging.warning("⚠️ [Scanner] 未配置主收款地址，挂起等待中...")
                        await asyncio.sleep(10)
                        continue

                    master_addr = str(sys_config.master_receive_address).strip()
                    global_special_addr = (
                        str(sys_config.global_special_address).strip()
                        if sys_config.global_special_address
                        else None
                    )

                    active_tenants = (
                        await meta_session.execute(
                            select(Tenant).where(
                                Tenant.is_active == True,
                                Tenant.is_banned == False,
                                Tenant.has_special_energy_right == True,
                                Tenant.special_energy_address.is_not(None),
                            )
                        )
                    ).scalars().all()

                tenant_addr_map = {
                    str(t.special_energy_address).strip(): t.id
                    for t in active_tenants
                    if t.special_energy_address and str(t.special_energy_address).strip()
                }
                watch_addresses = [master_addr]
                if global_special_addr:
                    watch_addresses.append(global_special_addr)
                watch_addresses.extend(list(tenant_addr_map.keys()))
                watch_addresses = list(dict.fromkeys(watch_addresses))

                # ================= 引擎 A：原生 TRX =================
                for current_addr in watch_addresses:
                    if acquire_lock and (scanner_lock is None or not scanner_lock.is_held):
                        logging.critical("🚨 [Scanner] 扫块锁在扫描期间丢失，立即中止本轮扫描！")
                        break
                    if stop_event is not None and stop_event.is_set():
                        break

                    await scan_trx_address_once(
                        session_maker,
                        bot,
                        current_addr=current_addr,
                        master_addr=master_addr,
                        global_special_addr=global_special_addr,
                        tenant_addr_map=tenant_addr_map,
                        fallback_ts=fallback_ts,
                        now_ms=int(time.time() * 1000),
                    )
                    await asyncio.sleep(0.5)

                # ================= 引擎 B：USDT-TRC20 =================
                if (not acquire_lock or (scanner_lock is not None and scanner_lock.is_held)) and (
                    stop_event is None or not stop_event.is_set()
                ):
                    await scan_usdt_address_once(
                        session_maker,
                        bot,
                        master_addr=master_addr,
                        fallback_ts=fallback_ts,
                        now_ms=int(time.time() * 1000),
                    )

                await asyncio.sleep(1)

            except asyncio.CancelledError:
                raise
            except Exception as e:
                logging.error(f"❌ [Scanner] 扫块循环发生严重异常: {e}", exc_info=True)

            await asyncio.sleep(3)
    finally:
        if scanner_lock is not None:
            await scanner_lock.release()
        await close_scanner_http_session()


# ==================== 6. 点火开关 ====================
if __name__ == "__main__":
    from aiogram import Bot
    from aiogram.client.default import DefaultBotProperties

    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

    async def standalone_main():
        logging.info("🚀 准备点火！波场双轨扫块独立引擎启动中...")
        master_bot = Bot(token=MASTER_BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
        try:
            await run_scanner(master_bot, AsyncSessionLocal)
        finally:
            await master_bot.session.close()
            await default_engine.dispose()

    try:
        asyncio.run(standalone_main())
    except KeyboardInterrupt:
        logging.info("🛑 收到用户强制退出信号，扫块引擎已安全关停！")
