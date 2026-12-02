"""SQLite 持久层与事务性业务操作。

并发模型：
- 每个请求/工作线程使用独立连接，WAL 模式 + busy_timeout；
- 所有「读状态 → 求解 → 写结果」的关键区都以 `BEGIN IMMEDIATE`
  打开写事务，SQLite 写锁在此刻串行化，因此并发领单不会出现
  两个请求基于同一快照各自发单的问题；
- orders.machine_no 上有 UNIQUE 约束作为最后防线，重复领单返回原单。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from . import config, demo, linkage, linkage_demo
from .errors import CorrectionRejected, DomainError
from .solver import Projector, Seam, nearest_choice, conflict_report, solve_assignment

log = logging.getLogger("dome.storage")

SCHEMA = """
CREATE TABLE IF NOT EXISTS projectors (
    machine_no INTEGER PRIMARY KEY,
    lo         INTEGER NOT NULL,
    hi         INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS seams (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ordinal     INTEGER NOT NULL UNIQUE,
    a           INTEGER NOT NULL,
    b           INTEGER NOT NULL,
    dmin        INTEGER NOT NULL,
    dmax        INTEGER NOT NULL,
    version     INTEGER NOT NULL DEFAULT 1,
    status      TEXT NOT NULL DEFAULT 'active',
    correction_id INTEGER,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no        TEXT NOT NULL UNIQUE,
    machine_no      INTEGER NOT NULL UNIQUE,
    current_level   INTEGER NOT NULL,
    dispatch_gear   INTEGER NOT NULL,
    distance        INTEGER NOT NULL,
    feasible_lo     INTEGER NOT NULL,
    feasible_hi     INTEGER NOT NULL,
    status          TEXT NOT NULL DEFAULT 'dispatched',
    created_at      TEXT NOT NULL,
    dispatched_at   TEXT NOT NULL,
    completed_at    TEXT
);

CREATE TABLE IF NOT EXISTS corrections (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    correction_no   TEXT NOT NULL UNIQUE,
    target_seam_id INTEGER NOT NULL,
    new_a           INTEGER NOT NULL,
    new_b           INTEGER NOT NULL,
    new_dmin        INTEGER NOT NULL,
    new_dmax        INTEGER NOT NULL,
    reason          TEXT,
    status          TEXT NOT NULL,  -- rejected | accepted | applying | applied | failed
    before_json     TEXT NOT NULL,
    after_json      TEXT NOT NULL,
    reject_reason   TEXT,
    conflict_json   TEXT,
    snapshot_json   TEXT,
    created_at      TEXT NOT NULL,
    decided_at      TEXT,
    applied_at      TEXT
);

CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_type    TEXT NOT NULL,
    ref_id      INTEGER NOT NULL,
    status      TEXT NOT NULL,  -- pending | running | done | error
    payload     TEXT,
    result      TEXT,
    error       TEXT,
    created_at  TEXT NOT NULL,
    started_at  TEXT,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 全场实测档位（临时调暗后的现场读数），按机号 upsert
CREATE TABLE IF NOT EXISTS measurements (
    machine_no INTEGER PRIMARY KEY,
    level      INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);

-- 站点配置版本号：机位/接缝新增、更正生效、全场重置都会 +1；
-- 联动核查号记录发起时的版本，版本前进即旧号失效。
CREATE TABLE IF NOT EXISTS site_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS site_revision_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    revision    INTEGER NOT NULL,
    reason      TEXT NOT NULL,
    detail_json TEXT,
    created_at  TEXT NOT NULL
);

-- 联动核查单（按号查验的凭据；重置不删除历史核查单，只推进版本使旧号失效）
CREATE TABLE IF NOT EXISTS linkage_checks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    check_no        TEXT NOT NULL UNIQUE,
    config_revision INTEGER NOT NULL,
    note            TEXT,
    snapshot_json   TEXT NOT NULL,
    result_json     TEXT NOT NULL,
    created_at      TEXT NOT NULL
);
"""


def now_ts() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def connect() -> sqlite3.Connection:
    Path(config.DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(config.DB_PATH, timeout=config.BUSY_TIMEOUT_MS / 1000.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout={config.BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    conn = connect()
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(SCHEMA)
    finally:
        conn.close()
    log.info("database initialized at %s", config.DB_PATH)


# ---------------------------------------------------------------- 读取辅助

def load_projectors(conn: sqlite3.Connection) -> dict[int, Projector]:
    rows = conn.execute("SELECT machine_no, lo, hi FROM projectors ORDER BY machine_no").fetchall()
    return {r["machine_no"]: Projector(r["machine_no"], r["lo"], r["hi"]) for r in rows}


def load_active_seams(conn: sqlite3.Connection) -> list[Seam]:
    rows = conn.execute(
        "SELECT id, ordinal, a, b, dmin, dmax, version FROM seams "
        "WHERE status='active' ORDER BY ordinal, id"
    ).fetchall()
    return [
        Seam(
            id=r["id"],
            ordinal=r["ordinal"],
            a=r["a"],
            b=r["b"],
            dmin=r["dmin"],
            dmax=r["dmax"],
            version=r["version"],
        )
        for r in rows
    ]


def load_fixed_gears(conn: sqlite3.Connection) -> dict[int, int]:
    rows = conn.execute("SELECT machine_no, dispatch_gear FROM orders").fetchall()
    return {r["machine_no"]: int(r["dispatch_gear"]) for r in rows}


def projector_out(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "machine_no": r["machine_no"],
        "lo": r["lo"],
        "hi": r["hi"],
        "created_at": r["created_at"],
    }


def seam_out(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": r["id"],
        "ordinal": r["ordinal"],
        "a": r["a"],
        "b": r["b"],
        "dmin": r["dmin"],
        "dmax": r["dmax"],
        "version": r["version"],
        "status": r["status"],
        "correction_id": r["correction_id"],
        "created_at": r["created_at"],
        "updated_at": r["updated_at"],
    }


def order_out(r: sqlite3.Row, already_issued: bool = False) -> dict[str, Any]:
    return {
        "id": r["id"],
        "order_no": r["order_no"],
        "machine_no": r["machine_no"],
        "current_level": r["current_level"],
        "dispatch_gear": r["dispatch_gear"],
        "distance": r["distance"],
        "feasible_lo": r["feasible_lo"],
        "feasible_hi": r["feasible_hi"],
        "status": r["status"],
        "already_issued": already_issued,
        "created_at": r["created_at"],
        "dispatched_at": r["dispatched_at"],
        "completed_at": r["completed_at"],
    }


def correction_out(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": r["id"],
        "correction_no": r["correction_no"],
        "target_seam_id": r["target_seam_id"],
        "new_a": r["new_a"],
        "new_b": r["new_b"],
        "new_dmin": r["new_dmin"],
        "new_dmax": r["new_dmax"],
        "reason": r["reason"],
        "status": r["status"],
        "before": json.loads(r["before_json"]),
        "after": json.loads(r["after_json"]),
        "reject_reason": r["reject_reason"],
        "conflict": json.loads(r["conflict_json"]) if r["conflict_json"] else None,
        "snapshot": json.loads(r["snapshot_json"]) if r["snapshot_json"] else None,
        "created_at": r["created_at"],
        "decided_at": r["decided_at"],
        "applied_at": r["applied_at"],
    }


def job_out(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": r["id"],
        "job_type": r["job_type"],
        "ref_id": r["ref_id"],
        "status": r["status"],
        "payload": json.loads(r["payload"]) if r["payload"] else None,
        "result": json.loads(r["result"]) if r["result"] else None,
        "error": r["error"],
        "created_at": r["created_at"],
        "started_at": r["started_at"],
        "finished_at": r["finished_at"],
    }


def _next_seq(conn: sqlite3.Connection, key: str) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    seq = int(row["value"]) + 1 if row else 1
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(seq)),
    )
    return seq


# ---------------------------------------------------------------- 站点配置版本

def current_revision(conn: sqlite3.Connection) -> int:
    """当前现场配置版本号（无记录视为 0）。"""
    row = conn.execute("SELECT value FROM site_state WHERE key='site_revision'").fetchone()
    return int(row["value"]) if row is not None else 0


def bump_site_revision(conn: sqlite3.Connection, reason: str, detail: Optional[dict[str, Any]] = None) -> int:
    """在当前写事务内把配置版本 +1 并留痕。

    触发点严格限定为：新增机位、新增接缝、接缝更正生效、全场重置。
    退回（rejected）的更正不改动接缝，因此不调用本函数，不影响已发核查号。
    实测档位录入属于读数而非约束配置，也不推进版本。
    """
    rev = current_revision(conn) + 1
    ts = now_ts()
    conn.execute(
        "INSERT INTO site_state(key, value) VALUES('site_revision', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(rev),),
    )
    conn.execute(
        "INSERT INTO site_revision_log(revision, reason, detail_json, created_at) VALUES(?, ?, ?, ?)",
        (rev, reason, json.dumps(detail, ensure_ascii=False) if detail is not None else None, ts),
    )
    return rev


def latest_revision_event(conn: sqlite3.Connection) -> Optional[dict[str, Any]]:
    row = conn.execute(
        "SELECT revision, reason, detail_json, created_at FROM site_revision_log "
        "ORDER BY revision DESC, id DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    return {
        "revision": row["revision"],
        "reason": row["reason"],
        "detail": json.loads(row["detail_json"]) if row["detail_json"] else None,
        "created_at": row["created_at"],
    }


# ---------------------------------------------------------------- 实测档位

def upsert_measurements(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """批量录入/更新全场实测档位（按机号 upsert）。不推进配置版本。"""
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        ts = now_ts()
        for it in items:
            no = int(it["machine_no"])
            level = int(it["level"])
            conn.execute(
                "INSERT INTO measurements(machine_no, level, updated_at) VALUES(?, ?, ?) "
                "ON CONFLICT(machine_no) DO UPDATE SET level=excluded.level, updated_at=excluded.updated_at",
                (no, level, ts),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return list_measurements()


def load_measurements(conn: sqlite3.Connection) -> dict[int, int]:
    rows = conn.execute("SELECT machine_no, level FROM measurements").fetchall()
    return {int(r["machine_no"]): int(r["level"]) for r in rows}


def list_measurements() -> list[dict[str, Any]]:
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT machine_no, level, updated_at FROM measurements ORDER BY machine_no"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def measurement_out(r: sqlite3.Row) -> dict[str, Any]:
    return {"machine_no": r["machine_no"], "level": r["level"], "updated_at": r["updated_at"]}


# ---------------------------------------------------------------- 录入

def add_projectors(items: list[dict[str, int]]) -> list[dict[str, Any]]:
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = {r["machine_no"] for r in conn.execute("SELECT machine_no FROM projectors").fetchall()}
        total = len(existing)
        seen_batch: set[int] = set()
        ts = now_ts()
        for it in items:
            no = int(it["machine_no"])
            lo, hi = int(it["lo"]), int(it["hi"])
            if lo > hi:
                raise DomainError(422, "INVALID_RANGE", f"机号{no} 档位范围非法：lo={lo} > hi={hi}")
            if no in existing or no in seen_batch:
                raise DomainError(409, "PROJECTOR_DUPLICATE", f"机号 {no} 已存在，不能重复录入")
            seen_batch.add(no)
            total += 1
            if total > config.MAX_PROJECTORS:
                raise DomainError(
                    409,
                    "PROJECTOR_LIMIT",
                    f"投影机最多录入 {config.MAX_PROJECTORS} 台，当前将达到 {total} 台",
                )
            conn.execute(
                "INSERT INTO projectors(machine_no, lo, hi, created_at) VALUES(?,?,?,?)",
                (no, lo, hi, ts),
            )
        bump_site_revision(conn, "projector_added", {"machine_nos": [int(it["machine_no"]) for it in items]})
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return list_projectors()


def add_seams(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        pnos = {r["machine_no"] for r in conn.execute("SELECT machine_no FROM projectors").fetchall()}
        if not pnos:
            raise DomainError(409, "NO_PROJECTORS", "尚未录入任何投影机，请先录入投影机档位范围")
        max_ord = conn.execute("SELECT COALESCE(MAX(ordinal),0) AS m FROM seams").fetchone()["m"]
        ts = now_ts()
        created: list[int] = []
        for it in items:
            a, b = int(it["a"]), int(it["b"])
            dmin, dmax = int(it["dmin"]), int(it["dmax"])
            if dmin > dmax:
                raise DomainError(422, "INVALID_INTERVAL", f"接缝 {a}→{b} 差值区间非法：dmin={dmin} > dmax={dmax}")
            if a == b:
                raise DomainError(422, "INVALID_SEAM", f"接缝两端必须是两台不同机号，收到 {a}→{b}")
            if a not in pnos or b not in pnos:
                raise DomainError(
                    422,
                    "UNKNOWN_MACHINE",
                    f"接缝引用了未录入的机号：{a if a not in pnos else b}",
                )
            max_ord += 1
            cur = conn.execute(
                "INSERT INTO seams(ordinal, a, b, dmin, dmax, version, status, created_at, updated_at) "
                "VALUES(?,?,?,?,?,1,'active',?,?)",
                (max_ord, a, b, dmin, dmax, ts, ts),
            )
            created.append(int(cur.lastrowid))
        bump_site_revision(conn, "seam_added", {"seam_ids": created, "count": len(created)})
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return [get_seam(sid) for sid in created]


# ---------------------------------------------------------------- 查询

def list_projectors() -> list[dict[str, Any]]:
    conn = connect()
    try:
        rows = conn.execute("SELECT * FROM projectors ORDER BY machine_no").fetchall()
        return [projector_out(r) for r in rows]
    finally:
        conn.close()


def list_seams(active_only: bool = True) -> list[dict[str, Any]]:
    conn = connect()
    try:
        sql = "SELECT * FROM seams"
        if active_only:
            sql += " WHERE status='active'"
        sql += " ORDER BY ordinal, id"
        return [seam_out(r) for r in conn.execute(sql).fetchall()]
    finally:
        conn.close()


def get_seam(seam_id: int) -> dict[str, Any]:
    conn = connect()
    try:
        r = conn.execute("SELECT * FROM seams WHERE id=?", (seam_id,)).fetchone()
        if r is None:
            raise DomainError(404, "SEAM_NOT_FOUND", f"接缝 #{seam_id} 不存在")
        return seam_out(r)
    finally:
        conn.close()


def list_orders() -> list[dict[str, Any]]:
    conn = connect()
    try:
        rows = conn.execute("SELECT * FROM orders ORDER BY id").fetchall()
        return [order_out(r) for r in rows]
    finally:
        conn.close()


def get_order(order_id: int) -> dict[str, Any]:
    conn = connect()
    try:
        r = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        if r is None:
            raise DomainError(404, "ORDER_NOT_FOUND", f"工单 #{order_id} 不存在")
        return order_out(r)
    finally:
        conn.close()


def get_order_by_machine(machine_no: int) -> dict[str, Any]:
    conn = connect()
    try:
        r = conn.execute("SELECT * FROM orders WHERE machine_no=?", (machine_no,)).fetchone()
        if r is None:
            raise DomainError(404, "ORDER_NOT_FOUND", f"机号 {machine_no} 尚未领单")
        return order_out(r)
    finally:
        conn.close()


def list_corrections() -> list[dict[str, Any]]:
    conn = connect()
    try:
        rows = conn.execute("SELECT * FROM corrections ORDER BY id DESC").fetchall()
        return [correction_out(r) for r in rows]
    finally:
        conn.close()


def get_correction(correction_id: int) -> dict[str, Any]:
    conn = connect()
    try:
        r = conn.execute("SELECT * FROM corrections WHERE id=?", (correction_id,)).fetchone()
        if r is None:
            raise DomainError(404, "CORRECTION_NOT_FOUND", f"更正单 #{correction_id} 不存在")
        return correction_out(r)
    finally:
        conn.close()


def list_jobs() -> list[dict[str, Any]]:
    conn = connect()
    try:
        rows = conn.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 100").fetchall()
        return [job_out(r) for r in rows]
    finally:
        conn.close()


def state_snapshot() -> dict[str, Any]:
    conn = connect()
    try:
        return {
            "projectors": [projector_out(r) for r in conn.execute("SELECT * FROM projectors ORDER BY machine_no").fetchall()],
            "seams": [seam_out(r) for r in conn.execute("SELECT * FROM seams WHERE status='active' ORDER BY ordinal, id").fetchall()],
            "orders": [order_out(r) for r in conn.execute("SELECT * FROM orders ORDER BY id").fetchall()],
            "measurements": [measurement_out(r) for r in conn.execute("SELECT * FROM measurements ORDER BY machine_no").fetchall()],
            "corrections": [correction_out(r) for r in conn.execute("SELECT * FROM corrections ORDER BY id DESC").fetchall()[:50]],
            "jobs": [job_out(r) for r in conn.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 50").fetchall()],
            "site_revision": current_revision(conn),
        }
    finally:
        conn.close()


# ---------------------------------------------------------------- 领单 / 完工

def dispatch_order(machine_no: int, current_level: int) -> dict[str, Any]:
    """领单（按机号幂等）。

    关键区在一个 IMMEDIATE 写事务内完成：读取最新档位/接缝/已发档位 →
    求解最近可行档 → 插入工单。并发同机号请求由 UNIQUE 约束与
    「先查原单」保证重领返回原单。
    """
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")

        p_row = conn.execute("SELECT * FROM projectors WHERE machine_no=?", (machine_no,)).fetchone()
        if p_row is None:
            raise DomainError(404, "PROJECTOR_NOT_FOUND", f"机号 {machine_no} 未录入，不能领单")

        existing = conn.execute("SELECT * FROM orders WHERE machine_no=?", (machine_no,)).fetchone()
        if existing is not None:
            # 已发档位固定：重领一律给原单，不重新求解、不改档位。
            conn.commit()
            return order_out(existing, already_issued=True)

        projectors = load_projectors(conn)
        seams = load_active_seams(conn)
        fixed = load_fixed_gears(conn)

        if not seams:
            raise DomainError(409, "NO_SEAMS", "尚未录入任何接缝，无法判定全场共同解，暂不发单")

        choice = nearest_choice(machine_no, int(current_level), projectors, seams, fixed)
        if choice is None:
            report = conflict_report(projectors, seams, fixed) or {}
            conn.rollback()
            raise DomainError(
                409,
                "NO_COMMON_SOLUTION",
                f"机号{machine_no} 领单失败：按发单时的接缝与已发档位，全场不存在共同整数解，暂不发单。",
                details={"machine_no": machine_no, "current_level": current_level, "conflict": report},
            )

        seq = _next_seq(conn, "order_seq")
        order_no = f"WO-{seq:04d}"
        ts = now_ts()
        cur = conn.execute(
            "INSERT INTO orders(order_no, machine_no, current_level, dispatch_gear, distance, "
            "feasible_lo, feasible_hi, status, created_at, dispatched_at) "
            "VALUES(?,?,?,?,?,?,?,'dispatched',?,?)",
            (
                order_no,
                machine_no,
                int(current_level),
                choice.gear,
                choice.distance,
                choice.lo,
                choice.hi,
                ts,
                ts,
            ),
        )
        order_id = int(cur.lastrowid)
        row = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        conn.commit()
        log.info(
            "dispatch %s machine=%s current=%s gear=%s interval=[%s,%s] dist=%s",
            order_no, machine_no, current_level, choice.gear, choice.lo, choice.hi, choice.distance,
        )
        return order_out(row, already_issued=False)
    except DomainError:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise
    except sqlite3.IntegrityError:
        # 并发下唯一约束兜底：另一请求已为本机号发单 → 返回原单。
        conn.rollback()
        row = get_order_by_machine(machine_no)
        row["already_issued"] = True
        return row
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def complete_order(order_id: Optional[int] = None, machine_no: Optional[int] = None) -> dict[str, Any]:
    if order_id is None and machine_no is None:
        raise DomainError(422, "BAD_REQUEST", "必须提供 order_id 或 machine_no")
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if order_id is not None:
            row = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
            ident = f"工单 #{order_id}"
        else:
            row = conn.execute("SELECT * FROM orders WHERE machine_no=?", (machine_no,)).fetchone()
            ident = f"机号 {machine_no} 的工单"
        if row is None:
            raise DomainError(404, "ORDER_NOT_FOUND", f"{ident} 不存在，无法报完工")
        if row["status"] != "completed":
            ts = now_ts()
            conn.execute("UPDATE orders SET status='completed', completed_at=? WHERE id=?", (ts, row["id"]))
            row = conn.execute("SELECT * FROM orders WHERE id=?", (row["id"],)).fetchone()
        conn.commit()
        return order_out(row)
    except DomainError:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------- 更正提交（同步闸门 + 异步算完）

def submit_correction(
    target_seam_id: int,
    new_dmin: int,
    new_dmax: int,
    new_a: Optional[int] = None,
    new_b: Optional[int] = None,
    reason: Optional[str] = None,
) -> dict[str, Any]:
    """提交接缝更正。

    同步执行「退回闸门」：在写事务内取当时最新的已发档位，把目标接缝替换为
    更正后的区间/端点，做一次完整可行性判定。
      - 不可行 → 落一条 rejected 更正记录并抛 CorrectionRejected（HTTP 409），
        原接缝、原工单一律不动；
      - 可行   → 落 accepted 更正 + pending 作业，立即返回（HTTP 202），
        由后台 worker 异步应用并重算；领单/完工路径不等待该作业。
    """
    if new_dmin > new_dmax:
        raise DomainError(422, "INVALID_INTERVAL", f"更正区间非法：dmin={new_dmin} > dmax={new_dmax}")

    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        target = conn.execute("SELECT * FROM seams WHERE id=? AND status='active'", (target_seam_id,)).fetchone()
        if target is None:
            raise DomainError(404, "SEAM_NOT_FOUND", f"待更正接缝 #{target_seam_id} 不存在或已失效")

        na = int(new_a) if new_a is not None else int(target["a"])
        nb = int(new_b) if new_b is not None else int(target["b"])
        if na == nb:
            raise DomainError(422, "INVALID_SEAM", f"更正后接缝两端不能是同一机号：{na}→{nb}")
        pnos = {r["machine_no"] for r in conn.execute("SELECT machine_no FROM projectors").fetchall()}
        if na not in pnos or nb not in pnos:
            raise DomainError(422, "UNKNOWN_MACHINE", f"更正接缝引用了未录入的机号：{na if na not in pnos else nb}")

        before = {
            "id": target["id"],
            "ordinal": target["ordinal"],
            "a": target["a"],
            "b": target["b"],
            "dmin": target["dmin"],
            "dmax": target["dmax"],
            "version": target["version"],
        }
        after = {"a": na, "b": nb, "dmin": int(new_dmin), "dmax": int(new_dmax)}

        proposed: list[Seam] = []
        for r in conn.execute("SELECT * FROM seams WHERE status='active' ORDER BY ordinal, id").fetchall():
            if r["id"] == target_seam_id:
                proposed.append(
                    Seam(id=r["id"], ordinal=r["ordinal"], a=na, b=nb,
                         dmin=int(new_dmin), dmax=int(new_dmax), version=r["version"])
                )
            else:
                proposed.append(
                    Seam(id=r["id"], ordinal=r["ordinal"], a=r["a"], b=r["b"],
                         dmin=r["dmin"], dmax=r["dmax"], version=r["version"])
                )

        projectors = load_projectors(conn)
        fixed = load_fixed_gears(conn)
        conflict = conflict_report(projectors, proposed, fixed)

        seq = _next_seq(conn, "correction_seq")
        correction_no = f"CR-{seq:04d}"
        ts = now_ts()

        if conflict is not None:
            cur = conn.execute(
                "INSERT INTO corrections(correction_no, target_seam_id, new_a, new_b, new_dmin, new_dmax, "
                "reason, status, before_json, after_json, reject_reason, conflict_json, created_at, decided_at) "
                "VALUES(?,?,?,?,?,?,?,'rejected',?,?,?,?,?,?)",
                (
                    correction_no, target_seam_id, na, nb, int(new_dmin), int(new_dmax), reason,
                    json.dumps(before, ensure_ascii=False), json.dumps(after, ensure_ascii=False),
                    conflict["message"], json.dumps(conflict, ensure_ascii=False), ts, ts,
                ),
            )
            cid = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM corrections WHERE id=?", (cid,)).fetchone()
            conn.commit()
            corr = correction_out(row)
            log.info("correction %s rejected on seam %s: %s", correction_no, target_seam_id, conflict["message"])
            raise CorrectionRejected(corr, conflict)

        cur = conn.execute(
            "INSERT INTO corrections(correction_no, target_seam_id, new_a, new_b, new_dmin, new_dmax, "
            "reason, status, before_json, after_json, created_at, decided_at) "
            "VALUES(?,?,?,?,?,?,?,'accepted',?,?,?,?)",
            (
                correction_no, target_seam_id, na, nb, int(new_dmin), int(new_dmax), reason,
                json.dumps(before, ensure_ascii=False), json.dumps(after, ensure_ascii=False), ts, ts,
            ),
        )
        cid = int(cur.lastrowid)
        jcur = conn.execute(
            "INSERT INTO jobs(job_type, ref_id, status, payload, created_at) VALUES('correction_apply',?,'pending',?,?)",
            (cid, json.dumps({"correction_no": correction_no}, ensure_ascii=False), ts),
        )
        job_id = int(jcur.lastrowid)
        crow = conn.execute("SELECT * FROM corrections WHERE id=?", (cid,)).fetchone()
        jrow = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        conn.commit()
        log.info("correction %s accepted on seam %s -> job %s queued", correction_no, target_seam_id, job_id)
        return {"correction": correction_out(crow), "job": job_out(jrow)}
    except CorrectionRejected:
        # 拒绝记录已随事务提交；这里不能 rollback 掉它。
        raise
    except DomainError:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------- 后台 worker

def claim_pending_job() -> Optional[dict[str, Any]]:
    """认领一个待处理作业（短事务）。无作业返回 None。"""
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM jobs WHERE status='pending' ORDER BY id LIMIT 1"
        ).fetchone()
        if row is None:
            conn.commit()
            return None
        ts = now_ts()
        conn.execute("UPDATE jobs SET status='running', started_at=? WHERE id=?", (ts, row["id"]))
        conn.execute("UPDATE corrections SET status='applying' WHERE id=?", (row["ref_id"],))
        conn.commit()
        return job_out(conn.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone())
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def run_correction_job(job_id: int) -> None:
    """执行一次更正作业：重算（可含人为延时）→ 短事务内复核并应用。"""
    conn = connect()
    try:
        job_row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if job_row is None:
            return
        corr_row = conn.execute("SELECT * FROM corrections WHERE id=?", (job_row["ref_id"],)).fetchone()
        if corr_row is None:
            raise DomainError(404, "CORRECTION_NOT_FOUND", f"更正单 {job_row['ref_id']} 不存在")
        corr = correction_out(corr_row)
        target_id = corr["target_seam_id"]
        after = corr["after"]
    finally:
        conn.close()

    # —— 「更正算」阶段：不持有任何写锁，领单/完工可照常进行 ——
    read_conn = connect()
    try:
        projectors = load_projectors(read_conn)
        seams = load_active_seams(read_conn)
        fixed = load_fixed_gears(read_conn)
    finally:
        read_conn.close()

    if config.RECOMPUTE_DELAY_SECONDS > 0:
        log.info("job %s: simulated recompute delay %.2fs", job_id, config.RECOMPUTE_DELAY_SECONDS)
        import time
        time.sleep(config.RECOMPUTE_DELAY_SECONDS)

    proposed = [
        Seam(id=s.id, ordinal=s.ordinal,
             a=after["a"] if s.id == target_id else s.a,
             b=after["b"] if s.id == target_id else s.b,
             dmin=after["dmin"] if s.id == target_id else s.dmin,
             dmax=after["dmax"] if s.id == target_id else s.dmax,
             version=s.version)
        for s in seams
    ]
    conflict = conflict_report(projectors, proposed, fixed)
    assignment = solve_assignment(projectors, proposed, fixed) if conflict is None else None

    # —— 应用阶段：短写事务，按最新已发档位再复核一次 ——
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        target = conn.execute("SELECT * FROM seams WHERE id=? AND status='active'", (target_id,)).fetchone()
        if target is None:
            raise DomainError(404, "SEAM_NOT_FOUND", f"接缝 #{target_id} 已不存在")
        latest_fixed = load_fixed_gears(conn)
        latest_seams = load_active_seams(conn)
        latest_proposed = [
            Seam(id=s.id, ordinal=s.ordinal,
                 a=after["a"] if s.id == target_id else s.a,
                 b=after["b"] if s.id == target_id else s.b,
                 dmin=after["dmin"] if s.id == target_id else s.dmin,
                 dmax=after["dmax"] if s.id == target_id else s.dmax,
                 version=s.version)
            for s in latest_seams
        ]
        late_conflict = conflict_report(
            load_projectors(conn), latest_proposed, latest_fixed
        )
        ts = now_ts()
        if late_conflict is not None:
            conn.execute(
                "UPDATE corrections SET status='rejected', reject_reason=?, conflict_json=?, decided_at=? "
                "WHERE id=?",
                (late_conflict["message"], json.dumps(late_conflict, ensure_ascii=False), ts, corr["id"]),
            )
            conn.execute(
                "UPDATE jobs SET status='done', result=?, finished_at=? WHERE id=?",
                (json.dumps({"applied": False, "reason": "apply-time recheck failed", "conflict": late_conflict},
                            ensure_ascii=False), ts, job_id),
            )
            log.warning("job %s correction %s rejected at apply time", job_id, corr["id"])
        else:
            conn.execute(
                "UPDATE seams SET a=?, b=?, dmin=?, dmax=?, version=version+1, correction_id=?, updated_at=? "
                "WHERE id=?",
                (after["a"], after["b"], after["dmin"], after["dmax"], corr["id"], ts, target_id),
            )
            # 接缝更正真正生效（无论改后数值是否与原值相同，例如改回公差）都推进版本，
            # 使此前签发的联动核查号失效；被退回的更正走另一分支，不会到这里。
            bump_site_revision(
                conn,
                "seam_correction_applied",
                {
                    "correction_id": corr["id"],
                    "correction_no": corr["correction_no"],
                    "seam_id": target_id,
                    "after": after,
                },
            )
            snapshot = {"reference_assignment": assignment, "recomputed_at": ts}
            conn.execute(
                "UPDATE corrections SET status='applied', applied_at=?, decided_at=COALESCE(decided_at, ?), "
                "snapshot_json=? WHERE id=?",
                (ts, ts, json.dumps(snapshot, ensure_ascii=False), corr["id"]),
            )
            conn.execute(
                "UPDATE jobs SET status='done', result=?, finished_at=? WHERE id=?",
                (json.dumps({"applied": True, "reference_assignment": assignment}, ensure_ascii=False), ts, job_id),
            )
            log.info("job %s correction %s applied to seam %s", job_id, corr["id"], target_id)
        conn.commit()
    except Exception as exc:
        conn.rollback()
        err_conn = connect()
        try:
            err_conn.execute("BEGIN IMMEDIATE")
            err_conn.execute("UPDATE jobs SET status='error', error=?, finished_at=? WHERE id=?",
                             (repr(exc), now_ts(), job_id))
            err_conn.execute("UPDATE corrections SET status='failed' WHERE id=?", (corr["id"],))
            err_conn.commit()
        except Exception:
            err_conn.rollback()
        finally:
            err_conn.close()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------- 重置 / 种子

def reset_all() -> None:
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        # 业务数据与实测读数全部清空；meta 中的 WO/CR 序号随之归零（既有语义）。
        for table in ("corrections", "jobs", "orders", "seams", "projectors", "measurements", "meta"):
            conn.execute(f"DELETE FROM {table}")
        conn.execute("DELETE FROM sqlite_sequence")
        # 保留 linkage_checks 历史核查单与 site_state / 版本留痕：
        # 推进配置版本并记录 reset 事件，使所有旧核查号按「旧号失效」处理。
        bump_site_revision(conn, "venue_reset", {"reset": True})
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    log.info("all venue data reset (linkage check records retained, revision advanced)")


def seed_demo_if_empty() -> bool:
    """库为空时载入内置演示场景，返回是否执行了种子。"""
    conn = connect()
    try:
        count = conn.execute("SELECT COUNT(*) AS c FROM projectors").fetchone()["c"]
        if count > 0:
            return False
        conn.execute("BEGIN IMMEDIATE")
        ts = now_ts()
        for p in demo.DEMO_PROJECTORS:
            conn.execute(
                "INSERT INTO projectors(machine_no, lo, hi, created_at) VALUES(?,?,?,?)",
                (p["machine_no"], p["lo"], p["hi"], ts),
            )
        ordinal = 0
        for s in demo.DEMO_SEAMS:
            ordinal += 1
            conn.execute(
                "INSERT INTO seams(ordinal, a, b, dmin, dmax, version, status, created_at, updated_at) "
                "VALUES(?,?,?,?,?,1,'active',?,?)",
                (ordinal, s["a"], s["b"], s["dmin"], s["dmax"], ts, ts),
            )
        conn.commit()
        log.info("demo scenario seeded: %d projectors, %d seams", len(demo.DEMO_PROJECTORS), ordinal)
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def seed_linkage_scenario_if_empty() -> bool:
    """库为空时载入联动核查演示场景（12 机环形 + 全部完工工单 + 实测调暗）。

    供 Docker Compose /docs 开箱对比两种控台容量使用；与经典领单演示种子
    互斥（任一投影机已存在即跳过）。
    """
    conn = connect()
    try:
        count = conn.execute("SELECT COUNT(*) AS c FROM projectors").fetchone()["c"]
        if count > 0:
            return False
        conn.execute("BEGIN IMMEDIATE")
        ts = now_ts()
        for p in linkage_demo.LINKAGE_DEMO_PROJECTORS:
            conn.execute(
                "INSERT INTO projectors(machine_no, lo, hi, created_at) VALUES(?,?,?,?)",
                (p["machine_no"], p["lo"], p["hi"], ts),
            )
        ordinal = 0
        for s in linkage_demo.LINKAGE_DEMO_SEAMS:
            ordinal += 1
            conn.execute(
                "INSERT INTO seams(ordinal, a, b, dmin, dmax, version, status, created_at, updated_at) "
                "VALUES(?,?,?,?,?,1,'active',?,?)",
                (ordinal, s["a"], s["b"], s["dmin"], s["dmax"], ts, ts),
            )
        for no, gear in linkage_demo.LINKAGE_DEMO_TARGET_GEARS.items():
            order_no = f"WO-LC-{no:04d}"
            conn.execute(
                "INSERT INTO orders(order_no, machine_no, current_level, dispatch_gear, distance, "
                "feasible_lo, feasible_hi, status, created_at, dispatched_at, completed_at) "
                "VALUES(?,?,?,?,?,?,?,'completed',?,?,?)",
                (order_no, no, gear, gear, 0, 0, linkage_demo.LINKAGE_DEMO_LEVEL_RANGE[1], ts, ts, ts),
            )
        for no, level in linkage_demo.LINKAGE_DEMO_MEASURED_LEVELS.items():
            conn.execute(
                "INSERT INTO measurements(machine_no, level, updated_at) VALUES(?,?,?)",
                (no, level, ts),
            )
        conn.commit()
        log.info(
            "linkage demo seeded: %d projectors, %d ring seams, %d completed orders, %d readings "
            "(T=%s M=%s)",
            linkage_demo.LINKAGE_DEMO_MACHINE_COUNT,
            len(linkage_demo.LINKAGE_DEMO_SEAMS),
            len(linkage_demo.LINKAGE_DEMO_TARGET_GEARS),
            len(linkage_demo.LINKAGE_DEMO_MEASURED_LEVELS),
            linkage_demo.LINKAGE_DEMO_TARGET_GEAR,
            linkage_demo.LINKAGE_DEMO_MEASURED_LEVEL,
        )
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------- 联动核查

def _resolve_console_specs(
    console_ids: Optional[list[str]] = None,
    capacity_overrides: Optional[dict[str, int]] = None,
) -> list[dict[str, Any]]:
    """从 config.CONSOLES 取控台档案，按 id 过滤并应用临时容量覆盖。

    覆盖中出现的未知控台 id 会作为临时自定义控台追加，便于在 /docs 对比
    任意容量；未知的 console_ids 过滤目标则直接 422。
    """
    specs: list[dict[str, Any]] = [dict(c) for c in config.CONSOLES]
    if console_ids:
        wanted = [str(c) for c in console_ids]
        by_id = {str(c["console_id"]): c for c in specs}
        missing = [cid for cid in wanted if cid not in by_id]
        if missing:
            raise DomainError(
                422,
                "UNKNOWN_CONSOLE",
                f"未知控台 id：{missing}；可选控台：{[c['console_id'] for c in specs]}",
                details={"known": [c["console_id"] for c in specs]},
            )
        specs = [by_id[cid] for cid in dict.fromkeys(wanted)]
    if capacity_overrides:
        known = {str(c["console_id"]) for c in specs}
        for cid, cap in capacity_overrides.items():
            cap_i = int(cap)
            for c in specs:
                if str(c["console_id"]) == str(cid):
                    c["capacity"] = cap_i
                    break
            else:
                specs.append(
                    {
                        "console_id": str(cid),
                        "name": f"临时控台({cid})",
                        "role": "custom",
                        "capacity": cap_i,
                    }
                )
    return specs


def linkage_check_out(r: sqlite3.Row, *, number_valid: Optional[bool] = None,
                       current_revision: Optional[int] = None) -> dict[str, Any]:
    out = {
        "id": r["id"],
        "check_no": r["check_no"],
        "config_revision": r["config_revision"],
        "note": r["note"],
        "created_at": r["created_at"],
        "snapshot": json.loads(r["snapshot_json"]),
        "result": json.loads(r["result_json"]),
    }
    if number_valid is not None:
        out["number_valid"] = number_valid
    if current_revision is not None:
        out["current_revision"] = current_revision
    return out


def create_linkage_check(
    *,
    readings: Optional[list[dict[str, Any]]] = None,
    console_ids: Optional[list[str]] = None,
    capacity_overrides: Optional[dict[str, int]] = None,
    note: Optional[str] = None,
) -> dict[str, Any]:
    """在单个 IMMEDIATE 事务内读取同一份已提交现场配置、完成核查并落核查号。

    核查计算是纯函数、毫秒级；核查单持久化冻结输入快照与结果。创建核查号
    本身不推进配置版本（否则新号会立即自失效）。
    """
    specs = _resolve_console_specs(console_ids, capacity_overrides)
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")

        # 可选：随核查提交的实测读数，在同一事务内 upsert，保证「同一份配置」。
        if readings:
            ts = now_ts()
            for it in readings:
                no = int(it["machine_no"])
                level = int(it["level"])
                conn.execute(
                    "INSERT INTO measurements(machine_no, level, updated_at) VALUES(?, ?, ?) "
                    "ON CONFLICT(machine_no) DO UPDATE SET level=excluded.level, "
                    "updated_at=excluded.updated_at",
                    (no, level, ts),
                )

        pmap = load_projectors(conn)
        seams = load_active_seams(conn)
        order_rows = conn.execute("SELECT * FROM orders ORDER BY machine_no").fetchall()
        orders_by_machine = {int(r["machine_no"]): r for r in order_rows}
        measurements = load_measurements(conn)

        if not pmap:
            raise DomainError(
                409,
                "LINKAGE_PRECONDITION_FAILED",
                "尚未录入任何机位（投影机），无法进行联动核查；请先录入机位范围与接缝。",
                details={"missing_order_machines": [], "incomplete_order_machines": []},
            )

        missing_orders = sorted(no for no in pmap if no not in orders_by_machine)
        incomplete = sorted(
            no for no in pmap
            if no in orders_by_machine and orders_by_machine[no]["status"] != "completed"
        )
        if missing_orders or incomplete:
            raise DomainError(
                409,
                "LINKAGE_PRECONDITION_FAILED",
                "联动核查要求各机都有已完工工单；请先完成全部工单报完工后再核查。",
                details={
                    "missing_order_machines": missing_orders,
                    "incomplete_order_machines": incomplete,
                    "hint": "POST /api/orders/complete {\"machine_no\": 机号} 可报完工（幂等）",
                },
            )

        target_gears = {no: int(orders_by_machine[no]["dispatch_gear"]) for no in pmap}
        result = linkage.analyze_linkage(
            projectors=pmap,
            seams=seams,
            target_gears=target_gears,
            measured_levels=measurements,
            consoles=specs,
            restore_limit=config.LINKAGE_RESTORE_LIMIT,
        )

        if result["restore_count"] > config.LINKAGE_RESTORE_LIMIT:
            raise DomainError(
                409,
                "RESTORE_SET_LIMIT",
                f"需回档机位 {result['restore_count']} 台，超过联动核查上限 "
                f"{config.LINKAGE_RESTORE_LIMIT} 台（每台只切一次的同批模型最多覆盖该数量）。",
                details={
                    "restore_count": result["restore_count"],
                    "restore_limit": config.LINKAGE_RESTORE_LIMIT,
                    "restore_set": result["restore_set"],
                },
            )

        rev = current_revision(conn)
        seq_row = conn.execute("SELECT value FROM site_state WHERE key='linkage_check_seq'").fetchone()
        seq = int(seq_row["value"]) + 1 if seq_row is not None else 1
        conn.execute(
            "INSERT INTO site_state(key, value) VALUES('linkage_check_seq', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(seq),),
        )
        check_no = f"LC-{seq:04d}"
        ts = now_ts()

        snapshot = {
            "projectors": [
                {"machine_no": p.machine_no, "lo": p.lo, "hi": p.hi}
                for p in sorted(pmap.values(), key=lambda p: p.machine_no)
            ],
            "seams": [
                {
                    "id": s.id, "ordinal": s.ordinal, "a": s.a, "b": s.b,
                    "dmin": s.dmin, "dmax": s.dmax, "version": s.version,
                }
                for s in seams
            ],
            "orders": [
                {
                    "machine_no": r["machine_no"],
                    "order_no": r["order_no"],
                    "dispatch_gear": r["dispatch_gear"],
                    "status": r["status"],
                }
                for r in order_rows
            ],
            "measurements": measurements,
            "console_specs": specs,
            "restore_limit": config.LINKAGE_RESTORE_LIMIT,
        }

        cur = conn.execute(
            "INSERT INTO linkage_checks(check_no, config_revision, note, snapshot_json, result_json, created_at) "
            "VALUES(?,?,?,?,?,?)",
            (
                check_no,
                rev,
                note,
                json.dumps(snapshot, ensure_ascii=False),
                json.dumps(result, ensure_ascii=False),
                ts,
            ),
        )
        check_id = int(cur.lastrowid)
        row = conn.execute("SELECT * FROM linkage_checks WHERE id=?", (check_id,)).fetchone()
        conn.commit()
        log.info(
            "linkage check %s issued rev=%s restore=%s min_sync=%s backup_capable=%s",
            check_no, rev, result["restore_count"], result["minimum_sync_count"],
            result.get("decision", {}).get("backup_capable"),
        )
        return linkage_check_out(row, number_valid=True, current_revision=rev)
    except DomainError:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _find_check_row(conn: sqlite3.Connection, ref: str) -> Optional[sqlite3.Row]:
    row = conn.execute("SELECT * FROM linkage_checks WHERE check_no=?", (str(ref),)).fetchone()
    if row is not None:
        return row
    if str(ref).isdigit():
        n = int(ref)
        return conn.execute(
            "SELECT * FROM linkage_checks WHERE id=? OR check_no=?", (n, f"LC-{n:04d}")
        ).fetchone()
    return None


def get_linkage_check(ref: str) -> dict[str, Any]:
    """按核查号（LC-0001 / 数字 id / 序号）查验结果。

    若发起后现场配置版本已前进（新增机位/接缝、更正生效、全场重置），
    旧号立即失效：返回 409 LINKAGE_CHECK_STALE 并附最近变更原因。
    """
    conn = connect()
    try:
        row = _find_check_row(conn, ref)
        if row is None:
            raise DomainError(404, "LINKAGE_CHECK_NOT_FOUND", f"联动核查号 {ref} 不存在")
        rev = current_revision(conn)
        if int(row["config_revision"]) != rev:
            event = latest_revision_event(conn)
            result = json.loads(row["result_json"])
            raise DomainError(
                409,
                "LINKAGE_CHECK_STALE",
                f"核查号 {row['check_no']} 已失效：发起后现场配置发生变更"
                f"（版本 {row['config_revision']} → {rev}），请用当前配置重新发起联动核查。",
                details={
                    "check_no": row["check_no"],
                    "check_id": row["id"],
                    "created_revision": int(row["config_revision"]),
                    "current_revision": rev,
                    "latest_change": event,
                    "frozen_summary": {
                        "status": result.get("status"),
                        "restore_count": result.get("restore_count"),
                        "minimum_sync_count": result.get("minimum_sync_count"),
                        "backup_decision": result.get("decision", {}),
                    },
                    "hint": "旧号结果是发起时刻的冻结快照；本接口不返回旧计划，请重新 POST /api/linkage-checks",
                },
            )
        return linkage_check_out(row, number_valid=True, current_revision=rev)
    finally:
        conn.close()


def list_linkage_checks(limit: int = 50) -> dict[str, Any]:
    conn = connect()
    try:
        rev = current_revision(conn)
        rows = conn.execute(
            "SELECT * FROM linkage_checks ORDER BY id DESC LIMIT ?", (int(limit),)
        ).fetchall()
        items: list[dict[str, Any]] = []
        for r in rows:
            result = json.loads(r["result_json"])
            items.append(
                {
                    "id": r["id"],
                    "check_no": r["check_no"],
                    "created_at": r["created_at"],
                    "note": r["note"],
                    "config_revision": r["config_revision"],
                    "current_revision": rev,
                    "number_valid": int(r["config_revision"]) == rev,
                    "status": result.get("status"),
                    "restore_count": result.get("restore_count"),
                    "minimum_sync_count": result.get("minimum_sync_count"),
                    "backup_capable": result.get("decision", {}).get("backup_capable"),
                }
            )
        return {"count": len(items), "current_revision": rev, "checks": items}
    finally:
        conn.close()


def ping() -> bool:
    conn = connect()
    try:
        conn.execute("SELECT 1").fetchone()
        return True
    finally:
        conn.close()
