#!/usr/bin/env bash
# 热网监控平台启动脚本
#   ./run.sh            开发模式：后端 8000（仿真数据）+ 前端开发服务器 5173（热更新）
#   ./run.sh prod       单进程：构建前端（如未构建）后由后端在 8000 同时提供页面和 API（仿真数据）
#   ./run.sh scada      SCADA 接入演示：平台以 HEATNET_SOURCE=scada 启动，另起网关模拟器推送数据、执行指令
#                       （额外参数原样传给模拟器，如 ./run.sh scada --local ST13 --serve 8110）
# 常用环境变量：HEATNET_PORT（默认 8000）、HEATNET_DATA_DIR、HEATNET_DB_URL（PostgreSQL）、HEATNET_DEMO=0（生产）
set -euo pipefail
cd "$(dirname "$0")"
MODE="${1:-dev}"
[ $# -gt 0 ] && shift
PORT="${HEATNET_PORT:-8000}"
PIDS=()
cleanup() { for p in "${PIDS[@]:-}"; do [ -n "$p" ] && kill "$p" 2>/dev/null || true; done; }
trap cleanup EXIT INT TERM

need_build() {
  [ ! -f frontend/dist/index.html ] && return 0
  [ -n "$(find frontend/src frontend/index.html -newer frontend/dist/index.html -print -quit 2>/dev/null)" ]
}
build_frontend() {
  if need_build; then
    echo "==> 构建前端"
    (cd frontend && { [ -d node_modules ] || npm ci; } && npm run build)
  fi
}
wait_health() {
  for _ in $(seq 1 90); do
    curl -fsS "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1 && return 0
    sleep 1
  done
  echo "后端 90 秒内未就绪" >&2; return 1
}

case "$MODE" in
  dev)
    (cd backend && exec uvicorn app.main:app --port "$PORT") & PIDS+=($!)
    cd frontend && { [ -d node_modules ] || npm ci; } && API_TARGET="http://127.0.0.1:${PORT}" npm run dev
    ;;
  prod)
    build_frontend
    echo "==> 打开 http://127.0.0.1:${PORT}"
    cd backend && exec uvicorn app.main:app --host "${HEATNET_HOST:-0.0.0.0}" --port "$PORT"
    ;;
  scada)
    build_frontend
    (cd backend && HEATNET_SOURCE=scada exec uvicorn app.main:app --host "${HEATNET_HOST:-0.0.0.0}" --port "$PORT") & PIDS+=($!)
    wait_health
    echo "==> 平台（SCADA 模式）http://127.0.0.1:${PORT}；启动网关模拟器"
    (cd backend && exec python -m gateway_sim --platform "http://127.0.0.1:${PORT}" "$@") & PIDS+=($!)
    wait "${PIDS[0]}"
    ;;
  *)
    echo "用法：./run.sh [dev|prod|scada] [模拟器参数…]" >&2; exit 2
    ;;
esac
