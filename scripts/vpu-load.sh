#!/bin/sh
# Standalone, idempotent runtime loader for Unisoc T760 hardware VPU kernel
# modules and Android Bionic chroot runtime artifacts.
#
# Configuration via environment variables (all optional):
#   VPU_RUNTIME_DIR   Directory containing ko/, bin/, lib/ (auto-detected near script)
#   VPU_ANDROID_ROOT  Android chroot rootfs path (default: /opt/mu300/android)
#   VPU_CHROOT_TARGET Target directory inside chroot (default: /opt/vpu-runtime)
#   VPU_EXPECTED_KVER Required kernel release string (default: read from vpu.ko vermagic)
#   VPU_DEV_MODE      Octal mode for synced VPU char devices (default: 0660)
#   VPU_ENABLE_BBR    Load bundled sch_fq.ko + tcp_bbr.ko and enable BBR+FQ (default: 1; 0 to skip)
#
# Exits 0 when hardware VPU is ready; exits non-zero safely on unsupported platforms.
set -u

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" 2>/dev/null && pwd || echo ".")

detect_runtime_dir() {
    if [ -n "${VPU_RUNTIME_DIR:-}" ]; then
        echo "$VPU_RUNTIME_DIR"
        return 0
    fi
    for cand in "$SCRIPT_DIR/vpu" "$SCRIPT_DIR/vpu-runtime" "$SCRIPT_DIR/../vpu-runtime" "/opt/vpu-runtime"; do
        if [ -d "$cand/ko" ] && [ -d "$cand/bin" ] && [ -d "$cand/lib" ]; then
            echo "$cand"
            return 0
        fi
    done
    echo "$SCRIPT_DIR/vpu"
}

VPU_SRC=$(detect_runtime_dir)
ANDROID_ROOT="${VPU_ANDROID_ROOT:-/opt/mu300/android}"
CHROOT_VPU_REL="${VPU_CHROOT_TARGET:-/opt/vpu-runtime}"
CHROOT_VPU="$ANDROID_ROOT/${CHROOT_VPU_REL#/}"
EXPECTED_KVER="${VPU_EXPECTED_KVER:-}"
DEV_MODE="${VPU_DEV_MODE:-0660}"
case "$DEV_MODE" in
    0[0-7][0-7][0-7]|[0-7][0-7][0-7]) ;;
    *) DEV_MODE="0660" ;;
esac

KVER=$(uname -r 2>/dev/null || echo "")

# vermagic 以随包 ko 实际编译的内核为准，而不是写死版本号：
# 设备换内核后，用当前内核直接对比模块，避免误判成「支持的 5.4 内核」。
module_vermagic() {
    [ -f "$1" ] || return 0
    LC_ALL=C tr '\000' '\n' < "$1" 2>/dev/null |
        LC_ALL=C sed -n 's/^vermagic=\([^ ]*\).*/\1/p' | head -n 1
}
if [ -z "$EXPECTED_KVER" ]; then
    for ko in "$VPU_SRC"/ko/*.ko; do
        [ -f "$ko" ] || continue
        EXPECTED_KVER=$(module_vermagic "$ko")
        [ -n "$EXPECTED_KVER" ] && break
    done
fi
[ -n "$EXPECTED_KVER" ] || EXPECTED_KVER="$KVER"
if [ -z "$KVER" ] || [ "$KVER" != "$EXPECTED_KVER" ]; then
    echo "[vpu-load] kernel mismatch: running $KVER, module vermagic $EXPECTED_KVER" >&2
    exit 1
fi

if [ ! -e "$ANDROID_ROOT/system/bin/linker64" ] && [ ! -L "$ANDROID_ROOT/system/bin/linker64" ]; then
    echo "[vpu-load] missing Android linker: $ANDROID_ROOT/system/bin/linker64" >&2
    exit 1
fi

mod_loaded() {
    awk -v m="$1" '$1 == m { found=1 } END { exit !found }' /proc/modules 2>/dev/null
}

load_ko() {
    mname="$1"
    mpath="$2"
    mod_loaded "$mname" && return 0
    [ -f "$mpath" ] || { echo "[vpu-load] missing module: $mpath" >&2; return 1; }
    insmod "$mpath" || { echo "[vpu-load] insmod failed: $mpath" >&2; return 1; }
}

chardev_mm() {
    # Return decimal "major:minor" for a character device node, or empty string.
    ls -ln "$1" 2>/dev/null | awk '/^c/ { gsub(/,/, "", $5); print $5 ":" $6; exit }'
}

host_dev_mm() {
    name="$1"
    if [ -r "/sys/class/misc/$name/dev" ]; then
        mm=$(tr -d ' \r\n' < "/sys/class/misc/$name/dev" 2>/dev/null)
        case "$mm" in
            [0-9]*:[0-9]*) echo "$mm"; return 0 ;;
        esac
    fi
    chardev_mm "/dev/$name"
}

sync_node() {
    dev_path="$1"
    want_mm="$2"
    cur_mm=$(chardev_mm "$dev_path")
    if [ "$cur_mm" != "$want_mm" ]; then
        maj="${want_mm%%:*}"
        min="${want_mm#*:}"
        mkdir -p "$(dirname "$dev_path")" 2>/dev/null || true
        rm -f "$dev_path" 2>/dev/null || true
        mknod "$dev_path" c "$maj" "$min" || {
            echo "[vpu-load] mknod failed: $dev_path (c $maj $min)" >&2
            return 1
        }
    fi
    chmod "$DEV_MODE" "$dev_path" 2>/dev/null || true
    [ "$(chardev_mm "$dev_path")" = "$want_mm" ]
}

sync_chardev() {
    name="$1"
    want_mm=$(host_dev_mm "$name")
    [ -n "$want_mm" ] || return 1
    # Sync both host /dev/<name> and chroot /dev/<name> to kernel major:minor
    # (handles both separate chroot /dev and bind-mounted /dev cleanly).
    sync_node "/dev/$name" "$want_mm" || return 1
    sync_node "$ANDROID_ROOT/dev/$name" "$want_mm" || return 1
}

# 1. Load stock prerequisite modules from /lib/modules/<kver>
STOCK_MODS="/lib/modules/$KVER"
load_ko unisoc_iommu "$STOCK_MODS/unisoc-iommu.ko" || exit 1
load_ko apsys_dvfs "$STOCK_MODS/apsys-dvfs.ko" || exit 1

# 2. Load bundled VPU runtime modules
load_ko sprd_ion "$VPU_SRC/ko/sprd-ion.ko" || exit 1
load_ko sprd_vpu_pw_domain "$VPU_SRC/ko/sprd-vpu-pw-domain.ko" || exit 1
load_ko vpu "$VPU_SRC/ko/vpu.ko" || exit 1

# 3. Sync VPU character device nodes on host & Android chroot /dev (rebuilding on major:minor drift)
for name in ion sprd_vsp vpu_enc0 vpu_enc1; do
    if [ -r "/sys/class/misc/$name/dev" ] || [ -c "/dev/$name" ]; then
        sync_chardev "$name" || exit 1
    fi
done

# 4. Sync compiled VPU CLIs and vendor OMX shared libraries into Android chroot
if [ -d "$VPU_SRC/bin" ] && [ -d "$VPU_SRC/lib" ]; then
    mkdir -p "$CHROOT_VPU"
    for f in "$VPU_SRC"/bin/* "$VPU_SRC"/lib/*; do
        [ -f "$f" ] || continue
        b=$(basename "$f")
        dst="$CHROOT_VPU/$b"
        if [ ! -f "$dst" ] || ! cmp -s "$f" "$dst" 2>/dev/null; then
            cp -f "$f" "$dst.tmp" && mv -f "$dst.tmp" "$dst"
        fi
    done
    chmod 0755 "$CHROOT_VPU"/vpu_* 2>/dev/null || true
    chmod 0644 "$CHROOT_VPU"/*.so 2>/dev/null || true
fi

# 5. Final readiness check (char devices match host major:minor + binaries & libs present)
for name in sprd_vsp vpu_enc0 ion; do
    [ -c "/dev/$name" ] || { echo "[vpu-load] missing host device: /dev/$name" >&2; exit 1; }
    h_mm=$(host_dev_mm "$name")
    c_mm=$(chardev_mm "$ANDROID_ROOT/dev/$name")
    if [ -z "$h_mm" ] || [ "$c_mm" != "$h_mm" ]; then
        echo "[vpu-load] chroot device mismatch: $ANDROID_ROOT/dev/$name ($c_mm != $h_mm)" >&2
        exit 1
    fi
done
for bin in vpu_h264_dec vpu_h265_dec vpu_h264_enc vpu_h265_enc vpu_transcode; do
    [ -x "$CHROOT_VPU/$bin" ] || { echo "[vpu-load] missing binary: $CHROOT_VPU/$bin" >&2; exit 1; }
done
for lib in libmemion.so libomx_avcdec_hw_sprd.so libomx_avcenc_hw_sprd.so libomx_hevcdec_hw_sprd.so libomx_hevcenc_hw_sprd.so; do
    [ -f "$CHROOT_VPU/$lib" ] || { echo "[vpu-load] missing library: $CHROOT_VPU/$lib" >&2; exit 1; }
done

# 6. Best-effort TCP BBR + FQ pacing on matching 5.4.254 kernel (never blocks VPU readiness)
if [ "${VPU_ENABLE_BBR:-1}" != "0" ]; then
    [ -f "$VPU_SRC/ko/sch_fq.ko" ] && load_ko sch_fq "$VPU_SRC/ko/sch_fq.ko" 2>/dev/null || true
    [ -f "$VPU_SRC/ko/tcp_bbr.ko" ] && load_ko tcp_bbr "$VPU_SRC/ko/tcp_bbr.ko" 2>/dev/null || true
    if grep -qw bbr /proc/sys/net/ipv4/tcp_available_congestion_control 2>/dev/null; then
        if mod_loaded sch_fq; then
            cur_qd=$(cat /proc/sys/net/core/default_qdisc 2>/dev/null || echo "")
            if [ "$cur_qd" = "pfifo_fast" ] || [ "$cur_qd" = "fq_codel" ]; then
                echo fq > /proc/sys/net/core/default_qdisc 2>/dev/null || true
            fi
        fi
        cur_cc=$(cat /proc/sys/net/ipv4/tcp_congestion_control 2>/dev/null || echo "")
        if [ "$cur_cc" = "cubic" ] || [ "$cur_cc" = "reno" ]; then
            echo bbr > /proc/sys/net/ipv4/tcp_congestion_control 2>/dev/null || true
        fi
    fi
fi

exit 0
