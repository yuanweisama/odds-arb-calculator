# Odds Arb Calculator

多软庄 + 平博（Pinnacle）实时赔率匹配与套利计算面板。

- 后端：Python 3.10+ / FastAPI / uvicorn / httpx
- 前端：单页面板，WebSocket 实时推送
- 默认配置：软庄抓取直连；平博与下注账号走 `~/.dsh/proxy_pool` 代理池（无本地 Clash 时平博直连常被 403）

## 下载

```bash
git clone https://github.com/yuanweisama/odds-arb-calculator.git
cd odds-arb-calculator
```

## 安装

```bash
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt

# 可选：跑测试
.venv/bin/pip install pytest

# 可选：面板里自动登录抓 token 需要 Playwright（另占约 700MB）
.venv/bin/pip install playwright
PLAYWRIGHT_BROWSERS_PATH=$PWD/.cache/ms-playwright \
  .venv/bin/playwright install chromium
```

## 配置

```bash
cp config.example.yaml config.yaml
chmod 600 config.yaml
```

`config.example.yaml` 已经按无本地代理的环境配好：

- `sources.fetch_proxy.enabled: false`
- `sources.books.soft` / `soft2` 直连（`direct: true`）
- `sources.books.pinnacle` 使用 `use_pool: true`，从代理池取一条出口（实测部分机房 IP 直连平博会 403；如果你的机器直连可用，可改成 `direct: true`、`use_pool: false`）
- `sources.proxy_pool` 保持开启，读取 `~/.dsh/proxy_pool` 给平博和真实账号分配泰国出口
- `betting.accounts` 默认是空列表；在面板里添加账号，或按模板注释填写
- `betting.live_enabled` 默认 `false`，确认真实下注前请保持关闭
- 面板勾选「真实模式」后会写入 `betting.live_switch_on`，重启时在 `live_enabled: true` 且有可用真实账号的情况下自动恢复；取消勾选后重启保持关闭。自动模拟下注开关同样保存在 config 中，重启保持

凭证和 token 不放进仓库，放到仓库外 `~/.dsh/`（权限 600）：

| 文件 | 用途 |
|---|---|
| `~/.dsh/doowhite_token` | 软庄 soft 行情 token |
| `~/.dsh/victor999_token` | soft2 / victor999 行情 token |
| `~/.dsh/golden456_token`、`~/.dsh/golden456_public_token` | golden456 账号 / soft2 token |
| `~/.dsh/doowhite_accounts.json` | 面板自动登录用账号密码 |
| `~/.dsh/proxy_pool` | 下注侧代理池（一行一条，600 权限） |
| `~/.dsh/proxy_pool.bindings.json` | 账号到出口的 sticky 绑定 |

平博 pb 账号如果需要登录，可在面板里抓取登录会话，文件写到 `~/.dsh/pb_ps3838_session.json`；token 失效时会自动回退到 guest 接口。

## token 自动续期

- 后台每 `betting.token_check_sec`（默认 300 秒）检查一次启用真实账号的 token；查余额或自动下注遇到 401 时也会立即标记失效。
- 失效账号会自动排队重抓：先无头自动登录，失败时面板自动弹出远程浏览器，由用户完成验证码；抓到后自动写盘、验证余额并恢复自动下注。
- 单个账号连续失败 `betting.token_auto_max_attempts`（默认 3）次后暂停自动重抓，账号卡片会显示失败原因，可手动点「抓token」。
- 手动点「抓token」优先于自动队列；取消抓取或手动抓取后，自动重抓队列暂停 `betting.token_auto_pause_sec`（默认 600 秒）并让出抓取会话，可立即重新点抓取，不会再提示“已经有一个抓取任务在跑”。
- 定时检查不包含 `pb`/PS3838 行情账号和沙盒账号。
- 自动真实下注按账号并发执行（同一账号仍串行，避免重复下单），余额预检和下单不再逐账号等待。

## 运行

```bash
# 前台运行（无桌面服务器加 --no-browser）
.venv/bin/python tools/run_server.py --no-browser

# 或
./tools/serve.sh --no-browser
```

默认监听 `127.0.0.1:8800`。远程访问建议用 SSH 隧道：

```bash
ssh -L 8800:127.0.0.1:8800 user@server
# 本地浏览器打开 http://127.0.0.1:8800
```

面板没有登录认证，不要直接暴露公网。

### systemd 常驻（Linux 服务器）

```ini
# /etc/systemd/system/oddsarb.service
[Unit]
Description=Odds Arb Calculator
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=oddsarb
WorkingDirectory=/opt/odds-arb-calculator
Environment=TZ=Asia/Shanghai
Environment=PLAYWRIGHT_BROWSERS_PATH=/opt/odds-arb-calculator/.cache/ms-playwright
ExecStart=/opt/odds-arb-calculator/.venv/bin/python /opt/odds-arb-calculator/tools/run_server.py --host 127.0.0.1 --port 8800 --no-browser
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now oddsarb
curl -s http://127.0.0.1:8800/healthz
```

## 验证

```bash
.venv/bin/python tools/run_server.py --dry-run
.venv/bin/python tools/check_live.py
.venv/bin/python -m pytest tests -q
```

## 注意

- 本项目仅供学习和研究赔率数学，请自行确认所在地区的法律法规和站点条款。
- 不要把 `config.yaml`、`~/.dsh/`、`data/bet_records/`、`logs/`、`.tmp/` 提交到 git。
- 抓取侧直连若在某些网络不可达，可在 `config.yaml` 里给对应数据源单独配置 `proxy`；不影响下注侧代理池。
