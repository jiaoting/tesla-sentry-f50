#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SPRD VPU(vpu_transcode) 与 CPU(libx264) 转码质量/性能对比工具。

F50 的硬编不走 V4L2 M2M，而是 vpu-runtime + chroot 里的 vpu_transcode；
VPU 不可用时脚本会提示原因并保留 CPU 一栏。在设备上跑，用法示例:

    # 默认: 720p / 1500kbps / 取前 10 秒, 同时测 CPU 与 VPU
    python3 scripts/tsf-transcode-bench.py /mnt/archive/2026-12-01_12-00-00-front.mp4

    # 只测性能, 不算 PSNR/SSIM（快很多）
    python3 scripts/tsf-transcode-bench.py clip.mp4 --no-metrics

    # 一次跑多段/多个文件, 结果落 JSON
    python3 scripts/tsf-transcode-bench.py a.mp4 b.mp4 --json /tmp/bench.json

对比口径:
  * 两个编码器都用「相同分辨率 + 相同目标码率 + 相同帧率」, 这是相对公平的比法;
  * 画质指标以源视频为参考(缩放到输出分辨率后比 PSNR / SSIM / VMAF),
    数值越高越好; 同码率下 libx264 一般明显高于 VPU;
  * 同时记录耗时、实时倍率、CPU 秒数、文件大小与设备最高温度,
    温度用于判断是否已经进入温控降频。
"""

import argparse
import glob
import gzip
import json
import os
import platform
import re
import resource
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
try:
    import vpu_codec
except ImportError:
    vpu_codec = None

# 与 sentry-viewer.py 保持一致的画质档位 (宽, 高, kbps)
RES_SCALE = {"360p": (480, 360, 520), "480p": (640, 480, 900), "720p": (960, 720, 1500)}
FFMPEG_CANDIDATES = ["/opt/tesla-sentry/runtime/bin/ffmpeg", "/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg"]
FFPROBE_CANDIDATES = ["/opt/tesla-sentry/runtime/bin/ffprobe", "/usr/bin/ffprobe", "/usr/local/bin/ffprobe"]
ENCODERS = {
    "cpu": {"name": "libx264", "tag": "cpu-x264"},
    "vpu": {"name": "vpu_transcode", "tag": "vpu-hw"},
}


def vpu_available():
    if vpu_codec is None:
        return False
    try:
        return bool(vpu_codec.probe(auto_load=True).get("available"))
    except Exception:
        return False


def pick_bin(explicit, candidates, name):
    if explicit:
        if not (os.path.isfile(explicit) and os.access(explicit, os.X_OK)):
            sys.exit("找不到可执行的 %s: %s" % (name, explicit))
        return explicit
    for path in candidates:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    found = shutil.which(name)
    if found:
        return found
    sys.exit("找不到 %s，请用 --ffmpeg/--ffprobe 指定路径" % name)


def run(cmd, timeout=3600):
    """跑一个子进程，返回 (returncode, stdout, stderr)。"""
    try:
        p = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=timeout,
                           errors="replace")
        return p.returncode, p.stdout or "", p.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except OSError as ex:
        return 127, "", str(ex)


def child_cpu_seconds():
    """累计子进程 CPU 时间（用户态+内核态）。"""
    u = resource.getrusage(resource.RUSAGE_CHILDREN)
    return u.ru_utime + u.ru_stime


def max_temperature():
    vals = []
    for path in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
        try:
            with open(path) as f:
                vals.append(int(f.read().strip()) / 1000.0)
        except (OSError, ValueError):
            pass
    return max(vals) if vals else None


def _read_text(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as stream:
            return stream.read()
    except OSError:
        return ""


def _kernel_config():
    """读取内核配置；没有 /proc/config.gz 或 /boot/config-* 时返回空字符串。"""
    release = platform.release()
    for path, compressed in (("/proc/config.gz", True),
                             ("/boot/config-" + release, False)):
        if not os.path.isfile(path):
            continue
        try:
            if compressed:
                with gzip.open(path, "rt", encoding="utf-8", errors="replace") as stream:
                    return stream.read()
            return _read_text(path)
        except OSError:
            continue
    return ""


def kernel_video_report():
    """收集 V4L2 M2M 与 SPRD 私有 VPU 两套路径的状态。

    F50 走的是后者：vpu.ko 等私有模块生成 /dev/sprd_vsp、/dev/vpu_enc*，
    由 vpu-runtime 里的 vpu_transcode 编码，不需要 V4L2 M2M。
    """
    report = {
        "release": platform.release(),
        "video4linux": False,
        "dev_nodes": sorted(glob.glob("/dev/video*")),
        "sysfs_nodes": sorted(glob.glob("/sys/class/video4linux/video*")),
        "modules": [],
        "sprd_nodes": [p for p in ("/dev/sprd_vsp", "/dev/vpu_enc0", "/dev/vpu_enc1", "/dev/ion")
                       if os.path.exists(p)],
        "sprd_modules": [n for n in ("vpu", "sprd_ion", "sprd_vpu_pw_domain",
                                     "unisoc_iommu", "apsys_dvfs")
                         if os.path.isdir(os.path.join("/sys/module", n))],
        "vpu": vpu_available(),
        "compatible": "",
        "media_platform": None,
        "mem2mem_drivers": None,
    }
    for line in _read_text("/proc/devices").splitlines():
        if re.search(r"\bvideo4linux\b", line):
            report["video4linux"] = True
            break
    for name in ("videodev", "v4l2_mem2mem", "hantro_vpu", "sprd_vpu", "sprd_vsp"):
        if os.path.isdir(os.path.join("/sys/module", name)):
            report["modules"].append(name)
    report["compatible"] = _read_text("/proc/device-tree/compatible").replace("\0", " ").strip()
    config = _kernel_config()
    if config:
        report["media_platform"] = bool(re.search(r"^CONFIG_MEDIA_PLATFORM_SUPPORT=y", config, re.M))
        report["mem2mem_drivers"] = bool(re.search(r"^CONFIG_V4L_MEM2MEM_DRIVERS=y", config, re.M))
    return report


def print_kernel_video(report):
    print("内核: %s" % report["release"])
    print("V4L2 内核设备: %s" % ("有" if report["video4linux"] else
                                 "无（/proc/devices 未注册 video4linux）"))
    print("V4L2 节点: /dev %d 个, sysfs %d 个" %
          (len(report["dev_nodes"]), len(report["sysfs_nodes"])))
    if report["modules"]:
        print("已加载视频模块: %s" % ", ".join(report["modules"]))
    if report["media_platform"] is not None:
        print("内核配置: MEDIA_PLATFORM_SUPPORT=%s, V4L_MEM2MEM_DRIVERS=%s" %
              ("y" if report["media_platform"] else "n",
               "y" if report["mem2mem_drivers"] else "n"))
    print("SPRD VPU 节点: %s" % (", ".join(report["sprd_nodes"]) or "无"))
    if report["sprd_modules"]:
        print("SPRD VPU 模块: %s" % ", ".join(report["sprd_modules"]))
    print("SPRD VPU 编码: %s" % ("可用" if report["vpu"] else "不可用（将只测 CPU）"))


def ffmpeg_listing(ffmpeg, flag):
    rc, out, err = run([ffmpeg, "-hide_banner", flag], timeout=120)
    return (out + err)


def available_encoders(ffmpeg):
    text = ffmpeg_listing(ffmpeg, "-encoders")
    found = {key for key, meta in ENCODERS.items()
             if re.search(r"^\s*\S{6}\s+%s\s" % re.escape(meta["name"]), text, re.M)}
    if vpu_available():
        found.add("vpu")
    return found


def has_filter(ffmpeg, name):
    text = ffmpeg_listing(ffmpeg, "-filters")
    return re.search(r"^\s*\S+\s+%s\s" % re.escape(name), text, re.M) is not None


def probe(ffprobe, path):
    rc, out, err = run([ffprobe, "-v", "error", "-print_format", "json",
                        "-show_format", "-show_streams", path], timeout=120)
    if rc != 0:
        sys.exit("ffprobe 读取失败: %s\n%s" % (path, err.strip()[-400:]))
    data = json.loads(out)
    video = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
    if not video:
        sys.exit("文件里没有视频流: %s" % path)
    fps = 0.0
    for key in ("avg_frame_rate", "r_frame_rate"):
        raw = video.get(key) or ""
        if "/" in raw:
            num, den = raw.split("/", 1)
            try:
                if float(den):
                    fps = float(num) / float(den)
            except ValueError:
                pass
        if fps > 0:
            break
    return {
        "width": int(video.get("width") or 0),
        "height": int(video.get("height") or 0),
        "fps": round(fps, 2),
        "codec": video.get("codec_name") or "",
        "duration": float((data.get("format") or {}).get("duration") or 0),
    }


def encoder_args(kind, bitrate_kbps, preset, threads):
    if kind == "cpu":
        return ["-c:v", "libx264", "-preset", preset,
                "-b:v", "%dk" % bitrate_kbps,
                "-maxrate", "%dk" % (bitrate_kbps * 2),
                "-bufsize", "%dk" % (bitrate_kbps * 2),
                "-x264-params", "ref=2:bframes=0",
                "-threads", str(threads)]
    # VPU: 固定功能编码器, 不支持 preset/bframes, 只给目标码率
    return ["-c:v", "h264_v4l2m2m", "-b:v", "%dk" % bitrate_kbps]


def do_encode(ffmpeg, src, dst, kind, width, height, fps, bitrate_kbps,
              preset, threads, start, clip_seconds, src_duration=0):
    if kind == "vpu":
        if vpu_codec is None:
            return {"ok": False, "error": "vpu_codec 模块不可用", "wall": 0, "cpu": 0}
        cmd = vpu_codec.build_transcode_cmd(
            src, dst, width, height, fps, bitrate_kbps, "h264",
            ss=start or None, dur=clip_seconds or None, transport="mp4")
        if not cmd:
            return {"ok": False, "error": "SPRD VPU 不可用（缺少运行时或模块加载失败）",
                    "wall": 0, "cpu": 0}
    else:
        cmd = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
        if start:
            cmd += ["-ss", str(start)]
        if clip_seconds:
            cmd += ["-t", str(clip_seconds)]
        cmd += ["-i", src, "-an", "-sn", "-dn",
                "-vf", "scale=%d:%d:flags=bicubic,fps=%s" % (width, height, fps)]
        cmd += encoder_args(kind, bitrate_kbps, preset, threads)
        cmd += ["-pix_fmt", "yuv420p", "-movflags", "+faststart", dst]

    temp_before = max_temperature()
    cpu_before = child_cpu_seconds()
    t0 = time.perf_counter()
    rc, out, err = run(cmd)
    wall = time.perf_counter() - t0
    cpu = child_cpu_seconds() - cpu_before
    temp_after = max_temperature()

    if rc != 0 or not os.path.isfile(dst) or os.path.getsize(dst) == 0:
        return {"ok": False, "error": (err or out).strip()[-500:],
                "wall": round(wall, 2), "cpu": round(cpu, 2), "temp": temp_after}

    size = os.path.getsize(dst)
    duration = clip_seconds or max(0.0, src_duration - (start or 0))
    actual_kbps = (size * 8.0 / duration / 1000.0) if duration else 0.0
    return {
        "ok": True, "wall": round(wall, 2), "cpu": round(cpu, 2),
        "size": size, "actual_kbps": round(actual_kbps, 1),
        "realtime": round(duration / wall, 2) if wall and duration else 0.0,
        "temp_before": temp_before, "temp_after": temp_after,
    }


SSIM_RE = re.compile(r"All:\s*([0-9.]+)\s*\(([0-9.]+)\)")
AVG_PSNR_RE = re.compile(r"average:\s*([0-9.]+)")
VMAF_RE = re.compile(r"VMAF score:\s*([0-9.]+)")


def measure_quality(ffmpeg, src, out, width, height, want_vmaf):
    """以源视频为参考，比较 PSNR / SSIM（一次解码同时算）。"""
    chain = (
        "[0:v]setpts=PTS-STARTPTS,scale={w}:{h}:flags=bicubic[a];"
        "[1:v]setpts=PTS-STARTPTS,scale={w}:{h}:flags=bicubic[b];"
        "[a]split[a1][a2];[b]split[b1][b2];"
        "[a1][b1]ssim[o1];[a2][b2]psnr[o2]"
    ).format(w=width, h=height)
    cmd = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "info",
           "-i", out, "-i", src, "-lavfi", chain,
           "-map", "[o1]", "-map", "[o2]", "-f", "null", "-"]
    rc, std, err = run(cmd)
    text = std + err
    ssim, ssim_db, psnr = None, None, None
    m = SSIM_RE.search(text)
    if m:
        ssim, ssim_db = float(m.group(1)), float(m.group(2))
    m = AVG_PSNR_RE.search(text)
    if m:
        psnr = float(m.group(1))

    vmaf = None
    if want_vmaf and rc == 0:
        chain2 = (
            "[0:v]setpts=PTS-STARTPTS,scale={w}:{h}:flags=bicubic[a];"
            "[1:v]setpts=PTS-STARTPTS,scale={w}:{h}:flags=bicubic[b];"
            "[a][b]libvmaf"
        ).format(w=width, h=height)
        rc2, std2, err2 = run([ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "info",
                               "-i", out, "-i", src, "-lavfi", chain2,
                               "-f", "null", "-"])
        m = VMAF_RE.search(std2 + err2)
        if m:
            vmaf = float(m.group(1))
    return {"psnr": psnr, "ssim": ssim, "ssim_db": ssim_db, "vmaf": vmaf, "ok": rc == 0}


def snap16(value):
    """VPU 通常要求宽高是 16 的整数倍, 否则驱动直接报错。"""
    return max(16, int(round(value / 16.0)) * 16)


def fmt(value, digits=1, dash="-"):
    if value is None:
        return dash
    if isinstance(value, float):
        return ("%%.%df" % digits) % value
    return str(value)


def _width(text):
    """按终端显示宽度算长度（中文算 2 列）。"""
    total = 0
    for ch in str(text):
        total += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return total


def _pad(text, width):
    return str(text) + " " * max(0, width - _width(text))


def print_table(rows, title):
    headers = ["编码器", "目标kbps", "实测kbps", "大小MB", "耗时s", "实时x",
               "CPU s", "PSNR", "SSIM", "VMAF", "温度℃"]
    widths = [14, 9, 9, 8, 8, 8, 8, 7, 8, 7, 8]
    print("\n== %s ==" % title)
    print("  ".join(_pad(h, w) for h, w in zip(headers, widths)))
    for r in rows:
        cells = [
            r["kind"],
            fmt(r.get("target")),
            fmt(r.get("actual_kbps")),
            fmt((r.get("size") or 0) / 1048576.0, 2),
            fmt(r.get("wall"), 2),
            fmt(r.get("realtime"), 2),
            fmt(r.get("cpu"), 1),
            fmt((r.get("quality") or {}).get("psnr"), 2),
            fmt((r.get("quality") or {}).get("ssim"), 4),
            fmt((r.get("quality") or {}).get("vmaf"), 2),
            fmt(r.get("temp"), 1),
        ]
        print("  ".join(_pad(c, w) for c, w in zip(cells, widths)))
        if not r.get("ok", True):
            print("    └ 失败: %s" % r.get("error", ""))


def compare_one(ffmpeg, ffprobe, src, args, encoders, filters):
    meta = probe(ffprobe, src)
    if args.quality in RES_SCALE:
        width, height, kbps = RES_SCALE[args.quality]
    else:
        width = meta["width"] or 1280
        height = meta["height"] or 960
        kbps = args.kbps or 2000
    kbps = args.kbps or kbps
    fps = args.fps or meta["fps"] or 24
    fps = min(fps, 60)
    # VPU 对奇数/非 16 对齐尺寸敏感, 统一对齐到 16 的整数倍
    width, height = snap16(width), snap16(height)

    print("\n### %s" % src)
    print("    源: %dx%d @%sfps %s  时长 %.1fs" %
          (meta["width"], meta["height"], meta["fps"], meta["codec"], meta["duration"]))
    print("    输出: %dx%d @%sfps  %dkbps  片段 %.1fs" %
          (width, height, fps, kbps, args.clip_seconds or meta["duration"]))

    rows = []
    order = args.order or ["cpu", "vpu"]
    for kind in order:
        if kind not in encoders:
            rows.append({"kind": kind, "target": kbps, "ok": False,
                         "error": "%s 不可用（ffmpeg -encoders 里没有 %s）"
                                  % (ENCODERS[kind]["name"], ENCODERS[kind]["name"])})
            continue
        out = os.path.join(args.workdir, "%s.%s.%s.mp4" %
                           (os.path.splitext(os.path.basename(src))[0],
                            ENCODERS[kind]["tag"], args.quality))
        print("    → 正在编码 %s ..." % ENCODERS[kind]["name"])
        result = do_encode(ffmpeg, src, out, kind, width, height, fps, kbps,
                           args.preset, args.threads, args.start, args.clip_seconds,
                           src_duration=meta["duration"])
        result["kind"] = ENCODERS[kind]["name"]
        result["target"] = kbps
        result["output"] = out
        if result.get("ok"):
            result["temp"] = result.pop("temp_after", None)
            if not args.no_metrics:
                print("    → 正在计算 PSNR / SSIM%s ..." % (" / VMAF" if filters.get("libvmaf") else ""))
                result["quality"] = measure_quality(ffmpeg, src, out, width, height,
                                                    filters.get("libvmaf"))
        rows.append(result)
        if not args.keep and result.get("ok"):
            try:
                os.unlink(out)
            except OSError:
                pass

    print_table(rows, os.path.basename(src))
    ok_rows = [r for r in rows if r.get("ok") and r.get("wall")]
    if len(ok_rows) == 2:
        fast, slow = sorted(ok_rows, key=lambda r: r["wall"])
        q = [r for r in ok_rows if r.get("quality")]
        print("\n    速度: %s 比 %s 快 %.2f 倍" %
              (fast["kind"], slow["kind"], slow["wall"] / max(fast["wall"], 1e-6)))
        if len(q) == 2:
            qa, qb = sorted(q, key=lambda r: (r["quality"].get("ssim") or 0), reverse=True)
            delta = (qa["quality"].get("ssim") or 0) - (qb["quality"].get("ssim") or 0)
            print("    画质(SSIM): %s 高 %.4f" % (qa["kind"], delta))
    return {"source": src, "meta": meta,
            "output": {"width": width, "height": height, "fps": fps, "kbps": kbps},
            "rows": rows}


def main():
    ap = argparse.ArgumentParser(description="VPU vs CPU 转码质量/性能对比")
    ap.add_argument("sources", nargs="+", help="待测视频文件")
    ap.add_argument("--ffmpeg", default=None, help="ffmpeg 路径")
    ap.add_argument("--ffprobe", default=None, help="ffprobe 路径")
    ap.add_argument("--quality", default="720p", choices=list(RES_SCALE) + ["orig"],
                    help="画质档位（默认 720p=960x720/1500kbps）")
    ap.add_argument("--kbps", type=int, default=0, help="自定义目标码率，覆盖档位默认值")
    ap.add_argument("--fps", type=float, default=0, help="输出帧率，默认取源帧率")
    ap.add_argument("--preset", default="superfast", help="libx264 preset（默认 superfast）")
    ap.add_argument("--threads", type=int, default=4, help="libx264 线程数（默认 4，与设备一致）")
    ap.add_argument("--start", type=float, default=0, help="从第几秒开始截取")
    ap.add_argument("--clip-seconds", type=float, default=10,
                    help="每个文件取多少秒（默认 10；0 表示整段）")
    ap.add_argument("--order", default="cpu,vpu", help="测试顺序，默认 cpu,vpu（先测 CPU 再测 VPU）")
    ap.add_argument("--no-metrics", action="store_true", help="只测速度，不算 PSNR/SSIM")
    ap.add_argument("--json", default=None, help="把结果写入 JSON")
    ap.add_argument("--workdir", default=None, help="临时目录（默认系统临时目录）")
    ap.add_argument("--keep", action="store_true", help="保留转码产物，便于人眼对比")
    args = ap.parse_args()

    args.order = [x.strip() for x in (args.order or "").split(",") if x.strip()]
    for kind in args.order:
        if kind not in ENCODERS:
            sys.exit("--order 只支持 cpu,vpu")

    ffmpeg = pick_bin(args.ffmpeg, FFMPEG_CANDIDATES, "ffmpeg")
    ffprobe = pick_bin(args.ffprobe, FFPROBE_CANDIDATES, "ffprobe")
    encoders = available_encoders(ffmpeg)
    if not encoders:
        sys.exit("没有可用的编码器（libx264 与 SPRD VPU 都不可用），无法对比")

    kernel = kernel_video_report()
    print_kernel_video(kernel)
    filters = {"libvmaf": False if args.no_metrics else has_filter(ffmpeg, "libvmaf")}
    print("ffmpeg: %s" % ffmpeg)
    print("可用编码器: %s" % ", ".join(sorted(ENCODERS[k]["name"] for k in encoders)))
    print("libvmaf: %s" % ("有" if filters["libvmaf"] else "无（跳过 VMAF）"))
    temp = max_temperature()
    print("当前最高温度: %s" % (("%.1f℃" % temp) if temp is not None else "不可读"))

    owns_workdir = args.workdir is None
    args.workdir = args.workdir or tempfile.mkdtemp(prefix="tsf-bench-")
    os.makedirs(args.workdir, exist_ok=True)

    results = []
    try:
        for src in args.sources:
            if not os.path.isfile(src):
                print("\n跳过（文件不存在）: %s" % src)
                continue
            results.append(compare_one(ffmpeg, ffprobe, src, args, encoders, filters))
    finally:
        if owns_workdir and not args.keep:
            shutil.rmtree(args.workdir, ignore_errors=True)

    if args.json:
        with open(args.json, "w") as f:
            json.dump({"ffmpeg": ffmpeg, "kernel": kernel,
                       "encoders": sorted(encoders),
                       "vmaf": filters["libvmaf"], "results": results},
                      f, ensure_ascii=False, indent=2)
        print("\nJSON 已写入: %s" % args.json)

    if args.keep:
        print("\n转码产物保留在: %s" % args.workdir)
    print("\n提示: 温度与顺序会影响成绩，建议设备静置降温后，用 --order 交换顺序再跑一次取均值。")


if __name__ == "__main__":
    main()
