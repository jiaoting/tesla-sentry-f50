#!/bin/sh
# 构建 Tesla Cloud Sentry F50 的 OpenWrt 离线安装包（aarch64 + musl）。
#
# 产物：
#   dist/tesla-sentry-f50-offline-<version>.run
#   自解压安装器，直接执行：
#     sudo sh tesla-sentry-f50-offline-<version>.run
#   安装过程只使用包内 runtime/，不调用 git、apk、opkg 或任何在线下载。
#
# 需要 Linux aarch64 主机和 apk-tools（Alpine 3.23+）：
#   apk add curl ca-certificates blkid e2fsprogs e2fsprogs-extra flock losetup xz openssl
#   sudo ./openwrt/build-offline.sh
# 构建阶段会下载固定版本的便携 CPython 和 Noto Sans SC 字体；可用
# TSF_OFFLINE_CACHE 指定缓存目录，避免重复下载。
set -eu

root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
if [ "$(id -u)" != 0 ]; then
    if command -v sudo >/dev/null 2>&1; then
        exec sudo -E sh "$0" "$@"
    fi
    echo "请用 root 或 sudo 运行" >&2
    exit 1
fi

die() { echo "[ERROR] $*" >&2; exit 1; }

[ "$(uname -s)" = Linux ] && [ "$(uname -m)" = aarch64 ] ||
    die "离线运行库必须在 Linux aarch64 上构建（例如 Alpine 3.23 aarch64）"

version=$(sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$root/version.json" | head -n 1)
[ -n "$version" ] || die "无法从 version.json 读取版本号"

# APK 信任公钥：分发时随包安装到 /etc/apk/keys，供后续 apk/网页上传校验签名。
sign_key="${APK_SIGN_KEY:-}"
sign_pub="${APK_SIGN_PUBKEY:-}"
if [ -n "$sign_key" ]; then
    [ -f "$sign_key" ] || die "APK_SIGN_KEY 文件不存在: $sign_key"
elif [ -n "$sign_pub" ]; then
    [ -f "$sign_pub" ] || die "APK_SIGN_PUBKEY 文件不存在: $sign_pub"
elif [ -f "$root/openwrt/apk-key.pem" ]; then
    sign_pub="$root/openwrt/apk-key.pem"
else
    die "缺少 APK 签名公钥：设置 APK_SIGN_KEY 或 APK_SIGN_PUBKEY"
fi

cache=${TSF_OFFLINE_CACHE:-/tmp/tsf-offline-cache}
mkdir -p "$cache"

PBS_NAME='cpython-3.12.16+20261201-aarch64-unknown-linux-musl-install_only_stripped.tar.gz'
PBS_URL='https://github.com/astral-sh/python-build-standalone/releases/download/20261201/cpython-3.12.16%2B20261201-aarch64-unknown-linux-musl-install_only_stripped.tar.gz'
PBS_SHA='c796c6effc4a8dee6bd724b4558fda79515d555799a819a6f586a862c2bc2273'
FONT_NAME='NotoSansSC.ttf'
FONT_URL='https://raw.githubusercontent.com/google/fonts/2894aab31764f10f29c421bdfd2340d3b382d384/ofl/notosanssc/NotoSansSC%5Bwght%5D.ttf'
FONT_SHA='a3041811a78c361b1de50f953c805e0244951c21c5bd412f7232ef0d899af0da'

fetch() {
    url=$1
    sha=$2
    out=$3
    if [ -f "$out" ] && echo "$sha  $out" | sha256sum -c - >/dev/null 2>&1; then
        return 0
    fi
    echo "==> 下载 $(basename "$out")"
    tmp="$out.part"
    rm -f "$tmp"
    if command -v curl >/dev/null 2>&1; then
        curl -fL --retry 3 --connect-timeout 20 --max-time 600 -o "$tmp" "$url" ||
            die "下载失败: $url"
    elif command -v wget >/dev/null 2>&1; then
        wget -O "$tmp" "$url" || die "下载失败: $url"
    else
        die "需要 curl 或 wget 下载构建依赖"
    fi
    echo "$sha  $tmp" | sha256sum -c - >/dev/null 2>&1 ||
        die "SHA-256 校验失败: $(basename "$out")"
    mv "$tmp" "$out"
}

fetch "$PBS_URL" "$PBS_SHA" "$cache/$PBS_NAME"
fetch "$FONT_URL" "$FONT_SHA" "$cache/$FONT_NAME"

for tool in flock losetup blkid mke2fs tune2fs; do
    command -v "$tool" >/dev/null 2>&1 || die "缺少构建依赖: $tool（Alpine: apk add flock losetup blkid e2fsprogs e2fsprogs-extra）"
done
[ -x /bin/busybox ] || die "缺少 /bin/busybox"
[ -f /etc/ssl/certs/ca-certificates.crt ] || die "缺少 ca-certificates"
[ -e /lib/ld-musl-aarch64.so.1 ] || die "缺少 musl 动态加载器"

# 必须使用 util-linux 版本：busybox flock/losetup 不支持安装器的自检参数。
flock --version >/dev/null 2>&1 || die "flock 不是 util-linux 版本"
losetup --version >/dev/null 2>&1 || die "losetup 不是 util-linux 版本"
blkid --version >/dev/null 2>&1 || die "blkid 不可用"

stage=$(mktemp -d "${TMPDIR:-/tmp}/tsf-offline.XXXXXX") || exit 1
trap 'rm -rf "$stage"' EXIT INT TERM

pkg="$stage/tesla-sentry-f50-offline-$version"
runtime="$pkg/runtime"
mkdir -p "$pkg/scripts" "$pkg/openwrt/init.d" "$pkg/vendor/ffmpeg" \
    "$runtime/bin" "$runtime/lib" "$runtime/fonts" "$runtime/certs" "$runtime/etc"

if [ -n "$sign_pub" ]; then
    cp "$sign_pub" "$stage/apk-key.pem"
else
    command -v openssl >/dev/null 2>&1 || die "需要 openssl 从 APK_SIGN_KEY 推导公钥"
    if ! openssl pkey -in "$sign_key" -pubout -out "$stage/apk-key.pem" 2>/dev/null; then
        openssl rsa -in "$sign_key" -pubout -out "$stage/apk-key.pem" 2>/dev/null ||
            die "无法从 APK_SIGN_KEY 推导公钥"
    fi
fi
chmod 644 "$stage/apk-key.pem"
cp -p "$stage/apk-key.pem" "$pkg/apk-key.pem"
mkdir -p "$root/dist"

for file in sentry-viewer.py tesla-live-sync.py storage_allocation.py storage_resize.py \
            exfat_volume.py image_media.py vpu_codec.py driver_manager.py \
            version.json install.sh uninstall.sh; do
    cp -p "$root/$file" "$pkg/$file"
done
cp -p "$root"/scripts/* "$pkg/scripts/"
cp -a "$root"/vpu-runtime "$pkg/vpu-runtime"
cp -p "$root"/openwrt/init.d/* "$pkg/openwrt/init.d/"
cp -p "$root"/vendor/ffmpeg/*.tar.xz "$pkg/vendor/ffmpeg/"
chmod 755 "$pkg"/scripts/*.py "$pkg"/scripts/*.sh "$pkg"/vpu-runtime/bin/*

# ---- 便携 CPython（aarch64 musl，自带标准库，仅依赖系统 musl 加载器）----
rm -rf "$stage/pbs" && mkdir -p "$stage/pbs"
tar -xzf "$cache/$PBS_NAME" -C "$stage/pbs"
pbs="$stage/pbs/python"
[ -x "$pbs/bin/python3.12" ] || die "便携 Python 目录结构不符合预期"
cp "$pbs/bin/python3.12" "$runtime/bin/python3"
cp -a "$pbs/lib/python3.12" "$runtime/lib/"

# 去掉安装器不需要的测试/IDE/打包与 Tcl/Tk 组件，减少体积。
for name in test idlelib tkinter turtledemo ensurepip lib2to3 pydoc_data site-packages __pycache__; do
    rm -rf "$runtime/lib/python3.12/$name"
done
rm -f "$runtime"/lib/python3.12/lib-dynload/_tkinter*.so
rm -rf "$runtime"/lib/python3.12/config-*
find "$runtime/lib/python3.12" -type d -name __pycache__ -exec rm -rf {} \; 2>/dev/null || true

# ---- FFmpeg/ffprobe（仓库自带静态 aarch64 构建）----
rm -rf "$stage/ffmpeg" && mkdir -p "$stage/ffmpeg"
xz -dc "$pkg"/vendor/ffmpeg/*.tar.xz | tar -xf - -C "$stage/ffmpeg"
ffdir=$(find "$stage/ffmpeg" -mindepth 1 -maxdepth 1 -type d -name 'ffmpeg-*' | head -n 1)
[ -n "$ffdir" ] || die "FFmpeg 压缩包目录结构不符合预期"
cp "$ffdir/ffmpeg" "$runtime/bin/ffmpeg"
cp "$ffdir/ffprobe" "$runtime/bin/ffprobe"

# ---- musl 加载器与磁盘工具 ----
cp -L /lib/ld-musl-aarch64.so.1 "$runtime/lib/ld-musl-aarch64.so.1"
cp /bin/busybox "$runtime/bin/busybox"
cp -L "$(command -v flock)" "$runtime/bin/flock"
cp -L "$(command -v losetup)" "$runtime/bin/losetup.real"
cp -L "$(command -v blkid)" "$runtime/bin/blkid.real"
cp -L "$(command -v mke2fs)" "$runtime/bin/mkfs.ext4.real"
cp -L "$(command -v tune2fs)" "$runtime/bin/tune2fs.real"
cp /etc/mke2fs.conf "$runtime/etc/mke2fs.conf"
# 5.4 内核不认识 orphan_file, 运行时默认格式化必须关闭该特性
sed -i 's/,\{0,1\}orphan_file//g' "$runtime/etc/mke2fs.conf"

copy_lib() {
    name=$1
    src=$(find /usr/lib /lib -maxdepth 1 -name "$name" -print -quit 2>/dev/null || true)
    [ -n "$src" ] || die "缺少运行库: $name"
    cp -L "$src" "$runtime/lib/$name"
}
for lib in libblkid.so.1 libeconf.so.0 libuuid.so.1 libext2fs.so.2 libcom_err.so.2 libe2p.so.2 \
           libsmartcols.so.1; do
    copy_lib "$lib"
done

# 逐个核对磁盘工具的动态依赖，防止漏拷只有构建机才有的库。
for tool in losetup.real blkid.real mkfs.ext4.real tune2fs.real flock; do
    [ -x "$runtime/bin/$tool" ] || continue
    deps=$(ldd "$runtime/bin/$tool" 2>/dev/null || true)
    for lib in $(printf '%s\n' "$deps" | awk '$2 == "=>" && $3 ~ /^\// { print $1 }'); do
        case "$lib" in
            libc.musl-*|ld-musl-*) continue ;;
        esac
        [ -f "$runtime/lib/$lib" ] || die "运行库缺少 $lib（$tool 依赖）"
    done
done

# busybox 多合一工具：保留一个 busybox，其余用极小的 sh 包装器。
for applet in mount umount readlink setsid; do
    cat > "$runtime/bin/$applet" <<EOF
#!/bin/sh
dir=\$(CDPATH= cd -- "\$(dirname -- "\$0")" && pwd)
exec "\$dir/busybox" $applet "\$@"
EOF
done

cat > "$runtime/bin/losetup" <<'EOF'
#!/bin/sh
dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
LD_LIBRARY_PATH="$dir/../lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" exec "$dir/losetup.real" "$@"
EOF

cat > "$runtime/bin/blkid" <<'EOF'
#!/bin/sh
dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
LD_LIBRARY_PATH="$dir/../lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" exec "$dir/blkid.real" "$@"
EOF

cat > "$runtime/bin/mkfs.ext4" <<'EOF'
#!/bin/sh
dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
LD_LIBRARY_PATH="$dir/../lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" \
MKE2FS_CONFIG="$dir/../etc/mke2fs.conf" exec "$dir/mkfs.ext4.real" -t ext4 "$@"
EOF

cat > "$runtime/bin/tune2fs" <<'EOF'
#!/bin/sh
dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
LD_LIBRARY_PATH="$dir/../lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" exec "$dir/tune2fs.real" "$@"
EOF

cp "$cache/$FONT_NAME" "$runtime/fonts/NotoSansSC.ttf"
cp /etc/ssl/certs/ca-certificates.crt "$runtime/certs/cacert.pem"

# 把可能存在的符号链接全部展开；install.py 明确拒绝运行库中的符号链接。
if find "$runtime" -type l | grep -q .; then
    find "$runtime" -type l | while IFS= read -r link; do
        real=$(readlink -f "$link") || die "无法解析符号链接: $link"
        cp -L "$real" "$link.tmp"
        rm -f "$link"
        mv "$link.tmp" "$link"
    done
fi

# 安装器只接受 644/755 两种权限。
find "$runtime" -type f -exec chmod 644 {} \;
find "$runtime/bin" -type f -exec chmod 755 {} \;
chmod 755 "$pkg/install.sh" "$pkg/uninstall.sh"
chmod 755 "$pkg"/scripts/*.py "$pkg"/scripts/*.sh
chmod 755 "$pkg"/openwrt/init.d/*
chmod 644 "$runtime/fonts/NotoSansSC.ttf" "$runtime/certs/cacert.pem" "$pkg/apk-key.pem"

# ---- 自检：Python 标准库、子进程重启、磁盘工具、四路合成、中文水印、H.264 ----
export PYTHONDONTWRITEBYTECODE=1
"$runtime/bin/python3" -B -c \
    'import ssl,fcntl,http.server,zipfile,threading,ctypes,sqlite3,bz2,lzma,zlib,multiprocessing,hashlib,socket'
expected=$(readlink -f "$runtime/bin/python3")
actual=$("$runtime/bin/python3" -B -c 'import sys; print(sys.executable)')
[ "$(readlink -f "$actual")" = "$expected" ] || die "离线 Python 子进程无法通过自带路径重启"
"$runtime/bin/blkid" --version >/dev/null 2>&1 || die "离线 blkid 自检失败"
"$runtime/bin/flock" --version >/dev/null 2>&1 || die "离线 flock 自检失败"
"$runtime/bin/losetup" --version >/dev/null 2>&1 || die "离线 losetup 自检失败"

work="$stage/ffcheck"
mkdir -p "$work"
printf '1\n00:00:00,000 --> 00:00:01,000\n行车记录\n' > "$work/test.srt"
graph="[0:v]split=4[a][b][c][d];[a][b][c][d]xstack=inputs=4:layout=0_0|w0_0|0_h0|w0_h0,subtitles=test.srt:fontsdir=$runtime/fonts[v]"
if ! (cd "$work" && "$runtime/bin/ffmpeg" -v error -f lavfi -i 'color=size=160x90:rate=5' \
        -filter_complex "$graph" -map '[v]' -frames:v 5 -threads 1 -c:v libx264 \
        test.mp4 2>ffmpeg.err); then
    cat "$work/ffmpeg.err" >&2 || true
    die "离线 ffmpeg 编码自检失败"
fi
probe=$("$runtime/bin/ffprobe" -v error -select_streams v:0 \
    -show_entries stream=width,height,codec_name,nb_frames -of json "$work/test.mp4") ||
    die "离线 ffprobe 自检失败"
printf '%s' "$probe" | "$runtime/bin/python3" -B -c \
    'import json,sys; s=json.load(sys.stdin)["streams"][0]; assert (s.get("width"),s.get("height"),s.get("codec_name"),s.get("nb_frames"))==(320,180,"h264","5"), s' ||
    die "离线 ffmpeg 输出参数不符合预期"
"$runtime/bin/ffmpeg" -v error -i "$work/test.mp4" -f null - 2>"$work/ffmpeg-decode.err" ||
    { cat "$work/ffmpeg-decode.err" >&2 || true; die "离线 ffmpeg 解码自检失败"; }

find "$runtime" -type d -name __pycache__ -exec rm -rf {} \; 2>/dev/null || true

# ---- manifest：install.py 会逐文件校验大小/SHA-256/权限 ----
"$runtime/bin/python3" -B - "$runtime" <<'PY'
import hashlib
import json
import os
import sys

runtime = sys.argv[1]
files = {}
for base, dirs, names in os.walk(runtime):
    dirs.sort()
    names.sort()
    for name in names:
        path = os.path.join(base, name)
        rel = os.path.relpath(path, runtime).replace(os.sep, '/')
        if rel == 'manifest.json':
            continue
        if os.path.islink(path):
            raise SystemExit('离线运行库含符号链接: ' + rel)
        mode = 0o755 if os.stat(path).st_mode & 0o111 else 0o644
        os.chmod(path, mode)
        with open(path, 'rb') as stream:
            digest = hashlib.sha256(stream.read()).hexdigest()
        files[rel] = {'size': os.path.getsize(path), 'sha256': digest, 'mode': mode}
required = {'bin/python3', 'bin/ffmpeg', 'bin/ffprobe', 'bin/losetup', 'bin/blkid', 'bin/tune2fs',
            'bin/flock', 'bin/mount', 'bin/umount', 'bin/readlink', 'bin/setsid',
            'fonts/NotoSansSC.ttf', 'certs/cacert.pem', 'lib/ld-musl-aarch64.so.1'}
missing = required - set(files)
if missing:
    raise SystemExit('离线运行库缺少: ' + ', '.join(sorted(missing)))
with open(os.path.join(runtime, 'manifest.json'), 'w', encoding='utf-8') as stream:
    json.dump({'platform': 'aarch64-linux-musl', 'files': files}, stream,
              ensure_ascii=False, indent=1, sort_keys=True)
    stream.write('\n')
print('==> 运行库文件数: %d' % len(files))
PY
chmod 644 "$runtime/manifest.json"

mkdir -p "$root/dist"
run="$root/dist/tesla-sentry-f50-offline-$version.run"
payload="$stage/offline-payload.tar.gz"
rm -f "$run" "$payload"
tar -czf "$payload" -C "$stage" "tesla-sentry-f50-offline-$version"

cat > "$run" <<'STUB'
#!/bin/sh
# Tesla Cloud Sentry F50 离线安装器（自解压 .run）。
# 用法：sudo sh tesla-sentry-f50-offline-<version>.run [install.sh 参数]
set -eu
SELF=$0
case "$SELF" in
    /*) ;;
    *) SELF=$(CDPATH= cd -- "$(dirname -- "$SELF")" && pwd)/$(basename -- "$SELF") ;;
esac
if [ "$(id -u)" -ne 0 ]; then
    echo "请用 sudo 运行: sudo sh $SELF $*" >&2
    exit 1
fi
tmp=$(mktemp -d "${TMPDIR:-/tmp}/tsf-offline.XXXXXX")
trap 'rm -rf "$tmp"' EXIT INT TERM
line=$(awk '/^__TSF_PAYLOAD_BELOW__$/ { print NR + 1; exit }' "$SELF")
[ -n "$line" ] || { echo "安装包损坏：找不到载荷标记" >&2; exit 1; }
tail -n +"$line" "$SELF" | tar -xzf - -C "$tmp" || {
    echo "安装包损坏：解压失败" >&2
    exit 1
}
pkgdir=$(find "$tmp" -mindepth 1 -maxdepth 1 -type d -name 'tesla-sentry-f50-offline-*' | head -n 1)
[ -n "$pkgdir" ] || { echo "安装包损坏：目录结构不符合预期" >&2; exit 1; }
cd "$pkgdir"
sh ./install.sh "$@"
exit 0
__TSF_PAYLOAD_BELOW__
STUB
cat "$payload" >> "$run"
rm -f "$payload"
chmod 755 "$run"

# 自检：载荷必须能被 tar 正常读取。
line=$(awk '/^__TSF_PAYLOAD_BELOW__$/ { print NR + 1; exit }' "$run")
[ -n "$line" ] || die "自解压安装器缺少载荷标记"
tail -n +"$line" "$run" | tar -tzf - >/dev/null || die "自解压安装器载荷校验失败"

echo "==> 完成"
ls -lh "$run"
