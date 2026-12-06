# 架构与实现原理

本文对应本仓库当前实现，目标是解释中兴 F50 上「车机持续录像、设备只读同步、浏览器多路回放、低资源转码」如何协同工作。安装和设置见 [README](../README.md)，异常定位见 [故障排查](TROUBLESHOOTING.md)。

## 1. 设计目标与约束

F50 不是通用服务器：它只有约 1.4 GB 内存、无主动散热，既要维持 USB 虚拟 U 盘，又要同步录像、响应网页和执行 FFmpeg。车内休眠还可能直接断电。因此架构遵循以下原则：

1. **车机录制优先**：常规同步不挂载、不写入镜像，不主动打断 USB 导出。
2. **镜像与归档分离，直读兜底**：车机写 exFAT 镜像，网页使用 ext4 归档；归档缺失时直接从镜像按簇链读取，不再为了播放先复制一份。需要写入镜像时先解除导出并串行执行。
3. **网页优先可用**：数据卡异常时仍尽量启动网页，保留格式化、日志和修复入口。
4. **重负载串行**：FFmpeg 任务、媒体连接和缩略图均有并发限制，转码还受温度控制。
5. **恢复优于复杂状态**：关键配置原子写入，OTA 先自检再替换；镜像重建、LUN 弹出和服务重启都有恢复路径。

## 2. 组件总览

```text
                         USB 数据连接
┌──────────────┐  <=========================>  ┌───────────────────────────┐
│ Tesla 车机    │                              │ 中兴 F50 / OpenWrt          │
│ TeslaCam 录像 │                              │                           │
└──────┬───────┘                              │ USB Gadget / mass_storage │
       │ 写入虚拟 U 盘                          │            │              │
       ▼                                       │            ▼              │
┌──────────────────────┐                       │ img/teslacam.img (exFAT)  │
│ SentryClips          │                       │            │              │
│ SavedClips           │                       │            │ os.pread     │
│ RecentClips          │                       │            ▼              │
└──────────────────────┘                       │ tesla-live-sync.py        │
                                               │ 只读解析 / 增量复制        │
                                               │            │              │
┌──────────────┐         HTTP / Range / API     │            ▼              │
│ 手机/电脑浏览器 │  <=========================  │ archive/ + transcode_cache│
│ 多路播放器     │                              │            │              │
└──────────────┘                               │            ▼              │
                                               │ sentry-viewer.py          │
                                               │ 索引/播放/转码/导出/设置   │
                                               └───────────────────────────┘
```

| 组件 | 职责 |
|---|---|
| `sentry-viewer.py` | 单文件 Web 服务与前端；负责索引、播放、SEI、转码、导出、通知、存储管理、认证和 OTA |
| `tesla-live-sync.py` | 常驻只读同步器；解析 exFAT、识别完整片段、复制到归档并维护同步状态 |
| `exfat_volume.py` | 纯用户态 exFAT 分区/簇链/目录解析；支持裸卷、MBR、GPT，供直读与同步共用 |
| `image_media.py` | 镜像文件索引与 `ImageStream`：按 extent `pread` 读取，不挂载、不落盘；识别 FastStart/普通 MP4、SEI 时长与缩略图 |
| `storage_allocation.py` | 校验存储配额，统计真实/稀疏/硬链接占用，检查单盘与双存储分池预算 |
| `storage_resize.py` | 创建、调整或重建 exFAT 镜像，处理导出中断与恢复 |
| `scripts/tesla-gadget.sh` | 在现有 USB Gadget 中维护 `mass_storage.0` 和 LUN，执行 on/off/status/restore |
| `scripts/tesla-img.sh` | 为设备侧镜像写操作提供 detach → mount → exec → umount → attach 的安全包装 |
| `scripts/tesla-sync.sh` | 只负责 Boombox/锁车音写入，不再复制视频 |
| `scripts/usb-selfheal.sh` | 主机弹出 U 盘后检查空 LUN 并重新导出 |
| `scripts/tsf-maintenance.sh` | cron 维护入口；仅在存储和网页服务就绪时运行 USB 自愈或音频任务 |
| `openwrt/init.d/` | `tesla-mount`、`tesla-viewer`、`tesla-live`、`tesla-gadget` 的开机与 procd 管理 |

主程序内还包含 HTML/CSS/JavaScript 以及 `storage_allocation`、`storage_resize` 的压缩内嵌副本。正常启动优先使用同目录 `.py` 文件；旧设备只升级主程序而缺少模块时，才使用内嵌副本，避免 OTA 后直接无法启动。

## 3. 启动与服务关系

`tesla-mount` 是开机协调入口，基本顺序为：

1. 解析 `/etc/tesla-sentry.conf`，读取数据卡 UUID、设备路径和挂载点。
2. 立即尝试启动 `tesla-viewer`，不让存储故障阻塞唯一的管理入口。
3. 尝试把数据卡以 ext4、`noatime` 挂载到 `/mnt/tfcard`；UUID 失效时可回退到配置的设备路径。
4. 数据卡就绪后启动 USB 导出和 `tesla-live`；未就绪时记录错误，网页仍可工作。
5. 存储就绪只认「目标挂载点为可读写 ext4」，不会把恰好挂到该位置的其他文件系统当成本项目数据卡。

`tesla-viewer` 和 `tesla-live` 都由 procd 拉起并启用 respawn。主程序启动时先绑定 HTTP 端口并开始服务，再执行存储和硬件初始化；端口被旧实例占用时会有限重试，并只清理命令行中包含 `sentry-viewer.py` 的残留进程。

`TSF_LIVE_SYNC=0` 可持久关闭在线同步。网页开关会写回配置并调用 `tesla-live` 启停，而不是只修改当前页面状态。

## 4. 数据模型与目录

存储位置在网页「空间管理」选择：TF 卡为 `/mnt/tfcard`，内置卡为 `/mnt/mmc`。镜像直接放在盘根，归档与转码缓存也在盘根下：

```text
<TSF_VIDEO_ROOT>/
├── teslacam.img                  # 车机看到的虚拟 U 盘，exFAT 稀疏文件
├── archive/                      # Linux 侧长期归档
│   ├── SentryClips/
│   ├── SavedClips/
│   ├── RecentClips/
│   ├── DriveClips/
│   ├── boombox-queue/            # 待写入车机的音频
│   ├── boombox-done/             # 已成功写入的音频
│   └── .pruned                   # 删除墓碑，阻止旧事件重新同步
├── transcode_cache/              # 点播/预转码缓存（可能与归档不同盘）
│   └── app/
│       ├── thumbs/               # 列表与推送共用缩略图
│       ├── tel-cache/            # SEI 遥测解析缓存
│       └── stitch-tmp/           # 合成与导出临时文件
├── logs/
│   ├── tesla-live.log            # 在线同步日志
│   ├── tesla-gadget.log          # USB导出与自愈日志
│   └── tesla-sync.log            # Boombox音频写入日志
└── live-state.json               # 扫描状态和待确认文件
```

TF 卡未挂载时不会向 `/mnt/tfcard` 写入；旧版 `/mnt/sdcard` 与 `<盘>/tesla-sentry` 布局会在启动时自动迁移到上述结构。

程序目录默认为 `/opt/tesla-sentry`，保存主程序、脚本、`auth.conf`、`settings.json`、`storage.json`、OTA 状态与备份。`TSF_CACHE` 已废弃；缩略图等缓存当前归入 `transcode_cache/app/`。

默认镜像和归档位于同一数据盘；启用双存储分工后二者可分别落在机身与外置卡。容量统计同时考虑文件逻辑大小和 `st_blocks` 真实分配块，并通过设备号/inode 去重，避免稀疏镜像和硬链接造成夸大。

## 5. 虚拟 U 盘：USB Gadget 与 LUN

Linux USB Gadget 允许 F50 作为 USB 外设。`tesla-gadget.sh` 在 configfs 的现有 Gadget 中追加：

```text
/sys/kernel/config/usb_gadget/<gadget>/
├── functions/mass_storage.0/
│   └── lun.0/file -> teslacam.img 的内容指向
├── configs/<c.1>/massstorage -> mass_storage.0 的链接
└── UDC                          # 写入控制器名称后绑定到 USB 主机
```

`lun.0/file` 指向普通镜像文件，车机便把它识别为块设备。`on` 会检查已有导出、配置 LUN、绑定 UDC 并验证状态；失败时移除新链接并回滚。`off` 用于移除 mass storage，`restore` 只恢复 UDC 绑定，`status` 输出镜像、控制器和配置状态。

修改导出通常包含短暂的解绑/重绑。虽然脚本不删除 NCM/ACM 等功能配置，USB 主机仍可能感知一次重新枚举，因此不要在不了解影响时手动操作。

主机执行「弹出」可能触发 SCSI eject，使内核清空 `lun.0/file`。`usb-selfheal.sh` 检测空 LUN 后重新导出；网页管理或其他维护任务持锁时，它会跳过本轮。

## 6. 在线只读同步

### 6.1 为什么不直接挂载

exFAT 不是供车机和 Linux 同时读写的集群文件系统。镜像通过 `mass_storage` 导出时，再由 Linux 读写挂载会导致目录缓存和 FAT 状态不一致。常规视频同步因此不使用 mount，而是直接只读打开 backing file。

SentryPod 的「免拷贝直读」也**不是**挂载镜像，更不是把文件复制到临时目录：它用纯 Python 解析 exFAT（`exfat_volume.py`），在内存里建立 TeslaCam 目录到簇链的索引（`image_media.py`），再用 `os.pread` 按 extent 读取镜像内文件。原画播放与 HTTP Range 直接走这条路径；FFmpeg 需要文件参数时，连续文件用 `subfile,,start,end,,:` 协议指向镜像，碎片文件通过本机回环、带随机令牌的代理按 Range 读取，二者都不产生第二份录像。本仓库移植了同样的用户态解析与 `ImageStream`，但本轮只接入原画直读；低清转码仍走归档，避免同时改动转码/播放链路。

### 6.2 exFAT 解析

`tesla-live-sync.py` 使用 `os.pread` 按规范解析：

1. 校验 exFAT 引导扇区和关键字段。
2. 识别整盘、MBR 或 GPT 布局，计算真正的卷起始偏移。
3. 读取 FAT、簇位图和目录项，沿簇链定位 `TeslaCam/<分类>/<事件>/<文件>`。
4. 对损坏、正在格式化或暂时不可读的镜像等待后续轮次，不让常驻服务直接退出。
5. 镜像 inode、大小或引导签名变化时关闭旧句柄并重新打开。

解析过程不写镜像，也不改变车机看到的目录。

### 6.3 完整片段与增量复制

哨兵和手动保存片段通常要结合 `DataLength > 0` 以及连续两轮 `(DataLength, ValidDataLength, mtime)` 一致，才认为写入完成，减少复制缺少 `moov` 的半截 MP4。所有分类在复制前还会检查源文件 `moov` 已写齐；RecentClips 另检查有效数据长度，并采用更高频的分钟片段调度。

同步器比较目标路径和文件大小，已存在且一致的文件跳过；复制成功后，可附带同步 `event.json`。`.pruned` 中的「分类/事件」直接跳过，防止网页已经清理的旧事件被再次复制。

同名片段在多个分类出现时用硬链接复用同一份数据块，删除任一分类只减少链接数。建立硬链接前会验证候选片段本身可播放（有 `moov`）；已存在、大小一致但属于多链接却又播放不了的片段会被摘链重新复制。`tesla-live-sync.py --check-links` 可只读体检归档：0 字节、缺 `moov`、同名片段是否复用硬链接，异常时返回非 0。

### 6.4 调度与互斥

- RecentClips 默认每 5 秒检查，片尾临近时缩短间隔；SentryClips、SavedClips 默认每 15 秒。
- 外置卡测速标志存在时暂停同步写入。
- 数据卡空闲低于保护线时跳过新增复制。
- 网页管理、容量调整、音频写入和 USB 自愈共用 `/tmp/tsf-usb.lock`。只读同步持共享锁，其他写操作持排他锁。
- 同步失败采用递增重试；日志限制大小，避免异常时持续写满数据卡。

查看器在执行某些存储操作前，也会协作式停止当前归档同步并等待退出，避免页面操作与后台复制同时修改存储状态。

## 7. 录像索引与播放器

`sentry-viewer.py` 扫描归档目录，将事件元数据、文件大小、摄像头和片段时间整理为页面数据。归档里没有、但镜像里已经完整的片段由 `IMAGE_INDEX` 以只读方式补入列表，并带 `source=image`；同一事件归档优先、镜像补缺，`/media/...` 先查归档，未命中再直接按簇链发送，因此列表、实时预览、最近 1 小时、哨兵和手动保存都不依赖复制完成。一个事件目录常包含多分钟、多摄像头片段，播放器先按片段时间分组，再提供事件时间轴和片段切换。

前端支持：

- SentryClips、SavedClips、RecentClips、DriveClips 分类浏览与筛选。
- 实时滚动时间轴把与 RecentClips 窗口重叠的 SentryClips 按片段文件名时间并入，同一分钟去重并补齐缺失摄像头，停车区间不再空白；只收大小正常且能读出时长的片段。
- 单路和全览切换，按实际 4/6 路布局排列摄像头。
- 共享进度、缓冲状态、倍速、亮度、截屏、锁定/删除、下载与导出。
- 多路视频独立解码，通过定时测量和阈值纠偏维持时间一致。
- 预加载下一片段，复用已准备的 video；全览未齐时可等待后统一起播。
- 桌面端点击点缩放、右键拖动平移、缩略图定位；移动端进度拖动、长按倍速和全屏手势。

单路全屏在 Android 上沿用系统播放器。iOS 不调用任何系统全屏 API，也不启用视频原生 `controls`，而使用铺满视口的 `fs-mobile` 容器、自定义 `fs-ui` 控件和 CSS 横屏兜底；视频仍由 iOS 原生渲染，由 `fsPinch` 处理 1–8× 双指缩放和放大后单指平移，避免系统退出手势及原生控件吞掉触摸事件。

## 8. 转码与缓存流水线

### 8.1 清晰度与缓存

原画直接使用源文件；720p/480p/360p 分别按预设分辨率和码率生成。缓存键包含源路径、大小、mtime、清晰度和编码参数版本，源文件或编码参数变化后旧缓存自然失效。

转码缓存位于数据卡的 `archive/transcode_cache/`，而不是 `/tmp`。这可避免大文件占用 tmpfs 内存，也便于随归档清理。

### 8.2 起播与分片

低清晰度预览按 1 秒分片生成。补缓存顺序为「当前片段播放点之后 → 下一片段开头 → 下一片段其余」，算力优先花在播放点及之后，不回头编播放点之前的分片；起播、正常预读、下一片段和后台补缓存使用不同批量策略，目标是在首片可用后尽快开始播放，而不是等待整段转码完成。播放器支持 Range/分片请求、预读、下一段缓存和转码进度展示。

跳转到尚未转码的位置时，系统会提高目标请求优先级并停止不再需要的旧任务；客户端断连后，服务端通过 socket 状态检测停止无效写入，防止转码槽被永久占用。

### 8.3 资源与温度控制

- `Q_SEM` 将重型转码限制为少量并行：默认 2 个分片槽（可见画面与预读各占一个，互不阻塞），可由 `TSF_PART_SLOTS` 调整为 1（完全串行）到 4。
- 播放分片默认 6 线程、整段/导出默认 4 线程；实际线程数由「设置 → 视频编解码」的功耗档位覆盖（性能最强 8/6、均衡 6/4、温度最低 2/2、纯软解 4/3），`TSF_PART_THREADS` / `TSF_TR_THREADS` 仍可作为底层默认值。
- 温度优先级高于功耗档位：正常温度才使用该档位线程数；温度偏高或温控降档时按 3/2/1 核收缩，档位不会绕过温控。
- 在线预览的 1 秒分片默认落到 `/tmp` tmpfs（≥128 MB 时自动启用），预算默认 96 MB、最多占 tmpfs 25%，按最近使用淘汰；只有整段/导出缓存留在归档磁盘。这样拖动、跨分钟跳转和 4/6 路回看产生的小文件不会反复擦写 TF 卡。
- 缩略图有独立并发限制；媒体流默认限制 16 个并发，HTTP 服务最多 48 个工作线程。
- 温度采样会过滤 modem、PA、WiFi 等外设热区，避免把它们误当 SoC 温度。
- 温度升高时逐步降低转码核心；达到 80°C 后暂停或使用最低负载，低于 74°C 稳定后恢复，再按温度逐级回到正常档。
- 后台预热会检测用户播放/转码活动并主动让位；手动「立即转码」和暂停状态有独立任务控制。

### 8.4 四档功耗与 H.264/H.265 自动回退

| 档位 | 分片线程池 / 整段 | preset | 最高清晰度 | 说明 |
|---|---|---|---|---|
| 性能最强 | 8 / 6 | ultrafast | 720p | 拖动最跟手、机身最热；允许 libx265 软编 H.265 |
| 均衡推荐（默认） | 6 / 4 | superfast | 720p | 秒开与温度折中；H.265 请求自动回退 H.264 |
| 温度最低 | 2 / 2 | veryfast | 480p | 720p 请求自动降到 480p，适合夏季长时间停车回看 |
| 纯软解 | 4 / 3 | superfast | 720p | 强制 libx264，不启用任何硬件尝试，兼容性优先 |

分片线程池是两个转码槽共享的上限，单个分片实际线程数为「线程池 ÷ 并行槽数」（例如性能档 8÷2=4、均衡档 6÷2=3）。这样两路同时起播时不会把 8 核全部占满导致互相拖慢。

检测到 T760 VPU 时，H.265 优先由硬件输出 `hvc1`；没有硬编时才按「FFmpeg 含 libx265 + 当前档位允许软编（性能最强）」的条件软编，其余情况由 `video_effective_codec()` 回退 `libx264`，设置页会显示回退原因。缓存键包含档位和实际编码，切换后旧分片不会以错误分辨率/编码被复用。

### 8.5 T760 VPU 硬编（vpu-runtime）

实测设备内核为 `5.4.254-gb50db5b6224c`，SentryPod 自带的 SPRD VPU 模块 vermagic 与之一致，且设备树已有 `32000000.video-codec`、`32100000.enc-core1`、`32200000.video-codec` 节点，因此不需要重编内核。本仓库随安装包携带 `vpu-runtime/`（`vpu.ko`、`sprd-ion.ko`、`sprd-vpu-pw-domain.ko`、OMX/ion 库与 `vpu_transcode`）和 `scripts/vpu-load.sh`：

1. `vpu-load.sh` 按依赖顺序加载 `unisoc-iommu` → `apsys-dvfs` → `sprd-ion` → `sprd-vpu-pw-domain` → `vpu`，并同步 `/dev/sprd_vsp`、`/dev/vpu_enc0/1`、`/dev/ion` 的 major:minor 与权限到宿主和 Android chroot。
2. 编码进程通过 `chroot /opt/mu300/android` 调用 `/opt/vpu-runtime/vpu_transcode`，用 fd 3/4 传入源文件和输出目录，跨 chroot 读取宿主录像。
3. `vpu_codec.py` 负责探测、按需自动加载、构造命令；`sentry-viewer.py` 在预览分片和整段变体两条路径上优先尝试 VPU，失败（运行时缺失、内核不匹配、加载失败、编码失败）时返回 `False`，由原有 CPU/ffmpeg 路径接手。
4. 预览分片由 VPU 输出 MP4 后再用 ffmpeg `-c copy` 转 MPEG-TS，并用 `-output_ts_offset` 保持全片 PTS；整段变体则从原片取 AAC、从 VPU 输出取视频重新封装，H.265 加 `hvc1` 标签。
5. 「纯软解」档强制走 CPU，便于排查兼容性；其余档位在 VPU 可用时优先硬编。硬件路径不参与 CPU 线程亲和性与温控降档逻辑，但预览/VIP 请求的抢占规则保持一致。

VPU 模块与 `vpu_transcode` 只在本机实测过的内核/运行时组合上启用；其他内核或缺失 runtime 时保持 CPU 软编，不影响已有功能。

## 9. SEI 行车遥测

Tesla 行驶录像可在 H.264 NAL type 6（SEI）中逐帧嵌入 `SeiMetadata` protobuf。实现不依赖云端账户：

1. 遍历 MP4 box，定位 `moov/trak/mdia/minf/stbl`。
2. 从 `stsz`、`stco`、`stsc` 还原样本位置，从 `avcC` 得到 NAL 长度前缀宽度。
3. 拆分样本 NAL，筛选 type 6，并移除防竞争字节。
4. 定位 SEI magic 后，以标准库手写 varint、fixed32、fixed64 解码 protobuf 字段。
5. 默认按帧间隔抽样，将帧序号换算为播放时间；按源路径、大小和 mtime 缓存解析结果。

主要字段包括版本、挡位、帧序号、车速、油门、方向盘、左右转向灯、刹车、辅助驾驶、经纬度、航向和三轴加速度。刹车源数据为布尔状态，不表示踏板开度。

停车哨兵片段常不含完整 SEI，页面只展示实际可用字段；这不等于解析器故障。

## 10. 存储分配与生命周期

网页存储设置同时约束虚拟 U 盘、归档、驾驶记录、转码缓存和空闲保护。校验规则包括：

- 单卡模式：U 盘容量为 1–128 G；归档/驾驶记录的 0 表示不按总量限制。
- 双存储分工（`card` / `internal` / `hybrid`）：车机 U 盘、归档与缓存可分别落在机身或外置卡；每个物理池单独计算预算，机身池额外扣留 8 GiB 系统空间，禁止把 eMMC 写满。
- 设置页用两个滑块直观分配「车机 U 盘 / 归档区」，可一键把剩余空间全部给归档区，并实时显示已锁定占用与直读片段数。
- 驾驶记录配额不能超过非零的归档总配额。
- 调整/格式化 U 盘不再先删旧镜像：新镜像在 `.resize-new` 创建并校验，旧镜像硬链接为 `.resize-backup`，成功后原子替换并清理；断电后启动时 `recover_interrupted_resize()` 优先恢复有效备份（保留旧录像），否则清理残片，两者都无效才提示人工处理。
- 最低空闲线不能高于清理目标。
- 新建预算需计入镜像、归档、缓存和安全预留；调整镜像时结合归档实际占用评估。

清理层包含：

- 按分类天数、容量、事件数和 RecentClips 滚动窗口保留录像。
- 被锁定或正在写入的单元延后处理。
- 删除事件写入 `.pruned`，防止同步回灌。
- 不同分类的相同片段转换为硬链接，只有最后一个 inode 持有者删除后才释放空间。
- 删除源片段时清理关联转码缓存，另行扫描孤儿缓存和过期临时文件。
- 空闲低于保护线时暂停新增同步，并从最旧且不受保护的内容开始清理。

容量调整、格式化和外置卡操作会先停止相关同步，解除导出/挂载，完成后再恢复。镜像重建存在 `.resize-state`、`.resize-new`、`.resize-backup` 等状态文件，其他入口据此避让或恢复。

## 11. 导出、分享与通知

### 导出

单路下载可直接使用源文件或清晰度缓存。多画面合成默认尽量在浏览器本机使用 Canvas/MediaRecorder 完成，减少 F50 同时解码多路原片的压力。

带水印导出和苹果设备需要标准 H.264 MP4 时使用设备端受控流水线：先逐路处理，再合成并烧录时间、位置和行车数据。旧的通用设备端多路合成入口默认关闭，`TSF_STITCH=1` 仅是实验开关，不应作为常规部署方式。

中文字体优先使用已配置的 TTF/OTF，也可从 Google Fonts 获取 Noto Sans SC。缺少可用中文字体时应明确报错，不静默生成缺字水印。

### 通知

- 飞书：自建应用私聊或群机器人；可包含卡片、封面和视频，媒体上传受平台大小限制。
- 微信：爱语飞飞或 Server酱，只发文字提醒。
- Bark：新哨兵事件触发，可带时间、位置、原因、截图和跳转链接；支持分组、铃声和通知级别。

推送以已发现的新事件为输入，进行去重、等待片段稳定、延迟和失败重试。链接和截图能否从手机打开，还取决于「查看链接前缀」及实际网络可达性。

## 12. 认证、HTTP 边界与 OTA

认证配置位于 `/opt/tesla-sentry/auth.conf`：

- 配置密码后，页面、视频、缩略图、下载和 API 都需通过认证。
- 登录使用 HMAC 签名 Cookie，默认有效 30 天，同时兼容 HTTP Basic。
- 修改密码会更换签名密钥，让其他设备上的旧 Cookie 失效。
- 同一 IP 10 分钟内失败 8 次后限制 5 分钟。
- `auth.conf` 不存在表示主动关闭认证；文件存在但缺少有效凭据时拒绝启动，避免意外裸奔。
- 默认 HTTP 不加密，公网访问应通过 VPN 或 HTTPS 反向代理。

文件和 U 盘 API 使用 `realpath` 约束根目录，上传文件名和大小也有限制。HTTP 服务还设置读写超时、媒体并发、工作线程上限和较大的 accept 队列。所有 POST/DELETE 写操作统一做同源校验（`Sec-Fetch-Site` 与 `Origin`/`Host`），写请求不复用连接，避免请求体残留污染 keep-alive 管道。

HTTP 层按 1.1 协议工作：GET/HEAD 响应复用 TCP 连接，文本/JSON 动态压缩使用 6 级（首页模板预压仍用 9 级），缩略图按内容哈希长期强缓存；事件列表有 2 秒短缓存，合并多端同时刷新造成的重复目录扫描。

OTA 以 `version.json` 为清单，默认目标为作者仓库的 `dev` 分支。更新过程包括多源竞速、下载大小限制、Python 模块自检、主程序与配套模块发布、原子替换、服务重启和探活；失败时利用升级前备份回滚。FFmpeg 包有独立架构、路径、大小和 SHA-256 校验，与主程序更新解耦。

FFmpeg 只保留一份随包静态构建：离线包解压在 `/opt/tesla-sentry/runtime/bin`，apk 解包到 `/usr/bin`，不再同时拉取系统 `ffmpeg` 包。所有调用点（安装器、网页、VPU 转码与转码基准脚本）统一按 `TSF_FFMPEG` → 随包静态版 → `/usr/bin` → `/usr/local/bin` → `PATH` 查找，系统/固件版本只作回退。

命令行还提供 `sudo ./install.sh update`：默认拉取更新分支 `dev`（`--branch` 可指定，网页保存的更新分支次之）；当前目录是 git 仓库时执行 fetch + 快进合并，只传输增量，否则下载仓库压缩包到临时目录再安装。两条路径最终都调用 `scripts/install.py` 原地升级，保留镜像、录像、账号、设置与离线运行库。

## 13. 源码阅读索引

| 主题 | 入口 |
|---|---|
| 配置与内嵌模块 | `sentry-viewer.py` 顶部 `_EMBED_MODULES`、`_load_conf`、`CONF_DOCS` |
| OTA | `sentry-viewer.py` 的 `APP_VERSION`、`_ota_sources()`、更新与自检函数 |
| 存储预算 | `storage_allocation.py` |
| 镜像调整 | `storage_resize.py` |
| 免拷贝直读 | `exfat_volume.py`、`image_media.py`、`sentry-viewer.py` 的 `IMAGE_INDEX`、`resolve_media_source`、`serve_media_source` |
| USB 与镜像写操作 | `scripts/tesla-gadget.sh`、`scripts/tesla-img.sh` |
| 音频写入与自愈 | `scripts/tesla-sync.sh`、`scripts/usb-selfheal.sh` |
| exFAT 与同步循环 | `tesla-live-sync.py` 的 `ExFat`、`scan()`、`do_sync()`、`main()` |
| 转码与温控 | `sentry-viewer.py` 的 `Q_SEM`、`preview_part()`、`preview_cores()` |
| SEI | `sentry-viewer.py` 的 `_mp4_video_samples()`、`_tesla_sei()`、`parse_telemetry()` |
| 导出与推送 | `sentry-viewer.py` 的导出 worker、`_feishu_*`、微信和 Bark 相关函数 |
| 认证与 HTTP | `sentry-viewer.py` 的 `AUTH_*`、`Handler`、`BoundedServer` |
