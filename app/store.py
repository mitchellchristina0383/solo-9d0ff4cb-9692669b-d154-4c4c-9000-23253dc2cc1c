"""快照式数据存储。

核心设计：每次更正生成一个*新版本目录*（复制全部段 CSV 并改写命中的那一行），
再用原子替换的 ``CURRENT`` 指针发布版本。查询在开始时固定读取一次当前快照
（``Snapshot``），随后无论是段范围（manifest）还是实际 CSV 读数，都来自同一版本，
从而保证"每次查询的读数和段范围须来自同一版"。

并发模型（单进程多线程 / 单 gunicorn worker 多线程）：

* 查询不持写锁，固定快照后只读不可变的版本目录，更正期间照常完成；
* 更正持有写锁串行化，写新目录不触碰旧目录，最后原子发布；
* 更正失败（含模拟失败、校验失败）时清理半成品目录、不发布，旧快照与旧读数原样保留。
"""
from __future__ import annotations

import csv
import json
import math
import os
import shutil
import tempfile
import threading
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .sample_data import COLUMNS, write_seed


class StoreError(Exception):
    """存储层基础异常。"""


class RecordNotFound(StoreError):
    """更正的记录号在当前版本中不存在。"""


class InvalidVibration(StoreError):
    """更正的读数不是有效（有限）数字。"""


class SimulatedFailure(StoreError):
    """按请求模拟的更正失败。"""


def finite_float(value: Any) -> Optional[float]:
    """把 CSV/JSON 中的值解析为有限 float；NaN/±Infinity/不可解析一律返回 ``None``。"""
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def finite_min_max(tokens: Iterable[Any]) -> Tuple[float, float]:
    """只对有限读数求 min/max。

    旧实现把含 NaN 的值直接混入内置 ``min/max``，结果依赖行序（首行为 NaN 时
    整段 min/max 都变成 NaN；含 +Inf 时 max 变成 Infinity），污染 manifest 并
    产生浏览器无法解析的 JSON。这里忽略非有限值；整段都没有有限读数时返回
    ``(nan, nan)`` 占位，交由启动恢复或人工更正处理。
    """
    values = [v for v in (finite_float(t) for t in tokens) if v is not None]
    if not values:
        return float("nan"), float("nan")
    return min(values), max(values)


@dataclass(frozen=True)
class Segment:
    name: str
    filename: str
    path: str
    min_value: float
    max_value: float
    record_count: int

    def disjoint(self, low: float, high: float) -> bool:
        # 段范围若被 NaN/Inf 污染，剪枝判断不可靠：宁可打开该段逐行过滤，
        # 也不能因错误范围把同一班次的正常读数整段漏掉。
        if not (math.isfinite(self.min_value) and math.isfinite(self.max_value)):
            return False
        return self.max_value < low or self.min_value > high


@dataclass(frozen=True)
class Snapshot:
    version: int
    directory: str
    segments: List[Segment]


@dataclass(frozen=True)
class QueryResult:
    version: int
    low: float
    high: float
    hits: List[Dict[str, Any]]
    opened_files: List[str]
    skipped_segments: List[Dict[str, float]]
    considered_segments: List[Dict[str, float]]


@dataclass(frozen=True)
class RecoveryItem:
    """一条异常记录（或一个被污染的段范围）的恢复状态。"""

    record_id: str
    segment: str
    filename: str
    raw_value: str
    # recovered = 已在历史中找到最近有限读数并随修复版发布；
    # unresolved = 历史中找不到有限读数，当前版保持不变。
    status: str
    recovered_value: Optional[float] = None
    source_version: Optional[int] = None
    source_value: Optional[float] = None


@dataclass(frozen=True)
class RecoveryReport:
    """打开数据卷时的异常扫描与历史恢复结果。

    状态机：

    * ``clean``       —— 当前版所有读数与段范围均有限，无需恢复；
    * ``recoverable`` —— 发现异常且每条都能在已发布历史中找到最近有限读数
                         （启动流程随即原子发布修复版，随后状态转为 ``recovered``）；
    * ``recovered``   —— 本次打开已发布修复版：恢复读数与重算段范围同版生效；
    * ``unresolved``  —— 至少一条异常在历史中找不到有限读数，**不写任何新版本**，
                         记录号通过 :meth:`to_dict` / ``GET /api/recovery`` 与网页提示。
    """

    status: str
    current_version: int
    items: List[RecoveryItem]
    published_version: Optional[int] = None
    message: str = ""

    @property
    def recovered(self) -> List[RecoveryItem]:
        return [i for i in self.items if i.status == "recovered"]

    @property
    def unresolved(self) -> List[RecoveryItem]:
        return [i for i in self.items if i.status == "unresolved"]

    def to_dict(self) -> Dict[str, Any]:
        def item_dict(i: RecoveryItem) -> Dict[str, Any]:
            return {
                "record_id": i.record_id,
                "segment": i.segment,
                "filename": i.filename,
                "raw_value": i.raw_value,
                "status": i.status,
                "value": i.recovered_value,
                "source_version": i.source_version,
                "source_value": i.source_value,
            }

        return {
            "status": self.status,
            "current_version": self.current_version,
            "published_version": self.published_version,
            "message": self.message,
            "recovered": [item_dict(i) for i in self.recovered],
            "unresolved": [item_dict(i) for i in self.unresolved],
            "items": [item_dict(i) for i in self.items],
        }


class SnapshotStore:
    def __init__(self, data_root: str) -> None:
        self.data_root = os.path.abspath(data_root)
        self._lock = threading.Lock()
        os.makedirs(os.path.join(self.data_root, "versions"), exist_ok=True)
        if not os.path.exists(os.path.join(self.data_root, "CURRENT")):
            write_seed(self.data_root, version=1)
        self._snapshot = self._load_snapshot(self._read_current_version())
        # 打开已有数据卷时修复历史遗留的 NaN/无穷读数：能从已发布历史找回的，
        # 原子发布一个恢复版；找不到历史的记录只上报记录号，当前版原样保留。
        self._recovery = self._recover_on_open()

    # ------------------------------------------------------------------ 内部
    def _read_current_version(self) -> int:
        with open(os.path.join(self.data_root, "CURRENT"), "r", encoding="utf-8") as f:
            return int(f.read().strip())

    def _load_snapshot(self, version: int) -> Snapshot:
        vdir = os.path.join(self.data_root, "versions", f"v{version:06d}")
        with open(os.path.join(vdir, "manifest.json"), "r", encoding="utf-8") as f:
            manifest = json.load(f)
        if manifest["version"] != version:
            raise StoreError(f"manifest 版本号与目录不一致: {vdir}")
        segments = [
            Segment(
                name=item["name"],
                filename=item["filename"],
                path=os.path.join(vdir, item["filename"]),
                min_value=float(item["min_value"]),
                max_value=float(item["max_value"]),
                record_count=int(item["record_count"]),
            )
            for item in manifest["segments"]
        ]
        return Snapshot(version=version, directory=vdir, segments=segments)

    # ------------------------------------------------------------------ 只读
    def current(self) -> Snapshot:
        """返回当前不可变快照（引用原子可见，无需加锁）。"""
        return self._snapshot

    def recovery_report(self) -> RecoveryReport:
        """最近一次启动恢复 / 更正后复扫的报告（``GET /api/recovery`` 来源）。"""
        return self._recovery

    def get_record(self, record_id: str) -> Optional[Dict[str, Any]]:
        snap = self._snapshot
        for seg in snap.segments:
            for row in self._read_csv(seg.path):
                if row["record_id"] == record_id:
                    row["segment"] = seg.name
                    raw = row["vibration"]
                    value = finite_float(raw)
                    row["raw_vibration"] = raw
                    row["vibration"] = value if value is not None else float("nan")
                    row["finite"] = value is not None
                    return row
        return None

    @staticmethod
    def _read_csv(path: str) -> List[Dict[str, str]]:
        with open(path, "r", newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))

    # ------------------------------------------------------------------ 启动恢复
    def _published_versions(self, before_version: int) -> List[int]:
        """已发布历史版本号（目录名 ``vXXXXXX`` 且严格早于当前版），新→旧排序。"""
        vroot = os.path.join(self.data_root, "versions")
        versions: List[int] = []
        for name in os.listdir(vroot):
            if len(name) == 7 and name.startswith("v") and name[1:].isdigit():
                num = int(name[1:])
                if num < before_version and os.path.isdir(os.path.join(vroot, name)):
                    versions.append(num)
        versions.sort(reverse=True)
        return versions

    def _scan_anomalies(self, snap: Snapshot) -> List[RecoveryItem]:
        """扫描当前版 CSV 中所有非有限 / 不可解析的振动记录。"""
        items: List[RecoveryItem] = []
        for seg in snap.segments:
            for row in self._read_csv(seg.path):
                token = row.get("vibration", "")
                if finite_float(token) is None:
                    items.append(
                        RecoveryItem(
                            record_id=row.get("record_id", ""),
                            segment=seg.name,
                            filename=seg.filename,
                            raw_value=str(token),
                            status="unresolved",
                        )
                    )
        return items

    def _history_filenames(self, version: int) -> List[str]:
        """某历史版本包含的 CSV 文件名（优先用 manifest，缺失则列目录）。"""
        vdir = os.path.join(self.data_root, "versions", f"v{version:06d}")
        manifest_path = os.path.join(vdir, "manifest.json")
        if os.path.exists(manifest_path):
            with open(manifest_path, "r", encoding="utf-8") as f:
                manifest = json.load(f)
            names = [item["filename"] for item in manifest.get("segments", [])]
            if names:
                return names
        return [n for n in os.listdir(vdir) if n.endswith(".csv")]

    def _find_last_finite(
        self, record_id: str, before_version: int
    ) -> Optional[Tuple[int, float]]:
        """从已发布历史（版本新→旧）找回该记录最近一次有限读数。

        历史版本本身也可能含非有限值（污染扩散），遇到时跳过继续找更旧版本；
        同一版本内记录号唯一，命中该记录所在行后即结束本版本搜索。
        """
        for version in self._published_versions(before_version):
            vdir = os.path.join(self.data_root, "versions", f"v{version:06d}")
            for filename in self._history_filenames(version):
                path = os.path.join(vdir, filename)
                if not os.path.exists(path):
                    continue
                for row in self._read_csv(path):
                    if row.get("record_id") != record_id:
                        continue
                    value = finite_float(row.get("vibration", ""))
                    if value is not None:
                        return version, value
                    break  # 本版本该记录是非有限值：不再查同版其他文件，转更旧版本
                else:
                    continue  # 该 CSV 中没有此记录，继续本版本下一个段文件
                break  # 已在本版本命中该记录（非有限），结束本版本搜索
        return None

    def _build_recovery_report(self, snap: Snapshot) -> RecoveryReport:
        """扫描给定快照并为每条异常查找历史来源（只读，不写盘）。"""
        anomalies = self._scan_anomalies(snap)
        if not anomalies:
            # CSV 全部有限但 manifest 段范围被 NaN/Inf 污染时，也需要重算范围。
            range_bad = [
                seg
                for seg in snap.segments
                if not (math.isfinite(seg.min_value) and math.isfinite(seg.max_value))
            ]
            if not range_bad:
                return RecoveryReport(status="clean", current_version=snap.version, items=[])
            items = [
                RecoveryItem(
                    record_id="",
                    segment=seg.name,
                    filename=seg.filename,
                    raw_value="manifest_range",
                    status="recovered",
                )
                for seg in range_bad
            ]
            return RecoveryReport(
                status="recoverable",
                current_version=snap.version,
                items=items,
                message="manifest 段范围含 NaN/无穷值，将按 CSV 有限读数重算段范围",
            )

        resolved: List[RecoveryItem] = []
        unresolved: List[RecoveryItem] = []
        for item in anomalies:
            found = self._find_last_finite(item.record_id, snap.version)
            if found is None:
                unresolved.append(item)
            else:
                source_version, source_value = found
                resolved.append(
                    replace(
                        item,
                        status="recovered",
                        recovered_value=source_value,
                        source_version=source_version,
                        source_value=source_value,
                    )
                )
        items = resolved + unresolved
        if unresolved:
            ids = "、".join(i.record_id or "(空记录号)" for i in unresolved)
            return RecoveryReport(
                status="unresolved",
                current_version=snap.version,
                items=items,
                message=(
                    f"记录 {ids} 在已发布历史中找不到有限读数，当前版本保持不变；"
                    "请在网页更正表单按记录号提交有效读数"
                ),
            )
        return RecoveryReport(
            status="recoverable",
            current_version=snap.version,
            items=items,
            message=f"发现 {len(items)} 条非有限读数，均在已发布历史中找到最近有限读数",
        )

    def _publish_recovery(
        self, base: Snapshot, report: RecoveryReport
    ) -> Snapshot:
        """原子发布恢复版：复制当前版全部段，只替换异常单元格，并重算段范围。

        以**当前版**为基线，因此其他记录后来保存的有效更正（如 R0003=5.8、
        R0007=2.0）原样保留；恢复值只来自历史中该记录最近一次有限读数。
        """
        repairs = {
            item.record_id: item.recovered_value
            for item in report.recovered
            if item.record_id and item.recovered_value is not None
        }
        new_version = base.version + 1
        new_dir = os.path.join(self.data_root, "versions", f"v{new_version:06d}")
        tmp_dir = tempfile.mkdtemp(
            prefix=f".v{new_version:06d}.rec-tmp-",
            dir=os.path.join(self.data_root, "versions"),
        )
        try:
            manifest_segments: List[Dict[str, Any]] = []
            for seg in base.segments:
                rows = self._read_csv(seg.path)
                out_path = os.path.join(tmp_dir, seg.filename)
                out_rows: List[Dict[str, str]] = []
                with open(out_path, "w", newline="", encoding="utf-8") as f:
                    writer = csv.DictWriter(f, fieldnames=COLUMNS)
                    writer.writeheader()
                    for row in rows:
                        row = dict(row)
                        if row["record_id"] in repairs:
                            row["vibration"] = repr(repairs[row["record_id"]])
                        writer.writerow(row)
                        out_rows.append(row)
                new_min, new_max = finite_min_max(r["vibration"] for r in out_rows)
                manifest_segments.append(
                    {
                        "name": seg.name,
                        "filename": seg.filename,
                        "min_value": new_min,
                        "max_value": new_max,
                        "record_count": len(out_rows),
                    }
                )

            manifest = {
                "version": new_version,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "base_version": base.version,
                "recovery": {
                    "kind": "startup_history_recovery",
                    "repaired": [
                        {
                            "record_id": item.record_id,
                            "segment": item.segment,
                            "old_raw_value": item.raw_value,
                            "recovered_value": item.recovered_value,
                            "source_version": item.source_version,
                        }
                        for item in report.recovered
                        if item.record_id
                    ],
                    "range_recomputed": True,
                    "note": (
                        "打开数据卷时从已发布历史为每条异常记录找回最近一次有限读数；"
                        "以当前版为基线，保留其他记录后来保存的有效更正"
                    ),
                },
                "segments": manifest_segments,
            }
            tmp_manifest = os.path.join(tmp_dir, "manifest.json.tmp")
            with open(tmp_manifest, "w", encoding="utf-8") as f:
                json.dump(manifest, f, ensure_ascii=False, indent=2, allow_nan=False)
            os.replace(tmp_manifest, os.path.join(tmp_dir, "manifest.json"))

            os.replace(tmp_dir, new_dir)
            tmp_current = os.path.join(
                self.data_root, f".CURRENT.rec.{os.getpid()}"
            )
            with open(tmp_current, "w", encoding="utf-8") as f:
                f.write(str(new_version))
            os.replace(tmp_current, os.path.join(self.data_root, "CURRENT"))
            return self._load_snapshot(new_version)
        except BaseException:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise

    def _recover_on_open(self) -> RecoveryReport:
        """启动入口：全部异常可找回时发布恢复版；否则原样保留当前版并上报。"""
        snap = self._snapshot
        report = self._build_recovery_report(snap)
        if report.status != "recoverable":
            return report
        new_snap = self._publish_recovery(snap, report)
        # 恢复版与重算范围同版生效：内存快照立即切到恢复版（CURRENT 已原子切换）。
        self._snapshot = new_snap
        repaired = [
            f"{i.record_id}={i.recovered_value}(v{i.source_version})"
            for i in report.recovered
            if i.record_id
        ]
        if repaired:
            message = (
                f"已从已发布历史恢复 {len(repaired)} 条异常读数并发布 "
                f"v{new_snap.version}：{', '.join(repaired)}；段范围已一并重算"
            )
        else:
            message = f"CSV 读数均有限，已按全量读数重算段范围并发布 v{new_snap.version}"
        return RecoveryReport(
            status="recovered",
            current_version=snap.version,
            items=report.items,
            published_version=new_snap.version,
            message=message,
        )

    def query(self, low: float, high: float) -> QueryResult:
        """振动值区间查询。

        先以当前快照中每段的 min/max 做剪枝（不相交的段根本不打开），
        再打开剩余段 CSV 逐行过滤。命中记录、实际打开文件、段范围全部来自同一快照。
        """
        if low > high:
            raise StoreError("查询下限不得大于上限")
        if not (math.isfinite(low) and math.isfinite(high)):
            raise StoreError("查询区间上下限必须是有限数字，不能为 NaN 或无穷大")
        snap = self._snapshot  # 整次查询固定同一版
        hits: List[Dict[str, Any]] = []
        opened_files: List[str] = []
        skipped: List[Dict[str, float]] = []
        considered: List[Dict[str, float]] = []

        for seg in snap.segments:
            seg_info = {
                "name": seg.name,
                "filename": seg.filename,
                "min_value": seg.min_value,
                "max_value": seg.max_value,
            }
            if seg.disjoint(low, high):
                skipped.append(seg_info)
                continue
            considered.append(seg_info)
            opened_files.append(seg.path)
            for row in self._read_csv(seg.path):
                value = finite_float(row["vibration"])
                if value is None:
                    # 遗留异常记录（NaN/Inf/不可解析）已由恢复报告上报；
                    # 有限区间查询不纳入它们，也绝不让整次查询因单行异常失败。
                    continue
                if low <= value <= high:
                    hits.append(
                        {
                            "record_id": row["record_id"],
                            "shift": row["shift"],
                            "vibration": value,
                            "note": row["note"],
                            "segment": seg.name,
                        }
                    )

        hits.sort(key=lambda r: r["record_id"])
        return QueryResult(
            version=snap.version,
            low=low,
            high=high,
            hits=hits,
            opened_files=opened_files,
            skipped_segments=skipped,
            considered_segments=considered,
        )

    # ------------------------------------------------------------------ 更正
    def correct(
        self,
        record_id: str,
        new_value: Any,
        simulate_failure: bool = False,
    ) -> Dict[str, Any]:
        """按记录号更正读数，成功则发布新版本；任何失败都保留旧版本不动。"""
        try:
            new_value = float(new_value)
        except (TypeError, ValueError) as exc:
            raise InvalidVibration(f"读数必须是数字，收到: {new_value!r}") from exc
        if not math.isfinite(new_value):
            # NaN / +Infinity / -Infinity（含 "nan"、"Infinity"、"1e999"、
            # JSON 裸常量等解析路径）一律拒绝：绝不把非有限值写进 CSV。
            raise InvalidVibration(
                f"读数必须是有限数字，不能为 NaN 或无穷大，收到: {new_value!r}"
            )

        record_id = str(record_id).strip()
        if not record_id:
            raise StoreError("记录号不能为空")

        with self._lock:
            base = self._snapshot  # 以当前最新版为基线
            old_value: Optional[float] = None
            old_raw_value: Optional[str] = None
            target_file: Optional[str] = None
            target_shift: Optional[str] = None
            target_note: Optional[str] = None

            for seg in base.segments:
                for row in self._read_csv(seg.path):
                    if row["record_id"] == record_id:
                        old_raw_value = row["vibration"]
                        # 目标可能是历史遗留的 NaN/Inf/脏值：解析不出有限值时记 None，
                        # 原始 token 保留在 old_raw_value / manifest 中。
                        old_value = finite_float(row["vibration"])
                        target_file = seg.filename
                        target_shift = row["shift"]
                        target_note = row["note"]
                        break
                if target_file is not None:
                    break

            if target_file is None:
                raise RecordNotFound(f"当前版本 v{base.version} 中找不到记录 {record_id}")

            new_version = base.version + 1
            new_dir = os.path.join(
                self.data_root, "versions", f"v{new_version:06d}"
            )
            # 半成品放在临时目录，失败整体删除，绝不留下半版本
            tmp_dir = tempfile.mkdtemp(
                prefix=f".v{new_version:06d}.tmp-",
                dir=os.path.join(self.data_root, "versions"),
            )
            try:
                manifest_segments: List[Dict[str, Any]] = []
                for seg in base.segments:
                    rows = self._read_csv(seg.path)
                    out_path = os.path.join(tmp_dir, seg.filename)
                    out_rows: List[Dict[str, str]] = []
                    with open(out_path, "w", newline="", encoding="utf-8") as f:
                        writer = csv.DictWriter(f, fieldnames=COLUMNS)
                        writer.writeheader()
                        for row in rows:
                            if row["record_id"] == record_id:
                                row = dict(row)
                                row["vibration"] = repr(new_value)
                            writer.writerow(row)
                            out_rows.append(row)
                    # 段范围由写出后的全量行重算，且只统计有限读数，
                    # 避免同段遗留的 NaN/Inf 以行序相关的方式污染 min/max。
                    new_min, new_max = finite_min_max(r["vibration"] for r in out_rows)
                    manifest_segments.append(
                        {
                            "name": seg.name,
                            "filename": seg.filename,
                            "min_value": new_min,
                            "max_value": new_max,
                            "record_count": len(rows),
                        }
                    )

                # 模拟失败点：文件已写好但不发布，旧版本保持完好
                if simulate_failure:
                    raise SimulatedFailure(
                        f"已按请求模拟更正失败（记录 {record_id}），未发布新版本"
                    )

                manifest = {
                    "version": new_version,
                    "created_at": None,
                    "base_version": base.version,
                    "correction": {
                        "record_id": record_id,
                        "old_value": old_value,
                        "old_raw_value": old_raw_value,
                        "new_value": new_value,
                        "shift": target_shift,
                        "note": target_note,
                        "simulated_failure": False,
                    },
                    "segments": manifest_segments,
                }

                manifest["created_at"] = datetime.now(timezone.utc).isoformat()
                tmp_manifest = os.path.join(tmp_dir, "manifest.json.tmp")
                with open(tmp_manifest, "w", encoding="utf-8") as f:
                    # allow_nan=False：本应用新写的 manifest 必须是严格 JSON，
                    # 任何非有限值漏网都会让发布失败并清理半成品，而不是再次污染卷。
                    json.dump(manifest, f, ensure_ascii=False, indent=2, allow_nan=False)
                os.replace(tmp_manifest, os.path.join(tmp_dir, "manifest.json"))

                # 原子发布目录与指针
                os.replace(tmp_dir, new_dir)
                tmp_current = os.path.join(
                    self.data_root, f".CURRENT.tmp.{os.getpid()}"
                )
                with open(tmp_current, "w", encoding="utf-8") as f:
                    f.write(str(new_version))
                os.replace(tmp_current, os.path.join(self.data_root, "CURRENT"))

                self._snapshot = self._load_snapshot(new_version)
                # 更正可能基于仍含其他遗留异常的版本：复扫新快照，
                # 让 /api/recovery 与网页横幅反映最新状态（不自动再发布）。
                self._recovery = self._build_recovery_report(self._snapshot)
            except BaseException:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                raise

        return {
            "version": new_version,
            "record_id": record_id,
            "old_value": old_value,
            "old_raw_value": old_raw_value,
            "new_value": new_value,
            "segment": target_shift,
        }
