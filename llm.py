"""把同学的一句话整理成借用草稿。

优先调用课程大模型；没有配置凭据时退到本地规则替身，并如实标注来源。
整理不出结果时抛 DraftError，绝不返回"看起来成功"的空草稿。
"""

from __future__ import annotations

import json
import os
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

from dotenv import load_dotenv

load_dotenv(Path(__file__).with_name(".env"))

TIME_FMT = "%Y-%m-%d %H:%M"
DATE_FMT = "%Y-%m-%d"
CN_DIGITS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "日": 7, "天": 7}

NAME_STOPWORDS = {
    "我来", "我想", "我要", "我们", "老师", "同学", "这边", "请问", "能不能", "可以",
    "方便", "帮忙", "想借", "要借", "来借", "借用", "一台", "一块", "一个", "这个",
    "那个", "上次", "这台", "那台", "展示", "小组", "同学", "值班",
}

MODEL_KEYWORDS = [
    ("ESP32", "DK"), ("开发板", "DK"),
    ("万用表", "MT"), ("UT33D", "MT"),
    ("Yanshee", "RB"), ("迎宾", "RB"),
    ("悟空", "WK"),
    ("uGOT", "UG"), ("巡线", "UG"),
    ("温湿度", "TH"), ("DHT22", "TH"),
    ("超声波", "US"), ("HC-SR04", "US"),
    ("光敏", "LS"), ("GL5528", "LS"),
]

SYSTEM_PROMPT = """你是实训室值班台的数据整理助手。把同学的一句话整理成设备借用草稿。
只输出一个 JSON 对象，不要输出解释、不要用 Markdown 代码块。字段固定为：
{"asset_no": 资产编号或 null,
 "borrower": 借用人姓名或 null,
 "purpose": 用途短语或 null,
 "due_date": "YYYY-MM-DD" 或 null,
 "evidence": [{"field": 字段名, "quote": 原文片段}],
 "warnings": ["需要老师核对的地方"]}

硬性要求：
1. asset_no 只能取自给定台账。型号重复、指代不清（如"上次那块""那个表"）时一律填 null，
   并在 warnings 里说明需要按实物贴纸确认。
2. 同学说"已还/放回来了"不是归还事实，不要编造归还时间。
3. 没有约定归还日或说"还没定"时 due_date 填 null。
4. 不确定的内容宁可留 null，不要猜。
"""


class DraftError(Exception):
    """整理失败，消息可直接展示给值班老师。"""


def _ledger_lines(devices) -> str:
    return "\n".join(f"{d['asset_no']} {d['name']} {d['model']}" for d in devices)


def _blank_draft(text: str, engine: str) -> dict:
    return {
        "engine": engine,
        "raw_text": text,
        "asset_no": None,
        "candidates": [],
        "borrower": None,
        "purpose": None,
        "due_date": None,
        "evidence": [],
        "warnings": [],
        "note": "",
    }


def _sanitise(draft: dict, devices, today: date) -> dict:
    """把模型/规则给的字段对照台账再校验一遍。"""
    by_no = {d["asset_no"]: d for d in devices}

    asset_no = (draft.get("asset_no") or "").strip().upper() or None
    if asset_no and asset_no not in by_no:
        draft["warnings"].append(f"整理出的编号 {asset_no} 不在设备台账里，已清空，请按实物核对。")
        asset_no = None
    draft["asset_no"] = asset_no

    due = draft.get("due_date")
    if due:
        normalised = _normalise_date(str(due), today)
        if normalised is None:
            draft["warnings"].append(f"归还日期“{due}”看不懂，已留空，请手动确认。")
        draft["due_date"] = normalised
    else:
        draft["due_date"] = None

    for key in ("borrower", "purpose"):
        value = draft.get(key)
        draft[key] = str(value).strip() or None if value is not None else None

    evidence = draft.get("evidence") or []
    draft["evidence"] = [
        e for e in evidence
        if isinstance(e, dict) and e.get("field") and e.get("quote")
    ]
    draft["warnings"] = [str(w) for w in (draft.get("warnings") or []) if str(w).strip()]

    # 型号/名称线索：给出候选，不让程序替老师挑编号
    if draft["asset_no"] is None:
        prefix = draft.get("_kind_prefix")
        if prefix:
            draft["candidates"] = [
                {"asset_no": d["asset_no"], "name": d["name"], "model": d["model"]}
                for d in devices if d["asset_no"].startswith(prefix + "-")
            ]
            if draft["candidates"]:
                draft["warnings"].append(
                    f"只提到“{draft.get('_kind_hint')}”这类设备，同型号有多台，请按实物贴纸选具体编号。")
    if draft["asset_no"] and not draft["borrower"]:
        draft["warnings"].append("没听出借用人，请手动填写。")
    if draft["asset_no"] and not draft["due_date"]:
        draft["warnings"].append("没有约定归还日，可以留作未知。")
    return draft


def _normalise_date(value: str, today: date) -> str | None:
    value = value.strip()
    for fmt in (DATE_FMT, "%Y/%m/%d", "%Y.%m.%d"):
        try:
            return datetime.strptime(value, fmt).strftime(DATE_FMT)
        except ValueError:
            continue
    return parse_due_date(value, today)


def parse_due_date(text: str, today: date) -> str | None:
    """从一句话里找约定归还日，找不到返回 None。只做中文日常说法。"""
    if re.search(r"(还没定|没定|未定|再说|等通知|不确定)", text):
        return None

    if re.search(r"(今天|今日)", text):
        return today.strftime(DATE_FMT)
    if "明天" in text:
        return (today + timedelta(days=1)).strftime(DATE_FMT)
    if "后天" in text:
        return (today + timedelta(days=2)).strftime(DATE_FMT)

    match = re.search(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", text)
    if match:
        year, month, day = (int(x) for x in match.groups())
        try:
            return date(year, month, day).strftime(DATE_FMT)
        except ValueError:
            return None

    match = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]", text)
    if match:
        month, day = (int(x) for x in match.groups())
        for year in (today.year, today.year + 1):
            try:
                candidate = date(year, month, day)
            except ValueError:
                return None
            if candidate >= today:
                return candidate.strftime(DATE_FMT)
        return None

    match = re.search(r"(下下|下|本|这)?\s*(?:周|星期|礼拜)\s*([一二三四五六日天])", text)
    if match:
        prefix, weekday = match.groups()
        offset_weeks = {"下": 1, "下下": 2, "本": 0, "这": 0}.get(prefix or "", None)
        monday = today - timedelta(days=today.isoweekday() - 1)
        target = monday + timedelta(weeks=offset_weeks or 0, days=CN_DIGITS[weekday] - 1)
        if offset_weeks is None and target < today:
            target += timedelta(weeks=1)
        return target.strftime(DATE_FMT)
    return None


def _is_name(value: str) -> bool:
    if value in NAME_STOPWORDS:
        return False
    banned = "我你他她它们老师同学展示能想要来借还的了是吗呢把给"
    return not any(ch in value for ch in banned)


def _guess_borrower(text: str) -> str | None:
    labelled = re.search(r"借用人\s*[:：]\s*([\u4e00-\u9fa5A-Za-z]{2,8})", text)
    if labelled:
        return labelled.group(1)

    for pattern in (
        r"([\u4e00-\u9fa5]{2,4})\s*(?:同学)?\s*(?:想|要|来|准备|打算)\s*借",
        r"([\u4e00-\u9fa5]{2,4})\s*借",
    ):
        for match in re.finditer(pattern, text):
            if _is_name(match.group(1)):
                return match.group(1)

    head = re.match(r"^\s*([\u4e00-\u9fa5]{2,4})[\s，,：:]", text)
    if head and _is_name(head.group(1)):
        return head.group(1)
    return None


def _guess_purpose(text: str) -> str | None:
    match = re.search(r"(?:用来|用于|要做|想做|做|试|搞)\s*([\u4e00-\u9fa5A-Za-z0-9]{2,12})", text)
    if match:
        value = re.split(r"[，,。；;、]|还|送回", match.group(1))[0].strip()
        return value or None
    return None


def _offline_draft(text: str, devices, today: date) -> dict:
    draft = _blank_draft(text, "offline-rules")
    by_no = {d["asset_no"]: d for d in devices}

    asset_no = None
    for match in re.finditer(r"(?<![A-Za-z0-9])([A-Za-z]{2})\s*[-－]?\s*(\d{2})(?!\d)", text):
        candidate = f"{match.group(1).upper()}-{match.group(2)}"
        if candidate in by_no:
            asset_no = candidate
            draft["evidence"].append({"field": "asset_no", "quote": match.group(0).strip()})
            break
        draft["warnings"].append(f"原文里的“{match.group(0).strip()}”在台账中找不到，已忽略。")
    if asset_no:
        draft["asset_no"] = asset_no
        draft["evidence"].append(
            {"field": "asset_no", "quote": f"{by_no[asset_no]['name']}/{by_no[asset_no]['model']} 对应 {asset_no}"})

    if draft["asset_no"] is None:
        for keyword, prefix in MODEL_KEYWORDS:
            if keyword.lower() in text.lower():
                draft["_kind_hint"] = keyword
                draft["_kind_prefix"] = prefix
                draft["evidence"].append({"field": "asset_no", "quote": keyword})
                break

    borrower = _guess_borrower(text)
    if borrower:
        draft["borrower"] = borrower
        draft["evidence"].append({"field": "borrower", "quote": borrower})

    purpose = _guess_purpose(text)
    if purpose:
        draft["purpose"] = purpose
        draft["evidence"].append({"field": "purpose", "quote": purpose})

    due = parse_due_date(text, today)
    if due:
        draft["due_date"] = due
        draft["evidence"].append({"field": "due_date", "quote": due})

    if draft["asset_no"] is None and not draft.get("_kind_hint") and not draft["borrower"]:
        raise DraftError("这句话里既没听出借用人，也没听出借什么设备。请手动填写，或换个说法。")
    return draft


def _call_course_api(text: str, devices) -> dict | None:
    url, key, model = [os.getenv("COURSE_" + name, "").strip()
                       for name in ("BASE_URL", "API_KEY", "MODEL")]
    if not (url.startswith("https://") and key and model):
        return None

    user = f"台账：\n{_ledger_lines(devices)}\n\n同学的话：\n{text}"
    body = {
        "model": model,
        "temperature": 0,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user},
        ],
    }
    request = Request(
        url.rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + key},
    )
    try:
        with urlopen(request, timeout=40) as response:
            content = json.load(response)["choices"][0]["message"]["content"]
    except (URLError, OSError, KeyError, ValueError, IndexError, TypeError) as exc:
        raise DraftError("调用课程大模型失败，请检查本机 .env 与网络；这次没有生成草稿。") from exc
    return _parse_model_json(content)


def _parse_model_json(content: str) -> dict:
    text = (content or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise DraftError("模型没有按约定返回结构化信息，本次整理作废，请手动填写。")
    try:
        payload = json.loads(text[start:end + 1])
    except json.JSONDecodeError as exc:
        raise DraftError("模型返回的内容不是合法 JSON，本次整理作废，请手动填写。") from exc
    if not isinstance(payload, dict):
        raise DraftError("模型返回的结构不对，本次整理作废，请手动填写。")
    return payload


def extract_draft(text: str, devices, today: date | None = None) -> dict:
    """整理一句话，返回待老师核对的草稿。失败时抛 DraftError。"""
    text = (text or "").strip()
    if not text:
        raise DraftError("请先粘贴或输入同学的话。")
    today = today or date.today()

    payload = _call_course_api(text, devices)
    if payload is None:
        draft = _offline_draft(text, devices, today)
    else:
        draft = _blank_draft(text, "course-api")
        draft.update({key: payload.get(key) for key in ("asset_no", "borrower", "purpose", "due_date")})
        draft["evidence"] = payload.get("evidence") or []
        draft["warnings"] = payload.get("warnings") or []

    draft = _sanitise(draft, devices, today)
    draft.pop("_kind_hint", None)
    draft.pop("_kind_prefix", None)
    if draft["engine"] == "offline-rules":
        draft["note"] = "未配置课程大模型凭据，本次用本地规则整理，结果仍需老师核对。"
    return draft
