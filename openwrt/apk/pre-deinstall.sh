#!/bin/sh
# OpenWrt apk 卸载前调用: 复用仓库的 uninstall.sh。
# 默认只停止服务并删除程序/配置，保留镜像与归档录像。
set -u

SRC=/usr/share/tesla-sentry
export PATH=/usr/sbin:/usr/bin:/sbin:/bin

if [ -x "$SRC/uninstall.sh" ]; then
    logger -t tesla-sentry "运行卸载器: $SRC/uninstall.sh" 2>/dev/null || true
    /bin/sh "$SRC/uninstall.sh" ||
        logger -t tesla-sentry "uninstall.sh 返回失败，继续移除 apk 文件" 2>/dev/null || true
fi
exit 0
