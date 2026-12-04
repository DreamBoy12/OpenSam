"""Runtime prerequisite for concurrent reception and engineering workers.

SQLite 3.51.2 fixes the 3.51.0/3.51.1 Unix locking deadlock; 3.51.3 also fixes
the WAL-reset corruption issue. P5 uses one conservative version floor rather
than assuming that a vendor has backported either fix.
"""
import sqlite3


MINIMUM_SQLITE_VERSION = (3, 51, 3)


def require_safe_sqlite():
    """Check the loaded SQLite library before starting concurrent workers."""
    if sqlite3.sqlite_version_info < MINIMUM_SQLITE_VERSION or sqlite3.threadsafety == 0:
        raise RuntimeError("接收服务需要 SQLite 3.51.3 或更新版本，并启用线程安全支持。请在连接设置中选择符合要求的 Python 环境。")
