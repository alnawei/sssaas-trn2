# netts_api.py
import asyncio
import hashlib
import hmac
import json
import logging
import os
from contextlib import asynccontextmanager
from typing import Optional

import aiohttp

from config import (
    NETTS_API_KEY,
    NETTS_ORDER_URL_1H,
    NETTS_ORDER_URL_5M,
    NETTS_PRICING_URL,
    SERVER_IP,
)

NETTS_USERINFO_URL = os.getenv("NETTS_USERINFO_URL", "https://netts.io/apiv2/userinfo")
NETTS_ORDER_CHECK_URL = os.getenv("NETTS_ORDER_CHECK_URL", "https://netts.io/apiv2/order_check")

_REAL_CLIENT_SESSION = aiohttp.ClientSession
_shared_http_session: Optional[aiohttp.ClientSession] = None


@asynccontextmanager
async def _acquire_http_session():
    """
    复用模块级 aiohttp.ClientSession，避免每次请求新建连接池；
    同时在测试通过 monkeypatch 替换 netts_api.aiohttp.ClientSession 时自动走注入工厂，保证兼容性。
    """
    global _shared_http_session
    if aiohttp.ClientSession is not _REAL_CLIENT_SESSION:
        async with aiohttp.ClientSession() as patched_session:
            yield patched_session
        return

    if _shared_http_session is None or _shared_http_session.closed:
        _shared_http_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
    yield _shared_http_session


async def close_http_session() -> None:
    global _shared_http_session
    if _shared_http_session is not None and not _shared_http_session.closed:
        await _shared_http_session.close()
    _shared_http_session = None


def build_idempotency_key(
    receive_address: str,
    amount: int,
    order_id: int | str,
    *,
    api_key: Optional[str] = None,
) -> str:
    """
    严格遵循 Netts v2 官方文档生成 64 位小写十六进制 X-Idempotency-Key：
    HMAC-SHA256(api_key, f"{receiveAddress}:{amount}:order-{order_id}").hexdigest()
    """
    key_material = (NETTS_API_KEY if api_key is None else api_key).encode("utf-8")
    message = f"{receive_address.strip()}:{int(amount)}:order-{order_id}".encode("utf-8")
    return hmac.new(key_material, message, hashlib.sha256).hexdigest()


def _extract_upstream_order_ref(detail_data: dict) -> tuple[Optional[str], Optional[str]]:
    data_obj = detail_data.get("data") if isinstance(detail_data, dict) else None
    if not isinstance(data_obj, dict):
        data_obj = detail_data if isinstance(detail_data, dict) else {}
    upstream_order_id = (
        data_obj.get("orderId")
        or data_obj.get("order_id")
        or detail_data.get("orderId")
        or detail_data.get("order_id")
    )
    tx_hash = (
        data_obj.get("txHash")
        or data_obj.get("tx_hash")
        or data_obj.get("txId")
        or data_obj.get("txid")
        or data_obj.get("hash")
    )
    return (
        str(upstream_order_id).strip() if upstream_order_id else None,
        str(tx_hash).strip() if tx_hash else None,
    )


async def get_netts_pricing() -> Optional[dict]:
    """
    询价引擎：向 Netts 发起网络请求获取当前各时段价格。
    如果网络异常或超时，返回 None。
    """
    headers = {
        "X-API-KEY": NETTS_API_KEY,
        "X-Real-IP": SERVER_IP,
    }
    try:
        async with _acquire_http_session() as session:
            async with session.get(NETTS_PRICING_URL, headers=headers, timeout=10) as resp:
                if resp.status == 200:
                    return await resp.json()
                logging.error(f"[Netts API] 获取成本价失败，HTTP 状态码: {resp.status}")
                return None
    except Exception as e:
        logging.error(f"[Netts API] 网络探针异常: {e}")
        return None


async def delegate_energy(
    target_address: str,
    amount: int,
    duration: str = "1h",
    *,
    order_id: int | str | None = None,
) -> dict:
    """
    统一三态能量派发引擎（对齐 Netts v2 规范）：
    - 明确成功: {"success": True, "uncertain": False, "msg": ..., "upstream_order_id": ..., "tx_hash": ...}
    - 明确失败: {"success": False, "uncertain": False, "msg": ...}
    - 结果未知: {"success": False, "uncertain": True, "msg": ...}（必须转 MANUAL_REVIEW，严禁自动退款）
    """
    headers = {
        "X-API-KEY": NETTS_API_KEY,
        "X-Real-IP": SERVER_IP,
        "Content-Type": "application/json",
    }
    if order_id is not None:
        headers["X-Idempotency-Key"] = build_idempotency_key(target_address, amount, order_id)

    payload = {
        "receiveAddress": target_address,
        "amount": amount,
    }

    target_url = NETTS_ORDER_URL_5M if str(duration or "1h").lower() == "5m" else NETTS_ORDER_URL_1H

    try:
        async with _acquire_http_session() as session:
            async with session.post(target_url, json=payload, headers=headers, timeout=15) as resp:
                raw_text = await resp.text()
                if resp.status == 200:
                    try:
                        data = json.loads(raw_text)
                    except json.JSONDecodeError:
                        logging.error("[Netts API] HTTP 200 但返回非 JSON 格式，发货结果未知。")
                        return {"success": False, "msg": "上游返回非JSON格式", "uncertain": True}

                    if not isinstance(data, dict):
                        return {"success": False, "msg": "上游返回格式异常", "uncertain": True}

                    detail_data = data.get("detail", data)
                    if not isinstance(detail_data, dict):
                        return {"success": False, "msg": "上游 detail 结构异常", "uncertain": True}

                    if (
                        detail_data.get("code") in [0, 10000]
                        or detail_data.get("success") is True
                        or detail_data.get("status") == "success"
                    ):
                        upstream_order_id, tx_hash = _extract_upstream_order_ref(detail_data)
                        logging.info(
                            "[Netts API] 能量派发成功(%s) -> 地址: %s | 能量: %s | 上游单号: %s",
                            duration,
                            target_address,
                            amount,
                            upstream_order_id or "-",
                        )
                        return {
                            "success": True,
                            "uncertain": False,
                            "msg": "派发成功",
                            "upstream_order_id": upstream_order_id,
                            "tx_hash": tx_hash,
                        }

                    error_msg = detail_data.get("msg") or detail_data.get("message") or "未知上游拦截"
                    logging.warning("[Netts API] 能量派发被上游明确拒绝(%s): %s", duration, error_msg)
                    return {"success": False, "msg": f"上游拦截: {error_msg}", "uncertain": False}

                uncertain = resp.status in [408, 429, 500, 502, 503, 504]
                logging.error("[Netts API] HTTP 状态码异常: %s (uncertain=%s)", resp.status, uncertain)
                return {
                    "success": False,
                    "msg": f"上游接口 HTTP 状态码异常: {resp.status}",
                    "uncertain": uncertain,
                }

    except asyncio.TimeoutError:
        logging.error("❌ [Netts API] 能量派发请求超时，结果未知，需人工核对。")
        return {"success": False, "msg": "上游请求超时，发货结果未知", "uncertain": True}
    except aiohttp.ClientError as ce:
        logging.error(f"❌ [Netts API] 能量派发连接异常，结果未知: {ce}")
        return {"success": False, "msg": f"上游连接异常，发货结果未知: {str(ce)}", "uncertain": True}
    except Exception as e:
        logging.error(f"❌ [Netts API] 能量派发请求发生异常: {e}")
        return {"success": False, "msg": f"网络请求异常: {str(e)}", "uncertain": True}


async def fire_netts_silent(
    address: str,
    amount: int,
    duration: str = "1h",
    *,
    order_id: int | str | None = None,
) -> bool:
    """向后兼容的布尔包装层；新业务请直接调用三态 delegate_energy()。"""
    result = await delegate_energy(address, amount, duration, order_id=order_id)
    return bool(result.get("success"))


async def check_netts_order(upstream_order_id: str) -> dict:
    """
    依据 Netts v2 官方文档实现的订单查询辅助接口 (GET /apiv2/order_check?order_id=...)。
    注意：官方文档主要说明 1h 订单查询，实网 5m 订单行为需在有实盘账号环境下核验，
    因此仅作为人工复核辅助信息，不直接驱动自动退款。
    """
    headers = {
        "X-API-KEY": NETTS_API_KEY,
        "X-Real-IP": SERVER_IP,
    }
    try:
        async with _acquire_http_session() as session:
            async with session.get(
                NETTS_ORDER_CHECK_URL,
                headers=headers,
                params={"order_id": str(upstream_order_id).strip()},
                timeout=10,
            ) as resp:
                raw_text = await resp.text()
                if resp.status == 200:
                    try:
                        return {"ok": True, "status": 200, "data": json.loads(raw_text)}
                    except json.JSONDecodeError:
                        return {"ok": False, "status": 200, "error": "invalid_json"}
                return {"ok": False, "status": resp.status, "error": f"http_{resp.status}"}
    except Exception as exc:
        logging.error("[Netts API] 查询订单状态失败: %s", exc)
        return {"ok": False, "status": None, "error": str(exc)}


async def get_balance() -> Optional[float]:
    """
    📡 财务雷达接口：向 Netts v2 API 查询真实 TRX 余额。
    任何网络/鉴权/限流/解析错误均返回 None（严禁返回 0.0 造成误报，修复 F-26）。
    """
    headers = {
        "X-API-KEY": NETTS_API_KEY,
        "X-Real-IP": SERVER_IP,
    }
    try:
        async with _acquire_http_session() as session:
            async with session.get(NETTS_USERINFO_URL, headers=headers, timeout=10) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    if isinstance(data, dict) and data.get("status") == "success":
                        stats = data.get("stats") or {}
                        raw_balance = stats.get("balance")
                        if raw_balance is None:
                            logging.error("❌ [Netts API] 余额查询成功但 stats.balance 缺失")
                            return None
                        bal = float(raw_balance)
                        logging.info(f"📊 [Netts API] 成功获取真实余额: {bal} TRX")
                        return bal
                    error_msg = data.get("message", "未知业务错误") if isinstance(data, dict) else "响应格式错误"
                    logging.error(f"❌ [Netts API] 余额查询被拒: {error_msg}")
                    return None
                if resp.status == 401:
                    logging.error("❌ [Netts API] 余额查询 HTTP 401：API Key 无效或服务器 IP 未加入白名单！")
                    return None
                if resp.status == 429:
                    logging.warning("⚠️ [Netts API] 余额查询 HTTP 429：触发官方频率限制 (Rate Limit)！")
                    return None
                logging.error(f"❌ [Netts API] 获取余额失败，HTTP 状态码: {resp.status}")
                return None

    except asyncio.TimeoutError:
        logging.error("❌ [Netts API] 余额探测网络请求超时 (TimeoutError)")
        return None
    except aiohttp.ClientError as ce:
        logging.error(f"❌ [Netts API] 余额探测发生网络连接异常: {ce}")
        return None
    except Exception as e:
        logging.error(f"❌ [Netts API] 余额探测发生未捕获异常: {e}")
        return None
