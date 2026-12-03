#!/usr/bin/env python3
"""构造"带 NaN/无穷读数的旧数据卷"演示夹具（仅标准库）。

用途：
  * 复现旧版更正接口把非有限值写进 CSV 后，重启导致网页查询整体不可用的场景；
  * 为 ``SnapshotStore`` 启动恢复（从已发布历史找回最近有限读数）提供可重复的
    数据卷；
  * 在 Docker Compose 命名卷中注入旧卷后重启，演示"恢复后查询"。

用法（主机）：
  python3 -I scripts/seed_old_volume.py --root /tmp/old-volume --scenario recovery --force
  python3 -I scripts/seed_old_volume.py --root /tmp/short-history --scenario missing --force

容器内（Docker Compose）：
  docker compose run --rm --entrypoint python vibration-review \
      -I scripts/seed_old_volume.py --root /data --scenario recovery --force
  docker compose up -d        # 已在运行则：docker compose restart vibration-review

场景：
  recovery  ：v1 内置样例 → v2 有效更正 R0003=5.8 → v3 有效更正 R0007=2.0
              → v4 旧接口把 R0005 更正成 NaN（晚班首行，段范围被污染成 NaN）
              → v5 旧接口把 R0009 更正成 Infinity（夜班首行，max=Infinity）
              CURRENT=5。历史中 R0005 最近有限值在 v3（3.6），R0009 在 v4（5.9）；
              其他记录后来的有效更正（R0003=5.8、R0007=2.0）保留在当前版中。
  missing   ：只有 v1（CURRENT=1），其中夜班多出一条无任何历史的异常记录 R0099=NaN；
              恢复时找不到历史读数，应在网页提示记录号且当前版不变。

注意：本脚本只写数据目录，不启动服务；``--force`` 会删除目标下同名版本目录后重建。
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

COLUMNS = ["record_id", "shift", "vibration", "note"]

# 与 app/sample_data.py 的内置样例保持一致（夹具独立、仅依赖标准库）。
SEED_SEGMENTS: List[Tuple[str, str, List[Tuple[str, str, str]]]] = [
    (
        "白班",
        "day.csv",
        [
            ("R0001", "2.4", "冷却风机A 日间巡检"),
            ("R0002", "3.1", "排风机B 日间巡检"),
            ("R0003", "4.7", "送风机C 日间巡检"),
            ("R0004", "6.2", "引风机D 日间巡检"),
        ],
    ),
    (
        "晚班",
        "evening.csv",
        [
            ("R0005", "3.6", "冷却风机A 晚间巡检"),
            ("R0006", "4.2", "排风机B 晚间巡检"),
            ("R0007", "5.5", "送风机C 晚间巡检"),
            ("R0008", "7.1", "引风机D 晚间巡检"),
        ],
    ),
    (
        "夜班",
        "night.csv",
        [
            ("R0009", "5.9", "冷却风机A 夜间巡检"),
            ("R0010", "6.8", "排风机B 夜间巡检"),
            ("R0011", "8.3", "送风机C 夜间巡检"),
            ("R0012", "9.1", "引风机D 夜间巡检"),
        ],
    ),
]


def version_dir(root: str, version: int) -> str:
    return os.path.join(root, "versions", f"v{version:06d}")


def buggy_aggregate(tokens: List[str]) -> Tuple[Optional[float], Optional[float]]:
    """复刻旧版 store.correct 的 min/max 重算（float 解析 + 内置 min/max 顺序）。

    故意保留 NaN/Inf 的顺序相关污染，使夹具 manifest 与旧卷真实产物一致
    （json.dump 默认 allow_nan=True，会写出 NaN / Infinity 裸 token）。
    """
    new_min: Optional[float] = None
    new_max: Optional[float] = None
    for token in tokens:
        value = float(token)
        new_min = value if new_min is None else min(new_min, value)
        new_max = value if new_max is None else max(new_max, value)
    return new_min, new_max


def write_version(
    root: str,
    version: int,
    rows_by_file: Dict[str, List[Dict[str, str]]],
    corrections: Optional[List[Dict[str, object]]] = None,
) -> str:
    vdir = version_dir(root, version)
    os.makedirs(vdir, exist_ok=True)
    manifest_segments = []
    for shift_name, filename, _seed in SEED_SEGMENTS:
        rows = rows_by_file[filename]
        with open(os.path.join(vdir, filename), "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=COLUMNS)
            writer.writeheader()
            for row in rows:
                writer.writerow({k: row[k] for k in COLUMNS})
        mn, mx = buggy_aggregate([row["vibration"] for row in rows])
        manifest_segments.append(
            {
                "name": shift_name,
                "filename": filename,
                "min_value": mn,
                "max_value": mx,
                "record_count": len(rows),
            }
        )
    manifest: Dict[str, object] = {
        "version": version,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "segments": manifest_segments,
    }
    if corrections:
        # 旧版每个版本只带一条 correction；夹具里按版本传入即可。
        manifest["base_version"] = version - 1
        manifest["correction"] = corrections[0]
    with open(os.path.join(vdir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
        f.write("\n")
    return vdir


def seed_rows() -> Dict[str, List[Dict[str, str]]]:
    rows: Dict[str, List[Dict[str, str]]] = {}
    for shift_name, filename, records in SEED_SEGMENTS:
        rows[filename] = [
            {
                "record_id": rid,
                "shift": shift_name,
                "vibration": value,
                "note": note,
            }
            for rid, value, note in records
        ]
    return rows


def copy_rows(src: Dict[str, List[Dict[str, str]]]) -> Dict[str, List[Dict[str, str]]]:
    return {fn: [dict(r) for r in rs] for fn, rs in src.items()}


def set_value(rows: Dict[str, List[Dict[str, str]]], record_id: str, token: str) -> None:
    for rs in rows.values():
        for row in rs:
            if row["record_id"] == record_id:
                row["vibration"] = token
                return
    raise KeyError(f"夹具中找不到记录 {record_id}")


def write_current(root: str, version: int) -> None:
    tmp = os.path.join(root, f".CURRENT.fixture.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(str(version))
    os.replace(tmp, os.path.join(root, "CURRENT"))


def prepare_root(root: str, force: bool) -> None:
    os.makedirs(os.path.join(root, "versions"), exist_ok=True)
    if force:
        for name in os.listdir(os.path.join(root, "versions")):
            if name.startswith("v") and len(name) == 7:
                shutil.rmtree(os.path.join(root, "versions", name), ignore_errors=True)
        current = os.path.join(root, "CURRENT")
        if os.path.exists(current):
            os.remove(current)


def build_recovery(root: str, force: bool) -> int:
    prepare_root(root, force)
    v1 = seed_rows()
    write_version(root, 1, v1)

    v2 = copy_rows(v1)
    set_value(v2, "R0003", "5.8")  # 其他记录后来保存的有效更正
    write_version(
        root,
        2,
        v2,
        corrections=[
            {
                "record_id": "R0003",
                "old_value": 4.7,
                "new_value": 5.8,
                "shift": "白班",
                "note": "送风机C 日间巡检",
                "simulated_failure": False,
            }
        ],
    )

    v3 = copy_rows(v2)
    set_value(v3, "R0007", "2.0")  # 另一条有效更正（拉低晚班最小值）
    write_version(
        root,
        3,
        v3,
        corrections=[
            {
                "record_id": "R0007",
                "old_value": 5.5,
                "new_value": 2.0,
                "shift": "晚班",
                "note": "送风机C 晚间巡检",
                "simulated_failure": False,
            }
        ],
    )

    # v4：旧接口把 R0005 更正为 NaN。R0005 是晚班首行，旧聚合使晚班 min=max=NaN，
    # manifest 写出裸 NaN；网页 /api/segments、/api/query 的 JSON 因此无法被浏览器解析。
    v4 = copy_rows(v3)
    set_value(v4, "R0005", "nan")
    write_version(
        root,
        4,
        v4,
        corrections=[
            {
                "record_id": "R0005",
                "old_value": 3.6,
                "new_value": float("nan"),
                "shift": "晚班",
                "note": "冷却风机A 晚间巡检",
                "simulated_failure": False,
            }
        ],
    )

    # v5：旧接口把 R0009 更正为 Infinity；R0009 是夜班首行，夜班 max=Infinity。
    v5 = copy_rows(v4)
    set_value(v5, "R0009", "inf")
    write_version(
        root,
        5,
        v5,
        corrections=[
            {
                "record_id": "R0009",
                "old_value": 5.9,
                "new_value": float("inf"),
                "shift": "夜班",
                "note": "冷却风机A 夜间巡检",
                "simulated_failure": False,
            }
        ],
    )

    write_current(root, 5)
    return 5


def build_missing(root: str, force: bool) -> int:
    prepare_root(root, force)
    v1 = seed_rows()
    # 夜班首行插入一条历史中不存在的异常记录 R0099=NaN（无任何旧版本可找回）。
    night = v1["night.csv"]
    night.insert(
        0,
        {"record_id": "R0099", "shift": "夜班", "vibration": "nan", "note": "外来异常记录，无历史版本"},
    )
    write_version(root, 1, v1)
    write_current(root, 1)
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="构造 NaN/无穷旧卷演示夹具")
    parser.add_argument("--root", default=os.environ.get("VIBRATION_DATA_ROOT", "data"),
                        help="数据根目录（默认取 VIBRATION_DATA_ROOT 或 ./data）")
    parser.add_argument("--scenario", choices=["recovery", "missing"], default="recovery")
    parser.add_argument("--force", action="store_true", help="重建同名版本目录与 CURRENT")
    args = parser.parse_args()

    root = os.path.abspath(args.root)
    if args.scenario == "recovery":
        current = build_recovery(root, args.force)
        print(f"已构造 recovery 旧卷: {root}（CURRENT=v{current:06d}）")
        print("异常: R0005=NaN@evening.csv(首行), R0009=Infinity@night.csv(首行)")
        print("历史有限读数: R0005 -> v3 的 3.6；R0009 -> v4 的 5.9")
        print("保留的有效更正: R0003=5.8(v2+), R0007=2.0(v3+)")
    else:
        current = build_missing(root, args.force)
        print(f"已构造 missing 旧卷: {root}（CURRENT=v{current:06d}）")
        print("异常: R0099=NaN@night.csv(首行)，v1 为唯一版本，无历史可读")
    print("下一步：启动应用打开该卷；修复版会在启动时自动恢复（recovery 场景发布下一版）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
