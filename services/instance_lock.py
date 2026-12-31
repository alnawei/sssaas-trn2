import asyncio
import fcntl
import logging
import os
from contextlib import asynccontextmanager
from typing import Awaitable, Callable, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

APP_LEADER_LOCK = "sssaas_trn2:app_leader"
SCANNER_LEADER_LOCK = "sssaas_trn2:scanner_leader"
CLEANUP_LEADER_LOCK = "sssaas_trn2:cleanup_leader"


class LocalFileLock:
    """Optional same-host OS advisory lock using fcntl.flock."""

    def __init__(self, path: str):
        self.path = path
        self._fd: Optional[int] = None

    def acquire(self) -> bool:
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            self._fd = fd
            return True
        except BlockingIOError:
            os.close(fd)
            return False
        except Exception:
            os.close(fd)
            raise

    def release(self) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                os.close(self._fd)
            except Exception:
                pass
            self._fd = None


class MySQLNamedLock:
    """
    Dedicated-connection MySQL/MariaDB named lock with keepalive watchdog.

    Crucial invariants:
    1. The lock is acquired and released on ONE pinned physical connection
       obtained directly from `engine.connect()`, never returned to the pool
       until `release()` completes.
    2. A background watchdog periodically verifies `IS_USED_LOCK(:name) = :cid`
       on that same connection. If the connection drops or lock ownership is lost,
       `lost_event` is set and `on_lock_lost` is invoked immediately so the
       instance halts polling, schedulers, and background workers.
    """

    def __init__(
        self,
        engine: AsyncEngine,
        lock_name: str,
        *,
        heartbeat_interval: float = 15.0,
        on_lock_lost: Optional[Callable[[str], Awaitable[None] | None]] = None,
    ):
        self._engine = engine
        self.lock_name = lock_name
        self.heartbeat_interval = heartbeat_interval
        self._on_lock_lost = on_lock_lost
        self._conn: Optional[AsyncConnection] = None
        self._conn_id: Optional[int] = None
        self._watchdog_task: Optional[asyncio.Task] = None
        self._releasing = False
        self.lost_event = asyncio.Event()

    @property
    def is_held(self) -> bool:
        return self._conn is not None and not self.lost_event.is_set()

    async def acquire(self, timeout: int = 0) -> bool:
        if self._conn is not None:
            return not self.lost_event.is_set()

        self.lost_event.clear()
        self._releasing = False
        conn = await self._engine.connect()
        try:
            res = await conn.execute(
                text("SELECT GET_LOCK(:name, :timeout)"),
                {"name": self.lock_name, "timeout": int(timeout)},
            )
            acquired = res.scalar() == 1
            if not acquired:
                await conn.close()
                return False

            cid_res = await conn.execute(text("SELECT CONNECTION_ID()"))
            self._conn_id = int(cid_res.scalar())
            self._conn = conn
            if self.heartbeat_interval > 0:
                self._watchdog_task = asyncio.create_task(
                    self._watchdog_loop(),
                    name=f"lock-watchdog:{self.lock_name}",
                )
            logging.info("🔒 [InstanceLock] Acquired MySQL lock %s (conn_id=%s)", self.lock_name, self._conn_id)
            return True
        except Exception:
            await conn.close()
            raise

    async def verify_once(self) -> bool:
        if self._conn is None or self._conn_id is None:
            return False
        res = await self._conn.execute(
            text("SELECT IS_USED_LOCK(:name) = :cid"),
            {"name": self.lock_name, "cid": self._conn_id},
        )
        return res.scalar() == 1

    async def _trigger_loss(self, reason: str) -> None:
        if self._releasing or self.lost_event.is_set():
            return
        self.lost_event.set()
        logging.critical(
            "🚨 [InstanceLock] Lost MySQL lock %s (conn_id=%s): %s",
            self.lock_name,
            self._conn_id,
            reason,
        )
        if self._on_lock_lost is not None:
            try:
                outcome = self._on_lock_lost(reason)
                if asyncio.iscoroutine(outcome):
                    await outcome
            except Exception as cb_err:
                logging.error("❌ [InstanceLock] on_lock_lost callback failed: %s", cb_err)

    async def _watchdog_loop(self) -> None:
        try:
            while not self._releasing and self._conn is not None:
                await asyncio.sleep(self.heartbeat_interval)
                if self._releasing or self._conn is None:
                    break
                try:
                    ok = await self.verify_once()
                    if not ok:
                        await self._trigger_loss("IS_USED_LOCK ownership check returned false")
                        break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    await self._trigger_loss(f"heartbeat connection error: {exc}")
                    break
        except asyncio.CancelledError:
            pass

    async def release(self) -> None:
        self._releasing = True
        if self._watchdog_task is not None and not self._watchdog_task.done():
            self._watchdog_task.cancel()
            try:
                await self._watchdog_task
            except asyncio.CancelledError:
                pass
        self._watchdog_task = None

        conn = self._conn
        self._conn = None
        cid = self._conn_id
        self._conn_id = None

        if conn is not None:
            try:
                res = await conn.execute(
                    text("SELECT RELEASE_LOCK(:name)"),
                    {"name": self.lock_name},
                )
                released = res.scalar()
                logging.info(
                    "🔓 [InstanceLock] Released MySQL lock %s (conn_id=%s, result=%s)",
                    self.lock_name,
                    cid,
                    released,
                )
            except Exception as exc:
                logging.warning("⚠️ [InstanceLock] Release error for %s: %s", self.lock_name, exc)
            finally:
                try:
                    await conn.close()
                except Exception:
                    pass


@asynccontextmanager
async def pinned_mysql_lock(engine: AsyncEngine, lock_name: str, timeout: int = 3):
    """
    Context manager acquiring a MySQL named lock on a dedicated physical connection.
    Yields True if acquired, False otherwise. Always releases on the SAME connection
    in `finally`, completely isolated from any ORM AsyncSession commit/rollback.
    """
    lock = MySQLNamedLock(engine, lock_name, heartbeat_interval=0)
    acquired = await lock.acquire(timeout=timeout)
    try:
        yield acquired
    finally:
        if acquired:
            await lock.release()
