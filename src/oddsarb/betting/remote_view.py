"""按需虚拟显示 + 网页版远程浏览器。

只在没有本地 ``DISPLAY`` 时使用：抓 token 的无头自动流程失败后，
启动 Xvfb / openbox / x11vnc / websockify，让 Playwright 的可见浏览器
跑在虚拟显示里，面板再通过 noVNC 把画面嵌进网页。

设计约束
--------
- 不建常驻 systemd 服务：一次抓取结束就全部停掉
- 所有服务只监听 ``127.0.0.1``，WebSocket 由面板的 FastAPI 路由代理，
  且代理路径带随机 token
- 不把 VNC 端口直接暴露到公网
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import signal
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

log = logging.getLogger("oddsarb.remote_view")

RUNTIME_FILE = Path(__file__).resolve().parents[3] / ".tmp" / "remote_view.json"
SCREEN = "1440x900x24"
NOVNC_CANDIDATES = (
    "/usr/share/novnc",
    "/usr/share/noVNC",
    "/usr/share/novnc/web",
    "/opt/novnc",
)
NOVNC_ENTRIES = ("vnc.html", "vnc_lite.html")


def novnc_dir() -> Path | None:
    """返回 noVNC 静态文件目录（含 vnc.html / vnc_lite.html）。"""
    env = os.environ.get("ODDSARB_NOVNC_DIR", "").strip()
    cands = [Path(env)] if env else []
    cands.extend(Path(p) for p in NOVNC_CANDIDATES)
    for p in cands:
        try:
            if not p.is_dir():
                continue
            if any((p / name).is_file() for name in NOVNC_ENTRIES):
                return p
        except OSError:
            continue
    return None


def novnc_entry() -> str:
    """noVNC 入口文件名，优先完整的 vnc.html。"""
    base = novnc_dir()
    if base is None:
        return "vnc.html"
    for name in NOVNC_ENTRIES:
        if (base / name).is_file():
            return name
    return "vnc.html"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _pick_display() -> str:
    """挑一个还没被占用的 X display 号（:90 起，避开桌面常用的 :0/:1）。"""
    for n in range(90, 200):
        if Path("/tmp/.X11-unix/X%d" % n).exists():
            continue
        if Path("/tmp/.X%d-lock" % n).exists():
            continue
        return ":%d" % n
    raise RuntimeError("没有可用的 X display 号")


def _wait_port(port: int, proc: subprocess.Popen, timeout: float = 8.0) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        if proc.poll() is not None:
            return False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                return True
        except OSError:
            time.sleep(0.12)
    return False


def _wait_x_socket(display: str, proc: subprocess.Popen,
                   timeout: float = 8.0) -> bool:
    num = display.lstrip(":")
    sock = Path("/tmp/.X11-unix/X%s" % num)
    t0 = time.time()
    while time.time() - t0 < timeout:
        if proc.poll() is not None:
            return False
        if sock.exists():
            return True
        time.sleep(0.12)
    return False


class RemoteDisplay:
    """一次抓取期间存在的虚拟显示 + VNC/noVNC 后端。"""

    def __init__(self, width: int = 1440, height: int = 900) -> None:
        self.width = int(width)
        self.height = int(height)
        self._lock = threading.RLock()
        self._procs: list[subprocess.Popen] = []
        self._display = ""
        self._vnc_port = 0
        self._ws_port = 0
        self._token = ""
        self._ready = False
        self._error = ""

    # -------------------------------------------------- 对外状态

    @property
    def display(self) -> str:
        return self._display

    @property
    def ws_port(self) -> int:
        return self._ws_port

    @property
    def error(self) -> str:
        return self._error

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "ready": bool(self._ready),
                "url": self._view_url() if self._ready else "",
                "error": self._error,
            }

    def _view_url(self) -> str:
        # noVNC 的 path 参数默认是 websockify；这里指向面板自己的 WS 代理。
        # token 放在路径里，代理路由校验通过后才连接本机 websockify。
        return ("/novnc/%s?autoconnect=true&resize=scale&path="
                "api/bet/harvest/ws/%s" % (novnc_entry(), self._token))

    def ws_port_for(self, token: str) -> int:
        with self._lock:
            if not self._ready or not self._token:
                return 0
            if not token or not secrets.compare_digest(str(token), self._token):
                return 0
            return self._ws_port

    # -------------------------------------------------- 启动 / 停止

    def start(self) -> bool:
        with self._lock:
            if self._ready:
                return True
            self._error = ""
            if not os.environ.get("DISPLAY"):
                self._cleanup_stale()
            xvfb = shutil.which("Xvfb")
            x11vnc = shutil.which("x11vnc")
            websockify = shutil.which("websockify")
            missing = [name for name, exe in (
                ("Xvfb", xvfb), ("x11vnc", x11vnc),
                ("websockify", websockify)) if not exe]
            if novnc_dir() is None:
                missing.append("noVNC")
            if missing:
                self._error = "缺少远程浏览器组件: %s" % ", ".join(missing)
                log.warning(self._error)
                return False
            try:
                display = _pick_display()
            except Exception as e:
                self._error = str(e)
                log.warning("远程浏览器启动失败: %s", e)
                return False

            env = os.environ.copy()
            env.pop("DISPLAY", None)
            try:
                # 1) Xvfb：只监听本机 unix socket，不开放 TCP
                proc = self._spawn(
                    [xvfb, display, "-screen", "0", SCREEN,
                     "-nolisten", "tcp", "-ac"], env)
                if not _wait_x_socket(display, proc):
                    raise RuntimeError("Xvfb 启动失败（%s）" % display)

                xenv = env.copy()
                xenv["DISPLAY"] = display
                # 2) 窗口管理器（可选，但能让 Chromium 窗口正常最大化/聚焦）
                openbox = shutil.which("openbox")
                if openbox:
                    self._spawn([openbox, "--sm-disable"], xenv)

                # 3) x11vnc：只监听 127.0.0.1
                vnc_port = _free_port()
                proc = self._spawn(
                    [x11vnc, "-display", display,
                     "-rfbport", str(vnc_port),
                     "-localhost", "-forever", "-shared", "-nopw",
                     "-quiet", "-noxdamage"], xenv)
                if not _wait_port(vnc_port, proc):
                    raise RuntimeError("x11vnc 启动失败")

                # 4) websockify：只监听 127.0.0.1，把 WebSocket 转给 VNC
                ws_port = _free_port()
                proc = self._spawn(
                    [websockify,
                     "127.0.0.1:%d" % ws_port,
                     "127.0.0.1:%d" % vnc_port], env)
                if not _wait_port(ws_port, proc):
                    raise RuntimeError("websockify 启动失败")

                self._display = display
                self._vnc_port = vnc_port
                self._ws_port = ws_port
                self._token = secrets.token_urlsafe(24)
                self._ready = True
                self._write_runtime()
                log.info("远程浏览器已就绪: display=%s vnc=%d ws=%d",
                         display, vnc_port, ws_port)
                return True
            except Exception as e:
                self._error = str(e)
                log.warning("远程浏览器启动失败: %s", e)
                self.stop()
                return False

    def stop(self) -> None:
        with self._lock:
            self._ready = False
            self._token = ""
            procs = list(reversed(self._procs))
            self._procs = []
            self._display = ""
            self._vnc_port = 0
            self._ws_port = 0
            self._clear_runtime()
            for proc in procs:
                self._terminate(proc)
            # 再给一点时间退出，避免残留占用 display/端口
            deadline = time.time() + 2.0
            for proc in procs:
                if proc.poll() is None and time.time() < deadline:
                    try:
                        proc.wait(timeout=max(0.1, deadline - time.time()))
                    except Exception:
                        pass
            for proc in procs:
                if proc.poll() is None:
                    self._kill(proc)

    # -------------------------------------------------- 进程辅助

    def _spawn(self, cmd: list[str], env: dict[str, str]) -> subprocess.Popen:
        log.info("启动远程显示组件: %s", " ".join(cmd[:3]))
        proc = subprocess.Popen(
            cmd, env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True, start_new_session=True,
        )
        self._procs.append(proc)
        return proc

    @staticmethod
    def _terminate(proc: subprocess.Popen) -> None:
        if proc.poll() is not None:
            return
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass

    @staticmethod
    def _kill(proc: subprocess.Popen) -> None:
        if proc.poll() is not None:
            return
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    # -------------------------------------------------- 残留清理

    def _write_runtime(self) -> None:
        try:
            RUNTIME_FILE.parent.mkdir(parents=True, exist_ok=True)
            RUNTIME_FILE.write_text(json.dumps({
                "display": self._display,
                "vnc_port": self._vnc_port,
                "ws_port": self._ws_port,
                "pids": [p.pid for p in self._procs],
            }), encoding="utf-8")
        except OSError:
            pass

    def _clear_runtime(self) -> None:
        try:
            RUNTIME_FILE.unlink()
        except OSError:
            pass

    def _cleanup_stale(self) -> None:
        """清理上次进程被 kill -9 留下的 Xvfb/x11vnc/websockify。"""
        try:
            data = json.loads(RUNTIME_FILE.read_text(encoding="utf-8"))
        except Exception:
            return
        pids = data.get("pids") or []
        display = str(data.get("display") or "")
        for pid in pids:
            try:
                pid_i = int(pid)
            except (TypeError, ValueError):
                continue
            if pid_i == os.getpid():
                continue
            try:
                cmd = Path("/proc/%d/cmdline" % pid_i).read_bytes().decode(
                    "utf-8", "ignore").replace("\x00", " ")
            except OSError:
                continue
            # 只杀确实是我们启动的组件，避免 pid 复用误伤
            if not any(x in cmd for x in ("Xvfb", "x11vnc", "websockify")):
                continue
            if display and "Xvfb" in cmd and display not in cmd:
                continue
            try:
                os.kill(pid_i, signal.SIGTERM)
            except OSError:
                pass
        self._clear_runtime()
