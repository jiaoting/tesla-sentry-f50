#!/bin/sh
# Shared by the fresh-install boot and maintenance entry points.
# 就绪判断以「挂载点是 ext4 且 rw 挂载」为准。
# 旧实现还要求挂载来源等于 TSF_CARD_UUID 对应的设备: 重新格式化或换卡后 UUID
# 变了但配置来不及更新, 开机就会判定数据卡未就绪, 卡不挂载、同步不启动,
# 表现为「重启后录像全消失」。
tsf_internal_ready() {
    # 内置卡固定 /mnt/mmc; 必须是已挂载且可写, 未挂载时不要往 rootfs 目录写
    tsf_internal=${TSF_INTERNAL_DATA:-/mnt/mmc}
    [ -d "$tsf_internal" ] || return 1
    tsf_source=$(awk -v m="$tsf_internal" '$2 == m && $4 ~ /(^|,)rw(,|$)/ {print $1}' /proc/mounts)
    [ -n "$tsf_source" ]
}

# 双存储分工时判断是否还有角色落在外置卡上
tsf_role_uses_card() {
    case " ${TSF_IMG_POOL:-} ${TSF_ARCHIVE_POOL:-} ${TSF_CACHE_POOL:-} " in
        *" card "*) return 0 ;;
    esac
    return 1
}

tsf_storage_ready() {
    case "${TSF_STORAGE_MODE:-card}" in
        internal)
            tsf_internal_ready && return 0
            return 1
            ;;
        hybrid)
            if tsf_role_uses_card; then
                tsf_card_ready || return 1
            fi
            tsf_internal_ready || return 1
            return 0
            ;;
    esac
    tsf_card_ready
}

tsf_card_ready() {
    # 旧配置 /mnt/sdcard -> /mnt/tfcard; 未配置时默认 /mnt/tfcard
    tsf_mnt=${TSF_CARD_MNT:-/mnt/tfcard}
    case "$tsf_mnt" in /mnt/sdcard|/mnt/sdcard/*) tsf_mnt=/mnt/tfcard ;; esac
    [ -n "$tsf_mnt" ] || return 1
    tsf_source=$(awk -v m="$tsf_mnt" '$2 == m && $3 == "ext4" && $4 ~ /(^|,)rw(,|$)/ {print $1}' /proc/mounts)
    [ -n "$tsf_source" ]
}

# mke2fs 1.47+ 默认给 ext4 打开 orphan_file/orphan_present, 5.4 内核不认识
# 这个 ro_compat 特性, 会以 EINVAL 拒绝可读写挂载 (dmesg: unsupported
# optional features (10000))。仅在检测到该特性时清除, 不动其它特性。
tsf_repair_ext4_features_unlocked() {
    tsf_dev=$1
    tsf_feats=$(tune2fs -l "$tsf_dev" 2>/dev/null | sed -n 's/^Filesystem features:[[:space:]]*//p')
    case " $tsf_feats " in
        *" orphan_file "*) ;;
        *) return 1 ;;
    esac
    # orphan_present 置位时 tune2fs 会拒绝清除, 先让 e2fsck 处理孤立 inode。
    if command -v e2fsck >/dev/null 2>&1; then
        e2fsck -p "$tsf_dev" >/dev/null 2>&1
        case $? in
            0|1|2) ;;
            *) return 1 ;;
        esac
    fi
    tune2fs -O ^orphan_file "$tsf_dev" >/dev/null 2>&1 || return 1
    return 0
}

tsf_repair_ext4_features() {
    tsf_dev=$1
    [ -b "$tsf_dev" ] || return 1
    [ "$(blkid -o value -s TYPE "$tsf_dev" 2>/dev/null)" = "ext4" ] || return 1
    command -v tune2fs >/dev/null 2>&1 || return 1
    # 同一张卡可能同时被开机脚本和定时自愈任务处理, 修复必须串行。
    if command -v flock >/dev/null 2>&1; then
        ( flock -n 8 && tsf_repair_ext4_features_unlocked "$tsf_dev" ) 8>/tmp/tsf-card-fs.lock
    else
        tsf_repair_ext4_features_unlocked "$tsf_dev"
    fi
}
