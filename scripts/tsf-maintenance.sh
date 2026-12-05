#!/bin/sh
# Installed cron jobs run only while playback services are ready.
set -a
. /etc/tesla-sentry.conf || exit 1
set +a
. "$TSF_DIR/tsf-storage.sh" || exit 1
/etc/init.d/tesla-viewer running >/dev/null 2>&1 || exit 0
case "$1" in
    usb)
        # 不要求数据卡已就绪：慢插卡/异常重启后正是靠这里补挂并恢复导出。
        exec /bin/sh "$TSF_DIR/usb-selfheal.sh"
        ;;
    audio)
        tsf_storage_ready || exit 1
        for tsf_audio in "$TSF_ARCHIVE"/boombox-queue/*.wav "$TSF_ARCHIVE"/boombox-queue/*.mp3; do
            [ -f "$tsf_audio" ] && exec /bin/sh "$TSF_DIR/tesla-sync.sh"
        done
        exit 0
        ;;
    *) exit 2 ;;
esac
