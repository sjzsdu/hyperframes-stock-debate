# 部署 Agent 提示词 · 谈股论金工作台（容器 + 外置 SAU）

> 把下面整段复制给负责部署的 agent 即可。要求它有部署机 root/sudo 与 docker compose 权限。

---

你负责把「谈股论金」AI 财报视频工作台部署到生产服务器。项目是「主镜像（GitHub Actions 构建）+ 部署侧外置 SAU 发布运行时」两层结构。请严格按以下步骤执行，不要擅自改变架构边界。

## 目标

1. 跑起生产镜像 `sjzsdu/stock-video:latest`（linux/amd64，`docker compose pull` 拉取，无需 docker login）。
2. 在部署机准备外置 SAU 发布运行时并挂载进容器，使发布/登录预检可用。
3. 一次性验证：健康检查、模型清单、发布渠道状态 tool_ready=true。

## 背景知识（必须先读）

- 仓库：`github.com/sjzsdu` 下的 hyperframes-stock-debate（下称「主仓」）。**必须完整克隆，浅克隆会缺基线提交 `e9cddcc`，SAU 导出会失败。**
- 架构红线（ADR-004）：**SAU 绝对不打进镜像**。镜像只含生成链路（Node/HyperFrames、ffmpeg、chromium、tongstock）。SAU 是部署侧外置运行时，升级只换挂载目录、重启容器，不动镜像。
- 容器内 nginx 对外监听 8765，应用固定 `127.0.0.1:8766`——Host/Origin 归一与 CSRF 依赖这一层，**不要改端口**。
- SAU 安装步骤以主仓 `third_party/README.md` 为唯一真源；本文步骤即从中提取，若冲突以仓库文档为准。

## 第一步：准备部署目录与 SAU 运行时

```bash
git clone <主仓地址> stocktalk-src && cd stocktalk-src   # 完整历史，禁止 --depth 1
DEPLOY_DIR=/opt/stocktalk && mkdir -p "$DEPLOY_DIR"
python3 scripts/export_sau_runtime.py --destination "$DEPLOY_DIR/sau"
```

SAU 要求 **Python 3.12（<3.13）**，在部署机装好后：

```bash
uv sync --locked --project "$DEPLOY_DIR/sau"
uv pip install --python "$DEPLOY_DIR/sau/.venv/bin/python" -r runtime/sau-requirements.txt
"$DEPLOY_DIR/sau/.venv/bin/sau" --help   # 冒烟：必须能打印帮助
```

浏览器依赖：镜像内有 `/usr/bin/chromium`；SAU 的 venv 用 patchright/playwright。验证 `$DEPLOY_DIR/sau/.venv/bin/python` 里 playwright 能找到可用浏览器；不行就 `uv run --project "$DEPLOY_DIR/sau" sau` 所用的 python 执行 `playwright install chromium`（装进挂载目录内，不污染系统）。

权限：`chmod -R o-rwx "$DEPLOY_DIR/sau"`（账号数据目录要求私有，理想 0700）。**cookies 是账号资产：持久化、不纳入任何备份归档/问题附件、不跨版本复制（重新登录优先）。**

## 第二步：写运行配置

在 `$DEPLOY_DIR/config.platform.yaml`（注意：YAML 里必须写**展开后的绝对路径**，`$HOME` 不会自动展开）：

```yaml
dialogue:
  provider: oneapi
  options:
    base_url: https://oneapi.wnbgj.com/v1
    api_key_env: ONEAPI_API_KEY
publish:
  account: main                # 所有渠道统一这一个账号
  sau_dir: /opt/sau            # 容器内路径（见 compose 挂载）
  sau_executable: /opt/sau/.venv/bin/sau
```

## 第三步：docker-compose

```yaml
services:
  stock-video:
    image: sjzsdu/stock-video:latest
    ports: ["8765:8765"]
    environment:
      ONEAPI_API_KEY: "<从密钥管理注入，不要写进文件>"
      STOCKTALK_PUBLIC_ORIGIN: "https://<对外域名>"   # 必须与浏览器地址栏完全一致，不带尾斜杠和路径，配错 POST 一律 403
      STOCKTALK_STATE_DIR: /data/state                # 账号进程锁目录，确保可写；所有发布进程必须同一目录
      STOCKTALK_CONFIG: /app/config.platform.yaml
    volumes:
      - stock-video-data:/data
      - ./config.platform.yaml:/app/config.platform.yaml:ro
      - ./sau:/opt/sau          # rw：cookies 会写进来
volumes:
  stock-video-data:
```

`docker compose up -d` 后先看日志确认入口脚本无报错（数据卷属主修正、配置改写）。

## 第四步：验收清单（逐项执行并留证）

1. `curl -s http://127.0.0.1:8765/health` → `{"status":"ok",...}`
2. 容器内 SAU 可达：`docker compose exec stock-video /opt/sau/.venv/bin/sau --help`
3. `curl -s http://127.0.0.1:8765/api/publish/status` → `tool_ready: true`（false = 挂载路径或配置写错，检查 `sau_dir`/`sau_executable` 是否为容器内绝对路径）
4. 浏览器打开 `STOCKTALK_PUBLIC_ORIGIN`，确认 `/api/models` 有对话模型可选
5. 建一条测试任务走通生成（生成不需要 SAU）；`POST /api/preflight` 探活各渠道

## 已知缺口与红线（必须写进交付报告）

- **登录显示缺口（早期记录，已解决）**：容器无显示环境，网页「开始登录」触发的 headed 浏览器在容器里弹不出来，二维码没人扫。首期登录做法：在**宿主机**对挂载目录执行 `sau <平台> login --account main` 把 cookies 写进 `/opt/sau/cookies/`（会立刻被容器读到）；视频号快捷登录依赖 Mac 微信，服务器上不可用。2026-11-30 更新：登录桥已把二维码回传网页（浏览器类走 `qrcode_callback`，B站走 PTY + `qrcode.png`），不再需要 xvfb 或宿主机代扫；宿主机终端命令只作为菜单异常时的兜底。
- **探活超时 ≠ 登录失效**：preflight 超时要重试复核，只有确认失效才重新登录——重新登录会覆盖可能仍有效的 cookie。
- POST 403 优先查 `STOCKTALK_PUBLIC_ORIGIN` 与 Host 是否完全一致，不要改 nginx/CSRF 逻辑来「修」它。
- 不提供远程多人访问；服务是单运营者本机语义。出现 `RECOVERY_REQUIRED` 时，确认旧子进程全部退出后才能 `--ack-recovery` 重启。

交付物：compose 文件、配置文件、上述验收的命令输出、以及「登录缺口」的说明。
