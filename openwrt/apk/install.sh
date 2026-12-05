#!/bin/sh
# Tesla Cloud Sentry F50 - local apk installer for OpenWrt 25.12+.
# Place this file next to tesla-sentry-f50-*.apk and run as root:
#   sh install-apk.sh
# First install uses --allow-untrusted and installs the project public key to
# /etc/apk/keys/tesla-sentry-f50.pem; later signed packages can be installed or
# uploaded without --allow-untrusted.
# The apk post-install hook runs the regular project installer, which writes
# /opt/tesla-sentry, /etc/tesla-sentry.conf, registers procd services and starts them.
set -eu

case "${1:-}" in
    -h|--help)
        echo "用法: sh install.sh"
        echo "安装脚本同目录下的 tesla-sentry-f50-*.apk（需要 OpenWrt 25.12+ / apk）"
        exit 0
        ;;
esac

[ "$(id -u)" = 0 ] || { echo "请用 root 运行" >&2; exit 1; }
command -v apk >/dev/null 2>&1 || { echo "未找到 apk；仅支持 OpenWrt 25.12+" >&2; exit 1; }

dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
pkg=""
for file in "$dir"/tesla-sentry-f50-*.apk; do
    [ -f "$file" ] || continue
    pkg=$file
done
[ -n "$pkg" ] || { echo "未找到 $dir/tesla-sentry-f50-*.apk" >&2; exit 1; }

echo "==> 安装 $pkg"
echo "    首次安装使用 --allow-untrusted；包内会写入 /etc/apk/keys/tesla-sentry-f50.pem"
echo "    之后同密钥签名的版本可直接 apk add 或网页上传安装"
# 依赖从固件软件源解析；刷新失败时仍尝试用现有索引安装。
apk update >/dev/null 2>&1 || true
exec apk add --allow-untrusted "$pkg"
