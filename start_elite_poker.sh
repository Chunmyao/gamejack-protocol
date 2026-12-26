#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
EP_DIR="$ROOT_DIR/third_party/Elite-Poker"

if [[ ! -d "$EP_DIR/backend" || ! -d "$EP_DIR/frontend" ]]; then
  echo "未找到 third_party/Elite-Poker，请先克隆并安装依赖。" >&2
  exit 1
fi

cleanup() {
  echo ""
  echo "正在关闭 Elite-Poker 与 GameJack 桥接..."
  [[ -n "${PID_EP_BE:-}" ]] && kill "$PID_EP_BE" 2>/dev/null || true
  [[ -n "${PID_EP_FE:-}" ]] && kill "$PID_EP_FE" 2>/dev/null || true
  [[ -n "${PID_GJ:-}" ]] && kill "$PID_GJ" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

echo "[1/3] 启动 Elite-Poker Node.js 后端 (:3000)..."
(cd "$EP_DIR/backend" && PORT=3000 node server.js) &
PID_EP_BE=$!

sleep 1

echo "[2/3] 启动 Elite-Poker React GUI 前端 (:5173)..."
(cd "$EP_DIR/frontend" && npm run dev -- --host 127.0.0.1 --port 5173) &
PID_EP_FE=$!

echo "[3/3] 启动 GameJack 语义桥接 (:8765 -> ws://127.0.0.1:3000)..."
"$ROOT_DIR/.venv/bin/python" "$ROOT_DIR/server.py" \
  --game elite_poker \
  --elite-url ws://127.0.0.1:3000 \
  --lobby-name "GameJack Table" &
PID_GJ=$!

echo ""
echo "✅ 全部已启动！按 Ctrl+C 一键停止："
echo "   • Elite-Poker 原生 React 牌桌 GUI: http://127.0.0.1:5173/"
echo "   • GameJack 旁观/直播/调试控制台: http://127.0.0.1:8765/"
echo "   • AI 直连入桌示例: .venv/bin/python ai_driver.py --name AI-Poker --mock --delay 0.8"
echo ""

wait
