#!/usr/bin/env bash
# 前台启动面板（Ctrl+C 停止）。不要用 nohup/setsid 丢到后台。
#
#   tools/serve.sh                 # 默认 127.0.0.1:8800
#   tools/serve.sh --port 9000
#   tools/serve.sh --host 0.0.0.0 --no-browser
#   tools/serve.sh --reload        # 改代码自动重启（开发用）
#
# 为什么放这里而不是 /tmp：
#   之前把启动脚本丢在 /tmp/start2.sh，被系统清理后服务起不来，而且
#   后台进程没有输出，出问题看不见。前台跑，日志直接打到终端。
#
# 2026-12 补充：把自己的 pid 写到 .tmp/serve.pid，让 serve_win.sh --status
# 和 --restart 能准确找到"窗口里那个服务"，而不是靠 pgrep -f 撞到调用者自己。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
mkdir -p "$ROOT/.tmp"

PY="$ROOT/.venv/bin/python"
if [ ! -x "$PY" ]; then
  echo "没找到 .venv，先建环境：" >&2
  echo "  python3 -m venv .venv" >&2
  echo "  .venv/bin/pip install -r requirements.txt" >&2
  exit 2
fi

# 依赖检查（缺了直接说清楚，别甩 traceback）
"$PY" - <<'PYEOF' || exit 2
import importlib.util, sys
need = {"fastapi": "fastapi", "uvicorn": "uvicorn", "yaml": "PyYAML", "httpx": "httpx[socks]"}
miss = [p for m, p in need.items() if importlib.util.find_spec(m) is None]
if miss:
    print("缺少依赖: " + ", ".join(miss), file=sys.stderr)
    print("  .venv/bin/pip install -r requirements.txt", file=sys.stderr)
    sys.exit(1)
PYEOF

export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONDONTWRITEBYTECODE=1

# 启动信息由 oddsarb.main 统一打印（配置 / 日志路径 / Ctrl+C），这里不再重复刷屏。

# 端口预检：已经有人在监听就别再起第二个（否则 uvicorn 只会报
# "address already in use"，用户看不到真实原因）。用 --force 跳过。
PORT=8800
prev=""
for a in "$@"; do
  case "$prev" in --port) PORT="$a" ;; esac
  case "$a" in --port=*) PORT="${a#--port=}" ;; esac
  prev="$a"
done
if [ "${ODDSARB_FORCE:-0}" != "1" ] && ! printf '%s\n' "$@" | grep -qx -- '--force'; then
  if ss -ltn 2>/dev/null | grep -q ":$PORT "; then
    if curl -s --noproxy '*' --max-time 2 "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1; then
      echo
      echo "端口 $PORT 已经有服务在跑（面板：http://127.0.0.1:$PORT）"
      echo "不重复启动。要看状态： ./tools/serve_win.sh --status"
      echo "要重启：             ./tools/serve_win.sh --restart"
    else
      echo
      echo "端口 $PORT 被占了，但 /healthz 不通（可能是别的程序，或服务卡住了）"
      echo "先看看是谁： ss -ltnp | grep ':$PORT'"
      echo "确认要抢占就加 --force： ./tools/serve.sh --force"
    fi
    # 3 = "端口已被占用"（serve_loop.sh 认这个码，别再每 2 秒重启一次）
    exit 3
  fi
fi

# 不 exec，这样能拿到子进程 pid 并做信号转发（exec 之后就没有 bash 了，
# pidfile 会指到一个不存在的 shell 上）
#
# --no-browser 只给 main.py 用；--force 只是本脚本的开关，不能传给 argparse
child_args=()
for a in "$@"; do
  [ "$a" = "--force" ] && continue
  child_args+=("$a")
done
"$PY" -m oddsarb.main "${child_args[@]}" &
child=$!
echo "$child" > "$ROOT/.tmp/serve.pid"

cleanup() {
  rm -f "$ROOT/.tmp/serve.pid"
}
trap cleanup EXIT

# 用户按 Ctrl+C 时，信号会发给整个前台进程组（bash + uvicorn）。
# uvicorn 收到 SIGINT 通常会"优雅退出 0"，那样 serve_loop.sh 就分不清
# "崩溃重启"和"用户要停"，窗口会陷入开开关关的死循环。
# 所以这里自己记一笔：收到 INT 就一律以 130 退出。
got_int=0
on_int() {
  got_int=1
  kill -TERM "$child" 2>/dev/null || true
}
on_term() {
  kill -TERM "$child" 2>/dev/null || true
}
trap on_int INT
trap on_term TERM HUP

# 等子进程退出。被信号打断时 wait 返回 >128，这里统一取子进程真实退出码
code=0
while :; do
  if wait "$child"; then
    code=0
  else
    code=$?
    # wait 被打断（有 trap 触发）时子进程可能还在，继续等
    if kill -0 "$child" 2>/dev/null; then
      continue
    fi
  fi
  break
done

if [ "$got_int" -eq 1 ]; then
  code=130
fi

exit "$code"
