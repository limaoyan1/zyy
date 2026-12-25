"""把「值班资料」的两份 CSV 导入本地账（SQLite）。

用法：
    python prepare.py            # 本地账不存在时导入
    python prepare.py --reset    # 清掉本地账，按 CSV 重建
    python prepare.py --db 副本.db --reset   # 指定数据库文件（试用副本）
"""

from __future__ import annotations

import argparse
from pathlib import Path

import store

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "值班资料"


def main() -> int:
    parser = argparse.ArgumentParser(description="从值班资料建立本地账")
    parser.add_argument("--db", default=str(BASE_DIR / "data" / "records.db"))
    parser.add_argument("--reset", action="store_true", help="已有本地账也重建")
    args = parser.parse_args()

    db_path = Path(args.db)
    if db_path.exists() and not args.reset:
        print(f"{db_path} 已存在，未做改动。要按 CSV 重建请加 --reset。")
        return 0

    conn = store.connect(db_path)
    try:
        info = store.import_from_csv(conn, DATA_DIR / "设备台账.csv", DATA_DIR / "借用登记簿.csv")
        out = store.outstanding(conn)
    finally:
        conn.close()

    print(f"已导入：{info['devices']} 台设备，{info['loans']} 笔登记；当前在外 {len(out)} 台。")
    for item in out:
        due = item["due_date"] or "未约定"
        print(f"  {item['asset_no']}  {item['borrower']}  借出 {item['lent_at']}  约定归还 {due}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
