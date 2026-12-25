"""出口代理池：一个文件里多行代理，按名字稳定分配。

为什么需要
----------
用户手上是一组**泰国 IP 池**（`host:port:user:pass`），要求：

1. 配好之后**所有网络请求都走代理**（行情 + 查询 + 下单）
2. 每个账号**固定对到一个 IP**（sticky），不能这次 A 下次 B
3. 密码不能进 config、不能进日志、不能打印出来

所以这个模块只做三件事：读池、按 key 稳定挑一条、把凭证打码。

文件格式（默认 `~/.dsh/proxy_pool`，权限 600，不进仓库）::

    http://user:pass@1.2.3.4:8000
    http://user:pass@1.2.3.5:8000

也接受用户给的那种冒号分隔格式，读进来时统一转成 URL::

    1.2.3.4:8000:user:pass

分配规则
--------
`assign(keys)` 按**排序后的名字顺序轮转**分配（key 排序 → pool[i % n]），所以：

- 同一个名字每次启动都落到同一个 IP（sticky，配置顺序不变就稳定）
- 名字不同就一定错开（池子够大时不重复）—— 这点很关键：
  用哈希会出现两个账号挤到同一个 IP 的情况，而账号隔离靠的就是 IP 不同
- 池子条数变了会重新分配 —— 这是有意的（换池子就该重排）

`for_key(name)` 是单条查询的便捷方法，内部按 `[name]` 轮转，等价于
"只给我一个"；要批量分配请看 `assign()`。

**注意**：这里不做健康检查。哪个代理通了、哪个挂了由
`tools/net_doctor.py` 或调用方自己判断，本模块只负责"挑一个"。
"""

from __future__ import annotations

import json
import os
import re
import zlib
from pathlib import Path
from typing import Iterable
from urllib.parse import urlsplit

DEFAULT_POOL_FILE = "~/.dsh/proxy_pool"

# host:port:user:pass（用户给的格式）—— user/pass 里不能有冒号
_COLON_FORM = re.compile(r"^(?P<host>[^:\s]+):(?P<port>\d{1,5}):"
                         r"(?P<user>[^:\s]+):(?P<pass>[^:\s]+)$")


def mask(proxy: str) -> str:
    """把代理里的密码打码，只留主机和端口。

    >>> mask("http://u:secret@1.2.3.4:8000")
    'http://u:***@1.2.3.4:8000'
    """
    if not proxy:
        return ""
    return re.sub(r"(://[^:/@]+:)[^@]*(@)", r"\1***\2", proxy)


def normalize(line: str) -> str:
    """一行原文 → 代理 URL。认不出来返回空串（调用方跳过）。"""
    s = (line or "").strip()
    if not s or s.startswith("#"):
        return ""
    if "://" in s:
        return s
    m = _COLON_FORM.match(s)
    if m:
        return "http://%s:%s@%s:%s" % (m.group("user"), m.group("pass"),
                                       m.group("host"), m.group("port"))
    # 只有 host:port —— 无认证代理
    if re.match(r"^[^:\s]+:\d{1,5}$", s):
        return "http://" + s
    return ""


def proxy_key(proxy: str) -> str:
    """出口身份（host:port，不含账号密码）。"""
    u = urlsplit(str(proxy or ""))
    if u.hostname:
        return "%s:%s" % (u.hostname.lower(), u.port or "")
    return str(proxy or "")


def bindings_path_for(pool_file: str | Path | None = None) -> Path:
    """账号→出口绑定文件：默认放在代理池文件旁边的 `.bindings.json`。

    只存 `账号名 → host:port`（不含密码），用于重启/改池子顺序后保持
    同一账号长期固定走同一个出口。
    """
    p = Path(str(pool_file or DEFAULT_POOL_FILE)).expanduser()
    return p.with_name(p.name + ".bindings.json")


def load_bindings(path: str | Path | None) -> dict[str, str]:
    """读绑定表；文件不存在/损坏返回空表（自动重新分配并写回）。"""
    if not path:
        return {}
    p = Path(path).expanduser()
    try:
        data = json.loads(p.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items()
            if str(k).strip() and str(v).strip()}


def save_bindings(path: str | Path, bindings: dict[str, str]) -> None:
    """原子写绑定表（权限 600）。写失败抛 OSError，由调用方决定如何处理。"""
    p = Path(path).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(dict(sorted(bindings.items())),
                              ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, p)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


def load(path: str | Path | None = None) -> list[str]:
    """读代理池文件，返回代理 URL 列表（保持文件顺序、去重）。"""
    p = Path(str(path or DEFAULT_POOL_FILE)).expanduser()
    if not p.is_file():
        return []
    out: list[str] = []
    seen: set[str] = set()
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            u = normalize(line)
            if u and u not in seen:
                seen.add(u)
                out.append(u)
    except OSError:
        return []
    return out


class ProxyPool:
    """一组代理 + 稳定分配。

    `enabled=False`（或池子空）时 `for_key()` 一律返回空串 = 直连，
    这样"没配池子"和"配了但为空"行为一致，不会把调用方搞崩。
    """

    def __init__(self, proxies: list[str] | None = None, *,
                 enabled: bool = True) -> None:
        self.proxies = [p for p in (proxies or []) if p]
        self.enabled = bool(enabled) and bool(self.proxies)

    def __len__(self) -> int:
        return len(self.proxies)

    def __bool__(self) -> bool:
        return self.enabled

    @classmethod
    def from_file(cls, path: str | Path | None = None, *,
                  enabled: bool = True) -> "ProxyPool":
        return cls(load(path), enabled=enabled)

    def assign(self, keys, *, exclude: Iterable[str] = ()) -> dict[str, str]:
        """给一批名字分配代理，返回 {名字: 代理}。

        按名字排序后轮转，**保证不同名字尽量落在不同 IP 上**（池子够大就不重复）。
        排序是为了稳定：配置里调换账号顺序不会导致所有人换 IP。
        ``exclude`` 是已经被手写配置占用的出口，优先跳过，避免自动分配撞车。
        """
        if not self.enabled:
            return {k: "" for k in keys}
        ordered = sorted({str(k) for k in keys})
        reserved = {proxy_key(p) for p in (exclude or ()) if p}
        available = [p for p in self.proxies if proxy_key(p) not in reserved]
        if not available:
            available = list(self.proxies)
        return {k: available[i % len(available)]
                for i, k in enumerate(ordered)}

    def assign_bound(self, keys, *, exclude: Iterable[str] = (),
                     bindings: dict[str, str] | None = None
                     ) -> tuple[dict[str, str], dict[str, str]]:
        """按「账号长期绑定同一出口」分配。

        1. 已有绑定且该 IP 仍在池子里、没被手写 proxy 占用 → 原样沿用
           （改池子顺序、加新账号、重启服务都不会让老账号换 IP）；
        2. 新账号 / 绑定的 IP 被删掉 → 从池内剩余有效出口里挑一个未被
           占用的，并写回绑定表；
        3. 返回 `(账号→代理URL, 新绑定表)`，绑定表只存 host:port 不存密码。
        """
        if not self.enabled:
            return {str(k): "" for k in keys}, dict(bindings or {})
        ordered = sorted({str(k) for k in keys})
        stored = {str(k): str(v) for k, v in (bindings or {}).items()
                  if str(k).strip() and str(v).strip()}
        reserved = {proxy_key(p) for p in (exclude or ()) if p}
        by_key: dict[str, str] = {}
        for p in self.proxies:
            by_key.setdefault(proxy_key(p), p)
        result: dict[str, str] = {}
        used: set[str] = set(reserved)
        # 先保留仍有效的历史绑定（一个出口只绑给一个自动账号）
        for k in ordered:
            want = stored.get(k, "")
            if want and want in by_key and want not in used:
                result[k] = by_key[want]
                used.add(want)
        # 其余账号从没被占用的出口挑；池子比账号少时才复用
        avail = [p for p in self.proxies if proxy_key(p) not in used]
        if not avail:
            avail = [p for p in self.proxies if proxy_key(p) not in reserved]
        if not avail:
            avail = list(self.proxies)
        idx = 0
        for k in ordered:
            if k in result:
                continue
            p = avail[idx % len(avail)]
            idx += 1
            result[k] = p
            used.add(proxy_key(p))
        out = dict(stored)
        for k in ordered:
            out[k] = proxy_key(result[k])
        return result, out

    def for_key(self, key: str) -> str:
        """单个名字的代理（池子空/未启用返回空串 = 直连）。"""
        if not self.enabled:
            return ""
        return self.proxies[zlib.crc32(str(key or "").encode("utf-8"))
                            % len(self.proxies)]

    def all(self) -> list[str]:
        return list(self.proxies)

    def masked(self) -> list[str]:
        """给面板看的版本（密码已打码）。"""
        return [mask(p) for p in self.proxies]

    def summary(self) -> dict:
        return {
            "enabled": self.enabled,
            "count": len(self.proxies),
            "proxies": self.masked(),
        }

    def health_check(self, timeout: float = 8.0) -> list[dict]:
        """并发测一下池子里每条能不能用。

        返回 [{proxy: 原样 URL, ok, country, ip, error}]（顺序与池子一致）；
        本地面板按用户要求明文回显代理密码（接口只绑定 127.0.0.1）。
        """
        import httpx  # 延迟导入：本模块其它功能不需要网络
        from concurrent.futures import ThreadPoolExecutor

        targets = list(self.proxies)
        if not targets:
            return []

        def _one(p: str) -> dict:
            row = {"proxy": p, "ok": False, "ip": "", "country": "",
                   "error": ""}
            try:
                with httpx.Client(proxy=p, timeout=timeout,
                                  trust_env=False) as c:
                    r = c.get("http://ip-api.com/json",
                              params={"fields": "status,country,query"})
                d = r.json() if r.text[:1] == "{" else {}
                row["ok"] = bool(d.get("query"))
                row["ip"] = str(d.get("query") or "")
                row["country"] = str(d.get("country") or "")
                if not row["ok"]:
                    row["error"] = "HTTP %d" % r.status_code
            except Exception as e:
                row["error"] = "%s: %s" % (type(e).__name__, str(e)[:80])
            return row

        with ThreadPoolExecutor(max_workers=min(8, len(targets)),
                                thread_name_prefix="proxy-health") as ex:
            return list(ex.map(_one, targets))

    def healthy(self, timeout: float = 6.0) -> list[str] | None:
        """返回当前可用的代理 URL 列表；全部不可用/探测失败返回 None。

        调用方拿到 None 时应保持现有绑定不变（fail-open），避免网络抖动
        把账号出口全清空；只有确实测出部分可用时才用可用子集重绑。
        """
        if not self.enabled:
            return None
        rows = self.health_check(timeout=timeout)
        good = [r["proxy"] for r in rows if r.get("ok")]
        return good or None
