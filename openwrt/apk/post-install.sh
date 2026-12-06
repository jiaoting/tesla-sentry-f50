#!/bin/sh
# OpenWrt apk 安装/升级后调用: 复用仓库唯一的安装入口 install.sh。
# 安装器负责写入 /opt/tesla-sentry、/etc/tesla-sentry.conf、init.d 并启动服务。
set -eu

SRC=/usr/share/tesla-sentry
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
# apk 事务持锁期间不能再调用 apk; FFmpeg 由随包的静态构建提供, 不再依赖系统 ffmpeg 包。
export TSF_INSTALL_NO_PKG=1

if [ ! -f "$SRC/install.sh" ] || [ ! -f "$SRC/scripts/install.py" ]; then
    logger -t tesla-sentry "apk 安装源不完整: $SRC" 2>/dev/null || true
    echo "apk 安装源不完整: $SRC" >&2
    exit 1
fi

logger -t tesla-sentry "运行安装器: $SRC/install.sh install" 2>/dev/null || true
exec /bin/sh "$SRC/install.sh" install
