# syntax=docker/dockerfile:1
#
# sjzsdu/stock-video-sau —— 外置 SAU 运行时（linux/amd64）。
#
# 构建上下文不是本仓库：CI 先用 scripts/export_sau_runtime.py 从 git 基线
# e9cddcc:third_party/social-auto-upload 导出已校验快照，拷入本目录的
# sau-requirements.txt 与 BROWSER_LIBS.md 后，以该快照目录为 context 构建
# （见 docker-image-sau.yml）。
#
# 镜像契约（deploy 侧已固定，勿改）：
#   * /opt/sau 自包含源码、.venv（含 bin/sau）、.browsers；
#   * deploy 只通过 `docker run --rm -v <dir>:/export --entrypoint sh ... -c
#     'cp -a /opt/sau/. /export/'` 导出，故不依赖 ENTRYPOINT/VOLUME/WORKDIR；
#   * /opt/sau 内不含指向自身的绝对符号链接，且所有文件非 root 也可读；
#   * 浏览器系统库与字体由主镜像（python:3.12-slim-bookworm + apt chromium）提供，
#     本镜像只带 BROWSER_LIBS.md 作为对照清单。

FROM python:3.12-slim-bookworm

ARG UV_VERSION=0.12.5

# UV_PROJECT_ENVIRONMENT 必须显式给出：否则 uv sync 会把 venv 放到默认位置，
# deploy 挂载后就找不到 /opt/sau/.venv/bin/sau。
ENV UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/sau/.venv \
    UV_PYTHON=/usr/local/bin/python3.12 \
    UV_PYTHON_DOWNLOADS=never \
    PATCHRIGHT_BROWSERS_PATH=/opt/sau/.browsers \
    PLAYWRIGHT_BROWSERS_PATH=/opt/sau/.browsers \
    PYTHONPATH=/opt/sau \
    PYTHONDONTWRITEBYTECODE=1

RUN python -m pip install --no-cache-dir "uv==${UV_VERSION}"

COPY . /opt/sau

RUN set -eux; \
    uv sync --locked --project /opt/sau; \
    # SAU 的 uv.lock 漏了 playwright（多个 uploader 顶层 import 它）。
    uv pip install --python /opt/sau/.venv/bin/python -r /opt/sau/sau-requirements.txt; \
    # 主镜像没有 libGL：opencv-python 顶层 import cv2 会直接崩，换无头版。
    uv pip uninstall --python /opt/sau/.venv/bin/python opencv-python; \
    uv pip install --python /opt/sau/.venv/bin/python "opencv-python-headless==4.13.0.92"

# 浏览器二进制落在挂载目录内，随 /opt/sau 一起导出；不 apt install chromium。
RUN set -eux; \
    /opt/sau/.venv/bin/patchright install chromium; \
    /opt/sau/.venv/bin/playwright install chromium

# uv 建的 venv 里 bin/python 常是「指向 uv 托管解释器」的绝对路径软链。
# 导出到宿主机后该路径不存在（且契约禁止指向自身之外的链接），改成真实文件：
# pyvenv.cfg 的 home 仍指向 /usr/local/bin，主镜像里存在，venv 识别正常。
RUN set -eux; \
    if [ -L /opt/sau/.venv/bin/python ]; then \
        target=$(readlink -f /opt/sau/.venv/bin/python); \
        rm /opt/sau/.venv/bin/python; \
        cp "$target" /opt/sau/.venv/bin/python; \
    fi; \
    chmod 0755 /opt/sau/.venv/bin/python; \
    /opt/sau/.venv/bin/python -c 'import sys; assert sys.prefix == "/opt/sau/.venv", sys.prefix'

COPY BROWSER_LIBS.md /opt/sau/BROWSER_LIBS.md

# 构建期自检：缺一即失败，别把坏镜像推到 Docker Hub。
# conf.py 是 sau_cli 顶层依赖；SAU 自带 .dockerignore 默认排除它，CI 导出步骤已放行。
RUN set -eux; \
    test -f /opt/sau/conf.py; \
    /opt/sau/.venv/bin/sau --help > /dev/null; \
    test -d /opt/sau/.browsers; \
    /opt/sau/.venv/bin/python -c 'import cv2, segno, qrcode, playwright, patchright'; \
    find /opt/sau -type d -name __pycache__ -prune -exec rm -rf {} +; \
    rm -rf /root/.cache/uv /root/.cache/pip /tmp/*; \
    chmod -R a+rX /opt/sau
