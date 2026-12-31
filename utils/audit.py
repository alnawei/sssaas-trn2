"""Financial balance adjustment and manual resolution audit trail helpers (F-29 / M-05)."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from models import BalanceAuditLog
from utils.time_utils import utc_now


def record_balance_audit(
    session: AsyncSession,
    *,
    operator_type: str,
    operator_id: Optional[int],
    tenant_id: int,
    account_type: str,
    delta_amount: Decimal,
    balance_before: Decimal,
    balance_after: Decimal,
    reason: str,
    user_id: Optional[int] = None,
    ref_order_type: Optional[str] = None,
    ref_order_id: Optional[int] = None,
    idempotency_key: Optional[str] = None,
) -> BalanceAuditLog:
    """
    在当前数据库事务内写入不可篡改的账变审计流水（与资金更新同事务提交，确保账实一致）。
    """
    idem_key = (idempotency_key or f"{operator_type}:{account_type}:{tenant_id}:{uuid.uuid4().hex}")[:128]
    entry = BalanceAuditLog(
        idempotency_key=idem_key,
        operator_type=operator_type[:24],
        operator_id=operator_id,
        tenant_id=int(tenant_id),
        user_id=user_id,
        account_type=account_type[:32],
        delta_amount=Decimal(str(delta_amount)),
        balance_before=Decimal(str(balance_before)),
        balance_after=Decimal(str(balance_after)),
        ref_order_type=ref_order_type[:32] if ref_order_type else None,
        ref_order_id=ref_order_id,
        reason=(reason or "")[:255],
        created_at=utc_now(),
    )
    session.add(entry)
    return entry
