"""按当前内核检测、重新部署并加载随包外置内核模块。

背景：外置 ``.ko`` 与内核 vermagic 强绑定。设备内核升级/切换后，``/opt``
里的旧模块会因 ``Invalid module format`` 失效；文件系统驱动（ext4/exfat/
f2fs/vfat）也可能因为模块缺失或内核未内建而无法挂载。

本模块只做三件事：
1. 读取当前 ``uname -r`` 与模块 ``vermagic``，判断已加载/未加载/内置/缺失/不匹配；
2. 把随包自带的 VPU / BBR 模块重新部署到安装目录（不编译内核、不改内核配置）；
3. 用 ``modprobe`` / ``insmod`` 加载，失败时返回明确原因。

文件系统驱动不随包分发：内核已内建时显示「已内建，无需安装」；内核编为模块
时只会尝试系统 ``/lib/modules/<当前内核>`` 里的 ``modprobe``，不会误判为缺失。
"""
import glob
import gzip
import hashlib
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

try:  # 最小化固件可能裁掉 lzma，只影响 .ko.xz 的读取
    import lzma
except ImportError:  # pragma: no cover
    lzma = None

APP_DIR = "/opt/tesla-sentry"
DEFAULT_DEST = APP_DIR + "/vpu-runtime/ko"
DEFAULT_SOURCE_DIRS = (
    APP_DIR + "/vpu-runtime/ko",
    "/usr/share/tesla-sentry/vpu-runtime/ko",
)
_MODULE_FILE_RE = re.compile(rb"vermagic=([^\s\x00]+)")

# 加载顺序按依赖排列：网络队列 -> 拥塞控制 -> VPU 内存/电源域 -> VPU 本体 -> 文件系统。
_MODULES = (
    {"name": "sch_fq", "file": "sch_fq.ko", "label": "fq 队列规则",
     "group": "网络加速", "bundled": True, "order": 10,
     "config": ("CONFIG_NET_SCH_FQ",)},
    {"name": "tcp_bbr", "file": "tcp_bbr.ko", "label": "BBR 拥塞控制",
     "group": "网络加速", "bundled": True, "order": 11,
     "config": ("CONFIG_TCP_CONG_BBR",)},
    {"name": "sprd_ion", "file": "sprd-ion.ko", "label": "VPU ION 内存",
     "group": "硬件编码", "bundled": True, "order": 20},
    {"name": "sprd_vpu_pw_domain", "file": "sprd-vpu-pw-domain.ko",
     "label": "VPU 电源域", "group": "硬件编码", "bundled": True, "order": 21},
    {"name": "vpu", "file": "vpu.ko", "label": "VPU 编解码",
     "group": "硬件编码", "bundled": True, "order": 22},
    {"name": "ext4", "file": "ext4.ko", "label": "ext4 文件系统",
     "group": "文件系统", "bundled": False, "filesystem": "ext4", "order": 30,
     "config": ("CONFIG_EXT4_FS",)},
    {"name": "exfat", "file": "exfat.ko", "label": "exFAT 文件系统",
     "group": "文件系统", "bundled": False, "filesystem": "exfat", "order": 31,
     "config": ("CONFIG_EXFAT_FS",)},
    {"name": "f2fs", "file": "f2fs.ko", "label": "F2FS 文件系统",
     "group": "文件系统", "bundled": False, "filesystem": "f2fs", "order": 32,
     "config": ("CONFIG_F2FS_FS",)},
    {"name": "vfat", "file": "vfat.ko", "label": "VFAT 文件系统",
     "group": "文件系统", "bundled": False, "filesystem": "vfat", "order": 33,
     "config": ("CONFIG_VFAT_FS", "CONFIG_FAT_FS")},
)
# VPU 本体依赖原厂 IOMMU 与 DVFS 模块；必须先加载它们，再加载随包的
# sprd-ion / sprd-vpu-pw-domain / vpu。顺序反了会让 vpu.ko 报 Unknown symbol，
# 甚至在内核里解引用空指针导致设备直接掉线。
_VPU_DEPENDENCIES = (
    {"name": "unisoc_iommu", "file": "unisoc-iommu.ko", "label": "VPU IOMMU 依赖"},
    {"name": "apsys_dvfs", "file": "apsys-dvfs.ko", "label": "VPU DVFS 依赖"},
)
_LOAD_LOCK = threading.Lock()
_VERMAGIC_CACHE = {}
_SYSTEM_MODULE_CACHE = {}


def _text(path, limit=1 << 20):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as stream:
            return stream.read(limit)
    except OSError:
        return ""


def _bytes(path, limit=2 << 20):
    try:
        with open(path, "rb") as stream:
            return stream.read(limit)
    except OSError:
        return b""


def kernel_release():
    """当前运行内核，优先 /proc/sys/kernel/osrelease，失败再退回 uname。"""
    text = _text("/proc/sys/kernel/osrelease", 256).strip()
    if text:
        return text
    try:
        return subprocess.run(["uname", "-r"], capture_output=True, text=True,
                              timeout=5, errors="replace").stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def module_name(value):
    """统一模块名：去掉路径/后缀，- 与 _ 视为同一字符。"""
    name = os.path.basename(str(value or ""))
    for suffix in (".ko.gz", ".ko.xz", ".ko"):
        if name.endswith(suffix):
            name = name[:-len(suffix)]
            break
    return name.replace("-", "_")


def _module_bytes(path):
    """读取 .ko / .ko.gz / .ko.xz 的头部内容，用于解析 vermagic。"""
    data = _bytes(path)
    if not data:
        return b""
    try:
        if path.endswith(".gz") or data[:2] == b"\x1f\x8b":
            return gzip.decompress(data)
        if lzma is not None and (path.endswith(".xz") or data[:6] == b"\xfd7zXZ\x00"):
            return lzma.decompress(data)
    except Exception:
        return data
    return data


def read_vermagic(path):
    """读取模块 vermagic 的内核部分（第一个空格前），失败返回空串。"""
    if not path:
        return ""
    try:
        stamp = os.stat(path).st_mtime_ns
    except OSError:
        return ""
    cached = _VERMAGIC_CACHE.get(str(path))
    if cached and cached[0] == stamp:
        return cached[1]
    match = _MODULE_FILE_RE.search(_module_bytes(str(path)))
    value = match.group(1).decode("utf-8", "replace") if match else ""
    _VERMAGIC_CACHE[str(path)] = (stamp, value)
    return value


def modules_loaded():
    names = set()
    for line in _text("/proc/modules").splitlines():
        fields = line.split()
        if fields:
            names.add(module_name(fields[0]))
    return names


def modules_builtin():
    names = set()
    kver = kernel_release()
    candidates = ["/lib/modules/%s/modules.builtin" % kver]
    for path in candidates:
        for line in _text(path).splitlines():
            line = line.strip()
            if line:
                names.add(module_name(line))
    return names


def filesystem_types():
    names = set()
    for line in _text("/proc/filesystems").splitlines():
        fields = line.split()
        if fields:
            names.add(fields[-1].strip())
    return names


def _kernel_config():
    """读取内核配置（若固件提供）：/proc/config.gz、/boot/config-<kver> 等。"""
    kver = kernel_release()
    candidates = ["/proc/config.gz", "/boot/config-%s" % kver, "/boot/config",
                  "/lib/modules/%s/config" % kver]
    for path in candidates:
        if path.endswith(".gz"):
            data = _bytes(path)
            if not data:
                continue
            try:
                text = gzip.decompress(data).decode("utf-8", "replace")
            except (OSError, EOFError):
                continue
        else:
            text = _text(path, 4 << 20)
        if "CONFIG_" in text:
            return text, path
    return "", ""


def _config_value(config_text, options):
    for option in options:
        match = re.search(r"^%s=(.*)$" % re.escape(option), config_text, re.MULTILINE)
        if match:
            value = match.group(1).strip().strip('"')
            if value == "y":
                return "y"
            if value == "m":
                return "m"
            return "n"
        if re.search(r"^# %s is not set$" % re.escape(option), config_text, re.MULTILINE):
            return "n"
    return ""


def _system_module_path(name):
    """在 /lib/modules/<kver> 中查找系统模块；优先 modules.dep，避免全盘扫描。"""
    kver = kernel_release()
    cache_key = (kver, name)
    if cache_key in _SYSTEM_MODULE_CACHE:
        return _SYSTEM_MODULE_CACHE[cache_key]
    root = Path("/lib/modules") / kver
    found = ""
    for listing in ("modules.dep", "modules.order"):
        for line in _text(root / listing).splitlines():
            path = line.split(":", 1)[0].strip()
            if not path:
                continue
            if module_name(path) == name:
                candidate = root / path
                if candidate.is_file():
                    found = str(candidate)
                    break
        if found:
            break
    if not found:
        for pattern in (root / "kernel" / "fs" / "**" / ("%s.ko*" % name),
                        root / "kernel" / "net" / "**" / ("%s.ko*" % name),
                        root / "**" / ("%s.ko*" % name)):
            hits = sorted(glob.glob(str(pattern), recursive=True))
            hits = [p for p in hits if module_name(p) == name]
            if hits:
                found = hits[0]
                break
    _SYSTEM_MODULE_CACHE[cache_key] = found
    return found


def _stock_module(dep):
    """返回原厂依赖模块路径；优先固定文件名，再回退 modules.dep/全盘查找。"""
    root = Path("/lib/modules") / kernel_release()
    direct = root / dep["file"]
    if direct.is_file():
        return str(direct)
    return _system_module_path(dep["name"])


def _unload(name, actions=None):
    """尝试卸载模块；正在使用时返回 False，绝不强行操作。"""
    if name not in modules_loaded():
        return True
    if not _which("rmmod"):
        return False
    code, _out, detail = _run(["rmmod", name])
    if code == 0 and name not in modules_loaded():
        if actions is not None:
            actions.append("已卸载 %s 以便按依赖顺序重新加载" % name)
        return True
    if actions is not None:
        actions.append("无法卸载 %s，可能有进程正在使用：%s" % (name, _load_error(detail) or detail or "模块忙"))
    return False


def _ensure_vpu_dependencies(actions):
    """按 unisoc-iommu -> apsys-dvfs 顺序准备 VPU 依赖。

    如果旧版安装已经把 sprd-ion / 电源域单独加载，先尝试按反序卸载；
    卸载失败就跳过 VPU，避免在错误状态下继续 insmod 导致内核崩溃。
    """
    loaded = modules_loaded()
    builtin = modules_builtin()
    if "vpu" in loaded or "vpu" in builtin:
        return True
    for name in ("sprd_vpu_pw_domain", "sprd_ion"):
        if name in loaded and not _unload(name, actions):
            return False
    loaded = modules_loaded()
    for dep in _VPU_DEPENDENCIES:
        if dep["name"] in loaded or dep["name"] in builtin:
            continue
        path = _stock_module(dep)
        if not path:
            actions.append("%s 缺失：/lib/modules/%s 中没有 %s，无法按正确顺序加载 VPU"
                           % (dep["label"], kernel_release(), dep["file"]))
            return False
        if not _which("insmod"):
            actions.append("未找到 insmod 命令，无法加载 %s" % dep["label"])
            return False
        code, _out, detail = _run(["insmod", path])
        if code != 0 and dep["name"] not in modules_loaded():
            actions.append("%s 加载失败：%s" % (dep["label"], _load_error(detail) or detail or "insmod 返回 %d" % code))
            return False
        actions.append("%s 已通过 insmod 加载" % dep["label"])
    return True


def _source_dirs(sources=None):
    dirs = []
    for item in list(sources or []) + [os.environ.get("TSF_VPU_SOURCE_KO") or "",
                                       os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                    "vpu-runtime", "ko")]:
        if not item:
            continue
        path = Path(item)
        if path.is_dir():
            key = os.path.realpath(str(path))
            if key not in [os.path.realpath(str(d)) for d in dirs]:
                dirs.append(path)
    for item in DEFAULT_SOURCE_DIRS:
        path = Path(item)
        if path.is_dir() and os.path.realpath(str(path)) not in [os.path.realpath(str(d)) for d in dirs]:
            dirs.append(path)
    return dirs


def _default_dest(sources=None):
    dest = Path(DEFAULT_DEST)
    if dest.parent.is_dir():
        return dest
    dirs = _source_dirs(sources)
    return dirs[0] if dirs else dest


def _file_candidates(spec, sources, dest):
    """返回一个模块可用的全部 .ko：安装目录、随包目录、系统模块目录。"""
    items = []
    if spec.get("bundled"):
        dest_file = Path(dest) / spec["file"]
        if dest_file.is_file():
            items.append({"path": str(dest_file), "origin": "installed"})
        for directory in _source_dirs(sources):
            candidate = Path(directory) / spec["file"]
            if candidate.is_file() and os.path.realpath(str(candidate)) != os.path.realpath(str(dest_file)):
                items.append({"path": str(candidate), "origin": "bundled"})
    system_path = _system_module_path(spec["name"])
    if system_path and os.path.realpath(system_path) not in [
            os.path.realpath(item["path"]) for item in items]:
        items.append({"path": system_path, "origin": "system"})
    for item in items:
        item["vermagic"] = read_vermagic(item["path"])
        item["match"] = bool(item["vermagic"]) and item["vermagic"] == kernel_release()
    return items


def _missing_reason(spec, config_text, config_path):
    options = spec.get("config") or ()
    value = _config_value(config_text, options) if config_text else ""
    option = options[0] if options else ""
    if value == "n" and option:
        return "当前内核未开启 %s（既未内建，也没有可加载的 .ko）" % option
    if value == "m" and option:
        return "当前内核把 %s 编为模块，但系统缺少对应 .ko（kmod 未安装）" % option
    if spec.get("filesystem"):
        if config_text:
            return "当前内核未内建 %s，系统也没有对应模块" % spec["filesystem"]
        return "当前内核未内建 %s，系统也没有可加载的 .ko；挂载该文件系统会报 Invalid argument" \
               % spec["filesystem"]
    if option:
        return "未找到 %s 模块；内核可能未开启 %s" % (spec["name"], option)
    return "未找到 %s 模块，且当前内核未内建该驱动" % spec["name"]


def _status_one(spec, sources, dest, loaded, builtin, filesystems,
                config_text, config_path):
    name = spec["name"]
    candidates = _file_candidates(spec, sources, dest)
    value = _config_value(config_text, spec.get("config") or ()) if config_text else ""
    is_builtin = name in builtin
    if spec.get("filesystem") and spec["filesystem"] in filesystems:
        is_builtin = True
    # 内核配置明确为 y 时也视为内建：部分固件不提供 modules.builtin 文件。
    if value == "y":
        is_builtin = True
    matched = next((item for item in candidates if item["match"]), None)
    installed = next((item for item in candidates if item["origin"] == "installed"), None)
    chosen = matched or installed or (candidates[0] if candidates else None)
    file_mismatch = bool(installed and installed.get("vermagic")
                         and installed.get("vermagic") != kernel_release())

    if name in loaded:
        state = "loaded"
        reason = "模块已加载，与当前运行内核匹配"
    elif is_builtin:
        state = "builtin"
        reason = "已内建在内核中，无需安装或加载"
    elif matched:
        state = "ready"
        reason = "模块与当前内核匹配，可直接加载"
        if file_mismatch:
            reason += "；安装目录中的副本与当前内核不匹配，修复时会重新部署"
    elif candidates:
        state = "mismatch"
        reason = ("模块 vermagic %s 与当前内核 %s 不匹配，无法加载"
                  % (chosen.get("vermagic") or "未知", kernel_release()))
    else:
        state = "missing"
        reason = _missing_reason(spec, config_text, config_path)

    if name == "vpu" and state not in ("loaded", "builtin"):
        missing_deps = [dep["name"] for dep in _VPU_DEPENDENCIES
                        if dep["name"] not in loaded and dep["name"] not in builtin
                        and not _stock_module(dep)]
        if missing_deps:
            reason += "；缺少依赖模块 %s（原厂 /lib/modules 未提供）" % "、".join(missing_deps)

    return {
        "name": name,
        "label": spec["label"],
        "group": spec["group"],
        "bundled": bool(spec.get("bundled")),
        "filesystem": spec.get("filesystem") or "",
        "state": state,
        "state_label": {
            "loaded": "已加载", "builtin": "已内建，无需安装",
            "ready": "未加载（可加载）", "mismatch": "版本不匹配",
            "missing": "缺失",
        }.get(state, state),
        "ok": state in ("loaded", "builtin"),
        "loaded": name in loaded,
        "builtin": bool(is_builtin),
        "vermagic": (chosen or {}).get("vermagic") or "",
        "file": (chosen or {}).get("path") or "",
        "origin": (chosen or {}).get("origin") or "",
        "installed_vermagic": (installed or {}).get("vermagic") or "",
        "file_mismatch": file_mismatch,
        "config": value,
        "config_option": (spec.get("config") or ("",))[0],
        "reason": reason,
        "repairable": state in ("ready", "mismatch") and bool(matched),
    }


def status(sources=None, dest_dir=None):
    """只读检测：返回当前内核、每个模块的状态与总体结论。不会写文件或加载模块。"""
    kver = kernel_release()
    dest = Path(dest_dir) if dest_dir else _default_dest(sources)
    loaded = modules_loaded()
    builtin = modules_builtin()
    filesystems = filesystem_types()
    config_text, config_path = _kernel_config()
    modules = []
    try:
        for spec in sorted(_MODULES, key=lambda item: item["order"]):
            modules.append(_status_one(spec, sources, dest, loaded, builtin,
                                       filesystems, config_text, config_path))
    except Exception as exc:  # 诊断接口不能因为单个异常把网页打挂
        return {"ok": False, "kernel": kver, "modules": modules,
                "error": "驱动检测异常：%s" % exc,
                "msg": "驱动检测异常：%s" % exc}
    bad = [item for item in modules if not item["ok"]]
    missing = [item["label"] for item in modules if item["state"] == "missing"]
    mismatched = [item["label"] for item in modules if item["state"] == "mismatch"]
    return {
        "ok": not bad,
        "kernel": kver,
        "modules": modules,
        "missing": missing,
        "mismatched": mismatched,
        "config_file": config_path,
        "msg": ("驱动齐全：%d 个模块均已加载或内建" % len(modules)
                if not bad else _summary_text(missing, mismatched, bad)),
    }


def _summary_text(missing, mismatched, bad):
    parts = []
    if mismatched:
        parts.append("版本不匹配：" + "、".join(mismatched))
    if missing:
        parts.append("缺失：" + "、".join(missing))
    others = [item["label"] for item in bad
              if item["label"] not in missing and item["label"] not in mismatched]
    if others:
        parts.append("未加载：" + "、".join(others))
    return "；".join(parts) if parts else "驱动状态异常"


def _run(command, timeout=20):
    try:
        proc = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=timeout, errors="replace")
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except subprocess.TimeoutExpired:
        return 124, "", "执行超时"
    except OSError as exc:
        return 127, "", str(exc)


def _load_error(detail):
    text = (detail or "").strip().splitlines()
    last = text[-1] if text else "加载失败"
    low = last.lower()
    if "invalid module format" in low or "version magic" in low or "vermagic" in low:
        return "版本不匹配（模块编译内核与当前内核不一致）"
    if "unknown symbol" in low:
        return "依赖模块缺失或不兼容：%s" % last[:160]
    if "file exists" in low:
        return ""
    if "not found" in low or "no such file" in low:
        return "模块文件缺失"
    if "operation not permitted" in low or "permission denied" in low:
        return "需要 root 权限加载内核模块"
    return last[:200]


def _load_one(spec, item):
    """加载单个模块；返回 (是否成功, 说明)。"""
    name = spec["name"]
    if name in modules_loaded():
        return True, "已加载"
    path = (item or {}).get("path") or ""
    origin = (item or {}).get("origin") or ""
    detail = ""
    if origin in ("installed", "bundled"):
        # 随包模块通常不在 /lib/modules 的 depmod 数据库里，直接 insmod 最可靠。
        if not _which("insmod"):
            return False, "未找到 insmod 命令"
        if path:
            code, _out, detail = _run(["insmod", path])
            if code == 0:
                return True, "已通过 insmod 加载"
        if name in modules_loaded():
            return True, "已加载"
        if path:
            return False, _load_error(detail) or "insmod 返回 %d" % code
        return False, "模块文件缺失"
    # 系统模块优先走 modprobe，失败再尝试按实际路径 insmod。
    if _which("modprobe"):
        code, _out, detail = _run(["modprobe", name])
        if code == 0 or name in modules_loaded():
            return True, "已通过 modprobe 加载"
    if path:
        code, _out, detail2 = _run(["insmod", path])
        if code == 0 or name in modules_loaded():
            return True, "已通过 insmod 加载"
        detail = detail2 or detail
    return False, _load_error(detail) or "加载失败"


def _which(name):
    for directory in (os.environ.get("PATH") or "/usr/sbin:/usr/bin:/sbin:/bin").split(":"):
        candidate = os.path.join(directory, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return ""


def _deploy_bundled(spec, sources, dest, actions):
    """把一个随包模块的最新匹配副本部署到 dest；返回是否发生变化。"""
    dest = Path(dest)
    dest_file = dest / spec["file"]
    candidates = [item for item in _file_candidates(spec, sources, dest)
                  if item["origin"] == "bundled" and item["match"]]
    if not candidates:
        return False
    source = candidates[0]["path"]
    try:
        same = (dest_file.is_file() and
                os.path.getsize(source) == dest_file.stat().st_size and
                _digest(source) == _digest(str(dest_file)))
    except OSError:
        same = False
    if same:
        return False
    try:
        dest.mkdir(parents=True, exist_ok=True)
        temporary = dest / ("." + spec["file"] + ".tsf-tmp")
        shutil.copyfile(source, temporary)
        os.chmod(temporary, 0o644)
        temporary.replace(dest_file)
        actions.append("已重新部署 %s：%s -> %s" % (spec["label"], source, dest_file))
        return True
    except OSError as exc:
        actions.append("部署 %s 失败：%s" % (spec["label"], exc))
        return False


def _digest(path):
    try:
        with open(path, "rb") as stream:
            return hashlib.sha256(stream.read()).hexdigest()
    except OSError:
        return ""


def repair(sources=None, dest_dir=None):
    """检测并按需部署/加载模块。失败只记录原因，不会抛出到网页或安装流程。"""
    with _LOAD_LOCK:
        kver = kernel_release()
        dest = Path(dest_dir) if dest_dir else _default_dest(sources)
        actions = []
        try:
            before = status(sources, str(dest))
            builtin_now = {item["name"]: item.get("builtin")
                           for item in before.get("modules") or []}
            vpu_spec = next((item for item in _MODULES if item["name"] == "vpu"), None)
            vpu_loaded = "vpu" in modules_loaded() or "vpu" in modules_builtin()
            vpu_candidate = None
            if vpu_spec and not vpu_loaded:
                vpu_candidate = next((candidate for candidate in
                                      _file_candidates(vpu_spec, sources, dest)
                                      if candidate["match"]), None)
            skip_vpu = False
            if not vpu_loaded:
                if not (vpu_candidate and _ensure_vpu_dependencies(actions)):
                    skip_vpu = True
                    actions.append("VPU 依赖未就绪或没有匹配当前内核的 vpu.ko，"
                                   "跳过 VPU 内存/电源域/编解码加载")
            for spec in sorted([item for item in _MODULES if item.get("bundled")],
                               key=lambda item: item["order"]):
                # 内建模块不需要也不应该被随包 .ko 覆盖。
                if builtin_now.get(spec["name"]):
                    continue
                if skip_vpu and spec.get("group") == "硬件编码":
                    continue
                _deploy_bundled(spec, sources, dest, actions)
            report = status(sources, str(dest))
            for spec in sorted(_MODULES, key=lambda item: item["order"]):
                info = next((item for item in report["modules"]
                             if item["name"] == spec["name"]), None)
                if not info or info["state"] in ("loaded", "builtin"):
                    continue
                if skip_vpu and spec.get("group") == "硬件编码":
                    continue
                if info["state"] == "mismatch":
                    actions.append("%s 版本不匹配：模块 vermagic %s，当前内核 %s；"
                                   "随包没有匹配当前内核的副本，无法加载" %
                                   (info["label"], info["vermagic"] or "未知", kver))
                    continue
                if info["state"] == "missing":
                    actions.append("%s 缺失：%s" % (info["label"], info["reason"]))
                    continue
                item = next((candidate for candidate in _file_candidates(spec, sources, dest)
                             if candidate["match"]), None)
                if not item:
                    actions.append("%s 未加载：没有与当前内核匹配的模块文件" % info["label"])
                    continue
                ok, detail = _load_one(spec, item)
                if ok:
                    actions.append("%s %s" % (info["label"], detail))
                else:
                    actions.append("%s 加载失败：%s" % (info["label"], detail))
            report = status(sources, str(dest))
        except Exception as exc:
            return {"ok": False, "kernel": kver, "modules": [],
                    "actions": actions, "error": "驱动修复异常：%s" % exc,
                    "msg": "驱动修复异常：%s" % exc}
        ok = bool(report.get("ok"))
        if ok:
            msg = "驱动检测完成：%d 个模块均已加载或内建" % len(report["modules"])
        else:
            msg = report.get("msg") or "部分驱动未能加载，请查看下方明细"
        return {"ok": ok, "kernel": kver, "modules": report.get("modules") or [],
                "actions": actions, "msg": msg,
                "missing": report.get("missing") or [],
                "mismatched": report.get("mismatched") or []}
