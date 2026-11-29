"""把 Session 的少量 MySQL 语法适配到 SQLite，便于在没有数据库时跑逻辑测试。"""
import re
import sqlite3
from pathlib import Path

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"


def _translate(sql):
    sql = sql.replace("%s", "?")
    # 测试用单连接串行，去掉行锁即可。
    return re.sub(r"\s+FOR UPDATE", "", sql)


class SqliteSession:
    def __init__(self, connection):
        self.connection = connection

    def one(self, sql, params=()):
        cur = self.connection.execute(_translate(sql), params)
        row = cur.fetchone()
        return dict(row) if row is not None else None

    def all(self, sql, params=()):
        cur = self.connection.execute(_translate(sql), params)
        return [dict(row) for row in cur.fetchall()]

    def execute(self, sql, params=()):
        cur = self.connection.execute(_translate(sql), params)
        return cur.rowcount


def connect():
    conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    for source in sorted(MIGRATIONS.glob("*.sql")):
        for statement in source.read_text(encoding="utf-8").split(";"):
            if statement.strip():
                conn.execute(statement)
    conn.execute("""CREATE TABLE IF NOT EXISTS users (
                      email VARCHAR(150) PRIMARY KEY,
                      password_hash VARCHAR(200) NOT NULL,
                      role VARCHAR(20) NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS audit_events (
                      request_id VARCHAR(40) PRIMARY KEY, actor VARCHAR(150) NOT NULL,
                      verb VARCHAR(20) NOT NULL, path VARCHAR(500) NOT NULL,
                      status_code INTEGER NOT NULL,
                      occurred_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    return SqliteSession(conn)
