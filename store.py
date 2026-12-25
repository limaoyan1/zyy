"""设备借还的本地持久化与业务规则（SQLite）。

规则要点：
- 资产编号认实物，型号可以重复，归位位置不参与判断设备是否在柜。
- 只有留下"借出签认时间"的登记才算借出，只有留下"点收签认时间"的才算归还。
- 设备在外（存在未点收的登记）时不能再借出；归还后旧记录保留，可再次借出。
"""

from __future__ import annotations

import csv
import sqlite3
from datetime import date, datetime
from pathlib import Path

TIME_FMT = "%Y-%m-%d %H:%M"
DATE_FMT = "%Y-%m-%d"

SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
    asset_no  TEXT PRIMARY KEY,
    name      TEXT NOT NULL,
    model     TEXT NOT NULL,
    location  TEXT,
    note      TEXT
);

CREATE TABLE IF NOT EXISTS loans (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    sheet_ref        TEXT,
    asset_no         TEXT NOT NULL REFERENCES devices(asset_no),
    borrower         TEXT NOT NULL,
    purpose          TEXT,
    lent_at          TEXT NOT NULL,
    lent_teacher     TEXT,
    due_date         TEXT,
    returned_at      TEXT,
    returned_teacher TEXT,
    source           TEXT NOT NULL DEFAULT 'app'
);

CREATE INDEX IF NOT EXISTS idx_loans_asset ON loans(asset_no);
CREATE INDEX IF NOT EXISTS idx_loans_open  ON loans(asset_no, returned_at);
"""


class RuleError(Exception):
    """业务规则不允许该操作，消息可直接展示给值班老师。"""


def parse_time(value: str) -> datetime:
    try:
        return datetime.strptime((value or "").strip(), TIME_FMT)
    except ValueError as exc:
        raise RuleError(f"时间格式应为 YYYY-MM-DD HH:MM，收到的是“{value}”。") from exc


def parse_date(value: str) -> date:
    try:
        return datetime.strptime((value or "").strip(), DATE_FMT).date()
    except ValueError as exc:
        raise RuleError(f"日期格式应为 YYYY-MM-DD，收到的是“{value}”。") from exc


def connect(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn


def _clean(row: dict, key: str) -> str | None:
    return (row.get(key) or "").strip() or None


def import_from_csv(conn: sqlite3.Connection, devices_csv: str | Path,
                    ledger_csv: str | Path) -> dict:
    """把两份 CSV 读成本地账。重复执行会重建成 CSV 描述的状态。"""
    with open(devices_csv, encoding="utf-8-sig", newline="") as fp:
        devices = list(csv.DictReader(fp))
    with open(ledger_csv, encoding="utf-8-sig", newline="") as fp:
        loans = list(csv.DictReader(fp))

    checked = []
    for row in loans:
        lent_at = _clean(row, "借出签认时间")
        if lent_at is None:
            raise RuleError(f"{row.get('登记页码行号')} 缺少借出签认时间，无法入账。")
        parse_time(lent_at)
        returned_at = _clean(row, "点收签认时间")
        returned_teacher = _clean(row, "点收老师")
        if returned_at is not None:
            parse_time(returned_at)
        if (returned_at is None) != (returned_teacher is None):
            raise RuleError(
                f"{row.get('登记页码行号')} 的“点收签认时间/点收老师”只填了一项，账目不一致。")
        due = _clean(row, "约定归还日")
        if due is not None:
            parse_date(due)
        checked.append((row, lent_at, due, returned_at, returned_teacher))

    with conn:
        conn.execute("DELETE FROM loans")
        conn.execute("DELETE FROM devices")
        for row in devices:
            conn.execute(
                "INSERT INTO devices(asset_no, name, model, location, note) VALUES (?,?,?,?,?)",
                (_clean(row, "资产编号"), _clean(row, "设备名称"), _clean(row, "型号或套件标识"),
                 _clean(row, "归位位置"), _clean(row, "资料性质")),
            )
        for row, lent_at, due, returned_at, returned_teacher in checked:
            conn.execute(
                "INSERT INTO loans(sheet_ref, asset_no, borrower, purpose, lent_at,"
                " lent_teacher, due_date, returned_at, returned_teacher, source)"
                " VALUES (?,?,?,?,?,?,?,?,?,'ledger')",
                (_clean(row, "登记页码行号"), _clean(row, "资产编号"),
                 _clean(row, "借用人（化名）"), _clean(row, "用途"), lent_at,
                 _clean(row, "经手老师"), due, returned_at, returned_teacher),
            )

    return {"devices": len(devices), "loans": len(loans)}


def _open_loan(conn: sqlite3.Connection, asset_no: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM loans WHERE asset_no = ? AND returned_at IS NULL"
        " ORDER BY lent_at DESC, id DESC LIMIT 1",
        (asset_no,),
    ).fetchone()


def get_device(conn: sqlite3.Connection, asset_no: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM devices WHERE asset_no = ?", (asset_no,)).fetchone()


def devices_with_status(conn: sqlite3.Connection, query: str = "") -> list[sqlite3.Row]:
    sql = """
    SELECT d.*,
           l.id AS loan_id, l.borrower, l.lent_at, l.due_date, l.lent_teacher, l.purpose
      FROM devices d
      LEFT JOIN loans l
        ON l.id = (SELECT id FROM loans
                    WHERE asset_no = d.asset_no AND returned_at IS NULL
                    ORDER BY lent_at DESC, id DESC LIMIT 1)
    """
    params: list[str] = []
    if query.strip():
        sql += " WHERE d.asset_no LIKE ? OR d.name LIKE ? OR d.model LIKE ? OR l.borrower LIKE ?"
        like = f"%{query.strip()}%"
        params = [like, like, like, like]
    sql += " ORDER BY d.asset_no"
    return conn.execute(sql, params).fetchall()


def lend(conn: sqlite3.Connection, asset_no: str, borrower: str, purpose: str,
         lent_at: str, teacher: str, due_date: str | None) -> int:
    """记一笔借出。交付动作由老师完成，时间由老师签认。"""
    asset_no = (asset_no or "").strip().upper()
    borrower = (borrower or "").strip()
    purpose = (purpose or "").strip() or None
    teacher = (teacher or "").strip()
    due_date = (due_date or "").strip() or None

    if not asset_no:
        raise RuleError("请先确认资产编号。")
    if not borrower:
        raise RuleError("请填写借用人。")
    if not teacher:
        raise RuleError("请填写经手老师。")
    lent_dt = parse_time(lent_at)
    if due_date is not None and parse_date(due_date) < lent_dt.date():
        raise RuleError("约定归还日不能早于借出时间。")

    with conn:
        device = get_device(conn, asset_no)
        if device is None:
            raise RuleError(f"台账里没有编号为 {asset_no} 的设备，请按实物贴纸核对。")
        open_loan = _open_loan(conn, asset_no)
        if open_loan is not None:
            raise RuleError(
                f"{asset_no} 尚未收回：{open_loan['borrower']} 于 {open_loan['lent_at']} 借出，"
                "还没点收，不能再次借出。")
        cursor = conn.execute(
            "INSERT INTO loans(asset_no, borrower, purpose, lent_at, lent_teacher, due_date, source)"
            " VALUES (?,?,?,?,?,?,'app')",
            (asset_no, borrower, purpose, lent_dt.strftime(TIME_FMT), teacher, due_date),
        )
        return int(cursor.lastrowid)


def take_back(conn: sqlite3.Connection, asset_no: str, returned_at: str, teacher: str) -> int:
    """点收归还。只处理当前在外的这一笔。"""
    asset_no = (asset_no or "").strip().upper()
    teacher = (teacher or "").strip()
    if not teacher:
        raise RuleError("请填写点收老师。")
    if not asset_no:
        raise RuleError("请先确认要归还的资产编号。")
    ret_dt = parse_time(returned_at)

    with conn:
        open_loan = _open_loan(conn, asset_no)
        if open_loan is None:
            raise RuleError(f"{asset_no} 目前不在外，没有可以点收的借出记录。")
        if ret_dt < parse_time(open_loan["lent_at"]):
            raise RuleError("点收时间不能早于借出时间。")
        conn.execute(
            "UPDATE loans SET returned_at = ?, returned_teacher = ? WHERE id = ?",
            (ret_dt.strftime(TIME_FMT), teacher, open_loan["id"]),
        )
        return int(open_loan["id"])


def outstanding(conn: sqlite3.Connection, today: date | None = None) -> list[dict]:
    """当前在外的设备，附带是否已过约定归还日。"""
    rows = conn.execute(
        "SELECT l.*, d.name, d.model, d.location FROM loans l"
        " JOIN devices d ON d.asset_no = l.asset_no"
        " WHERE l.returned_at IS NULL"
        " ORDER BY (l.due_date IS NULL), l.due_date, l.lent_at"
    ).fetchall()
    today = today or date.today()
    result = []
    for row in rows:
        item = dict(row)
        item["overdue"] = bool(row["due_date"]) and parse_date(row["due_date"]) < today
        item["days_out"] = (datetime.now() - parse_time(row["lent_at"])).days
        result.append(item)
    return result


def device_history(conn: sqlite3.Connection, asset_no: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM loans WHERE asset_no = ? ORDER BY lent_at DESC, id DESC",
        (asset_no.strip().upper(),),
    ).fetchall()


def borrower_history(conn: sqlite3.Connection, name: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT l.*, d.name, d.model FROM loans l JOIN devices d ON d.asset_no = l.asset_no"
        " WHERE l.borrower = ? ORDER BY l.lent_at DESC, l.id DESC",
        ((name or "").strip(),),
    ).fetchall()


def all_devices(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM devices ORDER BY asset_no").fetchall()


def counts(conn: sqlite3.Connection, today: date | None = None) -> dict:
    today = today or date.today()
    out = outstanding(conn, today)
    return {
        "devices": conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0],
        "loans": conn.execute("SELECT COUNT(*) FROM loans").fetchone()[0],
        "out": len(out),
        "overdue": sum(1 for item in out if item["overdue"]),
        "lent_today": conn.execute(
            "SELECT COUNT(*) FROM loans WHERE lent_at LIKE ?", (today.strftime(DATE_FMT) + "%",)
        ).fetchone()[0],
        "returned_today": conn.execute(
            "SELECT COUNT(*) FROM loans WHERE returned_at LIKE ?", (today.strftime(DATE_FMT) + "%",)
        ).fetchone()[0],
    }
