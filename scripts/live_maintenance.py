"""Atomic admission gate: a host maintenance pause must not consume live clocks."""
import secrets
import sqlite3
import time
from contextlib import contextmanager,closing
from pathlib import Path

KEY='arena_maintenance_gate'


class LiveGamesBusy(RuntimeError):
    pass


def enter(database):
    database=Path(database)
    if not database.exists():return None
    with closing(sqlite3.connect(database,timeout=15)) as db, db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='app_config'").fetchone():return None
        db.execute('BEGIN IMMEDIATE')
        has_arena=db.execute("SELECT 1 FROM sqlite_master WHERE name='arena_games'").fetchone()
        if has_arena and db.execute("SELECT 1 FROM arena_games WHERE status='active' LIMIT 1").fetchone():
            raise LiveGamesBusy('Live games are active; maintenance was deferred without stopping services / توجد مباريات حية؛ أُجّلت الصيانة')
        value=str(int(time.time()*1000)+7200000)+':'+secrets.token_hex(16)
        old=db.execute('SELECT value FROM app_config WHERE key=?',(KEY,)).fetchone()
        if old and int(old[0].split(':',1)[0])>int(time.time()*1000):
            raise LiveGamesBusy('Another live-game maintenance gate is active')
        db.execute('INSERT OR REPLACE INTO app_config VALUES(?,?)',(KEY,value))
        return value


def leave(database,token):
    if token is None:return
    with closing(sqlite3.connect(database,timeout=15)) as db, db:
        db.execute('DELETE FROM app_config WHERE key=? AND value=?',(KEY,token))


@contextmanager
def window(database):
    token=enter(database)
    try:yield
    finally:leave(database,token)
