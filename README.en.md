# Tesla Cloud Sentry · ZTE F50 Optimized Edition

[中文](README.md) | **English**

**Chinese name: 特斯拉云哨兵·中兴F50优化专版. A virtual Sentry USB drive · multi-camera synchronized playback · SEI driving telemetry · watermarked export — optimized for the ZTE F50 and F50 Storage Edition.**

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB.svg)](https://www.python.org/)
[![Zero third-party deps](https://img.shields.io/badge/deps-zero-brightgreen.svg)](#features)

Plug a **ZTE F50 or F50 Storage Edition** into the glovebox USB port instead of the factory USB drive: the car keeps recording as usual, and you open a web page over the F50 Wi-Fi to review 4 / 6 synchronized camera angles, read SEI telemetry frame by frame, and export clips with a driving-info watermark.

This project supports only the ZTE F50 and F50 Storage Edition. Other travel routers, development boards, NAS devices, x86 machines and generic Linux deployment modes are not supported.

---

## Screenshots

> Screenshots use simulated event data; the UI is identical to a real device.

![Event list in the web UI](docs/screenshot-web.png)

![Six-camera synchronized playback](docs/screenshot-player.png)

<p align="center"><img src="docs/screenshot-mobile.png" width="330" alt="Mobile playback"></p>

---

## Features

| Capability | Details |
|---|---|
| 🗂 Virtual USB drive | A sparse exFAT image exported through USB Gadget `mass_storage`. A fresh install does not pre-create the image: the web UI guides you to Storage allocation to set the capacity and create it. Once created, the car recognizes it, shows the capacity and starts recording. Coexists with the network interface and serial console. |
| ⚡ Live view | `tesla-live-sync.py` parses exFAT **read-only** every 15 seconds (no mount, no USB disconnect), so the car writes while the web page reads; new clips usually show up within 15–30 seconds. The `*/10` cron job only writes Boombox audio. |
| 📦 Archive & rolling window | Video lands in a separate ext4 archive, never fighting the car for the image. `RecentClips` follows the car's rolling buffer and keeps only the last 60 minutes; the box-side copies of `SentryClips` / `SavedClips` are pruned by age/size (default 14 days / 12GB) while the drive-side originals stay untouched. `.pruned` tombstones prevent the "delete → re-copy" loop. |
| 🎬 Playback | **Single camera by default**: opening an event plays the camera that triggered it (a switcher bar below the player offers front / rear / left B-pillar / right B-pillar / grid — only the selected angle loads, and switching keeps your position). Grid view auto-fits 4 angles as 2×2 and 6 as 3×2, with 250ms sync correction, one shared progress bar and 0.5–4x speed. **Playback lands on the minute containing the trigger and starts 5 seconds before it** (marked with a red dot in the clip list). |
| 📊 Telemetry & metadata | Reads the SEI protobuf embedded in the bitstream: gear / speed / accelerator / brake / steering angle / turn signals / Autopilot state / GPS / 3-axis acceleration, updating frame by frame with playback. `event.json` supplies time / city / street / trigger reason / trigger frame. |
| 🔍 Filtering & preview | Trigger-reason and date filters combine; dates support a single day or a custom range. Deep links via `?ev=` `?date=` `?cat=` `?cam=` `?exp=1`. 📡 The "Live rolling clips" tab now opens a continuous player immediately, with a progress bar spanning the full rolling window and a minute-by-minute list for direct seeking, plus Original / 720p / 480p / 360p quality choice. Storage bars (the virtual drive counts actual written bytes inside the volume, not the sparse image's apparent size; the bar is colour-coded by usage: <30% green / 30–85% blue / >85% red) plus a live sync status. |
| 📶 Quality | Playback offers original / 720p / 480p / 360p (server-side transcode cache, counted at actual usage — no fixed cache budget). **480p is the default** — the same resolution used as the default for Feishu push and export; a single 480p stream starts in 0.08s over the public internet in testing. Manual choices are remembered and preferred next time. When a new Sentry / manually saved event lands, the background transcodes every camera's (6 on newer cars, 4 on older ones) trigger segment ± adjacent segments to 480p (up to 18 files per event) according to the "Pre-transcode" setting (default: latest 3 events per module) so it plays instantly — only when nobody is watching. **Live rolling clips and near-live preview are never pre-transcoded**: those clips are added every minute and scroll away quickly, so the cache would be wasted, and constant transcoding would keep a fanless box pegged and hot. They are transcoded on demand when you actually open them. **A missing cache never makes you wait**: the player starts with any existing lower-quality variant (falling back to the original only if none exists) and switches to the target quality on the next segment or next open, while the transcode runs in the background; a live transcode percentage is shown while waiting for the first frame. |
| 🎞 Export | Single-clip download, zip bundle, or multi-camera composite (2×2, or the third angle filling the bottom row when there are 3). Quality: original / 720p / 480p / 360p. **Composites take 4:3 cells from the source with no letterboxing** (single-clip original exports at 1280×960 with the source frame rate). Watermarked exports are always rendered on-device by ffmpeg to H.264 mp4 (+faststart, so WeChat and the photo library accept them directly). The overlay matches the web player (time / location on the left; speed / turn signal / gear / brake / accelerator on the right, plus an **Autopilot steering-wheel icon** that is blue when engaged and grey when not). Clips without driving telemetry (parked Sentry recordings) degrade to time + location only rather than silently dropping the watermark. |
| 📂 File management | One page for both the car USB drive and the archive: browse, upload, download; the action bar is ordered upload / move / copy / rename / delete, with multi-select batch operations (realpath-guarded). One click clears every recording under `TeslaCam/` while keeping the directory structure and leaving Boombox / Wraps alone. Drive management mode reverts to export automatically after 5 minutes idle. |
| 🚗 Driving recordings | A separate `DriveClips` store keeps **full-quality originals** for every camera, grouped into trips (detected from gear position and parking duration) and shown as continuous runs. When the quota fills, the oldest trips are pruned in order so recording can continue; protected clips are never pruned. |
| 🔒 Protection & storage budget | The archive player can lock / unlock / delete, and driving recordings are handled per whole trip. Lock state is honoured by sync, automatic pruning and file management alike, and a deleted recording is not re-synced. Settings shows the relationship between the USB drive, archive, driving-recording quota and free-space reserve (the transcode cache counts at actual usage, with no fixed budget); changing the USB capacity requires confirming that the drive will be cleared, then rebuilds the exFAT image (recovery files are kept on failure). The image may use at most half of the card's real capacity, because the archive mirrors the drive content and also holds transcode cache, lock chimes and wraps. |
| 🔔 Push | Pick Feishu, WeChat or Bark reminders from a dropdown. Feishu supports direct messages (self only) or a group bot webhook; WeChat supports iyuu.cn and Server酱; Bark supports iOS notifications with group / sound / icon and the trigger screenshot, plus title/body templates and a live style preview. Sends the trigger-frame cover card or a short clip starting 5 seconds before the trigger, optionally with the driving watermark burned in. Deduplicated, 20-second delay, 3 retries on failure. The export sheet can push too. |
| 🔐 Login protection | Fresh installs start with a blank password and prompt for a new one on the first page visit. HMAC-signed cookie valid for 30 days plus HTTP Basic. 8 wrong attempts from one IP within 10 minutes returns 429. Settings → Account lets you change the password or sign out. |
| 🔄 Online update | Multiple sources raced in parallel with a GitHub API fallback; the main file and its local modules are downloaded, self-checked and installed together → backup → atomic swap → restart → 150-second health probe that automatically reverts to the previous version if the new one does not come up, plus one-click rollback. Settings → Update has an **auto-update** toggle (on by default: upgrades when a new version appears and nobody is watching). |
| 🎨 Personalization | Custom title icon and name (defaults to 「特斯拉云哨兵」), dark / light / auto theme, 2 UI styles (Default / Pixel), 10 UI languages, lock chime (`LockChime.wav`), wraps `Wraps/`. |
| 🛡 Robustness | Journaled ext4 archive, boot-time self-check, service auto-restart, automatic LUN re-attach via `*/2` cron after eject, recovery from power loss. |

> 📢 **Changelog**: highlights of the major releases after 2.3 (instant playback / thermals / no-format first setup / export watermark / security & OTA) are in [docs/RELEASE-NOTES.md](docs/RELEASE-NOTES.md).

---

## Supported devices

**Only the ZTE F50 and F50 Storage Edition are supported.** The verified F50 Storage Edition configuration is Unisoc T760 / aarch64 / 1.4G RAM / 256G eMMC, OpenWrt 25.12.5, kernel 7.2.9 and `25100000.dwc3`, with a 2022 Model Y (4 cameras); newer 6-camera recordings are supported too.

Requirements: F50 OpenWrt with procd, USB Gadget / configfs, kernel exFAT, loop / losetup, root and Python 3.11+. A TF card is recommended for the image and archive. ffmpeg / ffprobe provide thumbnails, transcoding and watermarked exports.

Check before installing (read-only, changes nothing):

```sh
sudo ./install.sh check
```

See [docs/COMPATIBILITY.md](docs/COMPATIBILITY.md) for details.

---

## Installation

**1. Deploy** (over SSH on the device)

```sh
git clone https://github.com/jiaoting/tesla-sentry-f50.git
cd tesla-sentry-f50

sudo ./install.sh check                                                # read-only check
sudo ./install.sh install --port 8080 --data-mount /mnt/sdcard         # check + install + start
sudo ./install.sh apply   --port 8080 --data-mount /mnt/sdcard         # check + install, do not start
sudo ./install.sh install --init-card                                  # allow formatting an uninitialized TF card (wipes it)
sudo ./install.sh rollback                                             # restore the previous release if the web UI is down
sudo ./install.sh install --install-deps                               # install/repair ffmpeg & ffprobe and write the paths to config
sudo ./install.sh --help                                               # show all options
```

| Command / flag | Purpose |
|---|---|
| `./install.sh check` | Read-only self-check (kernel gadget / exFAT / loop / Python / FFmpeg / permissions), changes nothing |
| `./install.sh install` | Check + install into `/opt/tesla-sentry/`, write `/etc/tesla-sentry.conf`, register procd services and cron, start |
| `./install.sh apply` | Same as `install` but does not start the services |
| `./install.sh rollback` | Restore the program and config from before the last upgrade |
| `--port 8080` | Web UI port (default 8080) |
| `--data-mount /mnt/sdcard` | Mount point of the data disk holding image + archive (TF card recommended) |
| `--init-card` | Allow formatting the data card as ext4 when it is not initialized (wipes the card) |
| `--start` | With `apply`: start the services right after installing |
| `--install-deps` / `--ffmpeg` / `--ffprobe` | Install missing ffmpeg/ffprobe (or point to explicit paths) and write them to config |
| `--size-gb` / `--archive-gb` / `--drive-gb` | Kept for compatibility only; configure capacity in the web UI |
| `sudo ./uninstall.sh` | Stop services, remove program and cache, keep image and archived footage |
| `sudo ./uninstall.sh --purge` | Also delete the image and archive (irreversible) |

Upgrade an existing install (keeps config and recordings):

```sh
cd /root/tesla-sentry-f50
git pull
sudo ./install.sh
```

The TF card does not need to be mounted in advance: `install` detects an unmounted/uninitialized card, asks for confirmation and formats it as ext4 then mounts it (the card will be wiped); in non-interactive shells pass `--init-card` to allow formatting. If the web UI does not come back after an upgrade, run `sudo ./install.sh rollback` over SSH to restore the previous program and config.

The installer checks the F50 kernel / gadget / exFAT / Python / FFmpeg, installs into `/opt/tesla-sentry/`, writes `/etc/tesla-sentry.conf`, registers OpenWrt procd services and cron jobs, writes a blank-password configuration and starts the services. The first page visit prompts you to set a new password.

**First run**: a fresh install does not create the virtual Tesla USB image or preconfigure the archive location. Open `http://<F50-IP>:8080`, set a new password when prompted, then follow the on-page guide to **Settings → Storage allocation**, set the USB capacity, archive cap and safety reserve, and click "Resize USB drive" to create the image. After that, plug it into the car and recording starts.

The old `--size-gb` / `--archive-gb` / `--drive-gb` flags are still accepted for compatibility but are no longer used by fresh installs; capacity and archive allocation are configured in the web UI. Run `sudo ./install.sh --help` for all options.

**2. Plug it into the car**: after the first-run setup creates the image, insert it into the glovebox USB port — the head unit recognizes it, shows the capacity and starts recording. If the car asks to "Format USB device" on first insert, confirm it; the head unit rewrites the partition table and the web UI automatically detects the new partition/volume offset. If the UI still says "image not ready" after formatting, use "Format USB drive" under "Tesla USB capacity" in Storage allocation to rebuild it at the current size.

**3. Open the web UI**: `http://<device-ip>:8080` (join the box's hotspot, connect through a USB network interface, or add Tailscale / frp yourself). The user is `admin`; fresh installs start with a blank password and prompt you to set a new one. Video comes from the 15-second live sync, so you don't wait for scheduled archiving.

---

## Backend optimizations (performance · loading · disk)

Tuned for the F50's 1.4G RAM, fanless chassis and 5G uplink:

- **Instant playback**: if the requested quality is not transcoded yet, `/media` serves the first frame or an existing lower variant immediately and transcodes in the background. Playback prefers `faststart` outputs, cutting first-frame time from 3–6s to ~0.3s.
- **Chunked transcode + cache**: previews are generated per second and cached; the cache version is embedded in filenames so a parameter change invalidates old files automatically.
- **10s start buffer + 20–25s read-ahead**: smooths playback over the 5G uplink; long-press 3× fast-forward uses a global rate override that the playback loop no longer resets every frame.
- **Thumbnail concurrency limit**: thumbnails and push covers share a disk cache and a bounded ffmpeg pool, so opening dozens of events cannot starve the device.
- **Transcode profiles**: 720p/480p/360p at 1500/900/520 kbps with relaxed peak/buffer, much less blocking in motion; pre-transcode only the newest N events and only while nobody is watching.
- **Sparse exFAT image**: the virtual USB drive is a sparse image charged by real writes, exported via USB Gadget `mass_storage`; the archive lives on a separate ext4 filesystem so car writes and archive reads do not fight for I/O.
- **Disk lifecycle**: capacity / event-count / retention-days cleanup (whichever hits first), hard-link dedup, `.pruned` tombstones, a safety reserve (10G default), and automatic sync stop + LUN/loop release before card unmount/format/resize.
- **Network & resilience**: multi-source OTA race with GitHub API fallback and atomic upgrade/rollback; TLS 1.2 compatibility for Feishu with retries while Bark/WeChat use the default TLS; procd respawn, boot self-check, LUN auto-remount and power-loss self-heal.

---

---

---

## Configuration

Main config: `/etc/tesla-sentry.conf` (restart services after editing):

| Variable | Default | Purpose |
|---|---|---|
| `TSF_IMG` / `TSF_ARCHIVE` | `/mnt/sdcard/tesla-sentry/img/teslacam.img` / `/mnt/sdcard/tesla-sentry/archive` | Virtual drive image / archive root |
| `TSF_PORT` | `8080` | Web port |
| `TSF_LIVE_INTERVAL` | `15` | Live read-only sync poll interval, seconds |
| `TSF_IDLE` | `600` | Image idle seconds; only used by the cron job that mounts to write Boombox audio |
| `TSF_RECENT_ROLL_MIN` | `60` | `RecentClips` rolling window in minutes, 0 = no rolling |
| `TSF_BOX_KEEP_DAYS` | `14` | Box-side retention for Sentry / saved clips, by age; 0 = unlimited |
| `TSF_FREE_MIN_MB` / `TSF_FREE_TARGET_MB` | `4096` / `10240` | Free-space fallback cleanup: trigger threshold and target |
| `TSF_CACHE` | deprecated | App cache now lives in `TSF_TRANSCODE_DIR/app/`; kept only for compatibility |

OTA, Feishu push and authentication settings are **not** written to this file — they use environment variables (such as `TSF_OTA_SOURCES`, `TSF_OTA_REPO`) or the web UI. The full variable table is in section 8 of `docs/COMPATIBILITY.md`.

The web **⚙ Personalization** panel has 10 sub-tabs: Storage, Files, Lock chime, Wraps, Push, Account, Language, Appearance, Brand, Update.

- **Brand**: Settings → Brand. Replace the title-bar icon (png/jpg/webp, ≤3MB) and the name (≤24 characters). Changes apply instantly and propagate to the login page; the built-in 「特斯拉云哨兵」 icon and name are the defaults and can be restored with one click.
- **Online update**: Settings → Update compares against the repository's `version.json` and offers one-click upgrade / rollback. The update source can be a built-in repository or a custom source (`owner/repo` or a GitHub URL). Configuration and recordings are never part of an update.
- **Push**: Settings → Push. Choose Feishu, WeChat or Bark first; Feishu supports self-built-app direct messages (self only) or a group bot webhook, while WeChat can use iyuu.cn or Server酱, and Bark only needs a Device Key (optional group / sound / icon, title & body templates and a live style preview). Screenshots require a public "view link prefix". Hit "Send test" first.
- **Authentication**: credentials live in `/opt/tesla-sentry/auth.conf` (mode 600). Deleting that file and restarting disables auth (only advisable on a trusted LAN).
- **Drive management mode**: "Connect car USB drive" temporarily stops exporting and mounts the image; it reverts after 5 minutes idle. Avoid leaving it mounted while the car is driving or Sentry is active.
- **Lock chime**: WAV, 44.1kHz, 16-bit, <1MB, 1–5 seconds, named `LockChime.wav` in the root of the drive.
- **API**: dozens of endpoints for events, media, telemetry, uploads, file management, OTA and push — `do_GET` / `do_POST` / `do_DELETE` in `sentry-viewer.py` are the reference.

Restart services after changing configuration:

```sh
/etc/init.d/tesla-viewer restart
/etc/init.d/tesla-live restart
/etc/init.d/tesla-gadget restart
```

---

## FAQ

- **The car doesn't see the drive / asks to format it**: confirm `/sys/class/udc/` has a controller and `grep exfat /proc/filesystems` returns something, then run `/opt/tesla-sentry/tesla-gadget.sh status`. New deployments ship a pre-built exFAT filesystem, so this should not happen; all-zero images left by older installs are patched automatically during reinstall. If `--size` exceeds 128G (the addressing limit of the car-compatible layout), it falls back to a blank image that the car must format once; to write the filesystem manually run `python3 /opt/tesla-sentry/mkexfat.py <image-path> <size-GB>` (it refuses to overwrite an image that already holds data).
- **Black video**: the clips are H.265 / HEVC. Use Edge / Chrome on Windows (with an HEVC decoder) or Safari on iPhone; some Android browsers cannot play them.
- **No events in the web UI**: check `tesla-live.log` and `tesla-sync.log` under `/opt/tesla-sentry/`. Confirm the sync-status chip at the top is online, then verify the archive and image paths.
- **Thumbnails never appear / playback buffers for a long time**: look for a red "FFmpeg missing" bar at the top of the page, or run `grep TSF_FFMPEG /etc/tesla-sentry.conf` and execute that path with `-version`. Without a working `ffmpeg`/`ffprobe` every thumbnail request fails and the quality transcode silently falls back to the original file (which looks like endless buffering over a public link). On the F50 install ffmpeg with the package manager that matches your OpenWrt release (`opkg install ffmpeg` on 24.10 and older, `apk add ffmpeg` on 25.12+), then `sh install.sh apply --install-deps --ffmpeg /usr/bin/ffmpeg` — this also repairs an existing install (install dependencies → rewrite the config → restart the service). `TSF_FFMPEG`/`TSF_FFPROBE` should point at `/usr/bin/ffmpeg` and `/usr/bin/ffprobe`; avoid unknown aarch64 static builds.
- **Entering 0 in storage**: an archive cap of `0` means unlimited (no total-size pruning; the oldest clips are only removed when free space drops below the reserve line). The DriveClips cap must stay ≥1 and cannot exceed the archive cap.
- **Copying only the main program still works**: `sentry-viewer.py` uses `storage_allocation.py` and `storage_resize.py` from the same directory, but since 2.8.43 the main file embeds gzip copies of both and falls back to them when the files are missing, so a lone `sentry-viewer.py` still boots (`--ota-check` reports `modules=embedded`). Web OTA now downloads, self-checks and installs the main program, local modules and `tesla-live-sync.py` together and **refuses the upgrade, keeping the old version** if a module is missing or broken. For manual upgrades copying the related `.py` files together (or re-running `install.sh`) is still recommended, since it lets you hot-fix a module on its own.

### Update check fails (GitHub unreachable)

On mainland networks `raw.githubusercontent.com` and the jsDelivr endpoints are frequently reset or hit by TLS interference, and third-party mirrors come and go, so "Check for updates" may occasionally report **all download sources unavailable**. Since 2.8.13 the behaviour is:

- Seven built-in sources (`ghfast.top`, `gcore.jsdelivr.net`, `ghproxy.net`, `gh-proxy.org`, `gh-proxy.com`, raw, jsDelivr) are **raced in parallel** — any one of them working is enough, instead of waiting out each timeout in order;
- Errors list every failed source with its reason (timeout / connection blocked / certificate tampered / DNS failure), so you can tell a firewall problem from a dead mirror at a glance;
- Auto-update is on by default: after the network recovers it retries every 5 minutes and upgrades automatically, no manual clicking.

To add your own source, put a working mirror in the config (comma-separated, in the form `https://domain/<repo-path>/F50`):

```bash
echo 'TSF_OTA_SOURCES=https://ghfast.top/https://raw.githubusercontent.com/jiaoting/tesla-sentry-f50/F50,https://gcore.jsdelivr.net/gh/jiaoting/tesla-sentry-f50@F50' >> /etc/tesla-sentry.conf
/etc/init.d/tesla-viewer restart
```

**On old versions (2.8.12 and earlier) where even the check fails and the update page is unreachable**, overwrite the program manually once on the device; automatic updates resume afterwards:

```bash
wget -O /tmp/sv.py https://ghfast.top/https://raw.githubusercontent.com/jiaoting/tesla-sentry-f50/F50/sentry-viewer.py \
  || wget -O /tmp/sv.py https://gcore.jsdelivr.net/gh/jiaoting/tesla-sentry-f50@F50/sentry-viewer.py
python3 -m py_compile /tmp/sv.py && cp /tmp/sv.py /opt/tesla-sentry/sentry-viewer.py \
  && chmod 755 /opt/tesla-sentry/sentry-viewer.py && /etc/init.d/tesla-viewer restart
```

### Watermark checked but missing from the exported video

Burning the overlay on-device (`ffmpeg` + libass) requires a **CJK font**. Versions 2.8.18 and earlier silently skipped the whole subtitle chain when the font was missing — the export succeeded, with no watermark at all. Since 2.8.19:

- The export panel shows a "watermark font" status; when missing it offers **Install font** (one click, downloads from the official `google/fonts` repository, ~17MB, retried across mirrors) and **Upload** (local ttf/otf);
- With no font available the export is blocked with an explicit message rather than handing you a watermark-free video;
- Font detection also falls back to system font directories outside `/opt/tesla-sentry/fonts`, so boxes that already had a font installed work immediately after upgrading.

Installing the font manually (copying it from elsewhere works fine offline):

```bash
mkdir -p /opt/tesla-sentry/fonts
wget -O /opt/tesla-sentry/fonts/NotoSansSC.ttf \
  "https://cdn.jsdelivr.net/gh/google/fonts@main/ofl/notosanssc/NotoSansSC%5Bwght%5D.ttf" \
  || wget -O /opt/tesla-sentry/fonts/NotoSansSC.ttf \
  "https://ghfast.top/https://raw.githubusercontent.com/google/fonts/main/ofl/notosanssc/NotoSansSC%5Bwght%5D.ttf"
ls -l /opt/tesla-sentry/fonts/     # should be about 17MB
/etc/init.d/tesla-viewer restart
```

More troubleshooting in [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md); design details (read-only exFAT parsing, dual-path mutual exclusion, SEI decoding, drive-management state machine) in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

---

## Security notes

- Fresh installations start with a blank password and guide you through setting one, which enables site-wide login protection. **Running `python3 sentry-viewer.py` directly without an `auth.conf` leaves authentication off** — only do that on a trusted LAN. Deleting `auth.conf` is still the "disable auth" switch, but if the file exists without a `pass=` / `sha256=` entry, the service **refuses to start** instead of running unprotected.
- The login page and HTTP Basic share one rate limit: 8 failures from an IP within 10 minutes locks it for 5 minutes, and Basic cannot bypass it.
- Uploads are capped at 100MB, plain JSON endpoints at 1MB per request; per-connection read/write timeout is 30 seconds with up to 48 threads. Paths are confined to the archive / image mount points and cannot escape into system directories.
- Authentication and cookies travel over plain HTTP. Use HTTPS or a VPN for internet exposure; behind a reverse proxy send `X-Forwarded-Proto: https` (or set `TSF_COOKIE_SECURE=1`) and the login cookie gains `Secure` automatically.

## Disclaimer

This is a personal hobby project, not affiliated with Tesla. Changing how your car's storage behaves carries risk (data loss, interrupted recording). Evaluate it yourself and test with a small image first.

## Credits

- [baicyber/tesla-sentry-f50](https://github.com/baicyber/tesla-sentry-f50) — the upstream repository this project builds on; thanks to the original author for open-sourcing and maintaining it
- [teslausb](https://github.com/marcone/teslausb) — the pioneering Raspberry Pi USB-drive impersonator; the idea this project grew from
- [SentryBox](https://github.com/weitanism/sentrybox) — productized practice for an always-on in-car device
- [tesla-sentry-viewer](https://github.com/denysvitali/tesla-sentry-viewer) — reference for the web-viewer form factor

## License

[MIT](LICENSE)
