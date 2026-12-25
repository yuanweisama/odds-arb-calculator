#!/usr/bin/env bash
# 开**一个**终端窗口跑常驻服务。已经有窗口在跑就不再开。
#
#   tools/serve_win.sh              # 开窗口（已有就提示，不重复开）
#   tools/serve_win.sh --restart    # 先杀掉旧窗口再开新的
#   tools/serve_win.sh --status     # 只看状态
#   tools/serve_win.sh --no-launch  # 只解释"会不会新开窗口"，不真的开
#
# 设计原则（踩过的坑）：
#   以前每次改完代码都 `setsid --fork konsole -e ...` 开一个新窗口，
#   konsole 脱离进程树后 kill 不掉，`--hold` 又把窗口撑住，于是一路堆积。
#   现在用 pidfile 记窗口 pid，重复调用直接拒绝，不再无脑新开。
#
#   2026-12 修正两处"看起来在跑、其实判断错了"的问题：
#     1) 以前用 `pgrep -f oddsarb.main` 找服务进程，**会把调用者自己算进去**
#        （只要命令行里出现过这个词），于是 --status 经常报出两个 pid，
#        其中一个是当前这条命令。现在只认端口和 pidfile，不再全局 pgrep。
#     2) 窗口 pid 记的是 konsole 主进程，但 konsole 有时会被系统换掉；
#        现在同时校验 pidfile + 命令行，两者都对才认为"窗口在跑"。
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PIDFILE="$ROOT/.tmp/serve_win.pid"      # 窗口（konsole）pid
SVC_PIDFILE="$ROOT/.tmp/serve.pid"      # 窗口里那个 uvicorn 的 pid
LOG="$ROOT/.tmp/serve_win.log"
mkdir -p "$ROOT/.tmp"

# 并发保护：两个人（或两个 agent）同时敲命令时，只让一个去开窗口
LOCK="$ROOT/.tmp/serve_win.lock"
exec 9>"$LOCK"
if ! flock -n 9; then
  echo "另一个 serve_win.sh 正在执行，稍后再试。"
  exit 0
fi

_read_pid() {
  local f="$1"
  [ -f "$f" ] || return 1
  local pid; pid="$(cat "$f" 2>/dev/null || true)"
  [ -n "${pid:-}" ] || return 1
  # 只接受纯数字（pidfile 被写坏时不要瞎 kill）
  case "$pid" in
    *[!0-9]*) return 1 ;;
  esac
  echo "$pid"
}

is_running() {
  local pid; pid="$(_read_pid "$PIDFILE")" || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  # 确认这个 pid 确实是我们的窗口，而不是被系统复用了
  ps -o cmd= -p "$pid" 2>/dev/null | grep -qE "konsole.*serve_loop\.sh|bash .*serve_loop\.sh" || return 1
  return 0
}

# 服务进程：先看 pidfile，再用端口兜底。**不用 pgrep -f**（会匹配到调用者自己）。
service_pid() {
  local pid; pid="$(_read_pid "$SVC_PIDFILE")" || true
  if [ -n "${pid:-}" ] && kill -0 "$pid" 2>/dev/null \
     && ps -o cmd= -p "$pid" 2>/dev/null | grep -q "oddsarb.main"; then
    echo "$pid"; return 0
  fi
  # pidfile 不在（老版本起的服务）或进程已换：按端口找
  local port_pid
  port_pid="$(ss -ltnp 2>/dev/null | grep ':8800' | grep -oE 'pid=[0-9]+' | cut -d= -f2 | head -1)"
  if [ -n "${port_pid:-}" ] && ps -o cmd= -p "$port_pid" 2>/dev/null | grep -q "oddsarb.main"; then
    echo "$port_pid"; return 0
  fi
  return 1
}

show_status() {
  if is_running; then
    echo "窗口在跑：pid $(cat "$PIDFILE")"
  else
    echo "窗口没开"
  fi
  local pid
  if pid="$(service_pid)"; then
    echo "服务进程：$pid"
  else
    echo "服务进程：无"
  fi
  if ss -ltn 2>/dev/null | grep -q ':8800'; then
    echo "端口 8800：在监听"
    curl -s --noproxy '*' --max-time 3 http://127.0.0.1:8800/healthz 2>/dev/null && echo
  else
    echo "端口 8800：空闲"
  fi
}

# 已经在跑就直接退出 —— 这是"不要每次重启都新开窗口/标签页"的关键
already_running_notice() {
  echo "窗口已经在跑（pid $(cat "$PIDFILE")），不再开新的。"
  echo "看状态： tools/serve_win.sh --status"
  echo "要重开： tools/serve_win.sh --restart"
}

case "${1:-}" in
  --status)
    show_status
    exit 0
    ;;
  --no-launch)
    # 给 agent 用：想确认"这次调用会不会新开窗口"，但不想真开
    if is_running; then
      already_running_notice
    else
      echo "窗口没开，这次调用会新开一个。"
    fi
    exit 0
    ;;
  --restart)
    if is_running; then
      echo "停掉旧窗口 pid $(cat "$PIDFILE")…"
      kill "$(cat "$PIDFILE")" 2>/dev/null || true
      sleep 2
    fi
    if pid="$(service_pid)"; then
      echo "停掉服务 pid $pid…"
      kill "$pid" 2>/dev/null || true
      sleep 1
    fi
    rm -f "$PIDFILE" "$SVC_PIDFILE"
    ;;
esac

if is_running; then
  already_running_notice
  exit 0
fi

# 已有服务但没窗口（比如上轮的残留）：提醒一下，不擅自 kill
if pid="$(service_pid)"; then
  echo "注意：已经有服务在跑（pid $pid），但没有窗口记录。"
  echo "先确认那个是不是你要的，再决定："
  echo "  tools/serve_win.sh --restart     # 杀掉重开"
  exit 0
fi

# 起窗口。--noclose 不生效时靠 serve_loop.sh 末尾的 read 撑住
# 注意 `9>&-`：flock 的 fd 9 不能被 konsole 继承，否则常驻窗口会一直
# 持有这把锁，之后所有 serve_win.sh 调用都会报"另一个正在执行"。
setsid --fork konsole \
  -p "CustomTitle=赔率监控台" \
  -e bash -lc "exec '$ROOT/tools/serve_loop.sh'" \
  >>"$LOG" 2>&1 9>&- || {
    echo "konsole 起不来，试试在终端里直接跑：" >&2
    echo "  ./tools/serve_loop.sh" >&2
    exit 1
  }

# 记录窗口 pid（konsole 的 -e 子进程是 bash -> serve_loop.sh）
for _ in $(seq 1 20); do
  sleep 0.3
  # 取 konsole 主进程（命令行里有 serve_loop.sh 且以 konsole 开头）
  pid="$(pgrep -f "konsole.*serve_loop.sh" | head -1)"
  [ -n "$pid" ] || pid="$(pgrep -f "bash .*serve_loop.sh" | head -1)"
  if [ -n "${pid:-}" ]; then
    echo "$pid" > "$PIDFILE"
    break
  fi
done

sleep 1
if is_running; then
  echo "窗口已打开（pid $(cat "$PIDFILE")）"
  show_status
else
  echo "窗口好像没起来，日志看这里：$LOG" >&2
  exit 1
fi
