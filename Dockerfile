# syntax=docker/dockerfile:1
#
# 谈股论金 Web 工作台生产镜像（linux/amd64）。
#
# CI 构建：docker buildx build --platform linux/amd64 -t sjzsdu/stock-video:latest --push .
# 本地运行示例（仅为说明，本任务不执行构建）：
#   docker run -d --name stock-video -p 8765:8765 \
#     -e ONEAPI_API_KEY=... -e STOCKTALK_PUBLIC_ORIGIN=https://stock-video.wnbgj.com \
#     -v stock-video-data:/data sjzsdu/stock-video:latest
#
# 设计要点：
#   * Python 3.12 + 项目 web 依赖，入口是 tangulunjin-web（绝不带 --demo）。
#   * Node/npx/HyperFrames、tongstock、ffmpeg/ffprobe、Chromium、bl CLI 全部在构建期
#     安装并验证；容器首次运行不下载任何工具。
#   * 应用仍以 127.0.0.1:8766 运行并保留 Host/Origin + CSRF 校验；容器内 nginx 只把
#     外部 8765 的 Host/Origin 归一到应用期望的 loopback 形式，不关闭 CSRF。
#   * 配置读 /app/config.platform.yaml，运行数据落 /data；凭据只从进程环境注入。
#   * tongstock 只 COPY 二进制：新闻库在 HOME=/data 下的 .tongstock/cache。空卷时
#     /api/topics 会返回 insufficient_data（503）：先初始化（stockinfo sync 灌名录 →
#     news fetch --global → news reindex）或挂载宿主 ~/.tongstock；详见 docs/deploy-agent-prompt.md
#     第三步与验收第 6 条。应用进程的 HOME 由入口脚本显式钉回 /data——gosu 会把它
#     重置成 useradd 家目录，tongstock 会在 /home/stocktalk/.tongstock 另建空库。

ARG PYTHON_IMAGE=python:3.12-slim-bookworm
ARG NODE_IMAGE=node:22-bookworm
# tongstock 不在 PyPI：从官方镜像按 tag + digest 取固定版本 CLI（其二进制为 CGO/glibc，
# 与 bookworm 兼容）。升级版本时同步修改这里和验证步骤。
ARG TONGSTOCK_IMAGE=sjzsdu/tongstock:v0.3.0@sha256:3c9f024f916ce838917ebd1a17cff56d9c655412f3e83506ccddc3041f53d27c
ARG HYPERFRAMES_VERSION=0.9.84
ARG BAILIAN_CLI_VERSION=2.5.1
ARG APP_UID=10001
ARG APP_GID=10001

FROM ${NODE_IMAGE} AS node-runtime
FROM ${TONGSTOCK_IMAGE} AS tongstock-runtime

FROM ${PYTHON_IMAGE}
ARG HYPERFRAMES_VERSION
ARG BAILIAN_CLI_VERSION
ARG APP_UID
ARG APP_GID

# nginx：外部 8765 → 应用 8766 的同容器代理；gosu：卷权限修复后降权运行应用；
# gettext-base：渲染 nginx 模板；fonts-noto-cjk：中文封面/字幕渲染。
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl tzdata nginx gosu gettext-base \
        ffmpeg chromium fonts-noto-cjk \
    && rm -f /etc/nginx/sites-enabled/default /etc/nginx/conf.d/default.conf \
    && rm -rf /var/lib/apt/lists/*

# 官方 Node 镜像的 Node/npm/npx 原样复用（HyperFrames 0.9.x 要求 Node >= 22）。
# 不能直接 COPY /usr/local/bin/npm：软链会被解引用成 npm-cli.js，
# 它在 /usr/local/bin 下找不到 ../lib/cli.js（CI 实锤）。复制 node_modules 后重建软链。
COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node
COPY --from=node-runtime /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -sf ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -sf ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

# 固定版本 tongstock CLI（构建期落地，运行期零下载）。
COPY --from=tongstock-runtime /usr/local/bin/tongstock /usr/local/bin/tongstock

# HyperFrames 与 bl 都以固定版本全局安装。应用调用 `npx --yes hyperframes render ...`；
# 现代 npx 不会直接复用全局包，故后面用薄 shim 把这条调用转到该固定二进制。
RUN npm install -g --no-audit --no-fund \
        "hyperframes@${HYPERFRAMES_VERSION}" \
        "bailian-cli@${BAILIAN_CLI_VERSION}"

# 应用代码与 web 依赖。非 editable 安装，避免运行期依赖源码目录写权限。
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:${PATH}"
WORKDIR /app
COPY . /app
RUN pip install --no-cache-dir --upgrade pip setuptools wheel \
    && pip install --no-cache-dir --no-build-isolation ".[web]"

# 非 root 运行；入口脚本先以 root 修正挂载卷权限，再用 gosu 降到该用户。
RUN groupadd -g "${APP_GID}" stocktalk \
    && useradd -u "${APP_UID}" -g "${APP_GID}" -m -d /home/stocktalk -s /bin/bash stocktalk \
    && install -d -o "${APP_UID}" -g "${APP_GID}" -m 0750 /data /data/platform /data/output

COPY docker/entrypoint.sh /usr/local/bin/stocktalk-entrypoint
COPY docker/nginx.conf.template /etc/nginx/stocktalk/nginx.conf.template
# 用薄 shim 接管 `npx --yes hyperframes ...`：现代 npx 即使 PATH 上有全局包也会去
# registry 安装，shim 使构建期固定的版本在渲染时零下载；其它 npx 调用转给 npm 自带
# 的 npx-cli.js。注意 /usr/local/bin/npx 原本是指向 npx-cli.js 的软链，直接 COPY
# 会顺着软链把 npm 的 CLI 覆盖成 shim，造成无限递归（CI 实锤：npx --version 挂住）。
RUN rm -f /usr/local/bin/npx
COPY docker/npx-shim /usr/local/bin/npx
RUN chmod 0755 /usr/local/bin/stocktalk-entrypoint /usr/local/bin/npx

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Shanghai \
    HOME=/data \
    NPM_CONFIG_CACHE=/data/.npm \
    npm_config_update_notifier=false \
    XDG_CACHE_HOME=/data/.cache \
    XDG_CONFIG_HOME=/data/.config \
    STOCKTALK_BROWSER_PATH=/usr/bin/chromium \
    HYPERFRAMES_BROWSER_PATH=/usr/bin/chromium

# 构建期真实验证：版本/可执行性缺一即构建失败（不做 docker build 之外的运行时下载）。
RUN set -eux; \
    python --version | grep -q '3\.12\.'; \
    node --version; \
    npx --version | grep -qE '^[0-9]+\.'; \
    npm ls -g --depth=0 hyperframes | grep -q "hyperframes@${HYPERFRAMES_VERSION}"; \
    test -f "$(npm root -g)/hyperframes/bin/hyperframes.mjs"; \
    grep -q '/usr/local/bin/hyperframes' /usr/local/bin/npx; \
    npm ls -g --depth=0 bailian-cli | grep -q "bailian-cli@${BAILIAN_CLI_VERSION}"; \
    bl --version 2>/dev/null | grep -q "${BAILIAN_CLI_VERSION}"; \
    ffmpeg -version | head -1; \
    ffprobe -version | head -1; \
    chromium --version; \
    tongstock --help > /dev/null; \
    tangulunjin-web --help > /dev/null; \
    rm -rf /root/.npm /tmp/*

EXPOSE 8765
VOLUME /data
STOPSIGNAL SIGTERM
HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
    CMD curl -fsS -o /dev/null http://127.0.0.1:8765/health

ENTRYPOINT ["/usr/local/bin/stocktalk-entrypoint"]
