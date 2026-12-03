#!/usr/bin/env python3
"""NaN/无穷更正拦截 + 旧卷启动恢复 + 历史不足提示的回归测试。

运行：
  python3 -I run_tests.py
  # 或：PYTHONPATH=. python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from importlib.util import module_from_spec, spec_from_file_location

from app import create_app
from app.store import InvalidVibration, SnapshotStore

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SEED_SCRIPT = os.path.join(ROOT, "scripts", "seed_old_volume.py")

_spec = spec_from_file_location("seed_old_volume_fixture", SEED_SCRIPT)
seed_fixture = module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(seed_fixture)


def strict_json(text: str):
    """模拟浏览器 JSON.parse：遇到 NaN/Infinity 裸常量直接抛错。"""
    def reject_constant(const: str):
        raise ValueError(f"strict JSON rejects {const}")
    return json.loads(text, parse_constant=reject_constant)


def read(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


class NonFiniteCorrectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.join(self.tmp.name, "data")
        self.store = SnapshotStore(self.root)

    def assert_version_unchanged(self, version: int = 1) -> None:
        self.assertEqual(read(os.path.join(self.root, "CURRENT")).strip(), str(version))
        names = sorted(os.listdir(os.path.join(self.root, "versions")))
        self.assertEqual(names, [f"v{version:06d}"])

    def test_store_rejects_all_non_finite_forms(self) -> None:
        for bad in ("NaN", "nan", "NAN", "Infinity", "inf", "-Infinity", "-inf", "1e999"):
            with self.subTest(bad=bad):
                with self.assertRaises(InvalidVibration):
                    self.store.correct("R0003", bad)
                with self.assertRaises(InvalidVibration):
                    self.store.correct("R0003", float(bad) if bad not in ("1e999",) else float("inf"))
        self.assert_version_unchanged()
        self.assertIn("R0003,白班,4.7", read(os.path.join(self.root, "versions", "v000001", "day.csv")))

    def test_http_rejects_non_finite_and_keeps_current(self) -> None:
        app = create_app(data_root=os.path.join(self.tmp.name, "http-data"))
        client = app.test_client()

        resp = client.post("/api/correct", json={"record_id": "R0003", "new_value": "NaN"})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.get_json()["kind"], "invalid_vibration")
        self.assertIn("有限", resp.get_json()["error"])

        # 原始 JSON 中的 NaN 裸常量（Python json 可解析，浏览器/严格客户端不可）
        resp = client.post(
            "/api/correct",
            data='{"record_id": "R0003", "new_value": NaN}',
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.get_json()["kind"], "invalid_vibration")

        # JSON 数字 1e999 解析为 +Inf
        resp = client.post(
            "/api/correct",
            data='{"record_id": "R0003", "new_value": 1e999}',
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)

        seg = client.get("/api/segments").get_json()
        self.assertEqual(seg["version"], 1)
        current = os.path.join(self.tmp.name, "http-data", "CURRENT")
        self.assertEqual(read(current).strip(), "1")

    def test_non_finite_query_bounds_rejected(self) -> None:
        with self.assertRaises(Exception):
            self.store.query(float("nan"), 6.0)
        app = create_app(data_root=self.root)
        client = app.test_client()
        for qs in ("low=nan&high=6", "low=4&high=Infinity"):
            resp = client.get(f"/api/query?{qs}")
            self.assertEqual(resp.status_code, 400, qs)


class OldVolumeRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.join(self.tmp.name, "old-volume")
        seed_fixture.build_recovery(self.root, force=True)

    def test_open_recovers_all_anomalies_and_publishes_repaired_version(self) -> None:
        store = SnapshotStore(self.root)
        report = store.recovery_report()

        self.assertEqual(report.status, "recovered")
        self.assertEqual(report.current_version, 5)
        self.assertEqual(report.published_version, 6)
        self.assertEqual(store.current().version, 6)

        by_id = {i.record_id: i for i in report.recovered}
        self.assertEqual(set(by_id), {"R0005", "R0009"})
        self.assertEqual((by_id["R0005"].recovered_value, by_id["R0005"].source_version), (3.6, 3))
        self.assertEqual((by_id["R0009"].recovered_value, by_id["R0009"].source_version), (5.9, 4))

        v6 = os.path.join(self.root, "versions", "v000006")
        evening = read(os.path.join(v6, "evening.csv"))
        night = read(os.path.join(v6, "night.csv"))
        day = read(os.path.join(v6, "day.csv"))
        # 异常单元格已恢复为有限值
        self.assertIn("R0005,晚班,3.6,", evening)
        self.assertIn("R0009,夜班,5.9,", night)
        self.assertNotIn("nan", evening.splitlines()[1])
        self.assertNotIn("inf", night.lower())
        # 其他记录后来保存的有效更正原样保留（以当前版为基线，不回滚）
        self.assertIn("R0003,白班,5.8,", day)
        self.assertIn("R0007,晚班,2.0,", evening)

        manifest = json.loads(read(os.path.join(v6, "manifest.json")))  # 严格 JSON
        ranges = {s["filename"]: (s["min_value"], s["max_value"]) for s in manifest["segments"]}
        self.assertEqual(ranges["day.csv"], (2.4, 6.2))
        self.assertEqual(ranges["evening.csv"], (2.0, 7.1))
        self.assertEqual(ranges["night.csv"], (5.9, 9.1))
        self.assertEqual(manifest["recovery"]["kind"], "startup_history_recovery")
        self.assertEqual(read(os.path.join(self.root, "CURRENT")).strip(), "6")

        # 恢复后的读数与重算范围一起生效：照常查询
        ids_evening = {h["record_id"] for h in store.query(2.0, 7.1).hits if h["segment"] == "晚班"}
        self.assertEqual(ids_evening, {"R0005", "R0006", "R0007", "R0008"})
        crossing = {h["record_id"] for h in store.query(5.5, 6.0).hits}
        self.assertIn("R0003", crossing)   # 保留的有效更正仍跨入区间
        self.assertIn("R0009", crossing)   # 恢复的夜班读数重新可查
        pruned = store.query(7.5, 10.0)
        self.assertEqual([s["name"] for s in pruned.skipped_segments], ["白班", "晚班"])
        self.assertEqual({h["record_id"] for h in pruned.hits}, {"R0011", "R0012"})

    def test_recovery_persists_across_restart(self) -> None:
        SnapshotStore(self.root)  # 第一次打开：发布 v6
        store2 = SnapshotStore(self.root)  # 模拟重启：CURRENT 已是恢复版
        self.assertEqual(store2.current().version, 6)
        self.assertEqual(store2.recovery_report().status, "clean")
        self.assertEqual(sorted(os.listdir(os.path.join(self.root, "versions"))),
                         [f"v{i:06d}" for i in range(1, 7)])
        result = store2.query(3.5, 3.7)
        self.assertEqual({h["record_id"] for h in result.hits}, {"R0005"})

    def test_recovery_http_endpoint_and_strict_json(self) -> None:
        app = create_app(data_root=self.root)
        client = app.test_client()

        resp = client.get("/api/recovery")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["status"], "recovered")
        self.assertEqual(data["published_version"], 6)
        self.assertEqual({r["record_id"] for r in data["recovered"]}, {"R0005", "R0009"})

        # 网页调用的 /api/segments 与 /api/query 必须是浏览器可解析的严格 JSON，
        # 且段范围全部有限。
        for path in ("/api/segments", "/api/query?low=4&high=6", "/api/query?low=2&high=8"):
            raw = client.get(path).get_data(as_text=True)
            parsed = strict_json(raw)  # 不抛错即通过
            self.assertNotIn("NaN", raw)
            self.assertNotIn("Infinity", raw)
            if path.startswith("/api/segments"):
                self.assertEqual(parsed["version"], 6)
                for seg in parsed["segments"]:
                    self.assertTrue(isinstance(seg["min_value"], (int, float)))

        resp = client.get("/api/query?low=2&high=7.1")
        ids = {h["record_id"] for h in resp.get_json()["hits"]}
        self.assertIn("R0005", ids)
        self.assertIn("R0006", ids)  # 同一班次的正常读数恢复可查


class MostRecentFiniteHistoryTests(unittest.TestCase):
    def test_uses_newest_finite_history_not_seed(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = os.path.join(tmp.name, "volume")
        v1 = seed_fixture.seed_rows()
        seed_fixture.write_version(root, 1, v1)

        v2 = seed_fixture.copy_rows(v1)
        seed_fixture.set_value(v2, "R0005", "3.9")  # 历史中的一次有效更正
        seed_fixture.write_version(root, 2, v2)

        v3 = seed_fixture.copy_rows(v2)
        seed_fixture.set_value(v3, "R0005", "nan")  # 当前版被旧接口污染
        seed_fixture.write_version(root, 3, v3)
        seed_fixture.write_current(root, 3)

        store = SnapshotStore(root)
        report = store.recovery_report()
        self.assertEqual(report.status, "recovered")
        item = report.recovered[0]
        self.assertEqual(item.record_id, "R0005")
        self.assertEqual((item.recovered_value, item.source_version), (3.9, 2))
        self.assertIn("R0005,晚班,3.9,", read(os.path.join(root, "versions", "v000004", "evening.csv")))


class InsufficientHistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.join(self.tmp.name, "short-history")
        seed_fixture.build_missing(self.root, force=True)
        self.night_before = read(os.path.join(self.root, "versions", "v000001", "night.csv"))
        self.versions_before = sorted(os.listdir(os.path.join(self.root, "versions")))

    def test_unresolved_record_reported_and_current_version_untouched(self) -> None:
        store = SnapshotStore(self.root)
        report = store.recovery_report()

        self.assertEqual(report.status, "unresolved")
        self.assertEqual([i.record_id for i in report.unresolved], ["R0099"])
        self.assertEqual(report.published_version, None)
        self.assertIn("R0099", report.message)
        # 当前版不变：CURRENT、版本目录、CSV 字节均未被恢复流程改写
        self.assertEqual(read(os.path.join(self.root, "CURRENT")).strip(), "1")
        self.assertEqual(sorted(os.listdir(os.path.join(self.root, "versions"))), self.versions_before)
        self.assertEqual(
            read(os.path.join(self.root, "versions", "v000001", "night.csv")),
            self.night_before,
        )
        self.assertEqual(store.current().version, 1)
        # 同班次正常读数仍可查询（剪枝对污染范围 fail-open，脏行被跳过）
        result = store.query(7.5, 10.0)
        self.assertEqual({h["record_id"] for h in result.hits}, {"R0011", "R0012"})

    def test_http_surfaces_record_id_with_strict_json_and_manual_fix_closes(self) -> None:
        app = create_app(data_root=self.root)
        client = app.test_client()

        resp = client.get("/api/recovery")
        self.assertEqual(resp.status_code, 200)
        data = strict_json(resp.get_data(as_text=True))
        self.assertEqual(data["status"], "unresolved")
        self.assertEqual([u["record_id"] for u in data["unresolved"]], ["R0099"])

        # 含污染段范围的响应也必须是浏览器可解析的严格 JSON（非有限值降级 null）
        seg_raw = client.get("/api/segments").get_data(as_text=True)
        seg = strict_json(seg_raw)
        self.assertNotIn("NaN", seg_raw)
        night = next(s for s in seg["segments"] if s["filename"] == "night.csv")
        self.assertIsNone(night["min_value"])
        self.assertIsNone(night["max_value"])

        q_raw = client.get("/api/query?low=7.5&high=10").get_data(as_text=True)
        q = strict_json(q_raw)
        self.assertEqual({h["record_id"] for h in q["hits"]}, {"R0011", "R0012"})

        rec_raw = client.get("/api/records/R0099").get_data(as_text=True)
        rec = strict_json(rec_raw)["record"]
        self.assertEqual(rec["record_id"], "R0099")
        self.assertFalse(rec["finite"])
        self.assertIsNone(rec["vibration"])
        self.assertEqual(rec["raw_vibration"], "nan")

        # 人工按记录号提交有限更正：发布 v2，污染被消除
        resp = client.post("/api/correct", json={"record_id": "R0099", "new_value": 7.7})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        body = strict_json(resp.get_data(as_text=True))
        self.assertEqual(body["version"], 2)
        self.assertIsNone(body["old_value"])  # 原异常值经安全 JSON 降级为 null

        recovery = client.get("/api/recovery").get_json()
        self.assertEqual(recovery["status"], "clean")
        seg = client.get("/api/segments").get_json()
        self.assertEqual(seg["version"], 2)
        night = next(s for s in seg["segments"] if s["filename"] == "night.csv")
        self.assertEqual((night["min_value"], night["max_value"]), (5.9, 9.1))

        # 重启后保持修复结果，R0099 可被正常查询
        store2 = SnapshotStore(self.root)
        self.assertEqual(store2.current().version, 2)
        self.assertEqual(store2.recovery_report().status, "clean")
        hits = {h["record_id"] for h in store2.query(7.5, 10.0).hits}
        self.assertEqual(hits, {"R0011", "R0012", "R0099"})


class CleanVolumeTests(unittest.TestCase):
    def test_clean_seed_has_no_recovery_and_no_extra_version(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = SnapshotStore(os.path.join(tmp.name, "data"))
        report = store.recovery_report()
        self.assertEqual(report.status, "clean")
        self.assertEqual(report.items, [])
        self.assertEqual(store.current().version, 1)
        self.assertEqual(
            sorted(os.listdir(os.path.join(tmp.name, "data", "versions"))), ["v000001"]
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
