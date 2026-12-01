#!/usr/bin/env bash
# 容器入口：只做镜像/启动适配（卷权限、配置、代理、信号），不改应用业务逻辑。
set -Eeuo pipefail

DATA_DIR="${STOCKTALK_DATA_DIR:-/data}"
CONFIG_SOURCE="${STOCKTALK_CONFIG:-/app/config.platform.yaml}"
APP_UID="${STOCKTALK_UID:-10001}"
APP_GID="${STOCKTALK_GID:-10001}"
INTERNAL_PORT="${STOCKTALK_INTERNAL_PORT:-8766}"
PUBLIC_ORIGIN="${STOCKTALK_PUBLIC_ORIGIN:-}"

log() { printf '[stock-video] %s\n' "$*" >&2; }

if [[ ! -f "$CONFIG_SOURCE" ]]; then
    log "配置文件不存在: ${CONFIG_SOURCE}"
    exit 1
fi
if [[ -z "${ONEAPI_API_KEY:-}" ]]; then
    log "ONEAPI_API_KEY 未注入：模型列表等接口会返回配置错误。请用 -e ONEAPI_API_KEY=... 传入。"
fi

# 挂载卷常常是 root 属主：入口只修顶层目录，不递归遍历 /data（视频产物多了会把
# 启动拖过健康检查等待窗口），再降权到应用用户。
install -d -m 0750 "${DATA_DIR}" "${DATA_DIR}/platform" "${DATA_DIR}/output"
chown "${APP_UID}:${APP_GID}" "${DATA_DIR}" "${DATA_DIR}/platform" "${DATA_DIR}/output" 2>/dev/null || true
chmod 0750 "${DATA_DIR}" "${DATA_DIR}/platform" "${DATA_DIR}/output"
# Chromium's crash reporter also writes below XDG_CONFIG_HOME. A writable
# /data alone is insufficient after a root docker-exec created these children.
for browser_dir in "${DATA_DIR}/.config" "${DATA_DIR}/.cache" \
    "${DATA_DIR}/.config/chromium" "${DATA_DIR}/.cache/chromium"; do
    install -d -o "${APP_UID}" -g "${APP_GID}" -m 0700 "${browser_dir}"
done
chown -R "${APP_UID}:${APP_GID}" "${DATA_DIR}/.config/chromium" "${DATA_DIR}/.cache/chromium"
log "已修正数据目录顶层属主（非递归）：${DATA_DIR} /platform /output"
# tongstock 库目录同理：曾以 root `docker exec` 跑过 tongstock 时，/data/.tongstock 及其
# 下属文件会变 root 属主，应用（uid 10001）打不开、写不了 SQLite 的 -wal/-shm，
# 选题池同样报 insufficient_data。只修目录层，库文件属主交由使用方自行保证；
# 只读挂载宿主库时 chown 失败属预期，|| true 兜底。
install -d -m 0755 "${DATA_DIR}/.tongstock/cache" 2>/dev/null || true
chown "${APP_UID}:${APP_GID}" "${DATA_DIR}/.tongstock" "${DATA_DIR}/.tongstock/cache" 2>/dev/null || true
if ! gosu "${APP_UID}:${APP_GID}" test -w "${DATA_DIR}"; then
    log "数据目录不可写: ${DATA_DIR}（检查卷挂载权限）"
    exit 1
fi

# 以仓库的 config.platform.yaml 为基准，仅把运行数据目录改写为 /data/output。
RUNTIME_CONFIG="${DATA_DIR}/runtime.config.yaml"
/opt/venv/bin/python - "${CONFIG_SOURCE}" "${RUNTIME_CONFIG}" "${DATA_DIR}/output" <<'PY'
import pathlib
import sys
import yaml

src, dst, output_dir = sys.argv[1:]
config = yaml.safe_load(pathlib.Path(src).read_text(encoding="utf-8")) or {}
config.setdefault("output", {})["dir"] = output_dir
pathlib.Path(dst).write_text(
    yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8"
)
PY
chown "${APP_UID}:${APP_GID}" "${RUNTIME_CONFIG}"
chmod 0640 "${RUNTIME_CONFIG}"

# Configure SAU through its supported conf.py setting; no uploader source patch
# is needed. Keep generation available if an external SAU mount is absent/RO.
if [[ -n "${STOCKTALK_BROWSER_PATH:-}" ]]; then
    if ! /opt/venv/bin/python /app/runtime/sau_browser.py configure \
        --config "${RUNTIME_CONFIG}" --browser-path "${STOCKTALK_BROWSER_PATH}"; then
        log "SAU 浏览器配置失败：请检查 sau_dir 挂载与 conf.py 写权限；生成服务继续启动。"
    fi
fi

# 渲染代理配置：只替换 PUBLIC_ORIGIN_RULE，其余 nginx 变量保持原样。
# STOCKTALK_PUBLIC_ORIGIN 可选：未设置（或格式非法）时不插入白名单行，
# 避免空值被渲染成与「无 Origin」分支重复的 `if ($http_origin = "")`。
PUBLIC_ORIGIN_RULE='        # STOCKTALK_PUBLIC_ORIGIN 未设置：仅接受同源请求'
if [[ -n "${PUBLIC_ORIGIN}" ]]; then
    if [[ "${PUBLIC_ORIGIN}" =~ ^https?://[A-Za-z0-9._-]+(:[0-9]+)?$ ]]; then
        PUBLIC_ORIGIN_RULE="        if (\$http_origin = \"${PUBLIC_ORIGIN}\") { set \$stocktalk_origin_ok 1; }"
    else
        log "STOCKTALK_PUBLIC_ORIGIN 格式非法（${PUBLIC_ORIGIN}）：已忽略，仅接受同源请求；示例 https://stock-video.wnbgj.com"
    fi
else
    log "STOCKTALK_PUBLIC_ORIGIN 未设置：仅接受同源请求（推荐设为与浏览器地址完全一致的 https 源）。"
fi
export PUBLIC_ORIGIN_RULE
envsubst '${PUBLIC_ORIGIN_RULE}' \
    < /etc/nginx/stocktalk/nginx.conf.template \
    > /etc/nginx/conf.d/stocktalk.conf
nginx -t

# 应用继续监听 127.0.0.1:<INTERNAL_PORT>，保留 Host/Origin + CSRF 校验；
# nginx 对外监听 0.0.0.0:8765 并归一 Host/Origin（见 nginx.conf.template）。
nginx -g 'daemon off;' &
NGINX_PID=$!
# gosu 会把 HOME 重置成 useradd 的家目录（/home/stocktalk），覆盖镜像的 ENV HOME=/data；
# 不钉回去的话 tongstock 会在 /home/stocktalk/.tongstock 另建一个空库，选题池永远
# insufficient_data（2026-12-01 实锤）。显式 HOME 指向数据卷，保证库落在 /data 持久化。
gosu "${APP_UID}:${APP_GID}" env HOME="${DATA_DIR}" \
    XDG_CONFIG_HOME="${DATA_DIR}/.config" XDG_CACHE_HOME="${DATA_DIR}/.cache" tangulunjin-web \
    --config "${RUNTIME_CONFIG}" \
    --data-dir "${DATA_DIR}/platform" \
    --port "${INTERNAL_PORT}" &
APP_PID=$!

shutdown() {
    local code="${1:-0}"
    trap - TERM INT
    log "收到退出信号，停止 worker 与代理"
    kill -TERM "${APP_PID}" "${NGINX_PID}" 2>/dev/null || true
    wait "${APP_PID}" 2>/dev/null || true
    wait "${NGINX_PID}" 2>/dev/null || true
    exit "${code}"
}
trap 'shutdown 0' TERM INT

# 任一主进程退出即收掉另一个，并把它自己的退出码透给 Docker。
set +e
wait -n "${APP_PID}" "${NGINX_PID}"
status=$?
set -e
shutdown "${status}"
