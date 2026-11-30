# SAU 浏览器系统库对照清单

运行时镜像 `sjzsdu/stock-video-sau` **不安装** apt 包（chromium 与字体由主镜像
`sjzsdu/stock-video:latest` 提供）。镜像只带 patchright / playwright 下载的浏览器二进制，
路径为 `/opt/sau/.browsers`（`PATCHRIGHT_BROWSERS_PATH` / `PLAYWRIGHT_BROWSERS_PATH`）。

主镜像已 `apt install chromium fonts-noto-cjk`，通常这些库已经齐备。若部署冒烟
（`patchright` 无头启动一次 chromium）报 `error while loading shared libraries`，
按下面清单逐项核对；缺哪个补哪个，不要在运行时镜像里补。

Debian bookworm 上无头 chromium 常用系统库：

- `libnss3`、`libnspr4`
- `libatk1.0-0`、`libatk-bridge2.0-0`、`libatspi2.0-0`
- `libcups2`、`libdrm2`、`libgbm1`
- `libxkbcommon0`、`libxcomposite1`、`libxdamage1`、`libxfixes3`、`libxrandr2`
- `libx11-6`、`libxcb1`、`libxext6`
- `libpango-1.0-0`、`libcairo2`、`libglib2.0-0`
- `libasound2`
- `libdbus-1-3`、`libexpat1`
- 字体：`fonts-noto-cjk`（中文二维码下方文字与页面渲染）

为什么镜像里仍要 `opencv-python-headless`：SAU 的 `utils/login_qrcode.py` 顶层
`import cv2`，普通 `opencv-python` 依赖 `libGL.so.1`，主镜像没有 libGL → 登录桥一启动
就崩。`headless` 版不链接 libGL。浏览器二进制与 Python 包是两套依赖，别混为一谈。
