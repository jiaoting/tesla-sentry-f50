# 特斯拉云哨兵 · 中兴 F50 专版

**把中兴 F50 变成特斯拉车机的虚拟 U 盘、录像归档器和多路回放服务器。**

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](https://www.python.org/)
[![Platform: ZTE F50](https://img.shields.io/badge/Platform-ZTE%20F50-blue.svg)](#支持设备与兼容性)

车机把哨兵、手动保存和行车录像写入 F50 暴露的 exFAT 虚拟 U 盘；F50 在不挂载镜像、不中断录制的情况下，只读解析并归档新片段。手机或电脑连接 F50 后，即可在浏览器中筛选事件、同步回放 4/6 路画面、读取 SEI 行车数据、导出视频并接收事件推送。

本项目**只面向中兴 F50 / F50 存储版**，不是通用 NAS 或桌面视频播放器。

- [架构与实现原理](docs/ARCHITECTURE.md)
- [故障排查](docs/TROUBLESHOOTING.md)
- [版本更新记录](docs/RELEASE-NOTES.md)

---

## 界面预览

> 截图使用演示事件数据；实际路数、遥测字段和按钮状态以录像内容与设备能力为准。

### 网页端事件列表

![网页端事件列表](docs/screenshot-web.png)

### 六路同步回放

![六路同步回放](docs/screenshot-player.png)

### 移动端播放器

<p align="center"><img src="docs/screenshot-mobile.png" width="330" alt="移动端播放器"></p>

---

## 功能列表

| 功能 | 当前实现 |
|---|---|
| 虚拟 TeslaCam U 盘 | 稀疏 exFAT 镜像通过 USB Gadget `mass_storage` 导出给车机，网页可创建、调整、格式化和恢复导出 |
| 在线只读同步 | 直接解析 exFAT 引导扇区、分区偏移、FAT 和目录项，不挂载镜像；识别完整片段后复制到归档区 |
| 多路同步回放 | 单路、4 路 2×2、6 路 3×2和全览切换；共享时间轴、片段切换和播放进度；外网全览时每路自动用 360p 转码，降低设备负载 |
| 驾驶与实时滚动 | 分别浏览 SentryClips、SavedClips、RecentClips、DriveClips；支持按日期、原因筛选和深链定位 |
| 行车遥测 | 从 MP4/H.264 SEI 中解析挡位、车速、油门、刹车、方向盘、转向灯、辅助驾驶、坐标和三轴加速度 |
| 多档清晰度 | 原画、720p、480p、360p；按需转码、缓存复用、实时显示转码/缓冲进度 |
| 预览护卡 | 在线预览的 1 秒临时分片优先写入 `/tmp` 内存盘（自动探测 tmpfs 与容量预算），减少 TF 卡小文件擦写；未插卡时网页仍可打开，慢插卡由定时任务自动补挂并恢复导出 |
| 断电自愈 | 容量调整先建新镜像、保留旧镜像硬链接，再原子替换；异常断电后开机自动恢复旧镜像或清理残片，不会留下半成品 U 盘 |
| 四档功耗与编码 | 设置 →「视频编解码」提供性能最强 / 均衡推荐 / 温度最低 / 纯软解四档与 H.264/H.265 切换；默认均衡，检测到 T760 VPU 时自动硬编，无硬编时 H.265 自动回退 H.264，温度最低档自动把 720p 降到 480p |
| 后台预转码 | 默认关闭（各 0），按需转码一般 3 秒内起播；转码已优化，无需提前预转，可降低设备温度。需要时可手动设置预转事件数，范围为触发点前后各 1 分钟；有人播放时让出转码资源 |
| 播放器手势 | 进度拖动、快进快退、倍速、亮度、截屏；桌面缩放定位，移动端全屏捏合缩放与放大后平移 |
| 导出与分享 | 原片下载、ZIP、多画面合成、行车信息水印、系统分享；苹果设备使用设备端标准 H.264 MP4 导出 |
| 文件管理 | 归档与车机 U 盘浏览、上传、下载、复制、移动、重命名和删除；关键操作有路径约束 |
| 存储分配 | 双滑块直观分配车机 U 盘与归档区，支持「归档占满剩余」、已锁定占用展示与 256G 机身/外置卡分工；真实统计稀疏文件及硬链接占用 |
| 免拷贝直读 | 归档未完成时直接按簇链读取车机虚拟 U 盘，实时预览、最近 1 小时、哨兵与手动保存都不再双份复制；支持 Range/HEAD |
| 录像保护 | 全分类一键锁定（含最近 1 小时），直读片段锁定后自动存入归档区防循环覆盖；支持删除墓碑、防回灌和重复片段硬链接去重 |
| 事件推送 | 飞书私聊/群机器人、微信文字提醒（爱语飞飞/Server酱）、Bark；支持测试、延迟和失败重试 |
| 在线升级 | 按 `version.json` 检查和更新，多下载源竞速、文件自检、原子替换、重启探活与回滚 |
| 登录保护 | 首次设置密码，HMAC 登录 Cookie、HTTP Basic 兼容、失败限速；页面、媒体和 API 统一鉴权 |
| 界面个性化 | 深浅主题、默认/像素风格、品牌名称与图标、多语言、外网默认画质和地址格式 |

---

## 支持设备与兼容性

### 服务端

仅支持以下部署形态：

| 项目 | 要求 / 已验证环境 |
|---|---|
| 设备 | 中兴 F50 / F50 存储版 |
| 已验证硬件 | F50 存储版，紫光展锐 T760，aarch64，8 核，约 1.4 GB RAM |
| 已验证系统 | OpenWrt 25.12.5，procd，内核 7.2.9 |
| USB | 内核 USB Device/Gadget、configfs、`mass_storage`，已验证控制器 `25100000.dwc3` |
| 文件系统 | 数据卡使用 ext4；车机镜像使用 exFAT；需要 loop/losetup、mount 等工具 |
| Python | 3.11+；也可使用仓库为 aarch64 F50 准备的离线 runtime |
| 权限与服务 | root、procd、cron |
| FFmpeg | `ffmpeg` / `ffprobe` 用于缩略图、转码、合成和水印；安装器可补齐并校验 |
| 数据盘 | 建议 TF 卡，默认挂载 `/mnt/sdcard`，数据根目录 `/mnt/sdcard/tesla-sentry` |

不支持把 Windows、macOS、x86 NAS、普通手机或其他随身 WiFi 作为服务端。它们可以作为浏览器客户端。

### 车机与录像

- 已使用 2022 Model Y 4 路录像开发验证，代码同时适配 6 路录像。
- 不同车型和固件的编码、目录结构可能变化；首次部署应先用少量事件验证录制、同步和回放。
- H.264 可由主流现代浏览器直接播放；HEVC/H.265 是否可播放取决于浏览器和操作系统解码能力。
- SEI 遥测以录像实际包含的数据为准。停车哨兵片段常没有完整行车遥测，此时只显示可用字段。

### 浏览器与移动端

- 推荐当前版本的 Chrome、Edge、Safari；桌面和移动端均可访问。
- 多路播放、下载和转码会同时占用设备 CPU、内存与网络，实际流畅度取决于画质、路数和网络。
- Android 单路全屏沿用系统播放器；iOS 使用页面内全屏容器和自定义播放控件，不调用系统全屏 API，避免原生手势与画面平移冲突。双指捏合支持 1–8×，放大后可单指平移。
- 浏览器本机多画面合成依赖 Canvas/MediaRecorder；不支持时仍可下载原片或使用设备端导出路径。

安装前可执行只读预检：

```sh
sudo ./install.sh check
```

---

## 安装部署

以下命令均在 **F50 的 SSH 终端**中执行；源码安装部分假设仓库目录为当前目录。安装、服务和存储操作需要 root；已经以 root 登录时可省略示例中的 `sudo`。

### 1. 获取代码并预检

```sh
git clone https://github.com/jiaoting/tesla-sentry-f50.git
cd tesla-sentry-f50
sudo ./install.sh check
```

`check` 只检查硬件、Python、USB Gadget、exFAT、存储和 FFmpeg 能力，不修改系统。

### 2. Release 安装（OpenWrt 25.12+）

每个版本的 GitHub Release 提供两个独立资产：

- `tesla-sentry-f50-<version>.apk`：已签名的 apk，依赖由固件软件源解析（需要网络或已提前装好依赖）。
- `tesla-sentry-f50-offline-<version>.zip`：只含离线安装器 `tesla-sentry-f50-offline-<version>.run`，自带 aarch64 Python、FFmpeg/ffprobe、磁盘工具、字体和证书；安装过程不访问网络、不执行 `git fetch`，也不调用 `apk`/`opkg`。

首次安装 apk 需要建立信任。如果要从网页直接上传，先导入公钥：

```sh
mkdir -p /etc/apk/keys
wget -O /etc/apk/keys/tesla-sentry-f50.pem \
  https://raw.githubusercontent.com/jiaoting/tesla-sentry-f50/dev/openwrt/apk-key.pem
```

或允许未信任包完成首次安装（包内会自动写入公钥）：

```sh
sudo apk add --allow-untrusted ./tesla-sentry-f50-<version>.apk
```

安装过一次后，本机已信任项目 APK 公钥；后续版本可直接安装或通过网页上传，不需要 `--allow-untrusted`：

```sh
sudo apk add ./tesla-sentry-f50-<new-version>.apk
```

APK 使用项目签名密钥，公钥在包内 `/etc/apk/keys/tesla-sentry-f50.pem`；私钥只保存在发布环境（GitHub Actions Secret `APK_SIGN_KEY`），不会进入仓库。

离线安装（设备连不上网络时）：

```sh
unzip tesla-sentry-f50-offline-<version>.zip
sudo sh tesla-sentry-f50-offline-<version>.run
```

三种方式都会先检查内核：不是 5.4 系列会直接中止并提示「硬件编码需要 5.4 内核」，不会留下半装文件。安装或升级完成后会自动启用 BBR（`tcp_bbr` + `bbr` 拥塞控制 + `fq`），并写入重启后仍生效的配置；内核缺少 bbr 模块时只提示，不影响安装。

两种方式最终都会调用仓库原有的 `install.sh`/`scripts/install.py`，完成程序落盘、`/etc/tesla-sentry.conf` 配置、procd 服务注册并启动服务。安装逻辑与源码安装一致，不会自动格式化或挂载未准备的数据卡；需要 `--init-card` 时请使用下面的源码安装方式。

apk 的运行时文件位于 `/usr/share/tesla-sentry`，安装器仍把程序放到 `/opt/tesla-sentry`。离线包会把约 200 MB 运行库复制到 `/opt/tesla-sentry/runtime`，请先确认 `/opt` 空间充足。

### 3. 源码安装

```sh
# 预检 + 安装 + 启动服务；不带子命令时等同于 install
sudo ./install.sh

# 显式指定端口和数据盘挂载点
sudo ./install.sh install --port 8080 --data-mount /mnt/sdcard

# 只安装，不启动
sudo ./install.sh apply --port 8080 --data-mount /mnt/sdcard

# apply 安装完成后立即启动
sudo ./install.sh apply --start

# 明确允许初始化未准备的数据卡；格式化会清空该卡
sudo ./install.sh install --init-card --data-mount /mnt/sdcard

# 安装或修复 FFmpeg，并写回配置
sudo ./install.sh install --install-deps

# 显式指定工具路径
sudo ./install.sh apply --install-deps \
  --ffmpeg /usr/bin/ffmpeg --ffprobe /usr/bin/ffprobe

# 从 GitHub 拉取最新仓库并原地升级（默认主分支 F50，保留数据）
sudo ./install.sh update

# 指定分支更新
sudo ./install.sh update --branch dev

# 升级后网页无法启动时，恢复最近一次升级前备份
sudo ./install.sh rollback

# 查看安装器全部参数
python3 scripts/install.py --help
```

**数据卡安全规则：**不带 `--init-card` 时，安装器不会主动格式化或挂载未准备的数据卡；未挂载时只安装程序和配置，之后可通过开机服务或网页「外置卡管理」继续处理。`--init-card` 可能清空整张数据卡，执行前必须确认设备与备份。

安装器主要落点：

- 程序：`/opt/tesla-sentry/`
- 主配置：`/etc/tesla-sentry.conf`
- 登录凭据：`/opt/tesla-sentry/auth.conf`
- 网页服务：`/etc/init.d/tesla-viewer`
- 同步服务：`/etc/init.d/tesla-live`
- 开机存储与应用协调：`/etc/init.d/tsf-mount`

### 4. 安装参数总表

| 参数 | 作用 |
|---|---|
| `check` / `--check` | 只读预检 |
| `apply` / `--apply` | 安装或更新文件，不默认启动 |
| `install` | 安装并启动；也是 `install.sh` 默认动作 |
| `update` | 拉取最新仓库并原地升级：默认主分支 `F50`，本地是 git 仓库时用 fetch + 快进合并，否则下载压缩包；保留镜像、录像、账号与设置 |
| `update --branch NAME` | 指定更新分支，例如 `update --branch dev`；未指定时依次使用 `TSF_OTA_BRANCH`、网页「更新」保存的分支，最后回落到主分支 `F50` |
| `rollback` / `--rollback` | 回滚程序与配置备份 |
| `--start` | 与 `apply` 搭配，安装后启动 |
| `--init-card` | 显式允许格式化并挂载未初始化的数据卡 |
| `--data-mount PATH` | 数据卡挂载点，默认 `/mnt/sdcard` |
| `--port N` | 网页端口，默认 `8080` |
| `--install-deps` | 安装/修复 FFmpeg 依赖并写回配置 |
| `--ffmpeg PATH` | 指定 ffmpeg，可单独使用或配合 `--install-deps` |
| `--ffprobe PATH` | 指定 ffprobe |
| `--size-gb N` | 旧命令兼容参数；新安装不据此预建镜像，请在网页设置 U 盘容量 |
| `--archive-gb N` | 旧命令兼容参数；归档容量请在网页设置 |
| `--drive-gb N` | 旧命令兼容参数；驾驶记录容量请在网页设置 |

> `update` 会切换到目标分支并在工作区执行快进合并；仓库有未提交改动或已经分叉时会报错停止，不会覆盖本地代码。git 拉取失败/超时（非交互，最多 90 秒）会自动回退为下载仓库压缩包。旧版 `install.sh` 不认识 `update`，可先用 `grep -n UPDATE_MAIN_BRANCH install.sh` 确认。

### 5. 首次使用

1. 浏览器打开 `http://<F50-IP>:8080`，账号默认为 `admin`；首次安装为空密码并进入设置流程，请立即设置新密码。
2. 进入「设置 → 存储分配」，设置虚拟 U 盘容量、归档/驾驶记录配额、缓存和空闲保护，然后创建或调整镜像。
3. 将 F50 接入车机 USB 数据口，确认车机识别 TeslaCam。若车机要求格式化，确认已备份后允许其完成；同步器会自动识别整盘、MBR 或 GPT 分区偏移。
4. 等待新片段同步后，在网页查看事件。实时同步的状态与错误会显示在页面和同步日志中。

### 6. 升级、服务与维护命令

```sh
# 源码升级：进入实际克隆目录后执行
# git 仓库会 fetch + 快进合并（只拉增量）；不是仓库时自动下载压缩包
sudo ./install.sh update

# 指定分支（不指定时优先用网页「更新」保存的分支，否则主分支 F50）
sudo ./install.sh update --branch dev

# 传统方式：先手动 git pull 再重新安装
git pull
sudo ./install.sh install

# 服务状态与启停
/etc/init.d/tsf-mount status
/etc/init.d/tesla-viewer status
/etc/init.d/tesla-viewer restart
/etc/init.d/tesla-live status
/etc/init.d/tesla-live restart
/etc/init.d/tesla-gadget status
/etc/init.d/tesla-gadget restart

# 同步诊断；路径以实际 TSF_DIR 为准
python3 /opt/tesla-sentry/tesla-live-sync.py --dump
python3 /opt/tesla-sentry/tesla-live-sync.py --once
python3 /opt/tesla-sentry/tesla-live-sync.py --interval 15

# USB 虚拟 U 盘状态与操作
sh /opt/tesla-sentry/tesla-gadget.sh status
sh /opt/tesla-sentry/tesla-gadget.sh on
sh /opt/tesla-sentry/tesla-gadget.sh off
sh /opt/tesla-sentry/tesla-gadget.sh restore

# 安全地在镜像上执行写操作；结束会恢复导出
sh /opt/tesla-sentry/tesla-img.sh exec '<shell 命令>'
sh /opt/tesla-sentry/tesla-img.sh detach
sh /opt/tesla-sentry/tesla-img.sh attach

# 与 cron 共用的维护入口
sh /opt/tesla-sentry/tsf-maintenance.sh usb
sh /opt/tesla-sentry/tsf-maintenance.sh audio
```

`off`、`detach` 和 `exec` 会影响车机对 U 盘的访问。不要在正在录像且不了解影响时手动执行；`exec` 中的命令由调用者负责，执行前先备份。

### 7. 卸载

```sh
# 删除程序、配置和缓存，保留镜像与归档录像
sudo ./uninstall.sh

# 同时删除镜像与归档录像，不可恢复
sudo ./uninstall.sh --purge
```

---

## 针对 F50 的专门优化

### 存储与 USB

- **镜像与归档分离**：车机只写 exFAT 镜像，网页与清理任务只管理 ext4 归档区，避免双端挂载同一文件系统。
- **稀疏镜像**：名义容量不等于立即占用，按真实分配块统计磁盘消耗。
- **分区偏移自动识别**：兼容整盘 exFAT、MBR 和 GPT，适应车机重新格式化后的布局。
- **跨进程互斥**：网页挂载、容量调整、音频写入、USB 自愈和只读同步共用锁及状态检查，避免并发操作 loop/LUN。
- **弹出后自愈**：主机发送 SCSI eject 后，定时任务可重新绑定空 LUN。
- **卡异常仍可进网页**：查看器优先绑定端口并启动；数据卡未就绪时保留格式化、挂载、日志和更新入口。

### 同步与存储回收

- **完整片段判定**：结合 DataLength、ValidDataLength、mtime 和连续扫描状态，尽量避免复制仍在写入的 MP4。
- **差异化调度**：RecentClips 默认每 5 秒检查，临近片尾提高频率；哨兵和手动保存默认每 15 秒检查。
- **防回灌**：删除事件写入 `.pruned`，同步器跳过这些目录，避免旧片段反复复制。
- **硬链接去重**：不同分类的相同片段共享 inode，容量统计只计算一次。
- **孤儿缓存清理**：源片段删除后清理对应转码产物；缓存超过上限时淘汰最旧文件。
- **空闲保护**：默认低于 4096 MiB 暂停新增同步，清理目标默认为 10240 MiB；网页保存的保护线优先。

### 播放与转码

- **分片预览**：按 1 秒片段转码，批量摊薄 FFmpeg 启动开销；起播不等待整段完成；补缓存始终从当前播放点往后，先保当前段播放点之后的缓冲，再管下一段。
- **缓存键自失效**：源文件路径、大小、mtime、清晰度和编码参数版本共同决定缓存，源变化后不复用旧结果。
- **转码闸门**：点播、预热和导出共享转码槽位，默认允许 2 路分片并行（一路可见画面、一路预读），预读不会挡住正在播放的分片；可用 `TSF_PART_SLOTS` 调整。
- **用户播放优先**：后台预热检测到观看或点播请求时让位；拖动到未转码位置会提升对应任务优先级。
- **动态线程与温控**：播放分片默认 6 线程、整段默认 4 线程；温度升高时降到 3/2/1 线程，80°C 起暂停或极低负载运行，降温后分级恢复。
- **请求限流**：媒体流和缩略图分别限制并发；HTTP 服务限制工作线程，避免慢连接耗尽 1.4 GB 内存。
- **连接复用与短缓存**：HTTP/1.1 keep-alive 让首屏几十个缩略图和媒体分片复用同一条 TCP 连接；事件列表 2 秒内复用同一次扫描结果；动态响应压缩降到 6 级，弱机 CPU 更省。
- **前端断连检测**：客户端中断后停止继续写入，避免无效响应长期占用转码槽位。

### 播放器、导出与推送

- 多路视频共享时间轴并动态纠偏；片段切换复用预加载结果，减少黑屏和布局跳动。
- 桌面端提供以点击点为中心的分级缩放、右键拖动平移、缩略图定位；移动端支持全屏捏合缩放、平移和双击重置。
- 多画面本机合成减少 F50 同时解码多路原片的负载；带水印或苹果设备导出使用受控的设备端流水线。
- 飞书、微信和 Bark 配置按渠道隔离；事件去重、延迟、重试和 TLS 兼容处理避免重复通知。

---

## 配置和常用设置

### 配置优先级与文件

运行时路径优先级为：**显式环境变量 > `/etc/tesla-sentry.conf` > 代码默认值**。网页保存的播放、保留、存储和推送设置写入对应 JSON 文件后，通常优先于静态回退值。

| 文件 | 用途 |
|---|---|
| `/etc/tesla-sentry.conf` | 路径、端口、USB、FFmpeg 和高级运行参数 |
| `/opt/tesla-sentry/auth.conf` | 登录用户名、密码、Cookie 密钥与有效期 |
| `/opt/tesla-sentry/settings.json` | 网页播放、外观、地址、自动更新等设置 |
| `/opt/tesla-sentry/storage.json` | 网页存储分配 |
| `/opt/tesla-sentry/ota-target.json` | 当前 OTA 分支目标 |
| `<TSF_VIDEO_ROOT>/live-state.json` | 同步扫描与待确认状态 |
| `<TSF_ARCHIVE>/.pruned` | 已删除事件墓碑 |

### 常用配置项

| 配置项 | 默认值 / 说明 |
|---|---|
| `TSF_DIR` | 程序目录，默认 `/opt/tesla-sentry` |
| `TSF_VIDEO_ROOT` | 数据根目录，默认 `/mnt/sdcard/tesla-sentry` |
| `TSF_IMG` | 默认 `$TSF_VIDEO_ROOT/img/teslacam.img` |
| `TSF_ARCHIVE` | 默认 `$TSF_VIDEO_ROOT/archive` |
| `TSF_TRANSCODE_DIR` | 默认 `$TSF_ARCHIVE/transcode_cache` |
| `TSF_LOG_DIR` / `TSF_LIVE_LOG` | 安装器默认写入 `$TSF_VIDEO_ROOT/logs/` 下的 USB/音频/在线同步日志 |
| `TSF_PORT` | 网页端口，默认 `8080` |
| `TSF_CARD_UUID` / `TSF_CARD_DEVICE` | 数据卡 UUID / 设备路径，用于开机挂载 |
| `TSF_CARD_MNT` | 数据卡挂载点，默认 `/mnt/sdcard` |
| `TSF_LIVE_SYNC` | `0` 关闭在线同步，默认 `1` |
| `TSF_LIVE_INTERVAL` | 哨兵/手动保存扫描间隔，默认 `15` 秒 |
| `TSF_RECENT_ROLL_MIN` | RecentClips 滚动窗口，默认 `60` 分钟 |
| `TSF_RECENT_MAX_GB` | RecentClips 容量上限，默认 `12` G，0 为不限 |
| `TSF_ARCHIVE_TOTAL_GB` | 代码回退值 `30` G，安装器初始配置为 `34` G，0 为不限；网页设置可覆盖 |
| `TSF_DRIVE_MAX_GB` | 驾驶记录代码回退值 `12` G，0 为不限；网页设置可覆盖 |
| `TSF_CACHE_MAX_GB` | 转码缓存默认 `5` G，网页允许 1–64 G |
| `TSF_SENTRY_MAX_GB` / `TSF_SAVED_MAX_GB` | 哨兵/手动保存分类上限，默认 0，不限 |
| `TSF_FREE_MIN_MB` | 空闲保护线，默认 `4096` MiB |
| `TSF_FREE_TARGET_MB` | 清理目标空闲，默认 `10240` MiB |
| `TSF_PREWARM_SENTRY` / `TSF_PREWARM_SAVED` | 预转码最新事件数，默认各 `0`（关闭）；转码已优化，一般无需提前转码 |
| `TSF_FFMPEG` / `TSF_FFPROBE` | 工具路径；留空自动查找，安装器会校验可执行性 |
| `TSF_PART_THREADS` / `TSF_TR_THREADS` | 播放分片/整段转码线程上限，默认 `6` / `4` |
| `TSF_MEDIA_CONN` | 媒体流并发上限，默认 `16` |
| `TSF_IDLE` | 允许写入 Boombox 音频前的镜像空闲秒数，默认 `600` |
| `TSF_USB_LOCK` | USB 跨进程互斥锁，默认 `/tmp/tsf-usb.lock` |
| `TSF_OTA_BRANCH` | OTA 分支，默认 `F50` |
| `TSF_OTA_SOURCES` | 逗号分隔的自定义 OTA 根地址列表；设置后替代内置源 |

不建议为追求速度长期把线程数拉满。修改配置后重启对应服务：

```sh
/etc/init.d/tesla-viewer restart
/etc/init.d/tesla-live restart
# 修改 USB 或开机挂载相关配置时，必要时重启整机确认冷启动
```

### 网页常用设置

- **存储分配**：虚拟 U 盘容量、归档与驾驶记录配额、缓存、安全预留、镜像格式化、外置卡挂载与测速。
- **播放设置**：保留时间、分类容量/事件数、实时滚动窗口、预转码数量与手动转码控制。
- **外观与语言**：主题、界面风格、品牌名称/图标、语言和外网默认画质。
- **地址显示**：高德 Key 与地址格式；坐标不可用时保留原始信息。
- **推送**：先选择飞书、微信或 Bark，再填写对应凭据并发送测试。截图和链接依赖可访问的「查看链接前缀」。
- **账号**：修改用户名/密码、退出登录。环境变量控制的凭据不能通过网页覆盖。
- **更新**：选择分支、检查版本、查看说明、升级/回滚和自动更新。

---

## 常见问题

### 全新安装后为什么没有录像目录或镜像？

这是正常的首次状态。未准备数据卡时安装器不会擅自格式化；进入「存储分配」完成数据卡和镜像设置，再让车机开始录制。

### 网页有录像，车机 U 盘里却没有？

网页读取的是归档区，车机读取的是 `teslacam.img`，两者是不同副本。归档不会自动回写镜像；确需回写时使用 `tesla-img.sh exec`，不要直接同时挂载写入。

### 车机提示无法读取 USB 或反复要求格式化？

先检查 gadget 的 `lun.0/file` 是否仍指向镜像、UDC 是否为 `configured`，再检查数据线和镜像文件系统。已存有重要录像时不要直接格式化。详见[故障排查](docs/TROUBLESHOOTING.md#3-车机不识别-u-盘或提示格式化)。

### 有事件但缩略图、低清晰度或导出失败？

优先检查 FFmpeg 是否可执行、是否具备 H.264 编码器和必要滤镜，再执行 `sudo ./install.sh install --install-deps`。网页的转码诊断入口可现场测试目录、编码器、温度和抽帧。

### 播放黑屏或只有声音？

先切换到「原画」验证源文件；再用 `ffprobe` 检查编码。HEVC 播放依赖客户端解码器，不是单靠服务端转码配置就能解决。源片段尚未写完整时也可能暂时无法播放。

### 遥测面板没有车速、油门等字段？

许多停车哨兵片段本身不含 SEI，这是数据源缺失。行驶录像仍无数据时，再检查遥测缓存和解析错误。

### 归档区或缓存上限填 0 表示什么？

归档总上限、驾驶记录和分类的容量/数量限制中，0 通常表示不按该项清理；但仍受磁盘空闲保护。转码缓存不是 0 为无限，其网页范围为 1–64 G。具体以当前设置页提示为准。

### 为什么刚切换事件后亮度恢复为 1×？

亮度按事件恢复默认值，避免上一事件的提亮影响下一事件；同一事件内切换片段会保持当前亮度。

### iOS 全屏为什么不是 `webkitEnterFullscreen` 原生全屏界面？

iOS 原生全屏及元素全屏的系统手势会在放大后平移时退出。当前使用铺满视口的页面内全屏和自定义控件，视频仍由 iOS 原生渲染；支持双指缩放 1–8×、放大后单指平移。Android 系统播放器路径不变。

### 收不到推送怎么办？

先使用「发送测试」确认凭据与网络，再确认实时同步和新事件扫描正常。Bark 只处理启用后的新事件；微信只发文字；飞书视频/封面和 Bark 图片还需要可访问的地址。

### OTA 检查或升级失败？

确认设备能访问至少一个下载源，查看页面列出的逐源错误和日志。也可以在设备的仓库目录直接用命令行更新：`sudo ./install.sh update`（默认主分支 `F50`，`--branch` 可指定分支；git 仓库增量合并，否则下载压缩包）。卡住时用 `sudo sh -x ./install.sh update` 观察停在哪一步。升级后服务异常时使用 `sudo ./install.sh rollback`；仍无法恢复时按故障排查文档收集日志。

---

## 打包与发布

apk 使用 APKv3 格式，需要 Linux 主机和 apk-tools v3（例如 Alpine 3.23+，提供 `apk mkpkg`）；离线包还需要 aarch64 构建环境：

```sh
# 发布包必须签名：APK_SIGN_KEY 指向 PEM 私钥
sudo APK_SIGN_KEY="$HOME/.config/tesla-sentry/apk-signing-key.pem" ./openwrt/build-apk.sh

# 离线安装包（构建时下载固定版本的便携 Python 与 Noto Sans SC，安装时完全离线）
sudo APK_SIGN_KEY="$HOME/.config/tesla-sentry/apk-signing-key.pem" ./openwrt/build-offline.sh
```

CI 从 GitHub Actions Secret `APK_SIGN_KEY` 读取私钥；缺失时发布会直接失败，避免再次产出未签名包。公钥会随包安装到 `/etc/apk/keys/tesla-sentry-f50.pem`。仅在本地调试时才可用 `APK_ALLOW_UNSIGNED=1` 构建未签名 apk。

产物在 `dist/`：

- `tesla-sentry-f50-<version>.apk`
- `tesla-sentry-f50-offline-<version>.zip`：仅包含自解压安装器 `.run`，执行 `sudo sh ...run`，不依赖 git 或在线下载

首次配置发布签名密钥（只需一次，之后所有版本复用）：

```sh
mkdir -p ~/.config/tesla-sentry
umask 077
openssl genrsa -out ~/.config/tesla-sentry/apk-signing-key.pem 4096

# 将私钥完整内容（含 BEGIN/END 行）保存为 GitHub Actions Secret：
# Settings → Secrets and variables → Actions → New repository secret
# 名称：APK_SIGN_KEY
```

构建时公钥会从私钥自动推导，随包写入 `/etc/apk/keys/tesla-sentry-f50.pem`。私钥不要提交到仓库；请离线备份，丢失后需要生成新密钥并让设备重新执行一次 `--allow-untrusted` 安装。

推送 `v*` 标签时，`.github/workflows/release-apk.yml` 会在 arm64 Alpine 容器里重新构建，并把已签名 apk 与只含离线安装器的 zip 作为两个独立资产发布到 GitHub Release；重复推送同一标签会先清空旧资产再上传。

---

## 安全提示

- 首次安装后请立即设置强密码。空密码只用于首次设置，不应用于长期运行。
- `auth.conf` 不存在表示主动关闭认证；**不要在无认证状态下把服务暴露到公网**。文件存在但凭据损坏时，服务会拒绝启动而不是静默关闭认证。
- 默认服务使用 HTTP。公网或不可信网络访问应使用 VPN、HTTPS 反向代理或其他加密通道；反向代理需正确传递 `X-Forwarded-Proto: https`，或设置 `TSF_COOKIE_SECURE=1`。
- 登录、媒体流、下载和 API 使用同一认证入口。同一 IP 在 10 分钟内连续失败 8 次会触发 5 分钟限制，但不能替代网络安全防护。
- 登录 Cookie 默认有效 30 天；修改密码会更换签名密钥并使其他设备的旧登录失效。
- 通用上传上限为 100 MB，锁车音等接口有更严格限制；文件接口通过真实路径约束防止目录逃逸，但仍应只向可信用户开放。
- 所有 POST/DELETE 写操作都做同源校验：`Sec-Fetch-Site: cross-site` 或 `Origin` 与 `Host` 不一致时直接返回 403，避免跨站请求伪造；写请求不复用连接，防止未读完的请求体污染后续请求。
- App Secret、Bark Key、微信 Token、高德 Key 和公网访问地址均属于敏感配置。分享日志或截图前请脱敏。
- `install.sh --init-card`、U 盘格式化、`uninstall.sh --purge`、`tesla-img.sh exec` 都可能造成不可逆数据变更，执行前必须备份。

---

## 免责声明

本项目是个人开源项目，与 Tesla, Inc.、中兴通讯及相关厂商无隶属、授权或背书关系。Tesla、Model 3、Model Y 等名称和商标归其各自权利人所有。

虚拟块设备、USB Gadget、录像同步、格式化、存储清理和在线升级均可能因断电、固件差异、存储介质故障或误操作导致数据丢失、录制中断或设备不可用。作者不保证适配所有车辆、固件和 OpenWrt 版本，也不对直接、间接或附带损失承担责任。使用前请备份重要录像，先在非关键环境验证，并遵守当地隐私、录音录像和数据保护法规。

软件按 [MIT License](LICENSE) 的「原样」条款提供，不附带明示或默示担保。

---

## 上游与第三方感谢

- [baicyber/tesla-sentry-f50](https://github.com/baicyber/tesla-sentry-f50)：本项目直接上游，感谢原作者及贡献者。
- [marcone/teslausb](https://github.com/marcone/teslausb)：树莓派模拟 Tesla U 盘与归档的开创性实践。
- [weitanism/sentrybox](https://github.com/weitanism/sentrybox)：车机常驻录像设备的产品化思路参考。
- [denysvitali/tesla-sentry-viewer](https://github.com/denysvitali/tesla-sentry-viewer)：网页录像查看器的形态参考。
- [OpenWrt](https://openwrt.org/) 与 Linux USB Gadget/configfs：提供设备运行和 USB 外设模拟基础。
- [Python](https://www.python.org/)：服务端与工具主要使用 Python 标准库实现。
- [FFmpeg](https://ffmpeg.org/)：提供探测、抽帧、转码、滤镜和合成能力；静态构建下载来源包含 [John Van Sickle 的 FFmpeg 构建](https://johnvansickle.com/ffmpeg/)。
- [Google Fonts / Noto Sans SC](https://github.com/google/fonts)：中文水印字体来源。

## License

[MIT](LICENSE)
