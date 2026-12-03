#!/usr/bin/env bash
# Docker Compose 恢复演示：注入带 NaN/无穷的"旧卷" → 启动 → 打开卷自动恢复 → HTTP 走查。
#
# 用法（在仓库根目录或 scripts/ 下均可）：
#   bash scripts/docker_recovery_demo.sh recovery
#   bash scripts/docker_recovery_demo.sh missing
#
# 前置：Docker 引擎与 docker compose 插件可用，主机有 curl 与 python3（走查脚本仅用标准库）。
# 说明：
#   * recovery —— 旧卷含 R0005=NaN、R0009=Infinity，历史可找回；容器首次打开即发布恢复版；
#   * missing  —— 旧卷只有 v1 且含无历史的 R0099=NaN；网页/API 提示记录号、当前版不变，
#                 脚本最后通过 API 人工更正 R0099=7.7 演示兜底闭环。
set -euo pipefail

SCENARIO="${1:-recovery}"
cd "$(dirname "$0")/.."

echo "==> [1/5] 构建镜像"
docker compose build

echo "==> [2/5] 向命名卷 vibration-data(/data) 注入 ${SCENARIO} 旧卷"
# 一次性容器复用 compose 的卷与环境变量；覆盖 entrypoint 直接跑夹具脚本。
docker compose run --rm --entrypoint python vibration-review \
    -I scripts/seed_old_volume.py --root /data --scenario "${SCENARIO}" --force

echo "==> [3/5] 启动服务（启动时打开旧卷并自动恢复）"
docker compose up -d

echo "==> [4/5] 等待 http://localhost:8000 就绪"
for i in $(seq 1 30); do
    if curl -fsS http://localhost:8000/api/recovery >/dev/null 2>&1; then break; fi
    sleep 1
done
curl -fsS http://localhost:8000/api/recovery | python3 -m json.tool || true

echo "==> [5/5] 恢复后查询走查（与原网页同一组 API，严格 JSON 解析）"
if [[ "${SCENARIO}" == "missing" ]]; then
    python3 -I scripts/recovery_demo.py --base-url http://localhost:8000 --fix-unresolved R0099=7.7
else
    python3 -I scripts/recovery_demo.py --base-url http://localhost:8000
fi

cat <<'TIP'

演示完成。现在用浏览器打开原网页查看效果：
  http://localhost:8000
  - recovery：顶部绿色横幅列出恢复明细（R0005→3.6 取自 v3、R0009→5.9 取自 v4），
    段范围已重算为有限值；在①中查询 [2,7.1] 可看到晚班全部记录（含恢复的 R0005）。
  - missing ：顶部红色横幅提示记录号 R0099 且当前版不变；点击记录号可直接填表人工更正。

清理：
  docker compose down            # 停止容器，保留命名卷
  docker compose down -v         # 同时删除 vibration-data 卷（下次启动回到内置样例）
TIP
