"""启动/常驻行为：不重复开窗口、不重复开标签页。

用户明确要求过两件事：

1. **不要每次重启都新开终端窗口**（以前 `setsid --fork konsole` 导致堆积）
2. **重载服务不要多出一个浏览器标签页**

第 1 条在 `tools/serve_win.sh`（pidfile + flock），第 2 条在 `main.py`
（`.tmp/browser_opened` 记一笔）。这里用子进程/临时目录把两条都验一遍，
不需要真的开 konsole 或浏览器。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import pytest

SERVE_WIN = ROOT / "tools" / "serve_win.sh"


def _run(*args, timeout=20):
    return subprocess.run(
        ["bash", str(SERVE_WIN), *args],
        capture_output=True, text=True, timeout=timeout,
        cwd=str(ROOT),
    )


@pytest.mark.skipif(not SERVE_WIN.exists(), reason="没有 serve_win.sh")
def test_serve_win_has_no_launch_mode():
    """`--no-launch` 必须能回答"会不会新开窗口"而不真的开。"""
    r = _run("--no-launch")
    assert r.returncode == 0, r.stderr
    assert ("窗口已经在跑" in r.stdout) or ("会新开一个" in r.stdout)


@pytest.mark.skipif(not SERVE_WIN.exists(), reason="没有 serve_win.sh")
def test_serve_win_status_reports_exactly_one_service_pid():
    """--status 只报一个服务 pid。

    踩过的坑：以前用 `pgrep -f oddsarb.main`，会把正在执行检查命令的
    shell 自己也算进去，于是永远显示两个 pid，其中一个还是调用者。
    """
    r = _run("--status")
    assert r.returncode == 0, r.stderr
    for line in r.stdout.splitlines():
        if line.startswith("服务进程："):
            val = line.split("：", 1)[1].strip()
            if val in ("无", ""):
                continue
            pids = val.split()
            assert len(pids) == 1, "服务进程应该只有一个，实际: %r" % pids
            return
    # 没起服务也算通过（CI 里通常没有常驻服务）


def test_browser_opened_flag_prevents_second_tab(tmp_path, monkeypatch):
    """同一个 URL 第二次启动不再开标签页（等价于"重启不多一个标签"）。"""
    import oddsarb.config as config_mod
    import oddsarb.main as main_mod

    (tmp_path / ".tmp").mkdir()
    monkeypatch.setattr(config_mod, "project_root", lambda: tmp_path)

    opened = []
    monkeypatch.setattr(main_mod, "_open_browser", lambda url, delay=1.5: opened.append(url))

    url = "http://127.0.0.1:8800"
    assert main_mod._already_open(url) is False   # 第一次：没开过
    assert main_mod._already_open(url) is True    # 第二次：已经开过
    # 换端口 = 想新开一个面板，应该重新开
    assert main_mod._already_open("http://127.0.0.1:8899") is False
    assert not opened, "这里只测判断逻辑，不该真的调浏览器"


def test_browser_opened_flag_unreadable_dir_is_safe(tmp_path, monkeypatch):
    """目录不可写时不能抛异常（不能因为记不了标记就起不来）。"""
    import oddsarb.config as config_mod
    import oddsarb.main as main_mod

    monkeypatch.setattr(config_mod, "project_root", lambda: Path("/proc/definitely-not-writable"))
    assert main_mod._already_open("http://127.0.0.1:8800") is False


def test_serve_loop_passes_no_browser_on_restart():
    """serve_loop.sh 的重启分支必须带 --no-browser。"""
    text = (ROOT / "tools" / "serve_loop.sh").read_text(encoding="utf-8")
    assert "--no-browser" in text
    # 第一次仍然允许开（用户首次启动要能看到面板）
    assert "first" in text
