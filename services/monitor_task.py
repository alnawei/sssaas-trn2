# services/monitor_task.py

import asyncio
import logging
from decimal import Decimal
from sqlalchemy import select

from config import MONITOR_INTERVAL_SECONDS
from models import SystemConfig, Tenant
from utils.validators import format_amount


async def run_financial_monitor(session_maker, bot, netts_service=None, interval_seconds: int | None = None):
    """生产级智能财务巡航监控 (配置周期对齐 + 防误报 + 防轰炸，修复 F-26)"""
    interval = max(30, int(interval_seconds if interval_seconds is not None else MONITOR_INTERVAL_SECONDS))
    logging.info("📡 [Financial Monitor] 智能财务防轰炸监控雷达已启动，轮询周期: %s 秒...", interval)

    netts_already_alerted = False
    netts_api_error_alerted = False
    tenant_alert_states: dict[int, bool] = {}

    while True:
        try:
            async with session_maker() as session:
                config_stmt = select(SystemConfig).where(SystemConfig.id == 1)
                config = (await session.execute(config_stmt)).scalar_one_or_none()

                if not config:
                    await asyncio.sleep(min(60, interval))
                    continue

                super_admin_id = getattr(config, "super_admin_tg_id", None)
                netts_threshold = Decimal(str(getattr(config, "netts_alert_threshold", 50.0) or 50.0))
                tenant_threshold = Decimal(str(getattr(config, "tenant_alert_threshold", 15.0) or 15.0))

                # 🚨 任务一：超管 Netts 真实余额智能预警
                if super_admin_id and str(super_admin_id).strip() not in ("", "None"):
                    try:
                        admin_chat_id = int(str(super_admin_id).strip())

                        if netts_service:
                            netts_balance = await netts_service.get_balance()

                            # 仅在返回有效数值时判断余额不足；返回 None 视为查询失败（修复 F-26）
                            if netts_balance is None:
                                raise ValueError("Netts 余额查询失败（返回 None）")

                            current_netts_bal = Decimal(str(netts_balance))
                            if not current_netts_bal.is_finite():
                                raise ValueError("Netts 余额返回非有限值")

                            if netts_api_error_alerted:
                                netts_api_error_alerted = False
                                try:
                                    await bot.send_message(
                                        chat_id=admin_chat_id,
                                        text="🟢 <b>【网络恢复通知】</b> Netts 接口已恢复通讯，雷达重新挂载！",
                                        parse_mode="HTML",
                                    )
                                except Exception:
                                    pass

                            if current_netts_bal < netts_threshold:
                                if not netts_already_alerted:
                                    alert_msg = (
                                        "🔴 <b>【最高级别财务预警】</b>\n\n"
                                        "⚠️ <b>您的 Netts 上游能量池余额已跌破预警线！</b>\n"
                                        f"💳 当前真实余额：<code>{format_amount(current_netts_bal)}</code> TRX\n"
                                        f"🛑 当前配置阈值：<code>{format_amount(netts_threshold)}</code> TRX\n\n"
                                        "<i>系统已开启静默，在充值恢复前不会再次打扰。</i>"
                                    )
                                    try:
                                        await bot.send_message(chat_id=admin_chat_id, text=alert_msg, parse_mode="HTML")
                                        netts_already_alerted = True
                                        logging.warning("🚨 [Monitor] Netts 余额不足，预警通知已送达超管！")
                                    except Exception as e:
                                        logging.error("❌ [Monitor] 发送预警失败: %s", e)
                            else:
                                if netts_already_alerted:
                                    netts_already_alerted = False
                                    try:
                                        await bot.send_message(
                                            chat_id=admin_chat_id,
                                            text="✅ <b>【资金恢复正常】</b> Netts 能量池余额已充足，预警雷达重新挂载！",
                                            parse_mode="HTML",
                                        )
                                        logging.info("✅ [Monitor] 余额已恢复，解除静默气囊。")
                                    except Exception:
                                        pass

                    except Exception as netts_err:
                        if not netts_api_error_alerted:
                            logging.error("⚠️ [Monitor] Netts 余额查询异常（不误报为 0 TRX）: %s", netts_err)
                            netts_api_error_alerted = True

                # 🔔 任务二：特价租户余额防打扰催收（跳过已封禁租户）
                active_tenants_stmt = select(Tenant).where(
                    Tenant.is_active == True,
                    Tenant.is_banned == False,
                    Tenant.has_special_energy_right == True,
                )
                active_tenants = (await session.execute(active_tenants_stmt)).scalars().all()

                for tenant in active_tenants:
                    tenant_id = tenant.id
                    tenant_tg_id = tenant.owner_tg_id
                    current_balance = tenant.deposit_balance

                    if current_balance is not None and Decimal(str(current_balance)) < tenant_threshold:
                        if not tenant_alert_states.get(tenant_id, False):
                            try:
                                tenant_chat_id = int(str(tenant_tg_id).strip())
                                reminder_msg = (
                                    "🔔 <b>【商铺本金不足提醒】</b>\n\n"
                                    "🤖 您的全自动能量机器人进货本金已跌破预警线！\n"
                                    f"💳 当前可用本金：<code>{format_amount(current_balance)}</code> TRX\n"
                                    f"🛑 最低预警线：<code>{format_amount(tenant_threshold)}</code> TRX\n\n"
                                    "<i>为保证自动发货，请及时充值。恢复前不再重复提醒。</i>"
                                )
                                await bot.send_message(chat_id=tenant_chat_id, text=reminder_msg, parse_mode="HTML")
                                tenant_alert_states[tenant_id] = True
                                await asyncio.sleep(0.5)
                            except Exception:
                                pass
                    else:
                        if tenant_alert_states.get(tenant_id, False):
                            tenant_alert_states[tenant_id] = False

        except asyncio.CancelledError:
            raise
        except Exception as e:
            logging.error("❌ [Financial Monitor] 巡航期间发生未捕获异常: %s", e, exc_info=True)

        await asyncio.sleep(interval)
