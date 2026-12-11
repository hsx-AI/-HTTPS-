#!/usr/bin/env python3
"""Generate isolated DEMO SQLite snapshots for local Mac verification.

Writes only under data/demo/. Does not touch data/*.db used for real copies.
All project/document names are prefixed with 【演示】.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "data" / "demo"
sys.path.insert(0, str(ROOT))

from excel_db import EXCEL_COLUMNS  # noqa: E402
from openpyxl import Workbook  # noqa: E402
from cgn_import import import_excel  # noqa: E402


def write_ae(path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    columns = EXCEL_COLUMNS + ["fetched_at", "source_file", "updated_at"]
    now = "2026-12-10 10:00:00"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "CREATE TABLE documents (" + ",".join(f'"{c}" TEXT' for c in columns) + ")"
        )
        conn.execute(
            'CREATE TABLE document_changes (id INTEGER PRIMARY KEY, "文件编号" TEXT, '
            "field_name TEXT, old_value TEXT, new_value TEXT, changed_at TEXT, "
            "source_file TEXT, sync_batch_id TEXT)"
        )
        for i in range(12):
            row = {k: "" for k in columns}
            row.update(
                {
                    "文件名称": f"【演示】AE质量计划 {i:02}",
                    "文件编号": f"DEMO-AE-{i:03}",
                    "文件版本": "A",
                    "所属项目": "【演示】HYT",
                    "适用机组号": "DEMO-U1",
                    "制造单位": "【演示】供方甲" if i % 2 == 0 else "【演示】供方乙",
                    "供应商名称": "【演示】供方甲" if i % 2 == 0 else "【演示】供方乙",
                    "流程状态": "完成" if i < 3 else "制造方编制",
                    "版本状态": "现行",
                    "创建时间": "2026-12-01",
                    "发起人": "演示用户",
                    "核安全报送级别": "NNS" if i % 2 else "",
                    "fetched_at": now,
                    "source_file": "demo-seed.xls",
                    "updated_at": now,
                }
            )
            conn.execute(
                "INSERT INTO documents VALUES (" + ",".join("?" for _ in columns) + ")",
                [row[c] for c in columns],
            )
            conn.execute(
                'INSERT INTO document_changes ("文件编号",field_name,old_value,new_value,'
                "changed_at,source_file,sync_batch_id) VALUES (?,?,?,?,?,?,?)",
                [
                    row["文件编号"],
                    "流程状态",
                    "制造方审核",
                    row["流程状态"],
                    "2026-12-01 09:00:00",
                    "demo-seed.xls",
                    "demo-batch",
                ],
            )
    return 12


def write_cgn(path: Path) -> int:
    xlsx = DEMO / "【演示】广核导入样本.xlsx"
    book = Workbook()
    ws = book.active
    headers = [
        "质量计划名称",
        "质量计划编码",
        "版本",
        "状态",
        "创建日期",
        "项目",
        "机组",
        "供应商",
        "内部编码",
        "状态",
        "新增加的业务信息",
    ]
    ws.append(headers)
    ws.append(
        [
            "【演示】广核计划甲",
            "DEMO-CGN-001",
            "A",
            "已审查",
            "2026-12-02",
            "【演示】HYT",
            "DEMO-U1",
            "【演示】供方甲",
            "DEMO-INT-001",
            "CFC",
            "演示字段",
        ]
    )
    ws.append(
        [
            "【演示】广核计划乙",
            "DEMO-CGN-002",
            "B",
            "审查中",
            "2026-12-03",
            "【演示】HYT",
            "DEMO-U1",
            "【演示】供方乙",
            "DEMO-INT-002",
            "历史数据",
            "演示字段",
        ]
    )
    book.save(xlsx)
    book.close()
    if path.exists():
        path.unlink()
    import_excel(path, xlsx)
    return 2


def write_marker() -> None:
    (DEMO / "DEMO_MODE.txt").write_text(
        "本目录为本地虚构演示数据，不是业务真库。\n"
        f"生成时间: {datetime.now().astimezone().isoformat(timespec='seconds')}\n"
        "真实副本应放到 Git 根目录 data/ 下对应文件名，不要覆盖本目录。\n",
        encoding="utf-8",
    )
    status = {
        "ok": True,
        "message": "本地演示模式（非业务真库）",
        "documentCount": 12,
        "receivedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
        "demo": True,
    }
    (DEMO / "sync_status.json").write_text(
        json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    cgn_status = dict(status)
    cgn_status["documentCount"] = 2
    (DEMO / "cgn_sync_status.json").write_text(
        json.dumps(cgn_status, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def main() -> int:
    DEMO.mkdir(parents=True, exist_ok=True)
    ae = write_ae(DEMO / "ecs_documents.db")
    cgn = write_cgn(DEMO / "cgn_documents.db")
    # Empty catalog / activity / monitor stay as separate files created on first write.
    for name in (
        "quality_plan_catalog.db",
        "quality_plan_activity.db",
        "intranet_document_monitor.db",
    ):
        target = DEMO / name
        if not target.exists():
            # touch empty placeholder only for catalog awareness; schema created by API
            pass
    write_marker()
    print(f"Demo AE rows: {ae}")
    print(f"Demo CGN rows: {cgn}")
    print(f"Demo dir: {DEMO}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
