# 风机振动记录复核（Flask + 本地分段 CSV）

楼宇运维场景：风机振动记录按班次存为本地 CSV 分段文件，网页支持按振动值区间
筛查需复核记录，并按记录号更正读数。

## 功能对照

| 需求 | 实现 |
| --- | --- |
| Flask 读取按班次分段的本地 CSV | `data/versions/vXXXXXX/` 下每个班次一个 CSV（白班/晚班/夜班），启动时自动播种内置样例 |
| 网页填写振动值区间查询 | 首页区间表单 → `GET /api/query?low=&high=`，闭区间过滤 |
| 按记录号更正读数 | 首页更正表单 → `POST /api/correct`，按全局唯一记录号定位并重写所在段 |
| 先按各段当前 min/max 排除不相交段，再读剩余文件 | 查询先读当前快照 `manifest.json` 的段范围做剪枝，只对相交段打开 CSV，响应同时返回剪枝段与实际打开的文件 |
| 列出命中记录和实际打开的文件 | 响应/页面均展示命中记录列表与 `opened_files` 绝对路径 |
| 更正期间查询照常完成 | 查询不持写锁，只读不可变快照目录；更正持写锁且写的是新目录，最后原子发布 |
| 每次查询的读数和段范围来自同一版 | 查询入口固定一次 `Snapshot` 引用，段范围与 CSV 路径都指向同一个不可变版本目录 |
| 内置样例可在更正提交前暂停，试查后再提交或模拟失败 | `scripts/demo.py` 交互模式在提交前暂停；网页表单读取当前值后也可暂停去试查；更正表单含"模拟失败"勾选 |
| 更正失败后仍按旧读数和旧范围查询 | 失败时半成品目录整体清理、`CURRENT` 指针不切换，旧版本目录不可变 |
| 拒绝 NaN/无穷更正 | `correct()` 对 `math.isfinite` 校验，`NaN/±Infinity/1e999/"nan"/"Infinity"/JSON 裸常量` 一律 400，不写 CSV、不发布新版本（`tests/test_recovery.py`） |
| 旧卷启动自动恢复 | 打开数据卷时扫描当前版非有限记录，从已发布历史（新→旧）找回每条记录**最近一次有限读数**，以当前版为基线只替换异常单元格、重算段范围，原子发布恢复版；其他记录后来的有效更正保留；重启后仍可查到 |
| 历史不足提示记录号 | 任一异常找不到历史有限读数时**不写盘、当前版不变**；`GET /api/recovery` 与 `/api/segments.recovery` 返回 `unresolved` 记录号，网页红色横幅列出且可点击填入更正表单人工兜底 |
| 所有 API 响应为严格 JSON | `SafeJSONProvider` 把非有限浮点降级为 `null`；查询对污染段范围 fail-open 不剪枝、跳过异常行，保证同班次正常读数始终可查、浏览器 `response.json()` 不抛错 |
| Docker Compose 启动 | `docker compose up --build`，数据持久化在命名卷 `vibration-data`；`scripts/docker_recovery_demo.sh` 可一键演示旧卷恢复/历史不足 |

## 架构与关键设计

### 快照式版本存储（`app/store.py`）

```
data/
├── CURRENT                  # 纯文本，当前版本号；os.replace 原子切换
└── versions/
    ├── v000001/
    │   ├── manifest.json    # 该版本每段 filename/min_value/max_value/record_count
    │   ├── day.csv
    │   ├── evening.csv
    │   └── night.csv
    ├── v000002/             # 每次更正生成完整新版本（复制全部段 + 改写命中行）
    └── .v000002.tmp-xxxx/   # 更正半成品；失败即删除，绝不发布
```

- **查询一致性**：`SnapshotStore.query()` 开始时读取一次当前 `Snapshot`，随后剪枝用的
  段范围与实际打开的 CSV 同处一个版本目录，不存在"范围是新版、读数是旧版"的错配。
- **并发**：单进程多线程（gunicorn 1 worker × 8 线程）。查询无锁；更正由一把
  `threading.Lock` 串行化。新快照引用是带 GIL 保护的原子赋值，查询线程要么看到
  旧版要么看到新版，永远看不到半成品。
- **更正失败**：所有写入先在临时目录完成；模拟失败/校验失败/异常时删除临时目录，
  `CURRENT` 与旧版本目录完全不动。段 min/max 在新版本中由全量行重算。

### 非有限值防护与旧卷恢复（`app/store.py`）

旧版更正接口曾把 `NaN`/`Infinity` 经 `repr()` 写进 CSV，并把顺序相关的
NaN/Inf min/max 写进 manifest；Python 能读裸 `NaN` JSON，但浏览器
`JSON.parse` 会拒绝，导致网页连同班次正常读数一起渲染失败。现在分三层处理：

1. **入口拒绝**：`correct()` 强制 `math.isfinite`；查询上下限同样校验。
   新写的 manifest 使用 `allow_nan=False`，段范围只按有限读数聚合
   （`finite_min_max`）。
2. **打开即恢复**：`SnapshotStore.__init__` 加载当前快照后执行
   `_recover_on_open()`。扫描当前版 CSV 的异常记录 → 枚举早于当前版的
   `vXXXXXX` 历史目录（新→旧）→ 取每条记录最近一次有限读数（历史中的
   非有限值跳过）。全部可找回时，以**当前版**为基线复制全部段、只替换异常
   单元格并重算范围，走与更正相同的临时目录 + 原子发布流程生成恢复版
   （manifest 含 `recovery` 来源块），内存快照与 `CURRENT` 同步切换。
   因此其他记录后来保存的有效更正不会被回滚，恢复结果重启后依然生效。
3. **历史不足**：只要有一条异常无历史有限读数，就不发布任何新版本
   （当前版逐字节不变），报告 `unresolved` 记录号；网页红横幅提示并支持
   点击记录号直接填表人工更正，更正发布后报告复扫转 `clean`。

读取侧另外保证：污染段范围不参与剪枝（`Segment.disjoint` 对非有限范围
fail-open）、查询跳过不可解析行；`SafeJSONProvider` 保证响应始终是严格 JSON。

完整的故障复现、修复清单、实测证据与余项见
[`RECOVERY_FIX_REPORT.md`](RECOVERY_FIX_REPORT.md)。

### HTTP 接口

| 方法 路径 | 说明 |
| --- | --- |
| `GET /` | 复核页面（查询、更正、段范围总览、恢复提示横幅） |
| `GET /api/query?low=4&high=6` | 区间查询；返回 hits / opened_files / skipped_segments / considered_segments / version；上下限须有限 |
| `GET /api/segments` | 当前版本各段及其 min/max；响应内嵌 `recovery` 恢复报告 |
| `GET /api/recovery` | 打开数据卷的恢复报告：`status`（clean/recoverable/recovered/unresolved）、`recovered`（含来源版本）、`unresolved`（记录号）、`published_version` |
| `GET /api/records/<id>` | 按记录号读取当前值（更正前预览）；异常记录返回 `finite:false`、`vibration:null`、`raw_vibration` 原始 token |
| `POST /api/correct` | body `{record_id, new_value, simulate_failure}`；成功 200，模拟失败 500，记录不存在 404，读数非数字或 NaN/无穷 400 |

所有 JSON 响应均为严格合法 JSON（非有限浮点在序列化层降级为 `null`）。

### 内置样例数据（`app/sample_data.py`）

3 个班次段、12 条记录（R0001–R0012），振动值 2.4–9.1 mm/s，记录号全局唯一。
首次启动且数据目录无 `CURRENT` 时自动写入 v1；挂载卷已有数据时不会覆盖。

## 运行方式

### Docker Compose（交付方式）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

数据保存在命名卷 `vibration-data`；`docker compose down -v` 可清空并恢复样例。

**旧卷恢复演示（题目场景）**——一键脚本会构建镜像、向命名卷注入带 NaN/无穷的
旧卷、启动并走查恢复后查询：

```bash
bash scripts/docker_recovery_demo.sh recovery   # 全部异常可从历史找回
bash scripts/docker_recovery_demo.sh missing    # 历史不足：网页提示 R0099 并演示人工兜底
```

手动步骤等价于：

```bash
docker compose build
docker compose run --rm --entrypoint python vibration-review \
    -I scripts/seed_old_volume.py --root /data --scenario recovery --force
docker compose up -d
python3 -I scripts/recovery_demo.py --base-url http://localhost:8000
# 浏览器打开 http://localhost:8000 查看顶部绿色恢复横幅与恢复后查询
```

### 本地直接运行（无 Docker 时）

```bash
pip install -r requirements.txt
python run_server.py            # 或： flask --app 'app:create_app' run --port 8000
```

### 旧卷夹具与恢复走查（本地）

```bash
# 构造 recovery 旧卷（v1~v5，含 R0005=NaN、R0009=Infinity 及两条有效更正）
python3 -I scripts/seed_old_volume.py --root /tmp/old-volume --scenario recovery --force
# 用与容器相同的 gunicorn 工厂命令启动
VIBRATION_DATA_ROOT=/tmp/old-volume \
  PYTHONPATH=.pylibs:. .pylibs/bin/gunicorn 'app:create_app()' \
  --bind 127.0.0.1:8000 --workers 1 --threads 8
# 另一终端：严格 JSON 走查恢复报告与恢复后查询
python3 -I scripts/recovery_demo.py --base-url http://localhost:8000
# 历史不足场景
python3 -I scripts/seed_old_volume.py --root /tmp/short-history --scenario missing --force
python3 -I scripts/recovery_demo.py --base-url http://localhost:8000 --fix-unresolved R0099=7.7
```

### 内置演示脚本（提交前暂停 / 模拟失败）

```bash
python scripts/demo.py                 # 交互模式：试查后暂停，回车提交 / n 取消
python scripts/demo.py --auto          # 自动成功路径
python scripts/demo.py --auto --fail   # 自动模拟失败路径
```

### 自测

```bash
python -I run_tests.py    # 隔离模式；依赖位于 .pylibs 时也可直接运行（当前 24 项）
# 标准环境等价：PYTHONPATH=. python -m unittest discover -s tests -v
```

## 验证结果（本环境实测）

本轮 NaN/无穷修复的完整证据（故障复现、24 项测试、gunicorn 真实 HTTP、
Node 严格 JSON 解析、jsdom 驱动真实网页的 10/10 与 12/12 交互检查、
Docker 受限说明）见 **[`RECOVERY_FIX_REPORT.md`](RECOVERY_FIX_REPORT.md)**。摘要：

- **自动化测试 24 项全部通过**：原 14 项无回归；新增 `tests/test_recovery.py`
  10 项覆盖非有限更正拦截（8 种形态 + HTTP 裸常量）、旧卷自动恢复与来源选择、
  有效更正保留、段范围重算、重启持久化、最近有限历史优先、历史不足时
  当前版不变 + 记录号上报 + 严格 JSON + 人工更正闭环、干净卷不误触发。
- **与容器同款 gunicorn 27 `'app:create_app()'` 实跑**：非法更正均 400 且版本
  不变；recovery 旧卷启动即发布 v6（R0005→3.6 取自 v3、R0009→5.9 取自 v4，
  R0003=5.8/R0007=2.0 保留，范围 2.4~6.2 / 2.0~7.1 / 5.9~9.1）；重启后
  clean@v6 且 R0005 可查；missing 卷上报 R0099、CURRENT/CSV 字节不变，
  人工更正 R0099→7.7 后闭环。
- **原网页验证**：Node `JSON.parse` 核对全部接口为严格 JSON；jsdom 加载真实
  页面与 `app.js` 驱动横幅/查询/点击记录号/填表更正全流程，recovery 10/10、
  missing 12/12 通过，无脚本错误；原 `scripts/demo.py --auto` 与
  `python run_server.py` 对仓库自带 v3 数据卷均正常。
- 上一轮基线验证（剪枝、跨入跨出、模拟失败、并发一致性等）继续有效，
  详见 git 基线版本与本文件历史说明。

## 未完成项 / 已知限制

1. **本沙箱无 Docker 运行时**（无 docker CLI/守护进程/socket、uid 1001 无
   cap、用户命名空间被禁），未能实际执行 `docker compose build/up`；
   已用与 entrypoint 相同的 gunicorn 命令和同代依赖完成等价端到端验证，
   并提供 `scripts/docker_recovery_demo.sh`，需在有 Docker 的机器上冒烟一次。
2. **前端 DOM 验证使用 jsdom**（执行真实 `app.js` 与页面），未做真实浏览器
   截图/视觉回归。
3. **恢复语义为全有或全无**：一卷中存在无历史的异常记录时不发布自动恢复版、
   当前版不变并提示全部无历史记录号；混合卷需先人工补齐这些记录后重启触发
   整体恢复（详见报告第 4 节）。
4. **单 worker 部署**：版本与写锁是进程内状态，Compose 固定 1 worker + 多线程。
   多副本/多机需要引入文件锁或把版本指针迁到数据库/S3 等共享存储，当前未实现。
5. 更正仅支持振动值字段，不支持新增/删除记录；CSV 解析依赖标准库 `csv`，
   未对缺列、重复记录号等异常格式做专门导入校验；历史找回为线性扫描，
   超大数据卷可加索引。
6. 无鉴权与审计 UI；更正/恢复历史可在各版本 `manifest.json` 的
   `correction`/`recovery` 字段追溯，但没有页面化历史回滚入口。
