"""SQLite persistence for the community-radio catch-up scheduler."""
from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager

DB_PATH = os.environ.get("RADIO_DB_PATH", "/data/radio.db")

# SQLite plus one application-level write lock: every state-changing request
# runs inside this lock so a re-scheduling pass always sees a stable snapshot
# even while claims/reports are arriving concurrently.
WRITE_LOCK = threading.RLock()


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


@contextmanager
def read_conn():
    conn = _connect()
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def write_conn():
    """Serialize all mutating transactions (claim, report, reschedule...)."""
    with WRITE_LOCK:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS pieces (
    piece_id   TEXT PRIMARY KEY,
    duration   INTEGER NOT NULL CHECK (duration > 0),
    content    TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE IF NOT EXISTS slots (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    start_sec  INTEGER NOT NULL,
    end_sec    INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    CHECK (end_sec > start_sec)
);

CREATE TABLE IF NOT EXISTS arrangements (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    code          TEXT NOT NULL UNIQUE,            -- 安排号 A0001...
    piece_id      TEXT NOT NULL REFERENCES pieces(piece_id),
    slot_id       INTEGER NOT NULL REFERENCES slots(id),
    kind          TEXT NOT NULL CHECK (kind IN ('initial','makeup')),
    status        TEXT NOT NULL DEFAULT 'pending'
                  CHECK (status IN ('pending','claimed','cancelled',
                                    'invalid','reported')),
    -- 领播时生成的播出号；首播回报凭它，补播回报凭安排号
    play_token    TEXT UNIQUE,
    -- 回报（同一安排只接受一次，改报/重报拒收，由唯一约束保证）
    report_kind   TEXT CHECK (report_kind IN ('first','makeup') OR report_kind IS NULL),
    actual_start  INTEGER,
    actual_end    INTEGER,
    is_full       INTEGER CHECK (is_full IN (0,1) OR is_full IS NULL),
    reported_at   TEXT,
    replaced_by   TEXT,                            -- 被哪轮补排失效
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE INDEX IF NOT EXISTS idx_arr_piece  ON arrangements(piece_id);
CREATE INDEX IF NOT EXISTS idx_arr_slot   ON arrangements(slot_id);
CREATE INDEX IF NOT EXISTS idx_arr_status ON arrangements(status);

-- 播出交接单：值班时段 [start_sec, end_sec)，签发即冻结当时的明细。
-- 同一时段可多次续签，后续单为补单并挂在原单（chain_root_no）下。
CREATE TABLE IF NOT EXISTS handover_sheets (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    sheet_no          TEXT NOT NULL UNIQUE,        -- H0001...
    start_sec         INTEGER NOT NULL,
    end_sec           INTEGER NOT NULL,
    issued_at         TEXT NOT NULL,
    operator          TEXT,
    is_supplement     INTEGER NOT NULL DEFAULT 0
                      CHECK (is_supplement IN (0,1)),
    parent_sheet_no   TEXT,                        -- 补单关联的原单号
    previous_sheet_no TEXT,                        -- 同段上一张单（续签链）
    chain_root_no     TEXT NOT NULL,               -- 同段续签链的原单号
    sequence          INTEGER NOT NULL DEFAULT 1,  -- 原单=1，补单递增
    CHECK (end_sec > start_sec)
);

CREATE INDEX IF NOT EXISTS idx_handover_period
    ON handover_sheets(start_sec, end_sec);
CREATE INDEX IF NOT EXISTS idx_handover_chain
    ON handover_sheets(chain_root_no, id);
-- 同一时段只能有一张原单，避免并发签发各建一张。
CREATE UNIQUE INDEX IF NOT EXISTS uq_handover_original_period
    ON handover_sheets(start_sec, end_sec) WHERE is_supplement = 0;
-- 同一续签链的序号唯一：并发续签只会有一张拿到该序号，其余重试后
-- 看到已提交的补单，避免同一次续签分裂成两张。
CREATE UNIQUE INDEX IF NOT EXISTS uq_handover_chain_sequence
    ON handover_sheets(chain_root_no, sequence);

CREATE TABLE IF NOT EXISTS handover_rows (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    sheet_no         TEXT NOT NULL REFERENCES handover_sheets(sheet_no),
    chain_root_no    TEXT NOT NULL,
    arrangement_id   INTEGER NOT NULL,
    arrangement_code TEXT NOT NULL,
    piece_id         TEXT NOT NULL,
    -- 已裁剪到本段的实播起止秒（左闭右开）
    actual_start     INTEGER NOT NULL,
    actual_end       INTEGER NOT NULL,
    report_kind      TEXT NOT NULL,
    is_full          INTEGER NOT NULL,
    reported_at      TEXT,
    -- 同一续签链内同一回报只收录一次（并发签发/重复续签的安全网）
    UNIQUE (chain_root_no, arrangement_id)
);

CREATE INDEX IF NOT EXISTS idx_handover_rows_sheet
    ON handover_rows(sheet_no, id);
"""


def init_db() -> None:
    # Make sure the parent directory exists (mounted volume in Docker).
    parent = os.path.dirname(os.path.abspath(DB_PATH))
    os.makedirs(parent, exist_ok=True)
    with read_conn() as conn:
        conn.executescript(SCHEMA)
