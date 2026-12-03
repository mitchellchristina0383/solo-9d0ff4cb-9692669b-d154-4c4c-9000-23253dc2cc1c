# 非有限更正拦截与旧卷启动恢复 —— 修复报告

日期：2026-12-03
范围：风机振动记录复核（Flask + 分段 CSV + 快照式版本存储）

## 1. 问题与根因

需求原文要点：更正接口会把 `NaN` / 无穷大写进 CSV；带这些值的旧卷重启后，
网页连同一班次的正常读数也可能查不到。要求：

1. 拒绝新的非有限更正，拒绝时当前版保持不变；
2. 打开已有数据卷时，从**已发布历史**为每条异常记录找回**最近一次有限读数**，
   保留其他记录后来保存的有效更正；
3. 恢复读数与重算的段范围同版生效，可照常查询/更正，重启后仍能查到；
4. 历史不足时在网页提示记录号，当前版不变；
5. 用 Docker Compose 启动并从原网页演示恢复后查询；
6. 试跑非法更正、旧卷恢复、历史不足，写明修复、验证与余项。

修复前用最小复现确认了完整故障链（脚本 `/tmp/scratch/before_repro.py`，
夹具由 `scripts/seed_old_volume.py` 生成）：

- **写入侧**：`SnapshotStore.correct()` 只做 `float(new_value)`，
  `float("NaN")`、`float("Infinity")`、`float("1e999")`、JSON 裸常量
  `NaN/Infinity` 都能通过；随后 `row["vibration"] = repr(new_value)` 把
  `nan`/`inf`/`-inf` 原样写进新 CSV。实测：
  - `POST /api/correct {"record_id":"R0002","new_value":"NaN"}` → **HTTP 200**，
    `v000002/day.csv` 出现 `R0002,白班,nan,...`；
  - 原始 JSON `"new_value": Infinity` → **HTTP 200**，`v000003/day.csv` 出现 `inf`。
- **范围污染**：更正时 min/max 用内置 `min/max` 混入 NaN/Inf，结果依赖行序：
  异常记录位于段首行且为 NaN 时整段 `min=max=NaN`（夹具晚班 R0005 即此情形）；
  首行为 +Inf 时 `max=Infinity`（夹具夜班 R0009 即此情形）。
  `json.dump` 默认 `allow_nan=True`，manifest 写出 `NaN`/`Infinity` 裸 token。
- **重启后网页整体不可用**：Python 的 `json.load` 能读裸常量，服务端不崩；
  但 `/api/segments`、`/api/query` 响应把污染的段范围（以及异常读数）序列化为
  `{"min_value": NaN, ...}` / `{"max_value": Infinity, ...}`。这不是合法 JSON，
  浏览器 `response.json()`（等价 `JSON.parse`）直接抛错。原前端
  `loadSegments()` 与 `doQuery()` 中 `await resp.json()` 没有解析兜底，
  于是页面停在初始态、查询结果不渲染——**同一班次的正常读数也一起看不到**。
  用 `parse_constant` 抛错的严格解析复现：三个接口均 "browser JSON.parse 失败"。

## 2. 实际修复

### 2.1 写入边界：拒绝一切非有限更正（`app/store.py`）

- `correct()` 在 `float()` 之后增加 `math.isfinite` 校验，
  对 `NaN / +Inf / -Inf` 及字符串 `"nan"`、`"Infinity"`、`"1e999"`、
  JSON 裸常量等所有解析路径抛出 `InvalidVibration`（HTTP 400，
  `kind=invalid_vibration`）。校验在加锁/写盘之前，**不创建版本目录、
  不切换 CURRENT、不改 CSV**，当前版原样保留。
- 查询区间上下限同样要求有限（`store.query` 与 API 400）。
- 更正重算段范围改用新增的 `finite_min_max()`：只统计有限读数，
  杜绝同段遗留 NaN/Inf 以行序相关方式污染新 manifest；新写 manifest 一律
  `json.dump(..., allow_nan=False)`（严格 JSON，漏网非有限值会让发布失败并清理半成品）。
- 更正目标若是历史异常记录，`old_value` 记为 `None` 并新增 `old_raw_value`
  保留 CSV 原始 token，manifest/响应不再携带 NaN。

### 2.2 打开数据卷时的启动恢复（`app/store.py`）

`SnapshotStore.__init__` 加载 CURRENT 快照后立即执行 `_recover_on_open()`：

1. **扫描**当前版每个段 CSV，凡 `finite_float()` 解析不出有限值的记录列为异常
   （覆盖 NaN/Inf 与脏字符串）；同时检测 manifest 段范围的非有限污染。
2. **历史找回**：枚举 `versions/vXXXXXX` 中严格早于当前版的已发布版本
   （新→旧），对每条异常记录取**最近一个有限读数**；历史版本自身的非有限值
   跳过并继续向更旧版本查找。
3. **全部可找回 → 原子发布恢复版** `v{current+1}`：以**当前版全部行**为基线
   复制三个段 CSV，仅替换异常单元格为历史值（`repr(有限float)`），
   用有限读数重算每段 min/max/record_count，manifest 增加 `recovery` 块
   （记录每条记录的旧 token、恢复值、来源版本），经临时目录 + `os.replace`
   原子发布目录与 CURRENT；内存快照同步切到恢复版。因此：
   - 其他记录后来保存的有效更正（夹具中 R0003=5.8、R0007=2.0）原样保留；
   - 恢复读数与重算范围在**同一新版本**生效，满足快照一致性；
   - 恢复结果落盘，重启后 CURRENT 指向恢复版，扫描为 clean，不再重复恢复。
4. **任一记录找不到历史 → 不写任何内容**：不发布新版本、不动 CURRENT/CSV，
   报告 `status="unresolved"` 并列出记录号；这就是"当前版不变"。
   操作员可在网页更正表单按记录号提交有限读数完成人工兜底
   （更正后复扫，报告转 clean；再重启亦稳定）。
5. 恢复报告通过 `RecoveryReport.to_dict()` 暴露：
   - 新接口 `GET /api/recovery`；
   - `GET /api/segments` 响应内嵌 `recovery` 字段。
   状态：`clean / recoverable / recovered / unresolved`。

### 2.3 读取路径的纵深防护（`app/store.py`）

- `Segment.disjoint()`：段范围含非有限值时**不剪枝**（fail-open），
  宁可打开 CSV 逐行过滤，也不会因错误范围漏掉同段正常读数。
- `query()` 对每行用 `finite_float()`，异常行跳过而不是让 `float()` 抛错，
  保证单行异常不影响整次查询。
- `get_record()` 返回 `vibration`（异常时为 NaN）、`finite` 标志与
  `raw_vibration` 原始 token。

### 2.4 API JSON 严格化（`app/__init__.py`）

- 新增 `SafeJSONProvider(DefaultJSONProvider)`，序列化前递归把非有限 float
  降级为 `null`，保证**所有**响应都是浏览器 `JSON.parse` 可解析的严格 JSON；
  异常信息不丢失——记录号/原始 token/来源在 `/api/recovery` 与记录接口中显式给出。

### 2.5 原网页（`templates/index.html` + `static/app.js`）

- 页顶新增恢复横幅 `#recovery-banner`（绿=已自动恢复并发布新版、
  红=历史不足并列出可点击记录号、黄=可恢复待重启）。
- 页面加载即拉 `/api/recovery`；更正提交后刷新横幅。
- 红色横幅中的记录号是链接：点击自动填入更正表单并读取当前值；
  读取异常记录时预览显示"非有限异常值（CSV 原始 token：nan）"，
  更正输入框不被 NaN 污染；提交前校验空值/非有限。
- `fetch`/`json` 解析加了 try/catch 与 `readJson()` 严格解析，
  段表/查询对 `null` 范围与值安全渲染（`—`/`异常`），并做了 HTML 转义。
- 原有查询、剪枝展示、文件列表、更正/模拟失败流程与布局保持不变。

### 2.6 交付与演示工具

- `Dockerfile` 增加 `COPY scripts ./scripts`，使夹具/走查脚本可在容器内使用。
- 新增 `scripts/seed_old_volume.py`（仅标准库）：可重复构造两种旧卷
  （`recovery`：v1 样例 → v2 R0003=5.8 → v3 R0007=2.0 → v4 R0005=NaN
  污染晚班 → v5 R0009=Infinity 污染夜班，CURRENT=5；`missing`：仅 v1 且
  夜班首行有无历史的 R0099=NaN）。
- 新增 `scripts/recovery_demo.py`：用**严格 JSON 解析**走查恢复报告、
  段范围、恢复后各区间查询、非法更正拦截，以及 `--fix-unresolved R0099=7.7`
  人工兜底闭环。
- 新增 `scripts/docker_recovery_demo.sh`：在有 Docker 的机器上一键完成
  构建 → 向命名卷注入旧卷 → `compose up` → 等待 → 走查（recovery/missing）。
- 新增 `tests/test_recovery.py`（10 个用例）；原有 `tests/test_store.py`
  14 个用例全部保留并通过。
- `README.md` 更新功能对照、恢复设计、接口与运行/验证说明。

## 3. 验证结果（本环境实测）

环境：Python 3.11.2、Node v22.23.4；系统 Python 无 Flask/pip，
已按项目既有约定把 `Flask 3.1.3 + gunicorn 27.0.1` 装入 `/workspace/.pylibs`
（gitignored；与 `requirements.txt` 的 `Flask>=3,<4`、`gunicorn>=21.2` 一致，
也是 Docker 镜像内会安装的同代版本）。

### 3.1 自动化测试：24/24 通过

```
$ python3 -I run_tests.py
Ran 24 tests in 0.217s
OK
```

- 原有 14 项（播种/剪枝/跨入跨出/旧版不可变/模拟失败/404/400/并发一致性/HTTP）
  全部仍通过，无回归。
- 新增 10 项：
  - 8 种非有限形态（`NaN/nan/NAN/Infinity/inf/-Infinity/-inf/1e999`）
    存储层全部 `InvalidVibration`，CURRENT 仍 v1、版本目录仅 v000001、CSV 不变；
  - HTTP 字符串 `NaN`、原始 JSON `NaN` 裸常量、`1e999` 均 400
    `kind=invalid_vibration` 且版本不变；非有限查询上下限 400；
  - recovery 夹具启动自动发布 v6：R0005=3.6 来源 v3、R0009=5.9 来源 v4；
    v6 中 R0003=5.8、R0007=2.0 保留；三段范围重算为
    白班 2.4~6.2、晚班 2.0~7.1、夜班 5.9~9.1；manifest 为严格 JSON；
    晚班全段查询命中 4 条、`[5.5,6.0]` 含 R0003 与恢复的 R0009、
    `[7.5,10]` 只开夜班命中 R0011/R0012；
  - **重启持久化**：第二次 `SnapshotStore` 打开同一根目录 → v6、
    报告 clean、无 v7，`[3.5,3.7]` 命中 R0005=3.6；
  - 最近有限值优先：v1 R0005=3.6、v2 有效更正为 3.9、v3 污染为 nan，
    恢复取 **v2 的 3.9** 而非种子 3.6；
  - 历史不足：R0099 唯一异常且无旧版本 → `unresolved`、CURRENT 仍 "1"、
    版本目录与 night.csv 字节不变；`/api/recovery` 与含污染范围的
    `/api/segments`、`/api/query` 均通过严格 JSON 解析；
    人工更正 R0099→7.7 发布 v2 后报告 clean、夜班范围 5.9~9.1，
    重开存储稳定在 v2 且 `[7.5,10]` 命中 R0011/R0012/R0099；
  - 干净播种卷报告 clean 且不产生额外版本。

### 3.2 与容器同款的 gunicorn 真实 HTTP 端到端

用 `docker/entrypoint.sh` 中**完全相同**的工厂命令与参数本地实跑
（`gunicorn 27.0.1 'app:create_app()' --workers 1 --threads 8`），
`VIBRATION_DATA_ROOT` 指向各夹具卷：

- **非法更正**（recovery 服务器，修复后代码）：
  `POST R0002 "NaN"/"Infinity"/"1e999"` 均 `HTTP 400 kind=invalid_vibration`，
  错误文案含"不能为 NaN 或无穷大"；三次拒绝后 `/api/segments` 版本仍为 v6。
- **旧卷恢复**（`/tmp/demo-recovery`，启动前 CURRENT=5）：进程启动即恢复，
  `GET /api/recovery` 返回 `status=recovered, published_version=6`，
  明细 `R0005 nan→3.6(v3)`、`R0009 inf→5.9(v4)`；`/api/segments` v6 范围全部有限；
  `scripts/recovery_demo.py` 用严格 JSON 走查全部查询符合预期
  （`[2,7.1]` 命中 10 条含恢复的 R0005 与同班次 R0006/R0007/R0008；
  `[5.5,6.0]` 命中保留更正 R0003=5.8 与恢复 R0009=5.9；
  `[7.5,10]` 剪枝白班/晚班只开 night.csv）。
- **重启也能查到**：杀掉 gunicorn 后以同一数据根再次启动，
  `/api/recovery` 为 `clean / current_version=6`，
  `/api/query?low=3.5&high=3.7` 命中 `[('R0005', 3.6)]`。
- **历史不足**（`/tmp/demo-missing`）：`/api/recovery` 返回
  `unresolved`，`unresolved=[R0099]`，message 明确"当前版本保持不变"；
  `/api/segments` 夜班 min/max 经安全 provider 输出 `null`（严格 JSON）；
  高区间查询仍命中正常的 R0011/R0012；
  `recovery_demo.py --fix-unresolved R0099=7.7` 经 API 人工兜底 →
  `HTTP 200 version=2 old_value=null old_raw_value='nan'`，
  再查恢复报告 `clean`。
- **浏览器解析路径核对**：用 Node 22 原生 `fetch` + 真实 `JSON.parse`
  （与浏览器 `response.json()` 同一严格解析器）请求全部页面接口，
  全部 `JSON.parse OK` 且无裸 `NaN/Infinity` token；`GET /` 200 且含
  `recovery-banner`，`/static/app.js` 200 且含 `loadRecovery`。
- **原网页逻辑 DOM 级验证（jsdom 31 加载真实 HTTP 页面并执行真实 app.js）**：
  - recovery 服务器（8003）：**10/10 通过**——绿色横幅文案含
    "自动恢复 2 条…发布为 v6…R0005：nan → 3.6（取自 v3）；R0009：inf → 5.9（取自 v4）"；
    段表 v6 三行；页面按钮驱动 `[2,7.1]` 命中 10 条且含 R0005/3.6/R0006；
    `[7.5,10]` 命中 R0011/R0012、剪枝与打开文件列表正确；无未捕获脚本错误。
  - missing 服务器（8002）：**12/12 通过**——红色横幅显示
    "…找不到任何有限读数，**当前版本保持不变**：R0099…"且记录号链接存在；
    污染夜班范围渲染为 `—`；点击 R0099 链接后预览显示
    "非有限异常值（CSV 原始 token：nan）"且数值输入框为空；
    在原表单填入 7.7 点"确认提交更正"→ 提示"更正成功并已发布 v2：
    R0099 异常值(nan) → 7.7（夜班）"，横幅消失（clean）；
    再查 `[7.5,10]` 命中 3 条含 R0099；无未捕获脚本错误。
- **无回归的原演示**：全新干净卷上 `python3 -I scripts/demo.py --auto`
  完整走通 R0003 4.7→5.8 发布 v2、跨入 `[5.5,6.0]`（命中 R0003/R0007/R0009）、
  段范围正确。
- **项目自带启动器**：`python3 -I run_server.py` 对仓库自带 `/workspace/data`
  （CURRENT=3 的干净卷）启动正常：`/api/segments` 返回 v3
  （白班 2.4~6.2、晚班 2.0~7.1、夜班 5.9~9.1）、recovery=clean、
  `/` 与 `/static/app.js` 均 200。

### 3.3 Docker Compose 执行情况（如实说明）

本沙箱**没有 Docker**：`which docker/docker-compose` 无二进制、
无 `/var/run/docker.sock`、无 dockerd/podman/nerdctl，当前用户 uid=1001
无 cap、`unshare -U` 被拒（无法 rootless 起守护进程），也无 apt 源/root。
因此无法在本次环境实际执行 `docker compose build/up`。已完成的等价验证：

- 用与 `docker/entrypoint.sh` 相同的 gunicorn 27 + `'app:create_app()'`
  工厂、1 worker/8 threads 实跑全部场景；依赖版本与镜像内
  `requirements.txt`（Flask 3.x、gunicorn 27）一致；
- 核对 `Dockerfile`（新增 `COPY scripts ./scripts` 后所有 COPY 源路径均存在）、
  `docker-compose.yml`（构建 `.`、端口 8000、`VIBRATION_DATA_ROOT=/data`、
  命名卷 `vibration-data`）与 entrypoint 命令；
- 提供一键脚本 `scripts/docker_recovery_demo.sh`，在有 Docker 的机器上
  可直接复现题目要求的 Compose 演示：

```bash
bash scripts/docker_recovery_demo.sh recovery   # 旧卷恢复 + 网页查询走查
bash scripts/docker_recovery_demo.sh missing    # 历史不足提示 + 人工兜底
# 然后浏览器打开 http://localhost:8000 查看横幅与查询
```

手动等价命令：

```bash
docker compose build
docker compose run --rm --entrypoint python vibration-review \
    -I scripts/seed_old_volume.py --root /data --scenario recovery --force
docker compose up -d
python3 -I scripts/recovery_demo.py --base-url http://localhost:8000
# 浏览器打开 http://localhost:8000
```

## 4. 余项 / 已知限制

1. **未在本环境真正跑 Docker Compose**（环境无容器运行时与权限，见 3.3）。
   代码路径已用同款 gunicorn 命令与同代依赖充分验证；需在有 Docker 的环境
   执行一次 `bash scripts/docker_recovery_demo.sh recovery` 做容器冒烟
   （预期与 3.2 的本地 gunicorn 结果一致：启动即发布 v6、网页绿横幅、查询恢复）。
2. 前端用 jsdom 加载真实页面与真实 `app.js` 完成了交互级验证，但未用
   真实浏览器/截图做视觉确认；CSS 横幅与响应式未做像素级检查。
3. 恢复发布采用**全有或全无**语义：一卷中只要有一条异常在历史中找不到有限
   读数，就不发布自动恢复版、当前版完全不动，页面列出全部无历史记录号；
   可恢复的其他记录会在操作员人工补齐无历史记录（或逐条有效更正）后，
   于下次启动时一并自动恢复。这是对"找不到历史读数时……当前版不变"的
   严格实现；若后续希望"可恢复的先恢复、不可恢复的挂起提示"的部分提交
   语义，需要再调整事务边界与前端状态。
4. 历史找回目前线性扫描各历史版本 CSV（演示规模 12 条 × 数版本，毫秒级）；
   若版本/记录量很大，可改为维护 record_id→版本值的索引或利用 manifest
   correction 链。
5. 既有架构限制不变：Compose 固定 1 worker 多线程，版本与写锁为进程内状态，
   多副本/多机需文件锁或共享存储；无鉴权与页面化历史回滚。
6. 本环境为验证而安装的 `/workspace/.pylibs`（8.1 MB，已被 `.gitignore`
   忽略）不属于交付代码；容器构建仍按 `requirements.txt` 安装。
7. 未创建 git commit（用户未要求）；所有改动均在工作区。
