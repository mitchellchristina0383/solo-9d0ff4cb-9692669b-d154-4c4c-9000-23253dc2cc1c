#!/usr/bin/env python3
"""恢复场景 HTTP 走查：模拟原网页依次调用的接口并打印结果。

与 ``static/app.js`` 调用的是同一组 API；所有响应都用**严格 JSON 解析**
（拒绝 NaN/Infinity 裸常量，等价于浏览器 ``response.json()`` / JSON.parse），
因此本脚本通过即说明原网页不会因非有限 token 而整页解析失败。

用法（服务已用 Docker Compose 或 gunicorn 启动在 8000）：
  python3 -I scripts/recovery_demo.py --base-url http://localhost:8000
  python3 -I scripts/recovery_demo.py --base-url http://localhost:8000 --fix-unresolved R0099=7.7

典型配合（本机无 Docker 时，用与容器 entrypoint 相同的 gunicorn 工厂命令）：
  python3 -I scripts/seed_old_volume.py --root /tmp/old-volume --scenario recovery --force
  VIBRATION_DATA_ROOT=/tmp/old-volume PYTHONPATH=.pylibs:. \
      .pylibs/bin/gunicorn 'app:create_app()' --bind 127.0.0.1:8000 \
      --workers 1 --threads 8 --timeout 60
  python3 -I scripts/recovery_demo.py
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from typing import Any, Dict, Optional, Tuple


def strict_loads(text: str) -> Dict[str, Any]:
    def reject_constant(const: str) -> None:
        raise ValueError(f"响应含浏览器 JSON.parse 不接受的常量 {const}")
    return json.loads(text, parse_constant=reject_constant)


def call(method: str, url: str, payload: Optional[dict] = None) -> Tuple[int, Dict[str, Any], str]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            text = resp.read().decode("utf-8")
            return resp.status, strict_loads(text), text
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8")
        try:
            return exc.code, strict_loads(text), text
        except ValueError:
            return exc.code, {"_raw": text}, text


def query(base: str, low: float, high: float, title: str) -> None:
    status, data, _ = call("GET", f"{base}/api/query?low={low}&high={high}")
    print(f"\n=== {title}：GET /api/query?low={low}&high={high}（HTTP {status}，严格 JSON 解析通过）===")
    print(f"快照版本 v{data.get('version')}，命中 {len(data.get('hits', []))} 条：")
    for hit in data.get("hits", []):
        print(f"  - {hit['record_id']} {hit['shift']} {hit['vibration']} mm/s  {hit['note']}")
    print("剪枝段:", ", ".join(
        f"{s['name']}[{s['min_value']}~{s['max_value']}]" for s in data.get("skipped_segments", [])
    ) or "无")


def main() -> int:
    parser = argparse.ArgumentParser(description="旧卷恢复后的网页 API 走查")
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument(
        "--fix-unresolved",
        default=None,
        help="历史不足场景下人工更正，格式 记录号=有限读数，如 R0099=7.7",
    )
    args = parser.parse_args()
    base = args.base_url.rstrip("/")

    status, recovery, _ = call("GET", f"{base}/api/recovery")
    if status != 200:
        print(f"无法连接服务 {base}（HTTP {status}），请先启动应用。", file=sys.stderr)
        return 1

    print("########## ① 打开数据卷的恢复报告 GET /api/recovery ##########")
    print(f"状态: {recovery.get('status')} | 当前版 v{recovery.get('current_version')} | "
          f"发布恢复版: {recovery.get('published_version')}")
    print(f"说明: {recovery.get('message')}")
    for item in recovery.get("recovered", []):
        print(f"  [已恢复] {item['record_id']}（{item['segment']}）{item['raw_value']} "
              f"→ {item['value']}，取自 v{item['source_version']}")
    for item in recovery.get("unresolved", []):
        print(f"  [无历史] {item['record_id']}（{item['segment']}）原始值 {item['raw_value']} "
              f"— 网页应提示该记录号，当前版不变")

    status, segments, _ = call("GET", f"{base}/api/segments")
    print("\n########## ② 段范围总览 GET /api/segments（严格 JSON）##########")
    print(f"版本 v{segments.get('version')}")
    for s in segments.get("segments", []):
        print(f"  - {s['name']} {s['filename']}: min={s['min_value']} max={s['max_value']} "
              f"records={s['record_count']}")

    print("\n########## ③ 恢复后查询（与原网页同一接口）##########")
    query(base, 2.0, 7.1, "晚班全段：被污染的 R0005 与同班次正常读数都应出现")
    query(base, 4.0, 6.0, "常规区间：正常读数查询不受影响")
    query(base, 5.5, 6.0, "跨更正区间：保留的 R0003=5.8 与恢复的 R0009=5.9 均应命中")
    query(base, 7.5, 10.0, "高区间剪枝：只打开夜班，命中 R0011/R0012")

    print("\n########## ④ 非法更正拦截（当前版必须不变）##########")
    for bad in ("NaN", "Infinity", "1e999"):
        status, data, _ = call("POST", f"{base}/api/correct",
                               {"record_id": "R0002", "new_value": bad})
        print(f"  POST R0002 new_value={bad!r} -> HTTP {status} kind={data.get('kind')} error={data.get('error')}")
    status, segments_after, _ = call("GET", f"{base}/api/segments")
    print(f"  非法更正后版本仍为 v{segments_after.get('version')}（应与步骤②一致）")

    if args.fix_unresolved:
        record_id, _, raw_value = args.fix_unresolved.partition("=")
        try:
            value = float(raw_value)
            if value != value or value in (float("inf"), float("-inf")):
                raise ValueError
        except ValueError:
            print(f"--fix-unresolved 需要有限数字，收到 {args.fix_unresolved!r}", file=sys.stderr)
            return 2
        print(f"\n########## ⑤ 历史不足人工兜底：POST /api/correct {record_id} → {value} ##########")
        status, data, _ = call("POST", f"{base}/api/correct",
                               {"record_id": record_id.strip(), "new_value": value})
        print(f"  -> HTTP {status}: {data}")
        status, recovery2, _ = call("GET", f"{base}/api/recovery")
        print(f"  再查 /api/recovery: status={recovery2.get('status')} "
              f"unresolved={[i['record_id'] for i in recovery2.get('unresolved', [])]}")

    print("\n走查完成。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
