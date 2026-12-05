#!/bin/sh
# 构建 Tesla Cloud Sentry F50 的 OpenWrt apk 安装包（APKv3，OpenWrt 25.12+）。
#
# 需要 Linux 主机和 apk-tools v3（提供 `apk mkpkg`），例如 Alpine 3.23+：
#   sudo ./openwrt/build-apk.sh
#
# 产物：
#   dist/tesla-sentry-f50-<version>.apk  安装包
#   dist/tesla-sentry-f50-<version>.zip  release 附件，仅含 apk 与 install.sh
set -eu

root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
if [ "$(id -u)" != 0 ]; then
    if command -v sudo >/dev/null 2>&1; then
        exec sudo -E sh "$0" "$@"
    fi
    echo "请用 root 或 sudo 运行" >&2
    exit 1
fi

command -v apk >/dev/null 2>&1 || { echo "需要 apk-tools v3（OpenWrt 25.12+/Alpine 3.23+）" >&2; exit 1; }
apk mkpkg --help 2>&1 | grep -q 'apk mkpkg' || {
    echo "当前 apk 不支持 mkpkg（需要 APKv3 工具链）" >&2
    exit 1
}
command -v python3 >/dev/null 2>&1 || { echo "需要 python3 生成 release zip" >&2; exit 1; }

version=$(sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$root/version.json" | head -n 1)
[ -n "$version" ] || { echo "无法从 version.json 读取版本号" >&2; exit 1; }

stage=$(mktemp -d "${TMPDIR:-/tmp}/tsf-apk.XXXXXX") || exit 1
trap 'rm -rf "$stage"' EXIT INT TERM

app="$stage/root/usr/share/tesla-sentry"
mkdir -p "$app/scripts" "$app/openwrt/init.d" "$app/vendor/ffmpeg"

for file in sentry-viewer.py tesla-live-sync.py storage_allocation.py storage_resize.py \
            version.json install.sh uninstall.sh; do
    cp -p "$root/$file" "$app/$file"
done
cp -p "$root"/scripts/* "$app/scripts/"
cp -p "$root"/openwrt/init.d/* "$app/openwrt/init.d/"
cp -p "$root"/vendor/ffmpeg/*.tar.xz "$app/vendor/ffmpeg/"

# 安装入口与辅助脚本必须可执行；其余文件保持仓库权限。
chmod 755 "$app/install.sh" "$app/uninstall.sh"
chmod 755 "$app"/scripts/*.py "$app"/scripts/*.sh
chmod 755 "$app"/openwrt/init.d/*

chown -R 0:0 "$stage/root"

mkdir -p "$root/dist"
pkg="$root/dist/tesla-sentry-f50-$version.apk"
rm -f "$pkg"

echo "==> 打包 APKv3: $(basename "$pkg")"
apk mkpkg \
    --info "name:tesla-sentry-f50" \
    --info "version:$version" \
    --info "description:Tesla Sentry viewer and USB sync for ZTE F50 (installs /opt/tesla-sentry)" \
    --info "arch:noarch" \
    --info "license:MIT" \
    --info "origin:tesla-sentry-f50" \
    --info "url:https://github.com/jiaoting/tesla-sentry-f50" \
    --info "maintainer:jiaoting" \
    --info "depends:python3 ffmpeg blkid flock losetup e2fsprogs" \
    --script "post-install:$root/openwrt/apk/post-install.sh" \
    --script "post-upgrade:$root/openwrt/apk/post-install.sh" \
    --script "pre-deinstall:$root/openwrt/apk/pre-deinstall.sh" \
    --files "$stage/root" \
    --output "$pkg"

apk adbdump --allow-untrusted "$pkg" >/dev/null

check="$stage/check"
mkdir -p "$check"
apk extract --allow-untrusted --destination "$check" "$pkg" >/dev/null
for file in install.sh scripts/install.py openwrt/init.d/tesla-viewer \
            vendor/ffmpeg/ffmpeg-7.0.2-arm64-static.tar.xz; do
    [ -f "$check/usr/share/tesla-sentry/$file" ] || {
        echo "安装包缺少文件: $file" >&2
        exit 1
    }
done

zip="$root/dist/tesla-sentry-f50-$version.zip"
rm -f "$zip"
python3 - "$pkg" "$root/openwrt/apk/install.sh" "$zip" <<'PY'
import os
import sys
import zipfile

pkg, helper, out = sys.argv[1:4]
with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
    archive.write(pkg, os.path.basename(pkg))
    archive.write(helper, 'install.sh')
PY

echo "==> 完成"
ls -lh "$pkg" "$zip"
