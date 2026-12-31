# db_cleanup.py
"""
独立运维防重放历史清理脚本（修复 F-35）：
不再维护重复的删除实现，统一委托复用 services.cleanup_task.purge_processed_tx_history。
"""

import asyncio
import logging

from models import AsyncSessionLocal, engine
from services.cleanup_task import PROCESSED_TX_RETENTION_DAYS, purge_processed_tx_history
from utils.crypto import install_sensitive_log_filter
from utils.time_utils import utc_now

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
install_sensitive_log_filter()


async def cleanup_historical_txs() -> int:
    """独立运维任务：委托统一服务分批抹除超出保留期的防重放哈希记录。"""
    logging.info("🧹 [运维清理] 正在执行统一防重放历史数据清理（保留期 %d 天）...", PROCESSED_TX_RETENTION_DAYS)
    deleted_count = 0
    try:
        async with AsyncSessionLocal() as session:
            deleted_count = await purge_processed_tx_history(session, now=utc_now())
        if deleted_count > 0:
            logging.info("✅ [运维清理] 瘦身成功！物理删除了 %d 条历史交易防重记录。", deleted_count)
        else:
            logging.info("✨ [运维清理] 数据库很干净，没有需要清理的超期防重记录。")
    except Exception as e:
        logging.error("❌ [运维清理] 数据库清理任务发生严重异常: %s", e, exc_info=True)
        raise
    finally:
        await engine.dispose()
        logging.info("💤 [运维清理] 数据库连接池已释放，进程安全退出。")
    return deleted_count


if __name__ == "__main__":
    asyncio.run(cleanup_historical_txs())
