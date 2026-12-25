#!/usr/bin/env bash
# 在**同一个**终端窗口里常驻服务：挂了自动重启，不需要反复开窗口。
#
# 这个脚本是窗口里跑的那个循环。不要直接调用它 —— 用 tools/serve_win.sh。
#
# 行为：
#   1. 起 ./tools/serve.sh（第一次会顺手在浏览器里开面板）
#   2. 它退出（Ctrl+C / 崩了 / 被 kill）后等 2 秒
#   3. 回到第 1 步
#
# 所以想"重载"服务，只要 kill 掉里面的 uvicorn，窗口里会自动拉起来，
# 不用关窗口也不用新开窗口。
#
# **重启不再新开浏览器标签页**：只有这个循环的第一次启动会打开面板，
# 之后的重启都带 --no-browser。以前每 kill 一次就多一个标签页，原因是
# serve.sh 每次都把参数原样传下去，main.py 又无条件 webbrowser.open()。
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
mkdir -p "$ROOT/.tmp"

echo "============================================================"
echo " 赔率套利监控台 · 常驻服务"
echo " 项目: $ROOT"
echo " 重启服务：kill 掉下面的 uvicorn，这里会自动拉起来"
echo " 彻底停止：Ctrl+C"
echo "============================================================"
echo

first=1
while true; do
  if [ $first -eq 1 ]; then
    # 第一次：照常（默认会开面板标签页）
    "$ROOT/tools/serve.sh" "$@"
    first=0
  else
    # 重启：不再开新标签页
    "$ROOT/tools/serve.sh" "$@" --no-browser
  fi
  code=$?
  # 130 = SIGINT（用户按 Ctrl+C）→ 真停
  # 3   = 端口上已经有一个健康的服务（可能是另一个窗口/手动起的）→ 别抢
  # 其它 = 崩了/被 kill（143）→ 当作"要重载"，自动重启
  if [ $code -eq 130 ]; then
    echo
    echo "服务已停止（Ctrl+C）。"
    break
  fi
  if [ $code -eq 3 ]; then
    echo
    echo "端口上已经有一个健康的服务在跑，这个窗口不再重复启动。"
    echo "要接管它：先 ./tools/serve_win.sh --restart"
    break
  fi
  echo
  echo "[$(date +%H:%M:%S)] 服务退出（code=$code），2 秒后自动重启…"
  sleep 2
done

# 让窗口停在这里，用户能看到最后的报错再关
echo "按 Enter 关闭窗口"
read -r _
