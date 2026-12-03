#!/bin/sh
# Tesla Sentry F50 - 中兴 F50 专用安装入口 (仓库唯一的安装入口)
#
#   sudo ./install.sh                    # 预检 + 安装 + 启动服务
#   sudo ./install.sh check              # 仅预检 (只读): Python / ffmpeg / libx264 / 运行库 / USB Gadget / exFAT
#   sudo ./install.sh apply              # 预检 + 安装
#   sudo ./install.sh install            # 预检 + 安装 + 启动服务
#   sudo ./install.sh update             # 从 GitHub 获取最新仓库并原地升级 (默认 dev 分支, 保留数据)
#   sudo ./install.sh update --branch F50  # 指定分支
#   sudo ./install.sh rollback           # 回滚到最近一次升级前的程序与配置 (网页打不开时用)
#   sudo ./install.sh install --init-card  # 显式允许安装时格式化并挂载未初始化的数据盘
#   sudo ./install.sh --help             # 查看参数
#
# 安装器不会自动挂载或格式化数据盘 (TF 卡): 已挂载的 ext4 卡直接使用,
# 未挂载时只写入程序与配置, 由开机服务或网页「外置卡管理」完成挂载与首次设置。
# 需要在安装阶段初始化请显式加 --init-card (会清空该卡数据)。

set -e

say() { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m[ERROR]\033[0m %s\n' "$*" >&2; exit 1; }

UPDATE_REPO="jiaoting/tesla-sentry-f50"
UPDATE_BRANCH="dev"

# OpenWrt 25.12 起改用 apk, 24.10 及更早仍是 opkg; 只用于提示, 不在这里改系统
ow_ver=$(sed -n "s/^DISTRIB_RELEASE=['\"]*\([0-9][0-9.]*\).*/\1/p" /etc/openwrt_release 2>/dev/null | head -n1)
ow_major=${ow_ver%%.*}
pkg_cmd() {
    if [ -n "$ow_major" ] && [ "$ow_major" -ge 25 ] 2>/dev/null && command -v apk >/dev/null 2>&1; then
        printf 'apk add %s' "$*"
    elif [ -n "$ow_major" ] && [ "$ow_major" -lt 25 ] 2>/dev/null && command -v opkg >/dev/null 2>&1; then
        printf 'opkg install %s' "$*"
    elif command -v opkg >/dev/null 2>&1 && ! command -v apk >/dev/null 2>&1; then
        printf 'opkg install %s' "$*"
    elif command -v apk >/dev/null 2>&1; then
        printf 'apk add %s' "$*"
    else
        printf 'apk add %s（25.12+）或 opkg install %s（24.10 及更早）' "$*" "$*"
    fi
}

sub=install
if [ $# -gt 0 ]; then
    case "$1" in
        check|apply|install|rollback|update) sub="$1"; shift ;;
        -h|--help) sub=check ;;
        -*) : ;;
        *) die "仅支持 check、apply、install、update 或 rollback 子命令" ;;
    esac
fi

# update: 只从仓库根目录取最新源码, 其余安装参数 (--init-card/--port/...) 继续透传
if [ "$sub" = update ]; then
    case "${1:-}" in
        --branch) [ -n "${2:-}" ] || die "--branch 需要分支名"; UPDATE_BRANCH="$2"; shift 2 ;;
        --branch=*) UPDATE_BRANCH="${1#*=}"; shift ;;
    esac
    [ -n "$UPDATE_BRANCH" ] || die "分支名不能为空"
fi

src=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
py=""
if [ -d "$src/runtime" ]; then
    case "$(uname -m)" in
        aarch64) py="$src/runtime/bin/python3" ;;
        *) die "离线运行环境仅支持 aarch64 架构的中兴 F50" ;;
    esac
fi
if [ -z "$py" ]; then
    py=$(command -v python3 || true)
    [ -n "$py" ] || die "需要 Python 3.11+ (OpenWrt: $(pkg_cmd python3 python3-pip))"
    "$py" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' \
        || die "需要 Python 3.11 或更新版本"
fi

if [ "$sub" = update ]; then
    tmpdir=$(mktemp -d "${TMPDIR:-/tmp}/tsf-update.XXXXXX") || die "无法创建临时目录"
    trap 'rm -rf "$tmpdir"' EXIT INT TERM
    say "从 GitHub 获取最新仓库 ($UPDATE_REPO@$UPDATE_BRANCH)"
    new_src=$("$py" - "$UPDATE_REPO" "$UPDATE_BRANCH" "$tmpdir" <<'PY'
import json
import os
import re
import shutil
import sys
import tarfile
import urllib.request

repo, branch, dest = sys.argv[1], sys.argv[2], sys.argv[3]
archive = os.path.join(dest, "repo.tar.gz")
root_real = os.path.realpath(dest)


def safe_extract(bundle):
    """以 root 解压前先校验成员路径, 拒绝绝对路径、.. 与链接。"""
    for member in bundle.getmembers():
        target = os.path.realpath(os.path.join(dest, member.name))
        if target != root_real and not target.startswith(root_real + os.sep):
            raise RuntimeError("压缩包包含非法路径: %s" % member.name)
        if member.issym() or member.islnk() or member.isdev():
            raise RuntimeError("压缩包包含非法链接: %s" % member.name)
    try:
        bundle.extractall(dest, filter="data")
    except TypeError:  # Python < 3.12 没有 filter 参数
        bundle.extractall(dest)


urls = [
    "https://ghfast.top/https://github.com/%s/archive/refs/heads/%s.tar.gz" % (repo, branch),
    "https://ghproxy.net/https://github.com/%s/archive/refs/heads/%s.tar.gz" % (repo, branch),
    "https://gh-proxy.com/https://github.com/%s/archive/refs/heads/%s.tar.gz" % (repo, branch),
    "https://gh-proxy.org/https://github.com/%s/archive/refs/heads/%s.tar.gz" % (repo, branch),
    "https://codeload.github.com/%s/tar.gz/refs/heads/%s" % (repo, branch),
    "https://github.com/%s/archive/refs/heads/%s.tar.gz" % (repo, branch),
]
last_error = ""
for url in urls:
    host = url.split("/")[2]
    try:
        print("尝试下载源: %s" % host, file=sys.stderr, flush=True)
        request = urllib.request.Request(url, headers={"User-Agent": "tsf-install-update"})
        with urllib.request.urlopen(request, timeout=60) as response, open(archive, "wb") as stream:
            shutil.copyfileobj(response, stream, 1 << 20)
        if os.path.getsize(archive) < 100000:
            raise RuntimeError("下载文件过小: %d 字节" % os.path.getsize(archive))
        with tarfile.open(archive, "r:gz") as bundle:
            safe_extract(bundle)
        for name in sorted(os.listdir(dest)):
            root = os.path.join(dest, name)
            manifest = os.path.join(root, "version.json")
            if not os.path.isfile(os.path.join(root, "scripts", "install.py")):
                continue
            with open(manifest, encoding="utf-8") as stream:
                version = str(json.load(stream).get("version") or "")
            if not re.fullmatch(r"\d{4}\.\d{2}\.\d{2}\.\d{3}", version):
                raise RuntimeError("version.json 版本号无效: %r" % version)
            print(root)
            sys.exit(0)
        raise RuntimeError("压缩包内未找到仓库根目录")
    except Exception as exc:
        last_error = "%s: %s" % (host, exc)
        print("下载失败 %s" % last_error, file=sys.stderr, flush=True)
        try:
            os.remove(archive)
        except OSError:
            pass
print("全部下载源均失败，最后错误: %s" % last_error, file=sys.stderr, flush=True)
sys.exit(1)
PY
    ) || die "下载或解压最新仓库失败（请检查设备网络后重试）"
    [ -n "$new_src" ] || die "下载内容为空"
    [ -f "$new_src/scripts/install.py" ] || die "仓库内容不完整: 缺少 scripts/install.py"
    [ -f "$new_src/sentry-viewer.py" ] || die "仓库内容不完整: 缺少 sentry-viewer.py"
    new_ver=$("$py" -c 'import json, sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["version"])' \
        "$new_src/version.json" 2>/dev/null || printf 'unknown')
    say "获取成功: 版本 $new_ver"
    set -- --apply --start "$@"
    say "调用安装器 (update -> $new_ver)"
    if "$py" -B "$new_src/scripts/install.py" "$@"; then
        rc=0
    else
        rc=$?
    fi
    rm -rf "$tmpdir"
    exit "$rc"
fi

case "$sub" in
    check)   : ;;
    apply)   set -- --apply "$@" ;;
    install) set -- --apply --start "$@" ;;
    rollback) set -- --rollback "$@" ;;
esac

say "调用安装器 ($sub)"
exec "$py" -B "$src/scripts/install.py" "$@"
