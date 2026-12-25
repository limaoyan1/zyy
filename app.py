"""实训室设备借还助手 · 本地网页应用。

启动：python app.py   然后浏览器打开 http://127.0.0.1:8000
首次启动会从「值班资料」的两份 CSV 建立本地账。
"""

from __future__ import annotations

import os
import sys
from datetime import date, datetime
from pathlib import Path

from flask import Flask, g, redirect, render_template, request, url_for

import llm
import store

BASE_DIR = Path(__file__).resolve().parent
SOURCE_DIR = BASE_DIR / "值班资料"
DB_PATH = Path(os.getenv("ASSET_DB") or (BASE_DIR / "data" / "records.db"))

app = Flask(__name__)


def db():
    if "db" not in g:
        g.db = store.connect(DB_PATH)
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def ensure_database() -> str | None:
    if DB_PATH.exists():
        return None
    devices_csv = SOURCE_DIR / "设备台账.csv"
    ledger_csv = SOURCE_DIR / "借用登记簿.csv"
    if not devices_csv.exists() or not ledger_csv.exists():
        raise SystemExit(f"找不到值班资料：{SOURCE_DIR}")
    conn = store.connect(DB_PATH)
    try:
        info = store.import_from_csv(conn, devices_csv, ledger_csv)
    finally:
        conn.close()
    return f"首次启动：已从值班资料导入 {info['devices']} 台设备、{info['loans']} 笔登记。"


def form_time(value: str | None) -> str:
    return (value or "").strip().replace("T", " ")


def to_input_time(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M")


@app.context_processor
def inject_globals():
    return {"today": date.today().strftime(store.DATE_FMT)}


@app.get("/")
def index():
    conn = db()
    return render_template(
        "index.html",
        active="index",
        stats=store.counts(conn),
        outstanding=store.outstanding(conn),
        recent=conn.execute(
            "SELECT l.*, d.name, d.model FROM loans l"
            " JOIN devices d ON d.asset_no = l.asset_no"
            " ORDER BY COALESCE(l.returned_at, l.lent_at) DESC, l.id DESC LIMIT 8"
        ).fetchall(),
    )


@app.get("/lend")
def lend_form():
    return render_template(
        "lend.html",
        active="lend",
        devices=store.all_devices(db()),
        form={"lent_at": to_input_time(datetime.now())},
        draft=None,
        error=None,
    )


@app.post("/lend/draft")
def lend_draft():
    conn = db()
    devices = store.all_devices(conn)
    text = request.form.get("raw_text", "")
    draft, error = None, None
    try:
        draft = llm.extract_draft(text, devices)
    except llm.DraftError as exc:
        error = f"整理失败：{exc}"
    except Exception as exc:  # 任何意外都不能被当成整理成功
        error = f"整理失败：{exc.__class__.__name__}，本次没有生成草稿。"

    form = {"lent_at": to_input_time(datetime.now())}
    if draft:
        form.update({
            "asset_no": draft["asset_no"] or "",
            "borrower": draft["borrower"] or "",
            "purpose": draft["purpose"] or "",
            "due_date": draft["due_date"] or "",
        })
    elif request.form.get("raw_text"):
        form["raw_text"] = text
    return render_template("lend.html", active="lend", devices=devices,
                           form=form, draft=draft, error=error, raw_text=text)


@app.post("/lend")
def lend_submit():
    conn = db()
    form = request.form.to_dict()
    try:
        store.lend(
            conn,
            asset_no=form.get("asset_no", ""),
            borrower=form.get("borrower", ""),
            purpose=form.get("purpose", ""),
            lent_at=form_time(form.get("lent_at")),
            teacher=form.get("teacher", ""),
            due_date=form.get("due_date", ""),
        )
    except store.RuleError as exc:
        return render_template("lend.html", active="lend", devices=store.all_devices(conn),
                               form=form, draft=None, error=str(exc)), 400
    return redirect(url_for("device_detail", asset_no=form["asset_no"].strip().upper()))


@app.get("/return")
def return_form():
    conn = db()
    return render_template(
        "return.html",
        active="return",
        outstanding=store.outstanding(conn),
        form={"returned_at": to_input_time(datetime.now()),
              "asset_no": request.args.get("asset_no", "")},
        error=None,
    )


@app.post("/return")
def return_submit():
    conn = db()
    form = request.form.to_dict()
    try:
        store.take_back(conn, form.get("asset_no", ""),
                        form_time(form.get("returned_at")), form.get("teacher", ""))
    except store.RuleError as exc:
        return render_template("return.html", active="return",
                               outstanding=store.outstanding(conn),
                               form=form, error=str(exc)), 400
    return redirect(url_for("device_detail", asset_no=form["asset_no"].strip().upper()))


@app.get("/devices")
def devices():
    conn = db()
    query = request.args.get("q", "")
    return render_template("devices.html", active="devices",
                           devices=store.devices_with_status(conn, query), query=query)


@app.get("/devices/<asset_no>")
def device_detail(asset_no: str):
    conn = db()
    device = store.get_device(conn, asset_no.upper())
    if device is None:
        return render_template("not_found.html", active="devices",
                               message=f"台账里没有编号为 {asset_no} 的设备。"), 404
    history = store.device_history(conn, asset_no)
    open_loan = next((row for row in history if row["returned_at"] is None), None)
    return render_template("device_detail.html", active="devices", device=device,
                           history=history, open_loan=open_loan)


@app.get("/borrowers/<name>")
def borrower_detail(name: str):
    conn = db()
    history = store.borrower_history(conn, name)
    return render_template("borrower_detail.html", active="devices", name=name, history=history)


if __name__ == "__main__":
    message = ensure_database()
    if message:
        print(message)
    print(f"设备借还助手已启动：http://127.0.0.1:{os.getenv('PORT', '8000')}")
    try:
        app.run(host="127.0.0.1", port=int(os.getenv("PORT", "8000")), debug=False)
    except KeyboardInterrupt:
        sys.exit(0)
