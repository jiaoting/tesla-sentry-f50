# 故障排查

本文按本仓库当前的 F50 部署结构编写。默认程序目录为 `/opt/tesla-sentry`，数据根目录为 `/mnt/sdcard/tesla-sentry`，网页端口为 `8080`。如果修改过 `/etc/tesla-sentry.conf`，请把命令中的路径和端口替换为实际值。

除特别说明外，命令均在 **F50 的 root SSH 终端**执行；使用 `./install.sh` 时先进入仓库目录。不要边录像边反复解绑 USB、挂载镜像或格式化存储；涉及镜像写操作前先备份重要录像。架构和目录说明见[架构与实现原理](ARCHITECTURE.md)，安装和配置见 [README](../README.md)。

## 1. 先收集基础状态

以下命令只读取状态，适合作为第一轮检查：

```sh
# 配置、系统与存储
cat /etc/tesla-sentry.conf
uname -a
cat /proc/mounts
losetup -a
df -h /mnt/sdcard /opt
# 数据卡inode耗尽也会让仍有容量的磁盘无法写入
df -i /mnt/sdcard

# 三个主要服务及gadget服务
/etc/init.d/tsf-mount status
/etc/init.d/tesla-viewer status
/etc/init.d/tesla-live status
/etc/init.d/tesla-gadget status

# USB Gadget、LUN和控制器
sh /opt/tesla-sentry/tesla-gadget.sh status
cat /sys/class/udc/*/state
cat /sys/kernel/config/usb_gadget/*/functions/mass_storage.0/lun.0/file

# exFAT、Python和转码工具
cat /proc/filesystems
python3 --version
/usr/bin/ffmpeg -version
/usr/bin/ffprobe -version

# 系统日志
logread

# 应用日志；不存在的文件可忽略
# 安装器默认将三类日志放在数据根目录的logs/；旧配置以TSF_LOG_DIR/TSF_LIVE_LOG为准
tail -n 100 /mnt/sdcard/tesla-sentry/logs/tesla-live.log
tail -n 100 /mnt/sdcard/tesla-sentry/logs/tesla-gadget.log
tail -n 100 /mnt/sdcard/tesla-sentry/logs/tesla-sync.log
```

`configured` 通常表示 USB 控制器已连接并配置；`lun.0/file` 应指向实际的 `teslacam.img`。如果文件不存在、内容为空或指向旧路径，继续看 USB 相关章节。

分享诊断信息前，请删除日志和截图中的密码、Cookie、Token、App Secret、Bark Key、高德 Key、公网地址、精确位置等敏感内容。不要分享 `auth.conf` 原文。

## 2. 网页打不开或异常退出

### 2.1 确认网络和端口

1. 确认客户端与 F50 网络互通，访问的是 `http://<F50-IP>:8080`，不是车机地址。
2. 在 F50 上检查服务、进程和监听端口：

```sh
/etc/init.d/tesla-viewer status
ps w
netstat -ltn
wget -q -O /dev/null http://127.0.0.1:8080/
```

`ps w` 中应有实际配置路径下的 `sentry-viewer.py`。如果本机 `wget` 成功而手机失败，优先排查 IP、防火墙、WiFi 客户端隔离、代理或访问协议，不要先重装应用。

3. 查看系统和启动错误，再重启一次服务：

```sh
logread
/etc/init.d/tesla-viewer restart
/etc/init.d/tesla-viewer status
```

如果配置了其他端口，以上 `8080` 必须一并替换。端口被占用时，先确认占用者是不是旧的查看器实例，不要随意结束无关进程。

### 2.2 数据卡异常时网页是否能用

当前启动流程会优先启动网页，再尝试挂载数据卡。数据卡故障本身不应成为网页完全不可用的理由；若网页也打不开，应同时检查 Python、端口和 `auth.conf`，而不是只处理 TF 卡。

网页能够打开但提示存储不可用时，先进入存储/外置卡管理页面查看具体错误，再按第 4 节处理。不要在网页已经提供恢复入口时直接格式化。

### 2.3 登录配置损坏或忘记密码

- `auth.conf` 不存在表示主动关闭认证。
- `auth.conf` 存在但没有有效凭据时，查看器会拒绝启动，避免意外以无认证模式运行。
- 同一 IP 在 10 分钟内连续失败 8 次会被限制 5 分钟；等待限制结束并确认账号密码，不要连续重试。

忘记密码且无法通过网页修改时，可在**可信局域网**内备份并移走凭据文件，再启动服务：

```sh
/etc/init.d/tesla-viewer stop
mv /opt/tesla-sentry/auth.conf "/opt/tesla-sentry/auth.conf.disabled.$(date +%s)"
/etc/init.d/tesla-viewer start
```

这会关闭由该文件提供的登录保护。请立即打开网页重新设置强密码，再把旧文件妥善保管或安全删除。若凭据由环境变量注入，还需同时修正对应环境配置；在公网或不可信网络中不要执行上述临时关闭认证的方法。

## 3. 车机不识别 U 盘或提示格式化

### 3.1 按顺序检查导出链路

```sh
sh /opt/tesla-sentry/tesla-gadget.sh status
cat /sys/class/udc/*/state
cat /sys/kernel/config/usb_gadget/*/functions/mass_storage.0/lun.0/file
ls -l /mnt/sdcard/tesla-sentry/img/teslacam.img
tail -n 100 /mnt/sdcard/tesla-sentry/logs/tesla-gadget.log
logread
```

重点区分：

| 现象 | 优先检查 |
|---|---|
| 完全看不到 USB 设备 | USB 数据线、车机数据口、UDC 是否存在及 gadget 是否绑定 |
| 有 USB 设备但无 U 盘 | `mass_storage.0` 链接、`lun.0/file` 和镜像路径 |
| 能看到盘但无法读取 | 镜像是否为有效 exFAT、是否正在调整容量或被网页挂载 |
| 反复连接/断开 | 多个启动入口是否同时操作、固件是否重绑 USB、供电是否稳定 |

换用确认支持数据的 USB 线，并排除只供电转接头。供电不足或车机休眠也会表现为设备掉线，不能只凭一次断线判断镜像损坏。

### 3.2 主机弹出后 LUN 为空

车机或电脑执行“弹出”可能让内核清空 `lun.0/file`。自愈脚本应在下一轮维护任务中重新导出，可检查：

```sh
cat /etc/crontabs/root
ps w
tail -n 100 /mnt/sdcard/tesla-sentry/logs/tesla-gadget.log
sh /opt/tesla-sentry/tsf-maintenance.sh usb
```

如果网页正在管理 U 盘、其他任务持有 `/tmp/tsf-usb.lock`、镜像不存在或数据卡未挂载，自愈会跳过。先解除对应管理状态，不要用多个终端同时执行 gadget 操作。

确需手动恢复时，先确认没有正在进行的镜像写操作，再执行：

```sh
sh /opt/tesla-sentry/tesla-gadget.sh on
sh /opt/tesla-sentry/tesla-gadget.sh status
```

该操作可能触发车机重新枚举 USB；录制中应谨慎使用。

### 3.3 车机要求格式化

先停止自动操作并备份现有镜像和归档。同步器兼容整盘 exFAT、MBR 和 GPT 布局，因此“直接挂载整盘失败”不等于镜像一定损坏。

只有在确认镜像里没有需要保留的录像、已了解格式化影响后，才允许车机格式化或通过网页重建。不要根据旧教程直接删除 `teslacam.img`；容量调整期间还应留意镜像旁的 `.resize-state`、`.resize-new`、`.resize-backup` 状态文件，不要手工删除这些恢复依据。

## 4. 数据卡未挂载、只读或空间异常

### 4.1 未挂载

```sh
cat /etc/tesla-sentry.conf
cat /proc/mounts
df -h /mnt/sdcard
logread
/etc/init.d/tsf-mount status
```

确认 `TSF_CARD_UUID`、`TSF_CARD_DEVICE`、`TSF_CARD_MNT` 与实际数据卡一致。默认不带 `--init-card` 的安装不会主动格式化或挂载未准备的数据卡；可优先通过网页「外置卡管理」处理。

确需由安装器初始化时，命令为：

```sh
./install.sh install --init-card --data-mount /mnt/sdcard
```

**该操作可能清空整张数据卡。执行前必须核对设备路径并备份。**

### 4.2 挂载后变成只读或出现 I/O 错误

先停止写入任务，保存日志，再排查卡本身：

```sh
cat /proc/mounts
df -h /mnt/sdcard
df -i /mnt/sdcard
logread
dmesg
```

只读重挂、坏块、掉电和文件系统错误都可能造成此现象。不要在仍挂载或仍向车机导出的状态下运行修复工具；先备份可读取的数据，再按文件系统工具的说明离线检查和修复。反复出现时，应更换可靠的 TF 卡和供电，而不是持续强制挂载。

### 4.3 镜像和归档占用看起来不一致

`teslacam.img` 是稀疏文件，文件管理器显示的逻辑容量不等于实际占用；相同片段还可能通过硬链接共享数据。请以网页存储统计、`df` 和实际块占用综合判断，不要把各项逻辑大小简单相加。

镜像、归档和缓存共用数据盘。容量不足时的处理顺序是：停止新增导出/转码，降低缓存或保留配额，清理不再需要的录像，再恢复同步。不要删除 `.pruned` 来“释放空间”，否则已清理事件可能被重新同步。

## 5. 没有新事件或同步长期停止

### 5.1 确认同步器运行

```sh
/etc/init.d/tesla-live status
ps w
python3 /opt/tesla-sentry/tesla-live-sync.py --dump
tail -n 100 /mnt/sdcard/tesla-sentry/logs/tesla-live.log
logread
```

哨兵和手动保存默认约 15 秒扫描一次，RecentClips 常规约 5 秒检查一次；完整片段还需要连续状态确认，因此不会在文件刚出现时立即归档。

需要手动跑一轮诊断时，先停常驻实例，避免两个进程同时写状态：

```sh
/etc/init.d/tesla-live stop
python3 /opt/tesla-sentry/tesla-live-sync.py --once
/etc/init.d/tesla-live start
```

`--dump` 用于查看解析状态，`--once` 只执行一轮，`--interval 15` 可指定常驻轮询间隔。不要把多个常驻实例同时启动。

### 5.2 同步存在但事件不出现

依次检查：

1. 车机是否确实在 `TeslaCam` 中产生了新片段，而不是只查看旧事件。
2. 镜像是否能被只读解析；重新格式化后的分区偏移是否已被识别。
3. 数据卡是否可写、空闲空间和 inode 是否充足。
4. 是否正在测速、网页 U 盘管理、镜像调整或其他持锁操作。
5. 事件是否已写入 `<TSF_ARCHIVE>/.pruned`。被用户清理的事件会由墓碑阻止回灌，这是预期行为。
6. 事件是否被锁定、保留策略或 RecentClips 滚动窗口影响。锁定用于防清理，不代表一定会从镜像重新复制。
7. 当前分类是否筛选了日期、原因或摄像头，导致事件被页面过滤。

如果 `TSF_LIVE_SYNC=0`，在线同步会被持久关闭；需在网页或配置中重新开启，并重启 `tesla-live`。

### 5.3 视频与音频不要混用同步入口

视频归档只由 `tesla-live-sync.py` 负责。`tesla-sync.sh` 和 `tsf-maintenance.sh audio` 只处理 Boombox/锁车音写入，不会补同步视频。

```sh
# 诊断视频
python3 /opt/tesla-sentry/tesla-live-sync.py --dump

# 诊断音频写入；会短暂停止USB导出，需避开录像
sh /opt/tesla-sentry/tsf-maintenance.sh audio
tail -n 100 /mnt/sdcard/tesla-sentry/logs/tesla-sync.log
```

音频任务出现 `busy` 表示镜像最近仍在写入，出现 `SKIP-MANAGED` 表示网页正在管理 U 盘，出现 `SKIP-LOCKED` 表示其他任务持锁。这些通常都是保护机制，不应通过删锁文件绕过。

## 6. 网页 U 盘管理连接失败

常见报错包括 loop 占用、挂载失败和卸载失败。

```sh
losetup -a
cat /proc/mounts
ps w
tail -n 100 /mnt/sdcard/tesla-sentry/logs/tesla-gadget.log
tail -n 100 /mnt/sdcard/tesla-sentry/logs/tesla-sync.log
```

处理原则：

- 等正在进行的容量调整、音频写入或文件管理任务结束，不要并行执行第二套挂载命令。
- `/tmp/teslamnt` 仍挂载时，先确认挂载源确实是本项目镜像且没有进程使用，再考虑正常卸载。
- 不要仅因看到 `/dev/loopX` 就分离它；先通过 `losetup -a` 确认 backing file，避免影响系统自身的 loop 根文件系统。
- 不要删除 `/tmp/tsf-usb.lock` 解决等待。锁文件存在本身不代表锁被持有，应检查实际进程和任务状态。
- 挂载成功但目录为空时，可能是 MBR/GPT 分区偏移问题；优先用网页或 `tesla-img.sh` 的现有逻辑，不要自行双挂载。

需要在镜像内执行维护命令时，使用仓库包装器：

```sh
sh /opt/tesla-sentry/tesla-img.sh exec '<shell 命令>'
```

它会处理解除导出、挂载、执行、卸载和恢复导出，但**不会保证你传入命令的数据安全**。命令执行前仍需备份。

## 7. 缩略图、转码或清晰度切换失败

### 7.1 检查 FFmpeg

```sh
/usr/bin/ffmpeg -version
/usr/bin/ffprobe -version
/usr/bin/ffmpeg -hide_banner -encoders
/usr/bin/ffmpeg -hide_banner -filters
./install.sh check
```

同时核对 `/etc/tesla-sentry.conf` 中 `TSF_FFMPEG`、`TSF_FFPROBE` 是否指向可执行文件。低清晰度播放通常需要 H.264 编码能力；水印导出还需要相应滤镜和字体。

需要安装或修复依赖时，优先让安装器按当前 OpenWrt 包管理器和 ABI 处理：

```sh
./install.sh install --install-deps
# 或显式指定路径
./install.sh apply --install-deps \
  --ffmpeg /usr/bin/ffmpeg --ffprobe /usr/bin/ffprobe --start
```

不要把桌面 Linux、glibc 或错误 CPU 架构的二进制直接复制到 F50 使用。

### 7.2 用原画和低清晰度交叉定位

- **原画正常、低清晰度失败**：重点看 FFmpeg、编码器、转码缓存目录、空间和温度。
- **原画也失败**：检查源片段是否完整、编码是否被客户端支持、HTTP Range/认证是否正常。
- **只有个别片段失败**：用 `ffprobe` 检查该文件；源文件损坏时重新转码通常无法修复缺失数据。
- **所有新片段失败**：查看 live 日志，确认是否复制了仍在写入的半截文件。

缓存位于 `<TSF_ARCHIVE>/transcode_cache/`，应用缩略图和遥测缓存位于其 `app/` 子目录，不再使用旧文档中的 `/opt/tesla-sentry/cache/`。源路径、大小、mtime、清晰度或编码版本变化会使缓存键变化。

如需清理缓存，优先通过网页存储/转码入口操作。手工删除前只针对已确认属于本项目的缓存，不能删除源录像、`.pruned` 或整个数据目录。

### 7.3 转码一直等待或速度突然下降

这不一定是故障。重型转码默认限制为 2 个并行槽位（可用 `TSF_PART_SLOTS` 调整），一路服务当前播放、一路做预读；后台预转会为正在观看的用户让路；温度升高后还会降低线程，80°C 起暂停或进入极低负载。

```sh
ps w
logread
cat /etc/tesla-sentry.conf
```

检查是否有多个播放、导出或手动转码请求同时排队，以及设备温度是否持续偏高。不要同时提高 `TSF_PART_THREADS`、`TSF_TR_THREADS` 和媒体并发来“加速”，这更容易导致内存压力、温控降档或重启。

### 7.4 硬件编码（VPU）不可用

F50 的硬件编码**不走 V4L2 M2M**。`h264_v4l2m2m` 需要 `CONFIG_MEDIA_PLATFORM_SUPPORT` 与平台驱动，而 mu300-linux 7.3.1 基线没有编入；设备实际使用的是 SPRD 私有 VPU：`vpu.ko`、`sprd-ion.ko`、`sprd-vpu-pw-domain.ko`，生成 `/dev/sprd_vsp`、`/dev/vpu_enc0/1`，再由 `/opt/mu300/android` chroot 内的 `vpu_transcode` 调用。

先在设备上确认：

```sh
uname -r
ls -l /dev/sprd_vsp /dev/vpu_enc0 /dev/vpu_enc1 /dev/ion 2>/dev/null
lsmod | grep -E 'vpu|sprd_ion|unisoc_iommu|apsys_dvfs'
ls -l /opt/tesla-sentry/vpu-runtime/ko /opt/tesla-sentry/vpu-runtime/bin 2>/dev/null
ls -l /opt/mu300/android/opt/vpu-runtime 2>/dev/null | head
VPU_RUNTIME_DIR=/opt/tesla-sentry/vpu-runtime VPU_ENABLE_BBR=0 sh /opt/tesla-sentry/scripts/vpu-load.sh; echo rc=$?
python3 -c "import sys; sys.path.insert(0,'/opt/tesla-sentry'); import vpu_codec; print(vpu_codec.probe(auto_load=True))"
```

排查顺序：

- 内核版本不是 `5.4.254-gb50db5b6224c` 时，`vpu.ko` 的 vermagic 对不上，`insmod` 会直接失败；此时只能回退 CPU，或为该内核重新编译模块。
- 缺少 `unisoc-iommu` / `apsys-dvfs` 时，先确认 `/lib/modules/$(uname -r)` 里有对应的原厂模块；`vpu-load.sh` 会按顺序加载。
- 节点存在但 chroot 内没有 `/opt/vpu-runtime/vpu_transcode` 或 OMX/ion 库时，`vpu-load.sh` 会从应用目录同步过去；权限不足会导致编码进程打不开节点。
- 设置页显示「VPU 不可用」时先看原因字段：内核不匹配、未安装 runtime、节点/chroot 不完整或模块加载失败。任何一步失败都会自动走 CPU，不影响播放与导出。
- 用文件 fd 方式跨 chroot 读取宿主录像；如果手动测试 `vpu_transcode` 时宿主路径不可见，属于正常现象，应通过 `--in-fd` / `--out-dir-fd` 传入。

已验证（2026-12-05，设备内核 `5.4.254-gb50db5b6224c`）：模块 vermagic 一致，自动加载后节点与 dmesg probe 正常；H.264/H.265 全片与 1 秒预览分片均能硬件编码，6 路并发预览稳定，温度约 46°C。若换用其他内核或缺失厂商运行时，硬件路径会自动回退 CPU 软编。

## 8. 播放黑屏、只有声音、卡顿或进度异常

### 8.1 编码与浏览器

先用 `ffprobe` 检查源文件编码：

```sh
/usr/bin/ffprobe -hide_banner -show_streams '/实际路径/片段.mp4'
```

- H.264 通常可由现代浏览器直接播放。
- HEVC/H.265 依赖操作系统和浏览器的解码支持；不能把它与 FFmpeg 服务端转码故障混为一谈。
- 哨兵片段可能仍在写入，MP4 索引尚不完整；等同步状态稳定后重试。

可先用“原画 + 单路 + 本地下载”验证源文件，再逐步恢复多路和低清晰度，以区分客户端解码、网络和服务端转码问题。

### 8.2 多路播放卡顿

1. 改为单路或降低清晰度，观察是否恢复。
2. 减少其他下载、导出和后台转码任务。
3. 检查 F50 与客户端之间的 WiFi/网络质量。
4. 查看是否有温控降档、内存压力或存储 I/O 错误。
5. 确认浏览器没有同时加载大量后台事件预览。

多路播放是多路独立解码加时间纠偏，不等于车机原始文件已经合成。某一路文件缺失或时长不同，页面会按实际可用片段处理。

### 8.3 切换事件后的亮度和 iOS 手势

切换事件后亮度恢复为 1× 是当前设计；同一事件内切换片段会保持亮度。

iOS 单路全屏使用页面内全屏容器和自定义控件，视频仍由 iOS 原生渲染；不调用系统全屏 API，也不启用视频原生 `controls`，以避免系统退出手势和原生控件吞掉触摸事件。双指缩放范围为 1–8×，放大后单指平移；Android 保持系统播放器全屏路径。若手势异常，请记录 iOS 版本、浏览器、是否放大、单指/双指操作及当时页面状态。

## 9. 遥测面板没有车速、油门或刹车

许多停车哨兵片段本身不含完整 SEI，这是数据源缺失，不是网页故障。请先用一段确认包含行车数据的行驶录像交叉验证。

当前解析器从 MP4 样本中的 H.264 NAL type 6 读取 Tesla SEI protobuf。源文件没有 SEI、编码不是预期格式或 MP4 索引损坏时，都无法生成完整遥测。刹车字段是布尔状态，不应理解为踏板开度。

如果同一文件以前有数据、更新后突然没有，再检查：

- 源文件路径、大小或 mtime 是否变化；
- `<TSF_ARCHIVE>/transcode_cache/app/tel-cache/` 中是否有旧解析缓存；
- 页面/API 返回的具体错误和查看器日志。

不要批量删除遥测缓存作为第一步；保留一个可复现片段和对应错误更便于定位。

## 10. 导出、分享或中文字体失败

### 10.1 导出失败

先区分导出方式：

- 原片下载主要受源文件、网络和认证影响。
- 浏览器多画面合成依赖 Canvas/MediaRecorder，浏览器不支持或标签页被系统挂起时可能失败。
- 带水印或苹果设备端标准 MP4 导出会使用受控的 FFmpeg 流水线，还受温度、空间和串行队列影响。
- 旧通用设备端多路合成默认关闭；不要为了排障直接开启 `TSF_STITCH=1`，高负载可能导致 F50 重启。

检查临时目录和缓存所在数据盘的可用空间，保留页面显示的完整错误。导出中断后先等待对应 worker 退出，不要立刻并发提交多个相同任务。

### 10.2 中文水印缺字或字体错误

确认 ffmpeg 构建包含所需文字滤镜，设备上存在可读取的 TTF/OTF 中文字体；项目可使用 Noto Sans SC。字体下载失败时检查 DNS、TLS 和外网访问。缺少可用中文字体时应按错误提示修复字体，不要继续生成缺字视频。

### 10.3 推送或分享链接不可用

1. 在设置页使用对应渠道的“发送测试”，保存并记录实际错误。
2. 检查设备 DNS、TLS、系统时间和到飞书/微信/Bark 服务的网络。
3. 确认已启用正确渠道，并填写该渠道要求的凭据；微信渠道只发文字。
4. 检查“查看链接前缀”是否是手机实际可访问的地址。`127.0.0.1`、设备内网 IP 或不可达域名会导致通知成功但链接打不开。
5. 飞书封面/视频和 Bark 图片还依赖文件大小、媒体上传及平台限制；文字测试成功不代表所有媒体都能上传。
6. Bark 只处理启用后的新事件，既有事件不会自动补发。

测试失败时不要反复分享完整 Token 或 App Secret。修改凭据后先重新测试，再等待新事件验证自动推送。

## 11. 存储清理、容量调整或空间不足

### 11.1 保留策略不符合预期

检查网页中的分类保留天数、事件数、容量、RecentClips 滚动窗口和锁定状态，再检查：

```sh
df -h /mnt/sdcard
df -i /mnt/sdcard
cat /proc/mounts
tail -n 100 /mnt/sdcard/tesla-sentry/logs/tesla-live.log
```

归档总上限、驾驶记录及分类限制中的 0 通常表示不按该项清理，但仍受磁盘空闲保护。转码缓存网页范围为 1–64 G，不应当把缓存填 0 理解成无限。

默认空闲保护线为 4096 MiB，清理目标为 10240 MiB。低于保护线时会暂停新增同步；如果目标值或配额设置不合理，即使删除部分录像也可能很快再次触发。

### 11.2 调整镜像后异常

检查镜像旁是否存在 `.resize-state`、`.resize-new`、`.resize-backup`，并保存相关日志。这些文件表示调整或恢复过程的状态，其他维护入口会据此避让。

- 不要同时发起第二次调整、音频写入或网页挂载。
- 不要删除状态文件或备份来强制继续。
- 先确认数据卡可写、空间足够、旧镜像和新镜像的实际大小，再按页面恢复提示处理。
- 已有重要录像时，优先复制备份，不要直接格式化“修复”。

## 12. OTA 检查、升级或回滚失败

1. 确认当前 OTA 分支和 `version.json` 来源符合预期。默认分支为 `dev`，自定义 `TSF_OTA_SOURCES` 后会替代内置源。
2. 查看更新页面列出的逐源错误，检查 DNS、TLS、系统时间、下载源可达性和剩余空间。
3. 如果只有某个源失败，先修复该源或恢复可用源列表，不要反复下载不明镜像。
4. 升级后网页无法启动时，保留 `logread` 错误，再执行：

```sh
./install.sh rollback
/etc/init.d/tesla-viewer status
```

5. 使用源码目录更新时，优先用 `update` 子命令（默认更新分支 `dev`）：

```sh
# git 仓库会 fetch + 快进合并；不是仓库或拉取失败时自动下载压缩包
./install.sh update

# 指定其他分支
./install.sh update --branch <分支名>
```

不使用 `update` 时也可以手动更新，但要确认更新的是设备实际部署的版本：

```sh
git pull
./install.sh install
```

执行 `update` 前先确认脚本版本，旧版 `install.sh` 不认识该子命令：

```sh
grep -n "UPDATE_MAIN_BRANCH" install.sh
```

回滚针对最近一次升级前的程序与配置备份，不等于恢复已删除录像。OTA 后新增脚本通常由后续清单维护；涉及 MU300 固件协调脚本时，首次启用仍需完整安装或按固件要求配套部署，不能只创建模式标记文件。

### 12.1 APK 安装提示 `UNTRUSTED signature`

OpenWrt 25.12 的 apk 默认只接受已信任公钥签名的包。出现：

```
ERROR: /tmp/upload.apk: UNTRUSTED signature
```

说明包未签名，或设备尚未导入项目公钥。apk 的签名校验发生在安装之前，包内的公钥要安装后才生效，所以**第一次**必须先导入公钥，或允许未信任包。

网页上传前先导入公钥（推荐，之后网页上传即可通过）：

```sh
mkdir -p /etc/apk/keys
wget -O /etc/apk/keys/tesla-sentry-f50.pem \
  https://raw.githubusercontent.com/jiaoting/tesla-sentry-f50/dev/openwrt/apk-key.pem
```

设备不能联网时，从已上传的 apk 里提取公钥：

```sh
rm -rf /tmp/tsf-key && mkdir /tmp/tsf-key
apk extract --allow-untrusted --destination /tmp/tsf-key /tmp/upload.apk
cp /tmp/tsf-key/etc/apk/keys/tesla-sentry-f50.pem /etc/apk/keys/
```

也可以直接允许未信任包完成首次安装，包内会自动写入公钥：

```sh
sudo apk add --allow-untrusted ./tesla-sentry-f50-<version>.apk
ls -l /etc/apk/keys/tesla-sentry-f50.pem
```

之后同密钥签名的版本可直接 `apk add` 或网页上传，不需要 `--allow-untrusted`。离线设备直接执行 release 里的 `.run` 安装器：

```sh
sudo sh tesla-sentry-f50-offline-<version>.run
```

更换签名密钥后，旧设备需要重新用 `--allow-untrusted` 安装一次，让新公钥进入 `/etc/apk/keys`。

## 13. 设备过热、卡顿或自动重启

先减少负载并改善散热：

- 暂停预转码、导出和多余播放页面，改单路或原画验证。
- 避免暴晒，检查供电和数据线；不要通过关闭温控来追求持续满负载。
- 检查是否误开实验性的设备端多路合成。
- 查看是否有大量 FFmpeg 进程、重复服务实例或存储 I/O 错误。

```sh
ps w
logread
dmesg
cat /etc/tesla-sentry.conf
```

当前实现会逐步降低转码线程，80°C 起暂停或极低负载运行，降温后分级恢复。温度高时速度下降属于保护行为。若设备已经重启，重启前的内核日志可能无法保留，应同时记录当时的路数、清晰度、导出类型、环境温度和供电条件。

后台预转码默认已关闭（`TSF_PREWARM_SENTRY` / `TSF_PREWARM_SAVED` 均为 0）。转码已优化，按需转码一般 3 秒内起播，通常无需提前转码；如果曾在网页里调大过预转数量，可改回 0 以降低设备温度。也可以在 `/etc/tesla-sentry.conf` 手动确认：

```sh
TSF_PREWARM_SENTRY=0
TSF_PREWARM_SAVED=0
```

然后重启查看器：

```sh
/etc/init.d/tesla-viewer restart
```

这只关闭后台预热，不会禁用用户主动发起的转码。

## 14. 修改代码后页面没有变化

1. 查看 `/etc/tesla-sentry.conf` 的 `TSF_DIR`，确认修改的是服务实际加载的文件，默认是 `/opt/tesla-sentry/sentry-viewer.py`。
2. 重启对应服务并确认进程已更新：

```sh
/etc/init.d/tesla-viewer restart
ps w
```

3. 从本机直接请求页面，确认返回内容包含新版本的特征；不要只看 HTTP 200。
4. 清除浏览器缓存或使用无痕窗口交叉验证。前端 HTML/CSS/JavaScript 内嵌在主程序中，仅修改仓库里的另一份副本不会自动生效。
5. 如果是 OTA 更新，核对更新页面显示的版本和实际分支，不要混用本地源码升级与 OTA 回滚状态。

## 15. 反馈问题时需要提供什么

请提供以下信息，并先脱敏：

- F50 型号、OpenWrt/内核版本、安装方式和当前应用版本；
- 车辆/固件、4 路或 6 路、源视频编码，以及问题发生在哪一分类；
- 客户端系统、浏览器及版本，单路/多路、原画/转码画质；
- 可复现步骤、实际结果、预期结果和首次出现时间；
- 对应时间段的 `logread`、`tesla-live.log`、`tesla-gadget.log` 或 `tesla-sync.log`；
- `df -h`、`df -i`、`losetup -a`、gadget 状态和相关配置项；
- 是否刚执行过格式化、容量调整、OTA、清理、镜像挂载或断电。

不要上传密码、Cookie、私钥、通知渠道凭据或未脱敏的位置信息。涉及源视频损坏时，优先保留一个最小可复现片段，不要先把唯一证据转码、改名或删除。
