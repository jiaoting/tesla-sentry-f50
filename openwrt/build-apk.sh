#!/bin/sh
# 构建 Tesla Cloud Sentry F50 的 OpenWrt apk 安装包（APKv3，OpenWrt 25.12+）。
#
# 需要 Linux 主机和 apk-tools v3（提供 `apk mkpkg`），例如 Alpine 3.23+：
#   sudo ./openwrt/build-apk.sh
#
# 产物：
#   dist/tesla-sentry-f50-<version>.apk  安装包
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

version=$(sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$root/version.json" | head -n 1)
[ -n "$version" ] || { echo "无法从 version.json 读取版本号" >&2; exit 1; }

sign_key="${APK_SIGN_KEY:-}"
sign_pub="${APK_SIGN_PUBKEY:-}"
if [ -z "$sign_key" ]; then
    if [ "${APK_ALLOW_UNSIGNED:-0}" = "1" ]; then
        echo "警告：未提供 APK_SIGN_KEY，产出未签名包（仅供本地调试，禁止发布）" >&2
    else
        echo "缺少 APK 签名私钥 APK_SIGN_KEY；发布包必须签名。本地调试可设 APK_ALLOW_UNSIGNED=1" >&2
        exit 1
    fi
elif [ ! -f "$sign_key" ]; then
    echo "APK_SIGN_KEY 文件不存在: $sign_key" >&2
    exit 1
fi

stage=$(mktemp -d "${TMPDIR:-/tmp}/tsf-apk.XXXXXX") || exit 1
trap 'rm -rf "$stage"' EXIT INT TERM

# 签名公钥：优先使用 APK_SIGN_PUBKEY，否则从私钥推导。公钥会随包安装到
# /etc/apk/keys/tesla-sentry-f50.pem，首次 --allow-untrusted 安装后设备即可校验后续签名包。
if [ -n "$sign_key" ]; then
    if [ -z "$sign_pub" ]; then
        command -v openssl >/dev/null 2>&1 || {
            echo "需要 openssl 从私钥推导公钥，或显式设置 APK_SIGN_PUBKEY" >&2
            exit 1
        }
        if ! openssl pkey -in "$sign_key" -pubout -out "$stage/apk-key.pem" 2>/dev/null; then
            openssl rsa -in "$sign_key" -pubout -out "$stage/apk-key.pem" 2>/dev/null || {
                echo "无法从 APK_SIGN_KEY 推导公钥" >&2
                exit 1
            }
        fi
    else
        [ -f "$sign_pub" ] || { echo "APK_SIGN_PUBKEY 文件不存在: $sign_pub" >&2; exit 1; }
        cp "$sign_pub" "$stage/apk-key.pem"
    fi
    chmod 644 "$stage/apk-key.pem"
fi

app="$stage/root/usr/share/tesla-sentry"
mkdir -p "$app/scripts" "$app/openwrt/init.d" "$app/vendor/ffmpeg"

for file in sentry-viewer.py tesla-live-sync.py storage_allocation.py storage_resize.py \
            exfat_volume.py image_media.py vpu_codec.py \
            version.json install.sh uninstall.sh; do
    cp -p "$root/$file" "$app/$file"
done
cp -p "$root"/scripts/* "$app/scripts/"
cp -a "$root"/vpu-runtime "$app/vpu-runtime"
cp -p "$root"/openwrt/init.d/* "$app/openwrt/init.d/"
cp -p "$root"/vendor/ffmpeg/*.tar.xz "$app/vendor/ffmpeg/"

if [ -f "$stage/apk-key.pem" ]; then
    cp -p "$stage/apk-key.pem" "$app/apk-key.pem"
    mkdir -p "$stage/root/etc/apk/keys"
    cp -p "$stage/apk-key.pem" "$stage/root/etc/apk/keys/tesla-sentry-f50.pem"
fi

# 安装入口与辅助脚本必须可执行；其余文件保持仓库权限。
chmod 755 "$app/install.sh" "$app/uninstall.sh"
chmod 755 "$app"/scripts/*.py "$app"/scripts/*.sh
chmod 755 "$app"/vpu-runtime/bin/*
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

if [ -n "$sign_key" ]; then
    echo "==> 签名 APKv3"
    apk adbsign --allow-untrusted --sign-key "$sign_key" "$pkg"
    mkdir -p "$stage/verify-keys"
    cp "$stage/apk-key.pem" "$stage/verify-keys/tesla-sentry-f50.pem"
    apk verify --keys-dir "$stage/verify-keys" "$pkg"
    cp -p "$stage/apk-key.pem" "$root/dist/tesla-sentry-f50-apk-key.pem"
fi
cp -p "$root/openwrt/apk/install.sh" "$root/dist/install-apk.sh"
chmod 755 "$root/dist/install-apk.sh"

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
if [ -n "$sign_key" ]; then
    [ -f "$check/usr/share/tesla-sentry/apk-key.pem" ] || {
        echo "安装包缺少文件: apk-key.pem" >&2
        exit 1
    }
    [ -f "$check/etc/apk/keys/tesla-sentry-f50.pem" ] || {
        echo "安装包缺少信任公钥: etc/apk/keys/tesla-sentry-f50.pem" >&2
        exit 1
    }
fi

echo "==> 完成"
ls -lh "$pkg"
