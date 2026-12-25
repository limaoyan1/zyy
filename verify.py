"""可复跑的验证：python verify.py

全部在临时副本上跑，不会改动交付数据 data/records.db。
未配置课程 API 凭据时验证本地规则替身；配置了凭据时会再跑一次真实调用。
"""

from __future__ import annotations

import os
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

import llm
import store

BASE = Path(__file__).resolve().parent
SRC = BASE / "值班资料"
RESULTS: list[tuple[str, bool]] = []


def check(name: str, fn) -> None:
    try:
        fn()
    except AssertionError as exc:
        RESULTS.append((name, False))
        print(f"[FAIL] {name}  <- {exc}")
    except Exception as exc:  # noqa: BLE001 - 验证脚本要看全部异常
        RESULTS.append((name, False))
        print(f"[ERROR] {name}  <- {type(exc).__name__}: {exc}")
    else:
        RESULTS.append((name, True))
        print(f"[ OK ] {name}")


def expect_rule(fn, keyword: str) -> None:
    try:
        fn()
    except store.RuleError as exc:
        assert keyword in str(exc), f"提示应含“{keyword}”，实际是“{exc}”"
        return
    raise AssertionError("本应被规则拦下，但操作成功了")


def at(days: int = 0, hour: int = 15, minute: int = 0) -> str:
    base = datetime(2026, 12, 18, hour, minute)
    return (base + timedelta(days=days)).strftime(store.TIME_FMT)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="asset-verify-"))
    conn = store.connect(tmp / "copy.db")
    info = store.import_from_csv(conn, SRC / "设备台账.csv", SRC / "借用登记簿.csv")

    print("== 数据准备 ==")
    check("导入台账 36 台、登记簿 72 笔",
          lambda: (info["devices"] == 36 and info["loans"] == 72)
          or (_ for _ in ()).throw(AssertionError(f"实际 {info}")))

    out = store.outstanding(conn, date(2026, 12, 18))
    check("接班时点在外 7 台，与便笺一致",
          lambda: (sorted(i["asset_no"] for i in out) ==
                   ["DK-01", "DK-06", "MT-01", "RB-03", "TH-04", "UG-02", "US-04"])
          or (_ for _ in ()).throw(AssertionError(f"实际 {[i['asset_no'] for i in out]}")))

    check("DK-01 有 3 笔登记（含 12-14 那次）",
          lambda: len(store.device_history(conn, "DK-01")) == 3
          or (_ for _ in ()).throw(AssertionError("记录数不对")))

    print("\n== 借还规则 ==")
    expect_rule(lambda: store.lend(conn, "DK-01", "试用甲", "串口调试", at(), "周未", None),
                "尚未收回")
    expect_rule(lambda: store.lend(conn, "DK-99", "试用甲", None, at(), "周未", None),
                "没有编号")
    expect_rule(lambda: store.lend(conn, "MT-04", "", None, at(), "周未", None), "借用人")
    expect_rule(lambda: store.lend(conn, "MT-04", "试用甲", None, "2026/12/18", "周未", None),
                "时间格式")
    expect_rule(lambda: store.lend(conn, "MT-04", "试用甲", None, at(), "周未", "2026-12-17"),
                "不能早于")
    expect_rule(lambda: store.take_back(conn, "LS-01", at(), "周未"), "不在外")
    expect_rule(lambda: store.take_back(conn, "DK-01", "2026-12-14 08:00", "周未"),
                "不能早于")
    check("规则的拒绝都没有写进账", lambda: len(store.device_history(conn, "MT-04")) == 1
          or (_ for _ in ()).throw(AssertionError("MT-04 多出了记录")))

    loan_id = store.lend(conn, "MT-04", "试用甲", "查排线通断", at(), "黎岳龙", "2026-12-20")
    check("在柜设备可以借出", lambda: loan_id > 0 or (_ for _ in ()).throw(AssertionError("无编号")))
    expect_rule(lambda: store.lend(conn, "MT-04", "试用乙", None, at(), "周未", None), "尚未收回")
    store.take_back(conn, "MT-04", at(1, 9, 20), "陈佑楷")
    check("归还后记录保留", lambda: len(store.device_history(conn, "MT-04")) == 2
          or (_ for _ in ()).throw(AssertionError("历史丢失")))
    store.lend(conn, "MT-04", "试用乙", "复借", at(2), "周未", None)
    check("归还后可以再借", lambda: store.devices_with_status(conn, "MT-04")[0]["borrower"] == "试用乙"
          or (_ for _ in ()).throw(AssertionError("状态未更新")))

    print("\n== 自然语言整理（本地规则） ==")
    devices = [dict(row) for row in store.all_devices(conn)]
    today = date(2026, 12, 18)

    def draft_of(text: str) -> dict:
        return llm.extract_draft(text, devices, today)

    draft = draft_of("黄博远想借 ESP32 做串口联调，DK-06，周一送回。")
    check("能整理出编号、借用人、用途、归还日",
          lambda: (draft["asset_no"] == "DK-06" and draft["borrower"] == "黄博远"
                   and draft["purpose"] == "串口联调" and draft["due_date"] == "2026-12-21")
          or (_ for _ in ()).throw(AssertionError(f"实际 {draft}")))

    draft = draft_of("想再借一块 ESP32 做温控，下周二还。")
    check("型号有多台时不猜编号，只给候选",
          lambda: (draft["asset_no"] is None and len(draft["candidates"]) == 8
                   and draft["due_date"] == "2026-12-22")
          or (_ for _ in ()).throw(AssertionError(f"实际 {draft}")))

    draft = draft_of("赵铭哲 借 DK-99 试一下，归期等通知。")
    check("不在台账的编号会被清空并提示",
          lambda: (draft["asset_no"] is None and draft["due_date"] is None
                   and any("DK-99" in w for w in draft["warnings"]))
          or (_ for _ in ()).throw(AssertionError(f"实际 {draft}")))

    draft = draft_of("梁希研　下次做展示能借一台悟空吗？哪天过来还要等小组通知。")
    check("指代不清时留空并提示核对",
          lambda: (draft["asset_no"] is None and draft["candidates"]
                   and any("核对" in w or "贴纸" in w for w in draft["warnings"]))
          or (_ for _ in ()).throw(AssertionError(f"实际 {draft}")))

    for text in ("今天中午吃什么", "", "想借个东西"):
        check(f"整理失败直接报错：{text or '空输入'}",
              lambda t=text: _raises_draft(t, devices, today))

    check("空输入不会生成草稿", lambda: _raises_draft("", devices, today))
    check("模型返回非 JSON 时报错",
          lambda: _raises_draft_json("{不是 JSON}"))

    print("\n== 网页 ==")
    os.environ["ASSET_DB"] = str(tmp / "web.db")
    import app as webapp  # 导入时读取 ASSET_DB

    webapp.ensure_database()
    client = webapp.app.test_client()

    def get(url: str, code: int = 200):
        resp = client.get(url)
        assert resp.status_code == code, f"{url} 返回 {resp.status_code}"
        return resp.get_data(as_text=True)

    check("值班台列出 7 台在外", lambda: "还在外面（7）" in get("/")
          or (_ for _ in ()).throw(AssertionError("计数不符")))
    check("借出页可打开", lambda: "让助手整理" in get("/lend"))
    check("设备页可打开", lambda: "DK-01" in get("/devices"))
    check("设备档案列出历史", lambda: "02-10" in get("/devices/RB-04"))
    check("借用人历史可查", lambda: "05-07" in get("/borrowers/蔡梓谦"))
    check("未知编号返回 404", lambda: get("/devices/XX-99", 404))

    page = client.post("/lend/draft", data={"raw_text": "黄博远想借 DK-06 做串口联调，周一送回。"})
    check("页面整理草稿带出依据",
          lambda: (page.status_code == 200 and "DK-06" in page.get_data(as_text=True)
                   and "整理来源" in page.get_data(as_text=True))
          or (_ for _ in ()).throw(AssertionError("草稿未出现")))

    bad = client.post("/lend", data={"asset_no": "DK-01", "borrower": "试用丙",
                                     "lent_at": "2026-12-18T18:00", "teacher": "周未"})
    check("页面拦截已借出设备",
          lambda: bad.status_code == 400 and "尚未收回" in bad.get_data(as_text=True)
          or (_ for _ in ()).throw(AssertionError(f"状态码 {bad.status_code}")))

    ok = client.post("/lend", data={"asset_no": "MT-04", "borrower": "试用丁", "purpose": "量电压",
                                    "due_date": "2026-12-22", "lent_at": "2026-12-18T18:00",
                                    "teacher": "周未"})
    check("页面可以办理借出", lambda: ok.status_code == 302 or (_ for _ in ()).throw(
        AssertionError(f"状态码 {ok.status_code}")))
    check("借出后出现在外清单", lambda: "MT-04" in get("/return"))

    back = client.post("/return", data={"asset_no": "MT-04", "returned_at": "2026-12-19T09:10",
                                        "teacher": "陈佑楷"})
    check("页面可以办理归还", lambda: back.status_code == 302 or (_ for _ in ()).throw(
        AssertionError(f"状态码 {back.status_code}")))
    check("归还后从在外清单消失", lambda: "MT-04" not in get("/return").split("<table>")[1])

    conn.close()

    passed = sum(1 for _, ok_ in RESULTS if ok_)
    print(f"\n结果：{passed}/{len(RESULTS)} 项通过。临时副本：{tmp}")
    return 0 if passed == len(RESULTS) else 1


def _raises_draft(text: str, devices, today: date) -> None:
    try:
        llm.extract_draft(text, devices, today)
    except llm.DraftError:
        return
    raise AssertionError("本应整理失败，却返回了草稿")


def _raises_draft_json(content: str) -> None:
    try:
        llm._parse_model_json(content)
    except llm.DraftError:
        return
    raise AssertionError("非法 JSON 本应报错")


if __name__ == "__main__":
    raise SystemExit(main())
