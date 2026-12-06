#!/bin/sh
# usb-selfheal.sh - 虚拟U盘自愈
#
# 场景: 主机(特斯拉车机 / Windows)对 U 盘执行"弹出"时, mass_storage 会收到
#       SCSI eject, 内核随即清空 lun.0/file, U 盘从此不再出现, 直到重新绑定镜像。
# 本脚本检测到 LUN 为空时自动重新导出, 建议由 cron 每 1~2 分钟执行一次。
#
# 安全: 与网页 U盘管理 / tesla-sync.sh / tesla-live-sync.py 共用跨进程锁,
#       别人持锁时直接跳过; 网页"U盘管理"模式(镜像已挂载)期间同样不干预。

[ -f /etc/tesla-sentry.conf ] && . /etc/tesla-sentry.conf

: "${TSF_DIR:=/opt/tesla-sentry}"
[ -f "$TSF_DIR/tsf-storage.sh" ] && . "$TSF_DIR/tsf-storage.sh"
: "${TSF_CARD_MNT:=/mnt/tfcard}"
case "$TSF_CARD_MNT" in /mnt/sdcard|/mnt/sdcard/*) TSF_CARD_MNT=/mnt/tfcard ;; esac
case "${TSF_VIDEO_ROOT:-}" in
    /mnt/sdcard) TSF_VIDEO_ROOT=/mnt/tfcard ;;
    /mnt/sdcard/*) TSF_VIDEO_ROOT=/mnt/tfcard${TSF_VIDEO_ROOT#/mnt/sdcard} ;;
esac
case "${TSF_IMG:-}" in
    /mnt/sdcard) TSF_IMG=/mnt/tfcard/teslacam.img ;;
    /mnt/sdcard/*) TSF_IMG=/mnt/tfcard${TSF_IMG#/mnt/sdcard} ;;
esac
case "${TSF_IMG:-}" in
    */tesla-sentry/img/teslacam.img) TSF_IMG="${TSF_IMG%/tesla-sentry/img/teslacam.img}/teslacam.img" ;;
    */img/teslacam.img) TSF_IMG="${TSF_IMG%/img/teslacam.img}/teslacam.img" ;;
esac
if [ "${TSF_STORAGE_MODE:-card}" = "internal" ]; then
    : "${TSF_IMG:=/mnt/mmc/teslacam.img}"
else
    : "${TSF_IMG:=$TSF_CARD_MNT/teslacam.img}"
fi
: "${TSF_MNT:=/tmp/teslamnt}"
: "${TSF_LOG_DIR:=$TSF_DIR}"
: "${TSF_USB_LOCK:=/tmp/tsf-usb.lock}"

IMG="$TSF_IMG"
MNT="$TSF_MNT"
LOCK="$TSF_USB_LOCK"
LOG="$TSF_LOG_DIR/tesla-gadget.log"
GADGET_SH="$TSF_DIR/tesla-gadget.sh"

# 跨进程互斥: 拿不到锁立刻退出 (下一轮 cron 再来)
exec 9>"$LOCK" 2>/dev/null || exit 0
flock -n 9 || exit 0

remount_card_if_needed() {
    # 外置 TF 卡比开机流程晚就绪时（tesla-mount 60 秒超时进入无卡待机），
    # 这里定时识别同一 UUID 的 ext4 数据卡并补挂，再拉起 tesla-live。
    [ "${TSF_STORAGE_MODE:-card}" = "internal" ] && return 0
    [ -n "${TSF_CARD_UUID:-}" ] && [ -n "${TSF_CARD_MNT:-}" ] || return 0
    case "$TSF_CARD_MNT" in /mnt/sdcard|/mnt/sdcard/*) TSF_CARD_MNT=/mnt/tfcard ;; esac
    awk -v m="$TSF_CARD_MNT" '$2 == m {found=1} END {exit !found}' /proc/mounts && return 0
    tsf_dev=""
    if [ -b /dev/mmcblk1p1 ] && [ "$(blkid -o value -s UUID /dev/mmcblk1p1 2>/dev/null)" = "$TSF_CARD_UUID" ]; then
        tsf_dev=/dev/mmcblk1p1
    else
        tsf_dev=$(blkid -U "$TSF_CARD_UUID" 2>/dev/null)
    fi
    [ -n "$tsf_dev" ] && [ -b "$tsf_dev" ] || return 1
    [ "$(blkid -o value -s TYPE "$tsf_dev" 2>/dev/null)" = "ext4" ] || return 1
    mkdir -p "$TSF_CARD_MNT" 2>/dev/null || return 1
    tsf_mounted=0
    mount -t ext4 -o noatime "$tsf_dev" "$TSF_CARD_MNT" 2>/dev/null && tsf_mounted=1
    if [ "$tsf_mounted" = 0 ] && command -v tsf_repair_ext4_features >/dev/null 2>&1 &&
       tsf_repair_ext4_features "$tsf_dev"; then
        mount -t ext4 -o noatime "$tsf_dev" "$TSF_CARD_MNT" 2>/dev/null && tsf_mounted=1
    fi
    if [ "$tsf_mounted" = 1 ]; then
        mkdir -p "$(dirname "$LOG")" 2>/dev/null || true
        echo "[$(date +%Y-%m-%d\ %H:%M:%S)] selfheal: remounted TF card $tsf_dev -> $TSF_CARD_MNT" >> "$LOG"
        if [ -x /etc/init.d/tesla-live ]; then
            /etc/init.d/tesla-live running >/dev/null 2>&1 ||
                setsid /etc/init.d/tesla-live start </dev/null >/dev/null 2>&1 9>&- &
        fi
        return 0
    fi
    return 1
}

remount_card_if_needed >/dev/null 2>&1 || true

find_gadget() {
    if [ -n "$TSF_GADGET" ] && [ -d "$TSF_GADGET" ]; then echo "$TSF_GADGET"; return 0; fi
    for d in /sys/kernel/config/usb_gadget/*/; do
        [ -d "$d/configs" ] && { echo "${d%/}"; return 0; }
    done
    return 1
}

[ -f "$IMG" ] || exit 0
GADGET=$(find_gadget) || exit 0
LUN="$GADGET/functions/mass_storage.0/lun.0/file"

# 网页正在管理(镜像已挂载) → 不干预
grep -q " $MNT " /proc/mounts && exit 0
# LUN 已绑定 → 无需处理
[ -n "$(cat "$LUN" 2>/dev/null)" ] && exit 0

echo "[$(date +%Y-%m-%d\ %H:%M:%S)] selfheal: LUN empty (host ejected?), re-exporting" >> "$LOG"
# 后台任务必须关掉 fd 9, 否则会继承锁直到它退出
if [ -f /etc/mu300/usb-storage-boot ] && [ -x "$TSF_DIR/tesla-usb-start.sh" ]; then
    setsid sh "$TSF_DIR/tesla-usb-start.sh" </dev/null >>"$LOG" 2>&1 9>&- &
else
    setsid sh "$GADGET_SH" on </dev/null >>"$LOG" 2>&1 9>&- &
fi
