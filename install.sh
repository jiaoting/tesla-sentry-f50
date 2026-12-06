#!/bin/sh
# Tesla Sentry F50 - 中兴 F50 专用安装入口 (仓库唯一的安装入口)
#
#   sudo ./install.sh                    # 预检 + 安装 + 启动服务
#   sudo ./install.sh check              # 仅预检 (只读): Python / ffmpeg / libx264 / 运行库 / USB Gadget / exFAT
#   sudo ./install.sh apply              # 预检 + 安装
#   sudo ./install.sh install            # 预检 + 安装 + 启动服务
#   sudo ./install.sh update             # 拉取默认更新分支 (dev) 最新仓库并原地升级 (保留数据)
#   sudo ./install.sh update --branch <分支名>  # 指定其他分支
#   sudo ./install.sh rollback           # 回滚到最近一次升级前的程序与配置 (网页打不开时用)
#   sudo ./install.sh install --init-card  # 显式允许安装时格式化并挂载未初始化的数据盘
#   sudo ./install.sh --help             # 查看参数
#
# update 的分支优先级: --branch 参数 > TSF_OTA_BRANCH 环境变量 >
# 网页「更新」里保存的更新分支 (/opt/tesla-sentry/ota-target.json) > 默认更新分支 dev。
# 当前目录是 git 仓库时执行 fetch + 快进合并, 只拉取增量; 否则下载仓库压缩包再安装。
#
# 安装器不会自动挂载或格式化数据盘 (TF 卡): 已挂载的 ext4 卡直接使用,
# 未挂载时只写入程序与配置, 由开机服务或网页「外置卡管理」完成挂载与首次设置。
# 需要在安装阶段初始化请显式加 --init-card (会清空该卡数据)。

set -e

say() { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m[ERROR]\033[0m %s\n' "$*" >&2; exit 1; }

UPDATE_REPO="jiaoting/tesla-sentry-f50"
UPDATE_MAIN_BRANCH="dev"    # 默认更新分支 (跟随 dev)
UPDATE_BRANCH=""            # 空 = 默认分支或已保存的指定分支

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

# update: 只处理分支参数, 其余安装参数 (--init-card/--port/...) 继续透传
if [ "$sub" = update ]; then
    case "${1:-}" in
        --branch) [ -n "${2:-}" ] || die "--branch 需要分支名"; UPDATE_BRANCH="$2"; shift 2 ;;
        --branch=*) UPDATE_BRANCH="${1#*=}"; shift ;;
    esac
fi

src=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
py=""
if [ -d "$src/runtime" ]; then
    # 离线包已自带 Python/ffmpeg/磁盘工具; 安装期间不再调用 apk/opkg, 避免联网。
    export TSF_INSTALL_NO_PKG=1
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

# 整个更新流程放在函数里: 函数体在拉取/合并前已解析完毕,
# 即使合并改写了 install.sh 本身, 也不会出现读到一半文件变化的问题。
run_update() {
    # ---- 分支解析: --branch > 环境变量 > 网页保存的更新分支 > 默认分支 dev ----
    if [ -z "$UPDATE_BRANCH" ]; then
        UPDATE_BRANCH="${TSF_OTA_BRANCH:-}"
    fi
    if [ -z "$UPDATE_BRANCH" ] && [ -f /opt/tesla-sentry/ota-target.json ]; then
        UPDATE_BRANCH=$("$py" -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8")).get("branch") or "")' \
            /opt/tesla-sentry/ota-target.json 2>/dev/null || true)
    fi
    case "$UPDATE_BRANCH" in
        main|master|"") UPDATE_BRANCH="$UPDATE_MAIN_BRANCH" ;;
    esac
    [ -n "$UPDATE_BRANCH" ] || die "分支名不能为空"
    say "开始更新: $UPDATE_REPO@$UPDATE_BRANCH"

    install_root=""
    tmpdir=""
    # ---- 本地 git 仓库: fetch + 快进合并, 只拉增量 ----
    if [ -d "$src/.git" ] && command -v git >/dev/null 2>&1; then
        fetch_timeout=""
        if command -v timeout >/dev/null 2>&1; then
            fetch_timeout="timeout 90"
        fi
        say "更新本地仓库并合并 ($UPDATE_REPO@$UPDATE_BRANCH, 最多等 90 秒)"
        # 非交互 + 短连接超时: 设备没有 SSH 密钥/无法访问 GitHub 时快速失败,
        # 不会卡在密码或 host key 提示上看起来"没有反应"。
        if $fetch_timeout env GIT_TERMINAL_PROMPT=0 GIT_ASKPASS=/bin/true \
                GIT_SSH_COMMAND='ssh -o BatchMode=yes -o ConnectTimeout=8' \
                git -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=20 \
                -C "$src" fetch --prune origin "$UPDATE_BRANCH"; then
            cur=$(git -C "$src" symbolic-ref --short -q HEAD 2>/dev/null || true)
            if [ "$cur" != "$UPDATE_BRANCH" ]; then
                say "切换分支: ${cur:-detached} -> $UPDATE_BRANCH"
                git -C "$src" checkout -q "$UPDATE_BRANCH" 2>/dev/null \
                    || git -C "$src" checkout -q -b "$UPDATE_BRANCH" --track "origin/$UPDATE_BRANCH" \
                    || die "切换分支失败：本地有未提交改动，请先提交或还原后重试"
            fi
            git -C "$src" merge --ff-only "origin/$UPDATE_BRANCH" \
                || die "快进合并失败：本地有未提交改动或已经分叉，请先处理后再重试"
            install_root="$src"
        else
            say "本地仓库拉取失败或超时，改用压缩包下载"
        fi
    fi

    # ---- 非 git 目录或 fetch 失败: 下载仓库压缩包到临时目录 ----
    if [ -z "$install_root" ]; then
        tmpdir=$(mktemp -d "${TMPDIR:-/tmp}/tsf-update.XXXXXX") || die "无法创建临时目录"
        trap 'rm -rf "$tmpdir"' EXIT INT TERM
        say "从 GitHub 下载最新仓库 ($UPDATE_REPO@$UPDATE_BRANCH)"
        new_src=$("$py" - "$UPDATE_REPO" "$UPDATE_BRANCH" "$tmpdir" <<'PY'
import json
import os
import re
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
            total = int(response.headers.get("Content-Length") or 0)
            done = 0
            step = -20
            next_mb = 0
            while True:
                chunk = response.read(1 << 20)
                if not chunk:
                    break
                stream.write(chunk)
                done += len(chunk)
                if total:
                    pct = done * 100 // total
                    if pct >= step + 20:
                        step = pct
                        print("已下载 %d%% (%d/%d MB)" % (pct, done >> 20, total >> 20),
                              file=sys.stderr, flush=True)
                elif (done >> 20) >= next_mb + 1:
                    next_mb = done >> 20
                    print("已下载 %d MB" % next_mb, file=sys.stderr, flush=True)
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
        install_root="$new_src"
    fi

    [ -f "$install_root/scripts/install.py" ] || die "仓库内容不完整: 缺少 scripts/install.py"
    [ -f "$install_root/sentry-viewer.py" ] || die "仓库内容不完整: 缺少 sentry-viewer.py"
    new_ver=$("$py" -c 'import json, sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["version"])' \
        "$install_root/version.json" 2>/dev/null || printf 'unknown')
    say "获取成功: 版本 $new_ver"
    set -- --apply --start "$@"
    say "调用安装器 (update -> $new_ver)"
    if "$py" -B "$install_root/scripts/install.py" "$@"; then
        rc=0
    else
        rc=$?
    fi
    if [ -n "$tmpdir" ]; then
        rm -rf "$tmpdir"
    fi
    return "$rc"
}

if [ "$sub" = update ]; then
    run_update "$@"
    exit 0
fi

case "$sub" in
    check)   : ;;
    apply)   set -- --apply "$@" ;;
    install) set -- --apply --start "$@" ;;
    rollback) set -- --rollback "$@" ;;
esac

say "调用安装器 ($sub)"
exec "$py" -B "$src/scripts/install.py" "$@"
