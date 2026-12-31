from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models import SystemConfig, Tenant
from tron_utils import is_valid_tron_address


def normalize_optional_address(raw: Optional[str]) -> Optional[str]:
    if raw is None:
        return None
    cleaned = str(raw).strip()
    return cleaned if cleaned else None


async def validate_tenant_special_address(
    session: AsyncSession,
    address: str,
    *,
    current_tenant_id: int,
) -> tuple[bool, str, Optional[str]]:
    """
    校验租户专属特价收款地址合法性与全局唯一性（修复 F-08）：
    - 规范化前后空格；校验 TRON Base58Check 合法性
    - 禁止与母平台主收款地址 / 全局特价兜底地址冲突
    - 禁止与其他租户的 special_energy_address 冲突（使用 BINARY 精确区分 TRON Base58 大小写）
    """
    addr = normalize_optional_address(address)
    if not addr or not is_valid_tron_address(addr):
        return False, "❌ 地址格式不正确！必须是以大写 T 开头的 34 位有效波场地址。", None

    sys_config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
    if sys_config:
        master_addr = normalize_optional_address(sys_config.master_receive_address)
        global_spec_addr = normalize_optional_address(sys_config.global_special_address)
        if master_addr and addr == master_addr:
            return False, "❌ 禁止绑定平台主收款地址作为特价收款地址，请更换您自己的独立波场地址。", None
        if global_spec_addr and addr == global_spec_addr:
            return False, "❌ 禁止绑定平台全局特价兜底地址，请更换您自己的独立波场地址。", None

    conflict_tenant = await session.scalar(
        select(Tenant.id).where(
            Tenant.id != current_tenant_id,
            Tenant.special_energy_address.is_not(None),
            func.binary(Tenant.special_energy_address) == addr,
        )
    )
    if conflict_tenant is not None:
        return False, "❌ 该特价收款地址已被其他代理商绑定，请更换您专属的波场钱包地址。", None

    return True, "OK", addr


async def validate_platform_address_change(
    session: AsyncSession,
    address: str,
    *,
    role: str,
) -> tuple[bool, str, Optional[str]]:
    """
    反向校验超管修改 master_receive_address / global_special_address 时不得与现有地址冲突（修复 F-08）。
    role: 'master' 或 'global_special'
    """
    addr = normalize_optional_address(address)
    if not addr or not is_valid_tron_address(addr):
        return False, "❌ 地址格式不正确！必须是以大写 T 开头的 34 位有效波场地址。", None

    sys_config = await session.scalar(select(SystemConfig).where(SystemConfig.id == 1))
    if sys_config:
        if role == "master":
            other = normalize_optional_address(sys_config.global_special_address)
            if other and addr == other:
                return False, "❌ 主收款地址不能与全局特价兜底地址相同，否则会导致资金分流冲突！", None
        elif role == "global_special":
            other = normalize_optional_address(sys_config.master_receive_address)
            if other and addr == other:
                return False, "❌ 全局特价兜底地址不能与全站主收款地址相同，否则会导致充值与直转冲突！", None

    conflict_tid = await session.scalar(
        select(Tenant.id).where(
            Tenant.special_energy_address.is_not(None),
            func.binary(Tenant.special_energy_address) == addr,
        )
    )
    if conflict_tid is not None:
        return False, f"❌ 该地址已被租户 #{conflict_tid} 绑定为特价收款地址，无法设为平台地址，请更换其他地址。", None

    return True, "OK", addr
