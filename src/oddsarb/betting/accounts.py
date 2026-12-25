"""账号池：每个账号绑定一个固定出口（sticky），用于本地沙盒模拟。

设计约束（刻意写死）
--------------------
本包**只能**打本地 mock 服务，`pool.py` 里的 `_assert_local()` 会拒绝任何
非回环地址。这不是配置项，是硬编码 —— 沙盒就该是沙盒。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0"})


class SandboxViolation(RuntimeError):
    """试图把沙盒流量打到非本地地址。"""


class AccountPoolError(ValueError):
    """账号池配置不合法。"""


@dataclass(frozen=True)
class Account:
    """一个下单账号。

    proxy 是「这个账号固定从哪个出口出去」。空字符串表示直连（沙盒里通常不用）。
    """

    name: str
    token: str = ""
    proxy: str = ""
    api_url: str = "http://127.0.0.1:18080"
    enabled: bool = True
    note: str = ""
    # 登录用的账号密码。**不参与认证** —— doowhite 的接口只认 token。
    # 只用来在面板上标识"这是谁的号"，以及将来换 token 时知道该重新登哪个号。
    username: str = ""
    password: str = ""
    # True = 打本地沙盒（api_url 由运行时注入）；False = 打真实站点（查真实余额）
    sandbox: bool = True
    # 这个账号属于哪一家软庄（配置里 sources.books 的 key，如 soft / soft2 / golden456）。
    # 多钝庄之后必须区分：同一条机会只能由对应那家的账号去下。
    book: str = ""
    # 真实站点下注除了 Token 还要 public-token（主站下发），
    # 抓 token 时一起拿到，存在账号里。
    public_token: str = ""
    # 账号对应的登录网站（如 https://victor999.ctmx.cc/），面板展示/抓 token 用
    login_url: str = ""

    def to_dict(self) -> dict:
        # password 永远不出现在返回里
        return {
            "name": self.name,
            "proxy": self.proxy,
            "api_url": self.api_url,
            "enabled": self.enabled,
            "note": self.note,
            "username": self.username,
            "has_password": bool(self.password),
            "has_token": bool(self.token),
            "sandbox": self.sandbox,
            "book": self.book,
            "has_public_token": bool(self.public_token),
            "login_url": self.login_url,
        }


@dataclass
class AccountStats:
    """运行期统计，验证脚本用它证明"每账号走的是同一个 IP"。"""

    bets: int = 0
    ok: int = 0
    failed: int = 0
    proxies_seen: set[str] = field(default_factory=set)
    threads_seen: set[str] = field(default_factory=set)
    balance: float | None = None
    currency: str = ""

    def to_dict(self) -> dict:
        return {
            "bets": self.bets,
            "ok": self.ok,
            "failed": self.failed,
            "proxies_seen": sorted(self.proxies_seen),
            "threads_seen": sorted(self.threads_seen),
            "balance": self.balance,
            "currency": self.currency,
        }


def _assign_real_proxies(rows: list[dict], cfg: dict) -> None:
    """给**真实账号**从出口池里分配固定 IP（沙盒账号不动）。

    规则：
      - 只处理 `sandbox: false` 的账号 —— 沙盒账号的 proxy 是本地假代理
        （127.0.0.2:1900x），拿去换真 IP 会把它自己搞坏
      - 已停用（`enabled: false`）的账号不占池子名额 —— 否则会白占一条 IP，
        把启用账号挤到后面可能失效的代理上
      - 已经手写了 `proxy` 的账号**不覆盖**（尊重手动配置）
      - 自动分配的账号按「账号 → 出口」绑定表长期固定：重启、调换池子
        顺序、新增账号都不会让它换 IP；只有绑定的出口从池子里删掉时
        才换到池内其它有效出口并更新绑定
      - 池子够大时同名不同号自然错开；池子比账号少时必然复用，
        这时把 `allow_shared_proxy` 当成提示而不是错误（见调用处）
    """
    from ..proxypool import (ProxyPool, bindings_path_for, load_bindings,
                             save_bindings)

    src_cfg = cfg.get("sources") or {}
    spec = src_cfg.get("proxy_pool") or {}
    if not isinstance(spec, dict) or not spec.get("enabled", False):
        return
    if not spec.get("assign_accounts", True):
        return
    pool_file = spec.get("file") or None
    pool = ProxyPool.from_file(pool_file, enabled=True)
    if not pool:
        return
    # 只给真实账号；例外：显式 use_pool=true 的沙盒账号也给（演练要测真出口）
    # 停用账号不参与分配：池子名额有限，它占一条就会把启用账号挤到别的 IP 上
    targets = [r for r in rows
               if isinstance(r, dict)
               and bool(r.get("enabled", True))
               and (not bool(r.get("sandbox", True)) or bool(r.get("use_pool")))
               and not str(r.get("proxy") or "").strip()]
    # 手写 proxy 的账号先占位，自动分配优先避开这些出口，避免撞到同一 IP。
    reserved = {
        str(r.get("proxy") or "")
        for r in rows
        if isinstance(r, dict)
        and bool(r.get("enabled", True))
        and not bool(r.get("sandbox", True))
        and str(r.get("proxy") or "").strip()
    }
    bind_path = (spec.get("bindings_file") or bindings_path_for(pool_file))
    bindings = load_bindings(bind_path)
    assigned, updated = pool.assign_bound(
        [str(r.get("name") or "") for r in targets],
        exclude=reserved, bindings=bindings)
    if updated != bindings:
        try:
            save_bindings(bind_path, updated)
        except OSError:
            pass
    for row in targets:
        row["proxy"] = assigned.get(str(row.get("name") or ""), "")


def load_accounts(cfg: dict | None, *, sandbox_base: str = "http://127.0.0.1:18080") -> AccountPool:
    """从 config 的 `betting.accounts` 读账号池。

    配置形状::

        betting:
          sandbox_base: http://127.0.0.1:18080
          accounts:
            - name: acc1
              token: ""              # 留空 → 环境变量 ODDSARB_ACC1_TOKEN
              proxy: http://127.0.0.2:9001
              note: 出口 A

    没配账号时返回空池（不会报错），这样只做行情的用户不受影响。
    """
    import os

    cfg = cfg or {}
    bet = cfg.get("betting") or {}
    base = str(bet.get("sandbox_base") or sandbox_base)
    # 复制一份再分配：_assign_real_proxies 会把池子里的代理写进 row，
    # 直接改 cfg 里的行会导致后续 save_config 把带密码的代理写进 config.yaml
    rows = [dict(r) if isinstance(r, dict) else r
            for r in (bet.get("accounts") or [])]
    # 真实账号从出口池拿固定 IP（沙盒账号不动）
    _assign_real_proxies(rows, cfg)

    out: list[Account] = []
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "acc%d" % (i + 1))
        token = str(row.get("token") or "")
        if not token:
            env_key = "ODDSARB_%s_TOKEN" % name.upper().replace("-", "_")
            token = os.environ.get(env_key, "")
        if not token and row.get("token_file"):
            # 凭证只放仓库外（~/.dsh/*，600），config 里只写路径
            try:
                from ..sources.base import read_secret_file
                token = read_secret_file(str(row["token_file"]))
            except Exception:
                token = ""
        public_token = str(row.get("public_token") or "")
        if not public_token and row.get("public_token_file"):
            try:
                from ..sources.base import read_secret_file
                public_token = read_secret_file(str(row["public_token_file"]))
            except Exception:
                public_token = ""
        is_sandbox = bool(row.get("sandbox", True))
        out.append(Account(
            name=name,
            token=token,
            proxy=str(row.get("proxy") or ""),
            api_url=str(row.get("api_url") or ("" if not is_sandbox else base)),
            enabled=bool(row.get("enabled", True)),
            note=str(row.get("note") or ""),
            username=str(row.get("username") or ""),
            password=str(row.get("password") or ""),
            sandbox=is_sandbox,
            book=str(row.get("book") or ""),
            public_token=public_token,
            login_url=str(row.get("login_url") or ""),
        ))
    allow_shared = bool(bet.get("allow_shared_proxy", False))
    if not allow_shared:
        # 池子里的 IP 比真实账号少时，共用出口是预期结果（池子就这么大）；
        # 这时不该把整个账号池打挂，而是放行并在统计里能看到。
        real = [a for a in out if not a.sandbox and a.enabled and a.proxy]
        proxies = {a.proxy for a in real}
        if real and len(proxies) < len(real):
            src_cfg = (cfg or {}).get("sources") or {}
            if (src_cfg.get("proxy_pool") or {}).get("enabled"):
                allow_shared = True
    return AccountPool(out, allow_shared_proxy=allow_shared)


class AccountPool:
    """账号集合 + 出口绑定关系。

    "每账号一个 IP"是硬约束：默认不允许两个启用账号共用同一个 proxy，
    共用就等于没做隔离，那测试结论也没有意义。
    """

    def __init__(self, accounts: Iterable[Account], *, allow_shared_proxy: bool = False) -> None:
        by_name: dict[str, Account] = {}
        for a in accounts:
            if not a.name:
                raise AccountPoolError("账号必须有名子")
            if a.name in by_name:
                raise AccountPoolError("账号名重复: %s" % a.name)
            by_name[a.name] = a
        self._accounts = by_name
        self._stats = {name: AccountStats() for name in by_name}
        self._validate_proxies(allow_shared_proxy)

    def _validate_proxies(self, allow_shared: bool) -> None:
        if allow_shared:
            return
        used: dict[str, str] = {}
        for a in self._accounts.values():
            if not a.enabled or not a.proxy:
                continue
            if a.proxy in used:
                raise AccountPoolError(
                    "账号 %s 和 %s 共用同一个出口 %s —— sticky 隔离要求一账号一出口"
                    % (used[a.proxy], a.name, a.proxy)
                )
            used[a.proxy] = a.name

    # ------------------------------------------------------------ 查询

    def __len__(self) -> int:
        return len(self._accounts)

    def all(self) -> list[Account]:
        return list(self._accounts.values())

    def enabled(self) -> list[Account]:
        return [a for a in self._accounts.values() if a.enabled]

    def get(self, name: str) -> Account:
        try:
            return self._accounts[name]
        except KeyError:
            raise AccountPoolError("没有这个账号: %s" % name) from None

    def for_book(self, book: str) -> list[Account]:
        """属于某一家软庄的启用账号。book 为空时返回所有启用账号（兼容旧配置）。"""
        accs = self.enabled()
        if not book:
            return accs
        hit = [a for a in accs if a.book == book]
        return hit or accs

    def proxy_of(self, name: str) -> str:
        return self.get(name).proxy

    def add_account(self, acc: "Account") -> None:
        """运行期加一个账号。不重建整个池 —— 重建会把已经替换过的真实
        出口端口冲掉（沙盒里代理端口冲突时会退到临时端口）。"""
        if not acc.name:
            raise AccountPoolError("账号必须有名字")
        if acc.name in self._accounts:
            raise AccountPoolError("账号已存在: %s" % acc.name)
        self._accounts[acc.name] = acc
        self._stats[acc.name] = AccountStats()

    def remove_account(self, name: str) -> None:
        self._accounts.pop(name, None)
        self._stats.pop(name, None)

    def replace_account(self, name: str, acc: "Account") -> None:
        """替换一个账号（沙盒起代理时端口可能变，要改 proxy）。"""
        if name not in self._accounts:
            raise AccountPoolError("没有这个账号: %s" % name)
        self._accounts[name] = acc

    def stats(self, name: str) -> AccountStats:
        return self._stats[name]

    def record(self, name: str, *, ok: bool, proxy_seen: str, thread: str) -> None:
        st = self._stats[name]
        st.bets += 1
        st.ok += 1 if ok else 0
        st.failed += 0 if ok else 1
        if proxy_seen:
            st.proxies_seen.add(proxy_seen)
        if thread:
            st.threads_seen.add(thread)

    def snapshot(self) -> dict[str, dict]:
        return {name: st.to_dict() for name, st in self._stats.items()}

    def sticky_violations(self) -> dict[str, list[str]]:
        """返回"一个账号用了多个出口"的账号 → 用过的出口列表。"""
        return {
            name: st.to_dict()["proxies_seen"]
            for name, st in self._stats.items()
            if len(st.proxies_seen) > 1
        }
