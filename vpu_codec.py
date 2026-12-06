"""F50 / UMS9620 T760 VPU hardware transcode helper.

The runtime is the same SPRD VPU stack used by SentryPod: three kernel modules
(``vpu.ko``, ``sprd-ion.ko``, ``sprd-vpu-pw-domain.ko``) plus an Android
userspace encoder inside the existing ``/opt/mu300/android`` chroot.

Everything here is optional.  If the runtime is missing, the kernel does not
match, or loading fails, callers keep using the existing CPU/ffmpeg pipeline.
"""
import os
import re
import shlex
import shutil
import subprocess
import threading
import time

APP_DIR = os.environ.get("TSF_DIR") or "/opt/tesla-sentry"
HERE = os.path.dirname(os.path.abspath(__file__))
ANDROID_ROOT = os.environ.get("TSF_ANDROID_ROOT") or "/opt/mu300/android"
CHROOT_RUNTIME = os.environ.get("TSF_VPU_CHROOT_DIR") or os.path.join(ANDROID_ROOT, "opt/vpu-runtime")
EXPECTED_KVER = (os.environ.get("TSF_VPU_EXPECTED_KVER") or "").strip()
NODES = ("/dev/sprd_vsp", "/dev/vpu_enc0", "/dev/vpu_enc1", "/dev/ion")
BINARIES = ("vpu_transcode", "vpu_h264_dec", "vpu_h264_enc", "vpu_h265_dec", "vpu_h265_enc")
LIBS = ("libmemion.so", "libomx_avcdec_hw_sprd.so", "libomx_avcenc_hw_sprd.so",
        "libomx_hevcdec_hw_sprd.so", "libomx_hevcenc_hw_sprd.so")

_CACHE = {"t": 0.0, "v": None}
_LOAD_LOCK = threading.Lock()
_LOAD_TRY = {"t": 0.0, "v": ""}


def _first_dir(paths):
    for path in paths:
        if path and os.path.isdir(path):
            return path
    return ""


def runtime_dir():
    return _first_dir([
        os.environ.get("TSF_VPU_RUNTIME"),
        os.path.join(APP_DIR, "vpu-runtime"),
        os.path.join(HERE, "vpu-runtime"),
    ])


def loader_path():
    return _first_path([
        os.environ.get("TSF_VPU_LOADER"),
        # 安装包把 scripts/ 下的脚本平铺到 APP_DIR；源码运行时才在 scripts/。
        os.path.join(APP_DIR, "vpu-load.sh"),
        os.path.join(HERE, "vpu-load.sh"),
        os.path.join(APP_DIR, "scripts/vpu-load.sh"),
        os.path.join(HERE, "scripts/vpu-load.sh"),
    ])


def _first_path(paths):
    for path in paths:
        if path and os.path.isfile(path):
            return path
    return ""


def _chroot_ready():
    if not os.path.isdir(CHROOT_RUNTIME):
        return False
    for name in BINARIES:
        if not os.path.isfile(os.path.join(CHROOT_RUNTIME, name)):
            return False
    for name in LIBS:
        if not os.path.isfile(os.path.join(CHROOT_RUNTIME, name)):
            return False
    return True


def _nodes_ready():
    return all(os.path.exists(path) for path in NODES)


def _kver():
    try:
        with open("/proc/sys/kernel/osrelease", encoding="utf-8") as stream:
            return stream.read().strip()
    except OSError:
        return ""


def _module_vermagic():
    """读取随包 vpu.ko 实际编译的内核版本，避免写死 5.4.254。"""
    runtime = runtime_dir()
    path = os.path.join(runtime, "ko", "vpu.ko") if runtime else ""
    if not path or not os.path.isfile(path):
        return ""
    try:
        with open(path, "rb") as stream:
            data = stream.read(2 << 20)
    except OSError:
        return ""
    match = re.search(rb"vermagic=([^\s\x00]+)", data)
    return match.group(1).decode("utf-8", "replace") if match else ""


def expected_kver():
    return EXPECTED_KVER or _module_vermagic()


def _load(reason):
    """Run the idempotent loader once every 30 seconds at most."""
    now = time.monotonic()
    if now - _LOAD_TRY["t"] < 30:
        return _LOAD_TRY["v"]
    _LOAD_TRY["t"] = now
    with _LOAD_LOCK:
        runtime = runtime_dir()
        loader = loader_path()
        if not runtime:
            _LOAD_TRY["v"] = "未找到 vpu-runtime 目录"
            return _LOAD_TRY["v"]
        if not loader:
            _LOAD_TRY["v"] = "未找到 vpu-load.sh（已查找安装目录 %s 和 scripts/）" % APP_DIR
            return _LOAD_TRY["v"]
        env = os.environ.copy()
        env.update({
            "VPU_RUNTIME_DIR": runtime,
            "VPU_ANDROID_ROOT": ANDROID_ROOT,
            "VPU_EXPECTED_KVER": expected_kver(),
            "VPU_CHROOT_TARGET": "/" + os.path.relpath(CHROOT_RUNTIME, ANDROID_ROOT),
        })
        try:
            proc = subprocess.run(["/bin/sh", loader], env=env, capture_output=True,
                                  text=True, timeout=30, errors="replace")
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            if proc.returncode == 0:
                _LOAD_TRY["v"] = ""
            else:
                _LOAD_TRY["v"] = (detail[-1] if detail else "VPU 运行时加载失败")
        except (OSError, subprocess.TimeoutExpired) as exc:
            _LOAD_TRY["v"] = "VPU 运行时加载失败: %s" % exc
        _CACHE.update(t=0.0, v=None)
        return _LOAD_TRY["v"]


def probe(auto_load=False, refresh=False):
    now = time.monotonic()
    if not refresh and _CACHE["v"] is not None and now - _CACHE["t"] < 3:
        return _CACHE["v"]
    kver = _kver()
    expected = expected_kver()
    nodes = _nodes_ready()
    chroot = _chroot_ready()
    runtime = runtime_dir()
    reason = ""
    if kver and expected and kver != expected:
        reason = "内核 %s 与 VPU 模块 vermagic %s 不匹配" % (kver, expected)
    elif not nodes or not chroot:
        # 已经加载好的设备（节点 + chroot 运行时齐全）不需要本地 vpu-runtime 也能编码；
        # 本地 runtime 只在需要首次加载/同步 chroot 时使用。
        if auto_load and runtime:
            reason = _load(reason)
            nodes = _nodes_ready()
            chroot = _chroot_ready()
        elif not runtime:
            reason = "未安装 vpu-runtime（请用完整 apk / 离线包升级）"
        if not reason and (not nodes or not chroot):
            reason = "VPU 模块已加载但设备节点/chroot 运行时仍不完整"
    ok = bool(not reason and nodes and chroot)
    status = {"available": ok, "kernel": kver, "expected_kernel": expected,
              "nodes": [p for p in NODES if os.path.exists(p)],
              "chroot_ready": chroot, "runtime": runtime,
              "reason": "" if ok else reason}
    _CACHE.update(t=now, v=status)
    return status


def available(auto_load=True):
    return bool(probe(auto_load=auto_load).get("available"))


def warmup():
    probe(auto_load=True, refresh=True)


def reset():
    """清空探测/加载缓存，驱动修复后重新判断硬件是否可用。"""
    _CACHE.update(t=0.0, v=None)
    _LOAD_TRY.update(t=0.0, v="")
    return probe(auto_load=True, refresh=True)


def _parse_input(src):
    """Return (host_path, offset|None, size|None) for a normal path or ffmpeg subfile URI."""
    text = str(src)
    match = re.match(r"^subfile,,start,(\d+),end,(\d+),,:(.+)$", text)
    if match:
        start, end, path = int(match.group(1)), int(match.group(2)), match.group(3)
        return path, start, max(0, end - start)
    return text, None, None


def build_transcode_cmd(src, out_path, width, height, fps, bitrate_kbps, codec,
                        ss=None, dur=None, transport="mp4", audio_from=None):
    """Build a shell command that runs vpu_transcode and remuxes to the final container.

    Returns None when hardware is unavailable, so the caller can use CPU/ffmpeg.
    ``audio_from`` keeps the original AAC track for full-clip variants; preview
    segments pass None because the existing preview pipeline is video-only.
    """
    status = probe(auto_load=True)
    if not status.get("available"):
        return None
    parsed = _parse_input(src)
    if not parsed:
        return None
    in_path, offset, size = parsed
    if not os.path.isfile(in_path):
        return None
    out_path = os.path.abspath(out_path)
    out_dir = os.path.dirname(out_path) or "."
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError:
        return None
    ffmpeg = os.environ.get("TSF_FFMPEG") or next(
        (path for path in ("/opt/tesla-sentry/runtime/bin/ffmpeg", "/usr/bin/ffmpeg",
                           "/usr/local/bin/ffmpeg") if os.path.isfile(path)), "")
    ffmpeg = ffmpeg or shutil.which("ffmpeg") or ""
    if not ffmpeg or not os.path.isfile(ffmpeg):
        return None
    video_tmp = out_path + ".vpu.mp4"
    vpu_args = [
        "--format", "mp4", "--codec", "h265" if codec == "h265" else "h264",
        "--out-file", os.path.basename(video_tmp),
        "--width", str(int(width)), "--height", str(int(height)),
        "--fps", str(int(fps or 24)), "--bitrate", str(int(bitrate_kbps) * 1000),
        "--gop-sec", "2.0",
    ]
    if ss is not None:
        vpu_args += ["--ss", "%.3f" % max(0.0, float(ss))]
    if dur is not None:
        vpu_args += ["--dur", "%.3f" % max(0.02, float(dur))]
    if offset is not None:
        vpu_args += ["--offset", str(offset)]
    if size is not None:
        vpu_args += ["--size", str(size)]

    if transport == "ts":
        remux = [ffmpeg, "-nostdin", "-loglevel", "error", "-y", "-i", video_tmp,
                 "-map", "0:v:0", "-c", "copy"]
        if ss is not None:
            # 每个分片单独转码，必须把 PTS 平移到全片时间轴，否则 HLS 每段都从 0 开始。
            remux += ["-output_ts_offset", "%.3f" % max(0.0, float(ss))]
        remux += ["-f", "mpegts", out_path]
    elif audio_from:
        remux = [ffmpeg, "-nostdin", "-loglevel", "error", "-y",
                 "-i", str(audio_from), "-i", video_tmp,
                 "-map", "0:a?", "-map", "1:v:0", "-c", "copy", "-shortest",
                 "-movflags", "+faststart"]
        if codec == "h265":
            remux += ["-tag:v", "hvc1"]
        # 临时文件名带 .vputmp 后缀, ffmpeg 无法据此推断容器, 必须显式指定 mp4。
        remux += ["-f", "mp4", out_path]
    else:
        remux = [ffmpeg, "-nostdin", "-loglevel", "error", "-y", "-i", video_tmp,
                 "-map", "0:v:0", "-c", "copy", "-movflags", "+faststart"]
        if codec == "h265":
            remux += ["-tag:v", "hvc1"]
        remux += ["-f", "mp4", out_path]

    chroot_bin = "/" + os.path.relpath(CHROOT_RUNTIME, ANDROID_ROOT)
    script = (
        "unset LD_PRELOAD LD_LIBRARY_PATH; "
        "rm -f {out} {video_tmp}; "
        "exec 3<{inp}; exec 4<{outdir}; "
        "{chroot} {android} {bin} --in-fd 3 --out-dir-fd 4 {vpu_args} || {{ rc=$?; rm -f {video_tmp}; exit $rc; }}; "
        "{remux}; rc=$?; rm -f {video_tmp}; exit $rc"
    ).format(
        out=shlex.quote(out_path),
        video_tmp=shlex.quote(video_tmp),
        inp=shlex.quote(in_path),
        outdir=shlex.quote(out_dir),
        chroot=shlex.quote("/usr/sbin/chroot"),
        android=shlex.quote(ANDROID_ROOT),
        bin=shlex.quote(chroot_bin.rstrip("/") + "/vpu_transcode"),
        vpu_args=" ".join(shlex.quote(item) for item in vpu_args),
        remux=" ".join(shlex.quote(item) for item in remux),
    )
    return ["sh", "-c", script]
