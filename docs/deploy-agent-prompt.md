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
# 选题池（/api/topics）依赖 tongstock 新闻库；镜像只带 CLI 二进制、不带数据。
# 若 compose 里只读挂载了宿主 ~/.tongstock，解开下面两行让 tongstock 只读库、不联网写入：
# topics:
#   consistency: cache_only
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
      # 可选：容器内 HOME=/data，tongstock 数据在 /data/.tongstock。空卷时选题池会报
      # insufficient_data。复用宿主已同步的新闻库时写绝对路径（YAML 不展开 ~），并配合
      # 配置里的 topics.consistency: cache_only；不挂就让容器自己联网同步。
      # - /Users/<宿主用户>/.tongstock:/data/.tongstock:ro
volumes:
  stock-video-data:
```

`docker compose up -d` 后先看日志确认入口脚本无报错（数据卷属主修正、配置改写）。

## 第四步：验收清单（逐项执行并留证）

1. `curl -s http://127.0.0.1:8765/health` → `{"status":"ok",...}`
2. 容器内 SAU 可达：`docker compose exec stock-video /opt/sau/.venv/bin/sau --help`
3. `curl -s http://127.0.0.1:8765/api/publish/status` → `tool_ready: true`（false = 挂载路径或配置写错，检查 `sau_dir`/`sau_executable` 是否为容器内绝对路径）
   `tool_ready` 只验证 CLI 可达，**还须执行浏览器冒烟**：
   ```bash
   docker compose exec -T --user 10001:10001 \
     -e HOME=/data -e XDG_CONFIG_HOME=/data/.config -e XDG_CACHE_HOME=/data/.cache \
     stock-video /opt/sau/.venv/bin/python /app/runtime/sau_browser.py check \
     --sau-dir /opt/sau --browser-path /usr/bin/chromium
   ```
   三组 `ok:true` 才算运行环境通过；失败保留完整 stderr。此检查不读取 cookie，也不访问第三方平台。
4. 浏览器打开 `STOCKTALK_PUBLIC_ORIGIN`，确认 `/api/models` 有对话模型可选
5. 建一条测试任务走通生成（生成不需要 SAU）；`POST /api/preflight` 探活各渠道
6. `curl -s http://127.0.0.1:8765/api/topics` 应返回非空 `items`；若 503 `TONGSTOCK_UNAVAILABLE`
   且带 `status='insufficient_data'`，说明容器内 tongstock 库缺数据或关联（**不是「今天没新闻」**）。
   空卷首次初始化必须按顺序执行（缺名录时 reindex 会报「实体识别器未初始化」，
   单跑 `topic --refresh` 救不回来，2026-12-01 实测）：
   `docker compose exec --user 10001:10001 -e HOME=/data stock-video tongstock stockinfo sync --force`  # 灌股票名录，逐只拉行情，全市场约 1-2 小时
   `docker compose exec --user 10001:10001 -e HOME=/data stock-video tongstock news fetch --global`     # 抓全局快讯入库
   `docker compose exec --user 10001:10001 -e HOME=/data stock-video tongstock news reindex`            # 重建新闻-股票关联
   然后重试 `/api/topics`；自选分组同样首次为空，需从宿主库导出 `watchlist` 表导入
   `/data/.tongstock/cache/tongstock.db`。不想等初始化就按第三步只读挂载宿主库并配
   `topics.consistency: cache_only`。另注意：用 root `docker exec` 跑过 tongstock 会让
   `/data/.tongstock` 变 root 属主，应用写不了 SQLite 的 WAL、同样报 insufficient_data
   ——入口脚本已修目录层属主，库文件属主异常时手动 `chown -R 10001:10001 /data/.tongstock`。

   **已有正常宿主库时，可导出仅含公开选题数据的独立缓存，避免复制整个行情库和私人自选/持仓：**

   ```bash
   # 在能返回当日非空榜单的宿主上执行；目标目录必须不存在。
   python3 scripts/export_topic_cache.py --destination ./topic-cache-seed
   # 将整个目录传到部署机。首次空库部署可挂载到 /data/.tongstock；必须可写，
   # tongstock 初次运行还需建表/执行迁移。只读缓存模式也不等于 SQLite 从不写入。
   # compose volumes: - /srv/stock-topic-cache:/data/.tongstock
   # 让目录和库文件归应用 uid/gid（默认 10001:10001），然后重建容器。
   docker compose exec --user 10001:10001 -e HOME=/data stock-video \
     tongstock topic --json -n 10 --consistency cache_only
   ```

   导出读取 SQLite 一致性事务，包含已提交 WAL 数据；只带 `stockinfo`、`news_items`、
   `news_stock_ref` 三张公开数据表，不带账户、持仓、自选或同步水位。不会覆盖已有目录。
   不要把种子直接覆盖到有账户数据的线上库；已有部署优先在原库按上面的初始化顺序修复，
   或备份后由部署负责人迁移公开表。种子只代表导出时的数据；上线必须核对当天榜单，
   并恢复容器联网同步（默认 `require_fresh`），不能把历史种子当成永久更新源。
   Web 的「刷新」现在同时绕过 Web 缓存并向 tongstock 下发 `--refresh`；
   显式配置 `cache_only` 时仍不联网。刷新不能替代名录初始化和关联重建。

## 已知缺口与红线（必须写进交付报告）

- **登录显示缺口（早期记录，已解决）**：容器无显示环境，网页「开始登录」触发的 headed 浏览器在容器里弹不出来，二维码没人扫。首期登录做法：在**宿主机**对挂载目录执行 `sau <平台> login --account main` 把 cookies 写进 `/opt/sau/cookies/`（会立刻被容器读到）；视频号快捷登录依赖 Mac 微信，服务器上不可用。2026-11-30 更新：登录桥已把二维码回传网页（浏览器类走 `qrcode_callback`，B站走 PTY + `qrcode.png`），不再需要 xvfb 或宿主机代扫；宿主机终端命令只作为菜单异常时的兜底。
- **浏览器类平台 goto 超时（2026-12-01 生产实测，抖音已证实）**：外置 SAU 多个登录/校验入口用
  裸 `page.goto(url)`，Playwright 默认 `wait_until="load"` + 30s。容器网络下页面埋点请求挂起会把
  `load` 拖过 30s → 网页报 `Page.goto: Timeout 30000ms exceeded`，此时二维码还没开始抓。抖音是
  实锤案例（`uploader/douyin_uploader/main.py` 原 351 行裸 goto）。已排除网络与代理：
  `curl https://creator.douyin.com/` 200 / 0.13s、无代理环境变量、A/B 加不加
  `--proxy-server=direct://` 无差异（不是 0010 那类代理掐断）。

  逐平台核对结论（各平台二维码抓取都自带 `wait_for`，改参数不会丢二维码）：

  | 平台 | 入口 | 原状 | 判定 |
  |---|---|---|---|
  | 抖音 | `douyin_cookie_gen` | 裸 goto | 已证实故障 |
  | 快手 | `ks_setup` 登录、`cookie_auth`、2 处上传 | 裸 goto | 同类隐患 |
  | 视频号 | `tencent_cookie_gen` 登录 | 裸 goto（keepalive 有 domcontentloaded 但只 30s） | 同类隐患 |
  | 百家号 | `baijiahao_cookie_gen` | 已是 domcontentloaded + 60000，另有直连参数 | 无需改 |
  | B站 | `_bilibili_login`（PTY + biliup） | 不走浏览器 goto | 完全不同类 |

  **每次用 `scripts/export_sau_runtime.py` 重新导出 SAU 后都要重做**（SAU 快照固定在 git
  `e9cddcc`，主仓按 `third_party/README.md` 约定不再新增 SAU 补丁）。下面脚本幂等：只给「没有
  `wait_until` 的 goto」补参数，已有参数的（百家号、抖音上传、视频号上传）自动跳过，可重复执行：
  ```bash
  docker compose exec -T stock-video /opt/venv/bin/python - <<'PY'
  from pathlib import Path
  FILES = [
      'uploader/douyin_uploader/main.py',
      'uploader/ks_uploader/main.py',
      'uploader/tencent_uploader/main.py',
      'uploader/baijiahao_uploader/main.py',
  ]
  SUFFIX = ', wait_until="domcontentloaded", timeout=90000)'
  for rel in FILES:
      p = Path('/opt/sau') / rel
      lines = p.read_text(encoding='utf-8').splitlines(keepends=True)
      changed = []
      for i, line in enumerate(lines):
          stripped = line.rstrip('\r\n')
          body = stripped.strip()
          if not body.startswith('await page.goto(') or 'wait_until' in body:
              continue
          if not body.endswith(')'):
              print(f'SKIP(multiline) {rel}:{i+1}')
              continue
          indent = stripped[:len(stripped) - len(stripped.lstrip())]
          newline = line[len(stripped):]
          lines[i] = indent + body[:-1] + SUFFIX + newline
          changed.append(i + 1)
      if changed:
          p.write_text(''.join(lines), encoding='utf-8')
      print(f'{rel}: patched {changed}' if changed else f'{rel}: already clean')
  PY
  ```
  登录桥每次会话都新起进程重读 SAU 源码，改完**不用重启容器**，直接回网页点「开始登录」重试。
- **视频号启动失败：容器没有 Google Chrome（2026-12-01 实测）**：外置 SAU
  `uploader/tencent_uploader/main.py` 的 `_build_launch_kwargs` 在 `LOCAL_CHROME_PATH` 为空时用
  `channel="chrome"`，要求 `/opt/google/chrome/chrome`；主镜像只装 Debian 的 `/usr/bin/chromium`，
  于是报 `BrowserType.launch: Chromium distribution 'chrome' is not found at /opt/google/chrome/chrome`。
  新版主镜像启动时使用受支持的 `conf.py:LOCAL_CHROME_PATH` 指向系统 Chromium，
  同时覆盖视频号登录、keepalive 与上传，无须修改 uploader 源码。
  对已有运行环境，也可以在部署该版本代码后以容器 root 执行以下幂等配置；挂载须可写，脚本保留 conf.py 的权限和属主：
  ```bash
  docker compose exec -T --user 0:0 stock-video \
    /opt/venv/bin/python /app/runtime/sau_browser.py configure \
    --sau-dir /opt/sau --browser-path /usr/bin/chromium
  ```
  配置块标记为 `BEGIN/END STOCKTALK BROWSER CONFIG`，保留原配置与所有 cookie。
  回退时移除该块可恢复原浏览器选择；不必替换 SAU 账号目录。
  主镜像还会固定应用 HOME/XDG 配置/缓存目录并修复 Chromium 专用子目录属主。
  这用于防止 root 调试留下不可写目录；并不代表所有 SIGTRAP 都由权限引起。
  浏览器启动失败现在会保留关键 stderr/退出信号；按第四步检查取得生产日志后才能确定具体原因。
- **浏览器冒烟通过但网页仍报 crashpad**：不要仅检查容器配置。新版在登录桥与发布子进程的创建边界再次隔离 XDG 配置/缓存目录，保留显式 `PLAYWRIGHT_BROWSERS_PATH` 与原有浏览器下载缓存，HOME 只有不可写时才改用应用私有目录。网页登录使用任务数据根下的 `browser-runtime/`；CLI 使用 `STOCKTALK_STATE_DIR/browser-runtime/`（未设置时为用户私有临时目录）。需要更新主应用代码，不能只重新导出 SAU。
- **视频号/B站一直准备二维码**：新版默认最多准备 60 秒（`publish.login_qrcode_timeout_seconds`），会返回最后阶段；二维码发出后才进入扫码等待。视频号使用 `domcontentloaded` 加载、跳过无头服务器的桌面微信快捷登录，并把二维码提取失败直接交给网页及活页面截图。B站的 PTY 会响应终端光标查询，菜单不再依赖「账号密码/浏览器登录」等全部选项都存在。
  B站首次可能需要从 GitHub 下载 biliup；部署时建议以应用身份预热，避免让首次扫码承担下载：
  ```bash
  docker compose exec -T --user 10001:10001 -e HOME=/data -e PYTHONPATH=/opt/sau \
    stock-video /opt/sau/.venv/bin/python -c \
    'from uploader.bilibili_uploader.runtime import ensure_biliup_binary; print(ensure_biliup_binary(force_check=False))'
  ```
  若预热请求失败，需要恢复部署机到 GitHub 的网络；延长二维码等待不能修复网络不通。
- **快手：二维码出来了，扫码后却「没啥用」（2026-12-01 实测）**：网页只显示一张静态二维码，
  扫码后的页面状态（「已扫描，请在手机上确认」/ 风控滑块 / 短信验证）宿主完全看不到；而且
  `ks_setup` 内部调 `get_ks_cookie` 时不传 `max_checks`，默认 `100×3s=300s`，正好等于
  LoginFlow 的 300s watchdog（再加抓码约 10s），**桥脚本带诊断的 `timeout` 事件永远发不出来**
  ——用户最终只看到泛化的「登录超时（300s未完成）——二维码可能已失效」，拿不到真原因。
  这与抖音那次的竞态是同一类，快手当时漏改。新镜像的 `runtime/sau_login_bridge.py` 已改为直接
  调 `get_ks_cookie(max_checks=_login_max_checks(...))`，并借 `_save_ks_qrcode` 钩子把活页面
  回传网页（每 2s 一帧 + 坐标点击 + 刷新指令），超时文案会带「最后页面 / 页面提示」。
  **镜像未更新前**，可先打这个热修让失败可诊断（只改挂载目录，立即生效，幂等）：
  ```bash
  docker compose exec -T stock-video /opt/venv/bin/python - <<'PY'
  from pathlib import Path
  p = Path('/opt/sau/uploader/ks_uploader/main.py')
  s = p.read_text(encoding='utf-8')
  pairs = [
      ('    max_checks: int = 100,\n', '    max_checks: int = 80,\n'),
      ('                "等待快手扫码登录超时",\n',
       '                "等待快手扫码登录超时（最后页面：" + page.url + "）",\n'),
  ]
  for old, new in pairs:
      if new in s:
          print('already patched:', new.strip()[:40])
          continue
      assert s.count(old) == 1, f'预期 1 处，实际 {s.count(old)} 处: {old!r}'
      s = s.replace(old, new)
  p.write_text(s, encoding='utf-8')
  print('kuaishou login patched')
  PY
  ```
  80×3s=240s，留 60s 给抓码与收尾，桥脚本就能在 watchdog 之前把「最后页面」交给网页。
  判读：`/opt/sau/logs/kuaishou.log` 末尾若是 `🥳 快手扫码登录成功` → 已登录成功，问题在复验/
  状态刷新；`😢 ... cookie 校验失败` → cookie 已写但 `cookie_auth` 复验未过（另起无头浏览器
  加载 storage_state，注意它同样走 `--proxy-server=direct://`）；只有 `🖼️ 二维码已经准备好啦`
  之后再无输出 → 页面没检测到登录跳转（扫码后未在手机上点「确认登录」，或停在 sts 回调中间态）。
- **容器内 tongstock 没有新闻库（选题池 503 的常见原因）**：Dockerfile 只 COPY 二进制到
  `/usr/local/bin/tongstock`，`/data/.tongstock` 初始为空；`require_fresh` 需要容器能直连
  东方财富/财联社等 7 个新闻源。网络受限、或同步水位已写但库里无该日期数据时，topic 返回
  `status=insufficient_data` + 空 items → 工作台 503。这是 tongstock 的诚实拒绝，不要用空榜单、
  历史榜单或推测数据兜底；按第三步挂库或恢复容器网络即可。
- **探活超时 ≠ 登录失效**：preflight 超时要重试复核，只有确认失效才重新登录——重新登录会覆盖可能仍有效的 cookie。
- POST 403 优先查 `STOCKTALK_PUBLIC_ORIGIN` 与 Host 是否完全一致，不要改 nginx/CSRF 逻辑来「修」它。
- 不提供远程多人访问；服务是单运营者本机语义。出现 `RECOVERY_REQUIRED` 时，确认旧子进程全部退出后才能 `--ack-recovery` 重启。

交付物：compose 文件、配置文件、上述验收的命令输出、以及「登录缺口」的说明。
