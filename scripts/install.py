#!/usr/bin/env python3
"""Install into a fresh F50/OpenWrt system; the data card is initialized automatically if needed."""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import storage_allocation

try:
    import driver_manager
except ImportError:  # 源码包不完整时不让安装器直接导入失败
    driver_manager = None

APP = '/opt/tesla-sentry'
CONF = '/etc/tesla-sentry.conf'
SERVICES = ('tsf-mount', 'tesla-gadget', 'tesla-live', 'tesla-viewer')
SCRIPTS = ('mkexfat.py', 'tesla-gadget.sh', 'tesla-usb-start.sh', 'tesla-img.sh', 'tesla-sync.sh',
           'usb-selfheal.sh', 'tsf-storage.sh', 'tsf-maintenance.sh', 'vpu-load.sh')
MARKER = 'installation.json'
FFMPEG_DOWNLOAD_URLS = (
    # 固定版本的 aarch64 全静态构建(无动态解释器, 可在 OpenWrt musl 上直接运行);
    # 不要用 BtbN 的 linuxarm64 包, 它是 glibc 动态链接, 在 F50 上会报“不可执行”。
    'https://johnvansickle.com/ffmpeg/releases/ffmpeg-7.0.2-arm64-static.tar.xz',
)
FFMPEG_STATE = '/etc/tesla-sentry-ffmpeg.json'


def collapse_dup_sentry(value):
    """折叠重复的 /tesla-sentry 段, 避免出现 tesla-sentry/tesla-sentry。"""
    text = str(value or '')
    while '/tesla-sentry/tesla-sentry' in text:
        text = text.replace('/tesla-sentry/tesla-sentry', '/tesla-sentry')
    return text


class InstallError(RuntimeError):
    pass


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--check', action='store_true', help='只检查（默认）')
    mode.add_argument('--apply', action='store_true', help='安装到全新设备')
    mode.add_argument('--rollback', action='store_true',
                      help='回滚到最近一次 install 升级前的程序与配置备份')
    parser.add_argument('--init-card', action='store_true',
                        help='显式允许安装时格式化并挂载数据盘为 ext4（会清空该卡数据）；不加此项安装器不会挂载数据盘')
    parser.add_argument('--start', action='store_true', help='安装成功后启动；仅与 --apply 一起使用')
    parser.add_argument('--data-mount', default='/mnt/tfcard',
                        help='视频存储（镜像+归档）所在盘的挂载点，建议 TF 卡；F50 默认 /dev/mmcblk1p1 挂载到 /mnt/tfcard')
    parser.add_argument('--size-gb', type=int, default=64,
                        help='兼容旧命令；全新安装不再预建镜像，容量在网页「存储分配」里设置')
    parser.add_argument('--archive-gb', type=int, default=34,
                        help='兼容旧命令；归档分配在网页「存储分配」里设置')
    parser.add_argument('--drive-gb', type=int, default=12,
                        help='兼容旧命令；驾驶记录配额在网页「存储分配」里设置')
    parser.add_argument('--port', type=int, default=8080)
    parser.add_argument('--ffmpeg')
    parser.add_argument('--ffprobe')
    parser.add_argument('--install-deps', action='store_true',
                        help='缺少 ffmpeg/ffprobe 时用固件的包管理器安装，并写回配置（可单独用于修复已安装设备）')
    return parser.parse_args(argv)


def run(command, **kwargs):
    timeout = kwargs.pop('timeout', 60)
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout, **kwargs)
    except OSError as exc:
        # 文件不存在、无执行权限或缺少依赖库(execve 返回 ENOENT)时给出可读信息,
        # 不再把裸 errno 抛到最外层变成“安装未完成：[Errno 2] ...”
        raise InstallError('无法执行 %s：%s' % (command[0], exc.strerror or exc)) from exc
    if result.returncode:
        raise InstallError('%s 失败：%s' % (command[0], result.stderr.strip()[-500:]))
    return result.stdout


def file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def ffmpeg_package(source):
    """读取并约束仓库内的 FFmpeg 包描述；没有该字段时兼容旧安装包。"""
    manifest = Path(source) / 'version.json'
    if not manifest.is_file():
        return None
    package = json.loads(manifest.read_text(encoding='utf-8')).get('ffmpeg_package')
    if package is None:
        return None
    if not isinstance(package, dict):
        raise InstallError('version.json 的 ffmpeg_package 格式无效')
    package = dict(package)
    path = PurePosixPath(str(package.get('path') or ''))
    size = package.get('size')
    digest = str(package.get('sha256') or '').lower()
    if (package.get('architecture') != 'aarch64' or not str(package.get('version') or '').strip()
            or path.is_absolute() or path.parts[:2] != ('vendor', 'ffmpeg') or '..' in path.parts
            or not isinstance(size, int) or isinstance(size, bool) or size <= 0
            or not re.fullmatch(r'[0-9a-f]{64}', digest)
            or not str(package.get('source_url') or '').startswith('https://')):
        raise InstallError('FFmpeg 包清单的路径、架构、大小或哈希无效')
    package['path'], package['sha256'] = path.as_posix(), digest
    return package


def validate_ffmpeg_archive(archive, package=None):
    archive = Path(archive)
    if package:
        if archive.stat().st_size != package['size']:
            raise InstallError('FFmpeg 包大小不符')
        if file_sha256(archive) != package['sha256']:
            raise InstallError('FFmpeg 包 SHA-256 不符')
    if not tarfile.is_tarfile(str(archive)):
        raise InstallError('FFmpeg 下载内容不是有效的 tar.xz 压缩包')


def download_ffmpeg_archive(archive, user_agent, package=None):
    """加速源优先；连接失败或连续 60 秒没有新数据时切换下一地址。"""
    errors = []
    urls = list(FFMPEG_DOWNLOAD_URLS)
    source_url = str((package or {}).get('source_url') or '')
    if source_url and source_url not in urls:
        urls.append(source_url)
    for index, url in enumerate(urls):
        try:
            print('正在下载 FFmpeg：%s' % url, flush=True)
            request = urllib.request.Request(url, headers={'User-Agent': user_agent})
            # timeout 同时作用于连接和每次 socket 读取，因此 60 秒无进度会主动断开。
            with urllib.request.urlopen(request, timeout=60) as stream, open(archive, 'wb') as out:
                got = 0
                while True:
                    chunk = stream.read(1024 * 1024)
                    if not chunk:
                        break
                    got += len(chunk)
                    if package and got > package['size']:
                        raise InstallError('FFmpeg 下载超过清单大小')
                    out.write(chunk)
            validate_ffmpeg_archive(archive, package)
            return
        except Exception as exc:
            errors.append('%s: %s' % (url.split('/')[2], str(exc)[:120]))
            if index + 1 < len(urls):
                print('下载失败或连续 60 秒无进度，切换下一下载地址重试', flush=True)
    raise InstallError('FFmpeg 下载失败：%s' % '；'.join(errors))


def write(path, content, mode=0o644, created=None):
    with path.open('x', encoding='utf-8', newline='\n') as stream:
        if created is not None:
            created.append(path)
        os.chmod(path, mode)
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())


def install_payload(source, target):
    """保留 APP 下的相对目录；文本统一 LF，二进制按字节原子发布。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name('.' + target.name + '.tsf-' + secrets.token_hex(6))
    suffix = source.suffix.lower()
    binary = (source.name.endswith('.tar.xz') or suffix in ('.so', '.ko')
              or source.parent.name in ('bin', 'lib', 'ko'))
    if binary:
        mode = 0o755 if source.parent.name == 'bin' else 0o644
    elif source.parent.name == 'bin' or suffix in ('.sh', '.py'):
        mode = 0o755
    else:
        mode = 0o644
    try:
        if binary:
            with source.open('rb') as src, temporary.open('xb') as out:
                shutil.copyfileobj(src, out, 1024 * 1024)
                out.flush()
                os.fsync(out.fileno())
        else:
            with temporary.open('x', encoding='utf-8', newline='\n') as out:
                out.write(source.read_text(encoding='utf-8'))
                out.flush()
                os.fsync(out.fileno())
        os.chmod(temporary, mode)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


class Installer:
    def __init__(self, source, args, root=Path('/')):
        self.source = Path(source)
        self.args = args
        self.root = Path(root)
        self.device = {}
        self.repaired = False
        self.upgrade = False
        self.ffmpeg_degraded = False
        self.warned = set()
        self.runtime = self.source / 'runtime' if (self.source / 'runtime').is_dir() else None

    def runtime_selftest(self):
        """离线运行库自检: Python 标准库、子进程重启、ffmpeg/libx264 与中文字幕滤镜。

        以前由 scripts/check-runtime.py 单独完成; 现在并入安装器的 check 流程,
        仓库只保留 install.sh 一个安装入口。"""
        if not self.runtime:
            return
        expected = str((self.runtime / 'bin/python3').resolve())
        run([self.python(), '-c',
             'import ssl,fcntl,http.server,zipfile,threading,ctypes,sqlite3,bz2,lzma,zlib,'
             'multiprocessing,hashlib,socket'])
        child = run([self.python(), '-c', 'import sys; print(sys.executable)'], timeout=30).strip()
        if os.path.realpath(child) != expected:
            raise InstallError('离线 Python 子进程无法通过自带加载器重启')
        for name in ('blkid', 'flock', 'losetup'):
            run([str(self.runtime / 'bin' / name), '--version'], timeout=30)
        with tempfile.TemporaryDirectory(prefix='tsf-check-') as directory:
            folder = Path(directory)
            (folder / 'test.srt').write_text(
                '1\n00:00:00,000 --> 00:00:01,000\n行车记录\n', encoding='utf-8')
            graph = ('[0:v]split=4[a][b][c][d];[a][b][c][d]xstack=inputs=4:layout=0_0|w0_0|0_h0|w0_h0,'
                     'subtitles=test.srt:fontsdir=' + str(self.runtime / 'fonts') + '[v]')
            run([str(self.runtime / 'bin/ffmpeg'), '-v', 'error', '-f', 'lavfi', '-i',
                 'color=size=160x90:rate=5', '-filter_complex', graph, '-map', '[v]',
                 '-frames:v', '5', '-threads', '1', '-c:v', 'libx264', 'test.mp4'],
                cwd=str(folder), timeout=90)
            info = run([str(self.runtime / 'bin/ffprobe'), '-v', 'error', '-select_streams', 'v:0',
                        '-show_entries', 'stream=width,height,codec_name,nb_frames', '-of', 'json',
                        str(folder / 'test.mp4')], timeout=30)
            stream = (json.loads(info).get('streams') or [{}])[0]
            if (stream.get('width'), stream.get('height'), stream.get('codec_name'),
                    stream.get('nb_frames')) != (320, 180, 'h264', '5'):
                raise InstallError('离线 ffmpeg 编码自检失败：' + info[:200])
            run([str(self.runtime / 'bin/ffmpeg'), '-v', 'error', '-i', str(folder / 'test.mp4'),
                 '-f', 'null', '-'], timeout=30)
        print('离线运行库自检通过：Python、子进程、磁盘工具、四路合成、中文水印和 H.264 编码。',
              flush=True)

    def python(self):
        return str(self.runtime / 'bin/python3') if self.runtime else sys.executable

    def tool(self, name):
        if self.runtime and (self.runtime / 'bin' / name).is_file():
            return str(self.runtime / 'bin' / name)
        return shutil.which(name)

    def mount_rows(self):
        rows = []
        for line in self.path('/proc/mounts').read_text().splitlines():
            parts = line.split()
            if len(parts) >= 4:
                rows.append(parts)
        return rows

    def data_mount_row(self):
        return next((row for row in self.mount_rows() if row[1] == self.args.data_mount), None)

    @staticmethod
    def mount_ready(row):
        return bool(row) and row[2] == 'ext4' and 'rw' in row[3].split(',')

    def card_device(self):
        """找一块可用的 TF/外置卡设备, 供安装时自动初始化。

        优先分区节点 (mmcblk1p1), 其次整卡与其它常见命名; 只做存在性判断,
        真正格式化前还会询问或要求 --init-card。
        """
        names = ['/dev/mmcblk1p1', '/dev/mmcblk1', '/dev/mmcblk0p1', '/dev/mmcblk0',
                 '/dev/sda1', '/dev/sda', '/dev/sdb1', '/dev/sdb']
        for name in names:
            if os.path.exists(self.path(name)):
                return name
        return ''

    def mkfs_ext4_tool(self):
        for candidate in (self.tool('mkfs.ext4'), '/sbin/mkfs.ext4', '/usr/sbin/mkfs.ext4'):
            if candidate and os.path.exists(candidate):
                return candidate
        raise InstallError('缺少 mkfs.ext4（e2fsprogs）；请先安装 e2fsprogs 后重试')

    def confirm_card_init(self, device, fs):
        """交互确认是否格式化数据盘; 非交互环境必须显式 --init-card。"""
        if self.args.init_card:
            return True
        if not sys.stdin.isatty():
            return False
        state = '未格式化的空卡' if not fs else '当前文件系统 %s' % fs
        default_yes = not fs
        prompt = ('检测到 TF 卡 %s（%s）未挂载为 ext4，安装需要先初始化。\n'
                  '格式化会清空该卡上的全部数据，是否继续？%s '
                  % (device, state, '[Y/n]' if default_yes else '[y/N]'))
        try:
            answer = input(prompt).strip().lower()
        except (EOFError, KeyboardInterrupt):
            return False
        if not answer:
            return default_yes
        return answer in ('y', 'yes', '是')

    def prepare_data_mount(self):
        """仅在显式 --init-card 时使用: 未初始化则格式化为 ext4, 并在未挂载时挂载。

        默认安装不会调用这里, 也不会自动挂载数据盘; 挂载交给开机服务或网页「外置卡管理」。
        """
        mount = self.args.data_mount
        device = self.card_device()
        if not device:
            raise InstallError('未检测到可用的 TF 卡；请插入 TF 卡后重试，'
                               '或用 --data-mount 指定已挂载的数据盘')
        fs = ''
        blkid = self.tool('blkid')
        if blkid:
            try:
                fs = run([blkid, '-o', 'value', '-s', 'TYPE', device]).strip()
            except InstallError:
                fs = ''
        if fs != 'ext4':
            if self.upgrade and not self.args.init_card:
                raise InstallError('数据盘 %s 不是 ext4，升级不会自动格式化以保护已有录像；'
                                   '确认数据可清空后加 --init-card 重试' % device)
            if not self.confirm_card_init(device, fs):
                raise InstallError('数据盘 %s 尚未初始化；执行 `sudo ./install.sh install --init-card` '
                                   '可格式化为 ext4（会清空该卡数据）' % device)
            for row in self.mount_rows():
                if row[0] == device:
                    try:
                        run([self.tool('umount'), row[1]], timeout=30)
                    except (InstallError, TypeError):
                        pass
            print('正在把 %s 格式化为 ext4（卷标 TESLA_DATA）…' % device, flush=True)
            mkfs = self.mkfs_ext4_tool()
            base = [mkfs, '-F', '-F', '-L', 'TESLA_DATA']
            try:
                # 5.4 内核不支持 mke2fs 1.47+ 默认开启的 orphan_file; 老版本 e2fsprogs
                # 不认识该特性名时会失败, 此时退回不带该参数的写法。
                run(base + ['-O', '^orphan_file', device], timeout=600)
            except InstallError:
                run(base + [device], timeout=600)
        self.path(mount).mkdir(parents=True, exist_ok=True)
        row = self.data_mount_row()
        if row and not self.mount_ready(row):
            try:
                run([self.tool('mount'), '-o', 'remount,rw', mount], timeout=30)
            except InstallError:
                try:
                    run([self.tool('umount'), mount], timeout=30)
                except InstallError:
                    pass
            row = self.data_mount_row()
        if not self.mount_ready(row):
            run([self.tool('mount'), device, mount], timeout=60)
            row = self.data_mount_row()
        if not self.mount_ready(row):
            raise InstallError('挂载 %s 到 %s 失败' % (device, mount))
        print('数据盘已就绪：%s → %s' % (device, mount), flush=True)
        return row

    def runtime_files(self):
        if not self.runtime:
            return {}
        manifest = json.loads((self.runtime / 'manifest.json').read_text(encoding='utf-8'))
        files = manifest['files']
        required = {'bin/python3', 'bin/ffmpeg', 'bin/ffprobe', 'bin/losetup', 'bin/blkid',
                    'bin/flock', 'bin/mount', 'bin/umount', 'bin/readlink', 'bin/setsid',
                    'fonts/NotoSansSC.ttf', 'certs/cacert.pem', 'lib/ld-musl-aarch64.so.1'}
        if manifest.get('platform') != 'aarch64-linux-musl' or not required.issubset(files):
            raise InstallError('离线运行环境不完整或平台不匹配')
        for name, info in files.items():
            relative = PurePosixPath(name)
            if (relative.is_absolute() or '..' in relative.parts or '\\' in name or
                    str(relative) != name):
                raise InstallError('离线运行环境含非法路径')
            path = self.runtime / name
            if (not path.is_file() or path.is_symlink() or path.stat().st_size != info['size'] or
                    not path.resolve().is_relative_to(self.runtime.resolve()) or
                    info.get('mode') not in (0o644, 0o755) or
                    hashlib.sha256(path.read_bytes()).hexdigest() != info['sha256']):
                raise InstallError('离线运行环境校验失败：' + name)
        return files

    def path(self, absolute):
        return self.root / absolute.lstrip('/')

    @property
    def data_home(self):
        mount = self.args.data_mount.rstrip('/')
        # 兼容误把「数据目录」当挂载点传入: 去掉尾部的 tesla-sentry, 保证只保留单层
        while mount.endswith('/tesla-sentry'):
            mount = mount[:-len('/tesla-sentry')]
        # 旧挂载点平滑迁移: 新规则统一使用 /mnt/tfcard
        if mount == '/mnt/sdcard':
            mount = '/mnt/tfcard'
        return mount or '/mnt/tfcard'

    def validate_options(self):
        mount = self.args.data_mount.rstrip('/')
        # --data-mount 应为卡片挂载点; 误传成 .../tesla-sentry 时自动纠正, 避免出现双层目录
        while mount.endswith('/tesla-sentry'):
            mount = mount[:-len('/tesla-sentry')]
        if mount == '/mnt/sdcard':
            mount = '/mnt/tfcard'
        if mount != self.args.data_mount:
            print('提示：--data-mount 应为数据卡挂载点，已修正为 %s' % mount)
            self.args.data_mount = mount
        if (not re.fullmatch(r'/[A-Za-z0-9_./-]+', mount) or
                '..' in PurePosixPath(mount).parts or str(PurePosixPath(mount)) != mount or
                mount in ('/', '/etc', '/opt', '/tmp', '/var', '/usr', '/root')):
            raise InstallError('数据盘路径必须是独立挂载点，且不含空格或 shell 字符')
        if not 1 <= self.args.size_gb <= 128:
            raise InstallError('镜像容量须在 1～128 G 范围内')
        if not 1 <= self.args.drive_gb <= self.args.archive_gb:
            raise InstallError('驾驶记录配额须大于 0 且不超过总归档配额')
        storage_allocation.validate_values(dict(archive_gib=self.args.archive_gb, drive_gib=self.args.drive_gb,
                                                free_min_gib=4, free_target_gib=10), self.args.size_gb)
        if not 1 <= self.args.port <= 65535:
            raise InstallError('端口须在 1～65535 范围内')
        if self.args.start and not self.args.apply:
            raise InstallError('--start 需要同时指定 --apply')

    def payload(self):
        result = {APP + '/' + name: self.source / name
                  for name in ('sentry-viewer.py', 'tesla-live-sync.py', 'storage_allocation.py',
                               'storage_resize.py', 'exfat_volume.py', 'image_media.py',
                               'vpu_codec.py', 'driver_manager.py')}
        result[APP + '/version.json'] = self.source / 'version.json'
        apk_key = self.source / 'apk-key.pem'
        if apk_key.is_file():
            result[APP + '/apk-key.pem'] = apk_key
        package = ffmpeg_package(self.source)
        if package:
            result[APP + '/' + package['path']] = self.source / package['path']
        runtime_root = self.source / 'vpu-runtime'
        if runtime_root.is_dir():
            for path in runtime_root.rglob('*'):
                if path.is_file():
                    result[APP + '/vpu-runtime/' + str(path.relative_to(runtime_root))] = path
        result.update({APP + '/' + name: self.source / 'scripts' / name for name in SCRIPTS})
        result.update({'/etc/init.d/' + name: self.source / 'openwrt/init.d' / name
                       for name in SERVICES})
        return result

    def install_apk_key(self):
        """安装 APK 信任公钥，后续 apk add / 网页上传无需 --allow-untrusted。"""
        key = self.source / 'apk-key.pem'
        if not key.is_file():
            return
        content = key.read_text(encoding='utf-8')
        target = self.path('/etc/apk/keys/tesla-sentry-f50.pem')
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_file() and target.read_text(encoding='utf-8', errors='replace') == content:
                return
            self._replace_file(target, content, 0o644)
            print('已安装 APK 信任公钥: %s' % target, flush=True)
        except OSError as exc:
            print('警告: 无法安装 APK 信任公钥 (%s): %s' % (target, exc), flush=True)

    def source_hashes(self):
        return {dest: file_sha256(src) for dest, src in self.payload().items()}

    def existing_install(self):
        """返回 new / same / upgrade。

        same: marker 与当前代码、参数完全一致；
        upgrade: 已有安装目录但代码或参数不同（含老版本没有 marker 的情况），
                 走原地升级，保留镜像、录像、账号与设置；
        new: 什么都没有，按全新安装。
        """
        marker = self.path(APP) / MARKER
        if marker.is_file():
            try:
                saved = json.loads(marker.read_text(encoding='utf-8'))
                matches = (saved['files'] == self.source_hashes() and
                           saved['options'] == self.options_record())
                for name, info in self.runtime_files().items():
                    installed = self.path(APP) / 'runtime' / name
                    matches = matches and file_sha256(installed) == info['sha256']
                for name, digest in saved['files'].items():
                    matches = matches and file_sha256(self.path(name)) == digest
                matches = matches and self.path(CONF).is_file()
                matches = matches and (self.path(APP) / 'auth.conf').is_file()
                matches = matches and (self.path(APP) / 'settings.json').is_file()
            except (OSError, ValueError, KeyError):
                matches = False
            return 'same' if matches else 'upgrade'
        targets = [APP, CONF, self.data_home] + ['/etc/init.d/' + name for name in SERVICES]
        for target in targets:
            if os.path.lexists(self.path(target)):
                return 'upgrade'
        return 'new'

    def options_record(self):
        # 容量与归档分配不再属于安装参数: 全新安装后在网页「存储分配」里设置
        options = {key: getattr(self.args, key) for key in
                   ('data_mount', 'port', 'ffmpeg', 'ffprobe')}
        if self.runtime:
            options['runtime'] = hashlib.sha256((self.runtime / 'manifest.json').read_bytes()).hexdigest()
        return options

    @staticmethod
    def _parse_old_conf(text):
        """把 /etc/tesla-sentry.conf 的文本解析成 dict (TSF_* → value), 跳过注释和空行。"""
        out = {}
        for raw in (text or '').splitlines():
            line = raw.strip()
            if not line or line.startswith('#'):
                continue
            if '=' not in line:
                continue
            k, _, v = line.partition('=')
            k, v = k.strip(), v.strip()
            if k.startswith('TSF_'):
                out[k] = v
        return out

    def configuration(self, old_conf_text=None, upgrade=False):
        """生成 conf 字符串。

        old_conf_text: 如果传入旧 conf 内容, 用于升级时继承用户修改过的键值。
        迁移规则:
          - TSF_TRANSCODE_DIR 旧形态 /.transcode → /transcode_cache
          - 缺 TSF_VIDEO_ROOT 但有 TSF_ARCHIVE → 反推 VIDEO_ROOT
          - 视频路径四键 (VIDEO_ROOT/IMG/ARCHIVE/TRANSCODE) 优先取新派生值,
            其他参数 (PORT/IDLE/GADGET/FFMPEG 等) 旧 conf 有就继承
        """
        # F50 推荐按 OpenWrt 版本用 apk/opkg 安装 ffmpeg；未显式指定时把配置固定到 /usr/bin。
        # 只写真正可执行的路径, 避免把损坏的 /usr/bin/ffmpeg 写进配置。
        def pick(name, standard):
            explicit = getattr(self.args, name)
            if explicit and self.executable(explicit):
                return explicit
            if self.executable(standard):
                return standard
            return self.device[name]
        ffmpeg = pick('ffmpeg', '/usr/bin/ffmpeg')
        ffprobe = pick('ffprobe', '/usr/bin/ffprobe')
        settings = dict(TSF_DIR=APP, TSF_CARD_UUID=self.device['uuid'],
                        TSF_CARD_MNT=self.args.data_mount,
                        TSF_VIDEO_ROOT=self.data_home,
                        TSF_IMG=self.data_home + '/teslacam.img',
                        TSF_ARCHIVE=self.data_home + '/archive',
                        TSF_TRANSCODE_DIR=self.data_home + '/transcode_cache',
                        TSF_LOG_DIR=self.data_home + '/logs',
                        TSF_LIVE_LOG=self.data_home + '/logs/tesla-live.log',
                        TSF_LIVE_STATE=self.data_home + '/live-state.json',
                        TSF_MNT='/tmp/teslamnt', TSF_LOOP=self.device['loop'],
                        TSF_PORT=self.args.port, TSF_IDLE=600, TSF_USB_TIMEOUT=300,
                        TSF_LOSETUP=self.device['losetup'], TSF_GADGET=self.device['gadget'],
                        TSF_GADGET_CONFIG=self.device['gadget_config'], TSF_UDC=self.device['udc'],
                        TSF_FFMPEG=ffmpeg, TSF_FFPROBE=ffprobe,
                        TSF_USB_LOCK='/tmp/tsf-usb.lock', TSF_RECENT_ROLL_MIN=60,
                        TSF_RECENT_KEEP_MIN=60, TSF_RECENT_MAX_GB=12,
                        TSF_BOX_KEEP_DAYS=14,
                        TSF_DRIVE_MAX_GB=self.args.drive_gb, TSF_ARCHIVE_TOTAL_GB=self.args.archive_gb,
                        TSF_DISK_GUARD_INTERVAL=60, TSF_FREE_MIN_MB=4096, TSF_FREE_TARGET_MB=10240,
                        TSF_LIVE_INTERVAL=15, TSF_SYNC_FAIL_RETRY_SEC=300,
                        TSF_SYNC_FAIL_RETRY_MAX_SEC=1800)

        # ---- 升级迁移: 合并旧 conf ----
        if old_conf_text:
            old = self._parse_old_conf(old_conf_text)
            # 1) 旧版 .transcode → transcode_cache
            old_tc = old.get('TSF_TRANSCODE_DIR', '')
            if old_tc.endswith('/.transcode'):
                old['TSF_TRANSCODE_DIR'] = old_tc[:-len('/.transcode')] + '/transcode_cache'
                print('迁移 TSF_TRANSCODE_DIR: %s -> %s' % (old_tc, old['TSF_TRANSCODE_DIR']))
            # 2) 缺 VIDEO_ROOT 但有 ARCHIVE → 反推; 旧版把 img/archive 直接放在卡根,
            #    新版统一到 <卡>/tesla-sentry, 镜像在后者时优先采用新布局
            if not old.get('TSF_VIDEO_ROOT') and old.get('TSF_ARCHIVE'):
                root = Path(old['TSF_ARCHIVE']).parent
                alt = root / 'tesla-sentry'
                if (alt / 'img' / 'teslacam.img').is_file() and not (root / 'img' / 'teslacam.img').is_file():
                    root = alt
                    old['TSF_IMG'] = str(root / 'img' / 'teslacam.img')
                    old['TSF_ARCHIVE'] = str(root / 'archive')
                    old['TSF_TRANSCODE_DIR'] = str(root / 'archive' / 'transcode_cache')
                old['TSF_VIDEO_ROOT'] = str(root)
                print('从旧 TSF_ARCHIVE 推导 TSF_VIDEO_ROOT = %s' % old['TSF_VIDEO_ROOT'])
            # 3) 其他键继承 (用户改过的 PORT / IDLE / GADGET / FFMPEG 等不被覆盖)
            #    排除视频路径四键 —— 让 install 自己的派生逻辑保持确定性
            path_keys = {'TSF_VIDEO_ROOT', 'TSF_IMG', 'TSF_ARCHIVE', 'TSF_TRANSCODE_DIR'}
            for k, v in old.items():
                if k in path_keys:
                    continue
                if k in settings:
                    settings[k] = v
            # 原地升级: 视频与日志路径沿用旧值, 录像留在原来的挂载点, 不因参数默认值变化被改走
            if upgrade:
                for key in ('TSF_VIDEO_ROOT', 'TSF_IMG', 'TSF_ARCHIVE', 'TSF_TRANSCODE_DIR',
                            'TSF_LOG_DIR', 'TSF_LIVE_LOG', 'TSF_LIVE_STATE',
                            'TSF_CARD_MNT', 'TSF_CARD_UUID',
                            'TSF_PYTHON', 'TSF_FONTS', 'PATH'):
                    if old.get(key):
                        settings[key] = old[key]
                for key in ('TSF_VIDEO_ROOT', 'TSF_IMG', 'TSF_ARCHIVE', 'TSF_TRANSCODE_DIR'):
                    if settings.get(key):
                        # 旧配置里可能已有重复的 tesla-sentry 段, 升级时一并修正
                        settings[key] = collapse_dup_sentry(settings[key])
                # FFmpeg 用本次探测/安装好的路径, 避免继续引用已失效的旧路径
                for key, name in (('TSF_FFMPEG', 'ffmpeg'), ('TSF_FFPROBE', 'ffprobe')):
                    if self.device.get(name):
                        settings[key] = self.device[name]

        if self.runtime:
            runtime = APP + '/runtime'
            settings.update(TSF_PYTHON=runtime + '/bin/python3', TSF_FONTS=runtime + '/fonts')
            for key in ('TSF_FFMPEG', 'TSF_FFPROBE', 'TSF_LOSETUP'):
                name = Path(settings[key]).name
                if str(settings[key]) == str(self.runtime / 'bin' / name):
                    settings[key] = runtime + '/bin/' + name
            settings['PATH'] = runtime + '/bin:/usr/sbin:/usr/bin:/sbin:/bin'
        comments = {
            'TSF_DIR': '程序安装目录', 'TSF_CARD_UUID': 'F50 数据卡 UUID',
            'TSF_CARD_MNT': 'F50 数据卡挂载点',
            'TSF_VIDEO_ROOT': '视频存储根目录: 镜像在根目录, archive/ 放归档, transcode_cache/ 放缓存',
            'TSF_IMG': '车机 U 盘镜像路径 (exFAT 稀疏文件)', 'TSF_ARCHIVE': '归档区目录',
            'TSF_TRANSCODE_DIR': '转码缓存目录', 'TSF_LOG_DIR': '运行日志目录',
            'TSF_LIVE_LOG': '实时同步日志路径', 'TSF_LIVE_STATE': '实时同步状态文件路径',
            'TSF_MNT': '挂载镜像写 Boombox/铃声时使用的临时挂载点',
            'TSF_LOOP': '挂载镜像时使用的 loop 设备', 'TSF_PORT': '网页端口',
            'TSF_IDLE': '镜像空闲多少秒后允许挂载写 Boombox 音频',
            'TSF_USB_TIMEOUT': 'U 盘文件管理模式无操作自动恢复导出的秒数',
            'TSF_LOSETUP': 'losetup 可执行文件路径', 'TSF_GADGET': 'USB Gadget configfs 目录',
            'TSF_GADGET_CONFIG': 'USB Gadget 配置名', 'TSF_UDC': 'USB 控制器名称 (UDC)',
            'TSF_FFMPEG': 'ffmpeg 路径', 'TSF_FFPROBE': 'ffprobe 路径',
            'TSF_USB_LOCK': 'U 盘导出/文件管理互斥锁文件',
            'TSF_RECENT_ROLL_MIN': '实时滚动记录保留分钟, 0=不滚动',
            'TSF_RECENT_KEEP_MIN': '空间兜底清理时最近必留分钟',
            'TSF_RECENT_MAX_GB': '实时滚动记录体积上限 G, 0=不限',
            'TSF_BOX_KEEP_DAYS': '哨兵/手动保存按天保留, 0=不限',
            'TSF_DRIVE_MAX_GB': '驾驶记录容量上限 G, 0=不限',
            'TSF_ARCHIVE_TOTAL_GB': '归档区总容量上限 G, 0=不限',
            'TSF_DISK_GUARD_INTERVAL': '磁盘空间检查间隔秒数',
            'TSF_FREE_MIN_MB': '存储卡空闲低于此值暂停同步 (MiB)',
            'TSF_FREE_TARGET_MB': '空间不足时清理到的目标空闲 (MiB)',
            'TSF_LIVE_INTERVAL': '在线只读同步轮询秒数',
            'TSF_SYNC_FAIL_RETRY_SEC': '同步失败后的初始重试秒数',
            'TSF_SYNC_FAIL_RETRY_MAX_SEC': '同步失败后的最长重试秒数',
            'TSF_PYTHON': 'F50 离线 Python 解释器路径', 'TSF_FONTS': '水印与导出字体目录',
            'PATH': '服务进程的命令搜索路径',
        }
        groups = []
        for key, value in settings.items():
            comment = comments.get(key)
            groups.append(('# ' + comment + '\n' if comment else '') + '%s=%s\n' % (key, value))
        return '\n'.join(groups)

    def cron_text(self, original):
        start, end = '# BEGIN F50 DEVICE SOURCE', '# END F50 DEVICE SOURCE'
        if start in original or end in original:
            raise_if = original.count(start) != 1 or original.count(end) != 1
            if raise_if or original.index(start) > original.index(end):
                raise InstallError('F50 定时任务区块不完整')
            original = re.sub(re.escape(start) + r'.*?' + re.escape(end) + r'\n?',
                              '', original, flags=re.S)
        prefix = '/etc/init.d/tesla-viewer running >/dev/null 2>&1 && /bin/sh ' + APP + '/'
        return (original.rstrip('\n') + '\n' + start + '\n' +
                '*/2 * * * * ' + prefix + 'tsf-maintenance.sh usb >/dev/null 2>&1\n' +
                '*/10 * * * * ' + prefix + 'tsf-maintenance.sh audio >/dev/null 2>&1\n' +
                end + '\n')

    def executable(self, path):
        """绝对路径对应的文件存在且有执行权限(不真正运行)。"""
        if not path:
            return False
        real = self.path(path)
        return real.is_file() and os.access(real, os.X_OK)

    def binary_runs(self, path):
        """真正跑一次 -version: 文件缺失、无权限、缺依赖库或 ABI 不匹配都算不可用。"""
        if not path:
            return False
        try:
            return subprocess.run([path, '-version'], stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, timeout=30).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def resolve_binary(self, name):
        """按 --ffmpeg/--ffprobe -> /usr/bin (apk 安装) -> PATH -> /opt/mu300 的顺序找可执行文件。
        F50 是 aarch64/OpenWrt，按版本用 `apk add`/`opkg install` 安装；/usr/bin 的包与系统 ABI 一致，
        不要优先使用来源不明的 aarch64 静态包。显式指定的路径也要确认文件存在且可执行，
        否则会把不存在的 /usr/bin/ffmpeg 当成可用路径，后面执行时报 FileNotFoundError。"""
        binary = getattr(self.args, name)
        if binary and not self.executable(binary):
            if binary not in self.warned:
                self.warned.add(binary)
                print('提示：--%s 指定的 %s 不存在或不可执行，改为自动查找/安装'
                      % (name, binary), flush=True)
            binary = None
        if not binary:
            standard = '/usr/bin/' + name
            if self.path(standard).is_file() and os.access(self.path(standard), os.X_OK):
                binary = standard
        if not binary:
            binary = self.tool(name)
        if not binary and self.executable('/opt/mu300/ffmpeg/' + name):
            binary = '/opt/mu300/ffmpeg/' + name
        if not binary or not re.fullmatch(r'/[A-Za-z0-9_./-]+', binary):
            return None
        return binary

    def openwrt_release(self):
        """读取 OpenWrt 版本; 25.x 起 apk, 24.10 及更早 opkg。"""
        for path in ('/etc/openwrt_release', '/etc/os-release'):
            try:
                text = self.path(path).read_text(encoding='utf-8', errors='ignore')
            except (OSError, UnicodeDecodeError):
                continue
            match = re.search(r'(?:DISTRIB_RELEASE|VERSION_ID)\s*=\s*["\']?([0-9][0-9.]*)', text)
            if match:
                return match.group(1)
        return ''

    def package_manager(self):
        """按 OpenWrt 版本返回 (apk/opkg, 可执行路径, 版本号)。"""
        apk, opkg = self.tool('apk'), self.tool('opkg')
        version = self.openwrt_release()
        nums = re.findall(r'\d+', version)[:2] if version else []
        prefer_apk = None
        if nums:
            try:
                prefer_apk = int(nums[0]) * 100 + (int(nums[1]) if len(nums) > 1 else 0) >= 2500
            except ValueError:
                prefer_apk = None
        if prefer_apk is True:
            order = [('apk', apk), ('opkg', opkg)]
        elif prefer_apk is False:
            order = [('opkg', opkg), ('apk', apk)]
        else:
            order = [('apk', apk), ('opkg', opkg)]
        for kind, manager in order:
            if manager:
                return kind, manager, version
        return '', '', version

    def pkg_hint(self, packages):
        kind, manager, _version = self.package_manager()
        if kind == 'apk':
            return 'apk add ' + ' '.join(packages)
        if kind == 'opkg':
            return 'opkg install ' + ' '.join(packages)
        return 'apk add %s（25.12+）或 opkg install %s（24.10 及更早）' % (
            ' '.join(packages), ' '.join(packages))

    def package_install(self):
        """按固件版本选择 apk/opkg 安装 ffmpeg 与完整库; 装不上原样告诉用户。"""
        # apk 包的 post-install 是在 apk 事务内执行的, 此时再调用 apk 会等待同一把锁。
        # 依赖由 apk 包声明负责; 这里只报告失败, 让安装继续走静态 FFmpeg 或降级路径。
        if os.environ.get('TSF_INSTALL_NO_PKG') == '1':
            raise InstallError('apk 包安装阶段不重复调用包管理器；请确保 apk 依赖已安装 ffmpeg/ffprobe')
        kind, manager, version = self.package_manager()
        if not manager:
            raise InstallError('缺少 ffmpeg/ffprobe，且系统没有 apk/opkg；'
                               '请先安装 ffmpeg，或用 --ffmpeg/--ffprobe 指定绝对路径 '
                               '(F50 推荐 /usr/bin/ffmpeg)')
        print('OpenWrt %s，使用 %s 安装依赖' % (version or '版本未知', kind), flush=True)
        tried = []
        try:
            run([manager, 'update'], timeout=180)
        except InstallError as exc:
            print('软件源刷新失败（继续尝试安装）：%s' % exc, flush=True)
        for package in ('ffmpeg', 'libx264', 'libffmpeg-full'):
            command = [manager, 'add', package] if kind == 'apk' else [manager, 'install', package]
            print('正在安装 FFmpeg 依赖：%s' % ' '.join(command), flush=True)
            try:
                run(command, timeout=600)
            except InstallError as exc:
                tried.append('%s: %s' % (package, str(exc)[:100]))
                continue
            if not (self.resolve_binary('ffmpeg') and self.resolve_binary('ffprobe')):
                tried.append('%s 安装后仍找不到 ffmpeg/ffprobe' % package)
        if self.resolve_binary('ffmpeg') and self.resolve_binary('ffprobe'):
            return
        raise InstallError('自动安装 FFmpeg 失败：%s；请手动执行 `%s`，'
                           '或用 --ffmpeg /usr/bin/ffmpeg 指定'
                           % ('；'.join(tried), self.pkg_hint(('ffmpeg',))))

    def ffmpeg_caps(self, binary):
        """真实能力探测: 编码器列表很长, 必须整段搜索, 不能截断。"""
        def dump(flag):
            try:
                p = subprocess.run([binary, '-hide_banner', flag], stdin=subprocess.DEVNULL,
                                   capture_output=True, text=True, timeout=60, errors='replace')
                return (p.stdout or '') + (p.stderr or '')
            except Exception:
                return ''
        enc, dec = dump('-encoders'), dump('-decoders')
        filters, muxers = dump('-filters'), dump('-muxers')
        row = r'^\s*\S{6}\s+%s\s'
        caps = {'x264': bool(re.search(row % 'libx264', enc, re.M)),
                'v4l2': bool(re.search(row % 'h264_v4l2m2m', enc, re.M)),
                'hevc': bool(re.search(row % 'hevc', dec, re.M)),
                'scale': bool(re.search(r'^\s*\S+\s+scale\s', filters, re.M)),
                'subtitles': bool(re.search(r'^\s*\S+\s+subtitles\s', filters, re.M)),
                'mp4': bool(re.search(r'^\s*\S+\s+mp4\s', muxers, re.M))}
        # 多路拼接与字幕依赖这些滤镜, 缺一个就算构建不完整
        for name in ('scale', 'pad', 'fps', 'xstack', 'setsar', 'subtitles'):
            caps[name] = bool(re.search(r'^\s*\S+\s+' + name + r'\s', filters, re.M))
        return caps

    def ffmpeg_ok(self, binary):
        """完整构建的标准: 能解 HEVC(Tesla 原片)、能编 H.264、有 mp4 封装与全部必需滤镜。"""
        caps = self.ffmpeg_caps(binary)
        return (caps['hevc'] and (caps['x264'] or caps['v4l2']) and caps['mp4']
                and all(caps[name] for name in ('scale', 'pad', 'fps', 'xstack', 'setsar', 'subtitles'))), caps

    def deps_missing(self):
        """安装前自检: 缺 ffmpeg/ffprobe、HEVC 解码、H.264 编码或必需滤镜时返回 True。"""
        ffmpeg, ffprobe = self.resolve_binary('ffmpeg'), self.resolve_binary('ffprobe')
        if not (ffmpeg and ffprobe):
            return True
        ok, _caps = self.ffmpeg_ok(ffmpeg)
        return not ok

    def install_static_ffmpeg(self):
        """优先安装仓库随包的 aarch64 构建，全部校验通过后再替换系统文件。"""
        if platform.machine() not in ('aarch64', 'arm64'):
            raise InstallError('静态 FFmpeg 仅提供 aarch64 构建，当前架构为 %s' % platform.machine())
        target = self.path('/usr/bin')
        binary, probe = target / 'ffmpeg', target / 'ffprobe'
        if (binary.is_file() and os.access(binary, os.X_OK)
                and probe.is_file() and os.access(probe, os.X_OK)):
            ok, _caps = self.ffmpeg_ok(str(binary))
            if ok:
                return {'ffmpeg': str(binary), 'ffprobe': str(probe)}
        package = ffmpeg_package(self.source)
        archive = self.source / package['path'] if package else None
        if archive and archive.is_file():
            try:
                validate_ffmpeg_archive(archive, package)
                print('使用安装包内置 FFmpeg %s，无需联网下载' % package['version'], flush=True)
            except (OSError, InstallError) as exc:
                print('随包 FFmpeg 校验失败，将尝试下载：%s' % exc, flush=True)
                archive = None
        else:
            archive = None
        download_dir = None
        if archive is None:
            print('正在获取 aarch64 静态 FFmpeg（60 秒无进度自动切换备用地址）', flush=True)
            download_dir = Path(tempfile.mkdtemp(prefix='tsf-ff-', dir='/tmp'))
            archive = download_dir / 'ffmpeg.tar.xz'
            try:
                download_ffmpeg_archive(archive, 'tsf-install/1.0', package)
            except BaseException:
                shutil.rmtree(download_dir, ignore_errors=True)
                raise
        target.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix='.tsf-ff-stage-', dir=str(target)))
        backups, published = {}, []
        success = False
        try:
            found = {}
            with tarfile.open(archive, 'r:xz') as tar:
                for member in tar.getmembers():
                    name = PurePosixPath(member.name).name
                    if name not in ('ffmpeg', 'ffprobe'):
                        continue
                    if not member.isfile() or name in found:
                        raise InstallError('FFmpeg 包包含重复或非普通文件：' + name)
                    found[name] = member
                if set(found) != {'ffmpeg', 'ffprobe'}:
                    raise InstallError('FFmpeg 包必须同时包含 ffmpeg 和 ffprobe')
                required = sum(member.size for member in found.values())
                if shutil.disk_usage(target).free < required:
                    raise InstallError('/usr/bin 空间不足，暂存 FFmpeg 需要 %d MiB' % (required >> 20))
                for name, member in found.items():
                    source = tar.extractfile(member)
                    if source is None:
                        raise InstallError('无法读取 FFmpeg 包成员：' + name)
                    with source, (staging / name).open('xb') as out:
                        shutil.copyfileobj(source, out, 1024 * 1024)
                        out.flush()
                        os.fsync(out.fileno())
                    os.chmod(staging / name, 0o755)
            staged_ffmpeg = staging / 'ffmpeg'
            run([str(staged_ffmpeg), '-version'], timeout=30)
            run([str(staging / 'ffprobe'), '-version'], timeout=30)
            ok, caps = self.ffmpeg_ok(str(staged_ffmpeg))
            if not ok:
                raise InstallError('静态 FFmpeg 校验失败（HEVC=%s libx264=%s scale=%s mp4=%s）'
                                   % (caps['hevc'], caps['x264'], caps['scale'], caps['mp4']))
            for name in ('ffmpeg', 'ffprobe'):
                destination = target / name
                if os.path.lexists(destination):
                    backup = target / ('.' + name + '.tsf-old-' + secrets.token_hex(6))
                    if destination.is_symlink():
                        os.symlink(os.readlink(destination), backup)
                    else:
                        try:
                            os.link(destination, backup)
                        except OSError:
                            shutil.copy2(destination, backup)
                    backups[name] = backup
                os.replace(staging / name, destination)
                published.append(name)
            ok, caps = self.ffmpeg_ok(str(binary))
            if not ok:
                raise InstallError('安装后的 FFmpeg 能力复核失败')
            run([str(probe), '-version'], timeout=30)
            if package:
                state = self.path(FFMPEG_STATE)
                state.parent.mkdir(parents=True, exist_ok=True)
                temporary = state.with_name('.' + state.name + '.' + secrets.token_hex(6))
                try:
                    with temporary.open('x', encoding='utf-8') as out:
                        json.dump({'version': package['version'], 'sha256': package['sha256'],
                                   'ffmpeg': '/usr/bin/ffmpeg', 'ffprobe': '/usr/bin/ffprobe'}, out)
                        out.flush()
                        os.fsync(out.fileno())
                    os.chmod(temporary, 0o644)
                    temporary.replace(state)
                finally:
                    temporary.unlink(missing_ok=True)
            success = True
        except BaseException:
            for name in reversed(published):
                (target / name).unlink(missing_ok=True)
            for name, backup in backups.items():
                if os.path.lexists(backup):
                    os.replace(backup, target / name)
            raise
        finally:
            if success:
                for backup in backups.values():
                    backup.unlink(missing_ok=True)
            shutil.rmtree(staging, ignore_errors=True)
            if download_dir:
                shutil.rmtree(download_dir, ignore_errors=True)
        return {'ffmpeg': str(binary), 'ffprobe': str(probe)}

    def provision_ffmpeg(self):
        """随包静态构建优先，包管理器兜底；最终失败只降级，不拖垮程序安装。"""
        def paths():
            return {name: self.resolve_binary(name) or '' for name in ('ffmpeg', 'ffprobe')}

        def check(resolved):
            if not all(resolved.values()):
                return False, {}
            try:
                for binary in resolved.values():
                    run([binary, '-version'], timeout=30)
            except Exception:
                return False, {}
            return self.ffmpeg_ok(resolved['ffmpeg'])

        resolved = paths()
        ok, caps = check(resolved)
        errors = []
        if not ok:
            print('FFmpeg 缺失或能力不足，优先使用安装包内置的静态构建', flush=True)
            try:
                resolved = self.install_static_ffmpeg()
                ok, caps = check(resolved)
            except Exception as exc:
                errors.append('静态包: %s' % exc)
                print('随包/静态 FFmpeg 安装失败，尝试系统包管理器：%s' % exc, flush=True)
                resolved = paths()
        if not ok:
            try:
                self.package_install()
            except Exception as exc:
                errors.append('包管理器: %s' % exc)
                print('补充安装完整 FFmpeg 失败：%s' % exc, flush=True)
            resolved = paths()
            ok, caps = check(resolved)
        if not ok:
            # 降级前复核: 文件存在但 exec 不出来(缺库/ABI 不符)的路径要清掉,
            # 否则 preflight/网页会继续拿它执行, 报裸 FileNotFoundError。
            for name in ('ffmpeg', 'ffprobe'):
                if resolved.get(name) and not self.binary_runs(resolved[name]):
                    resolved[name] = ''
            labels = {'hevc': 'HEVC 解码', 'mp4': 'MP4 封装', 'scale': 'scale', 'pad': 'pad',
                      'fps': 'fps', 'xstack': 'xstack', 'setsar': 'setsar', 'subtitles': 'subtitles'}
            missing = [label for key, label in labels.items() if not caps.get(key)]
            if not (caps.get('x264') or caps.get('v4l2')):
                missing.insert(0, 'H.264 编码（libx264/h264_v4l2m2m）')
            for name in ('ffmpeg', 'ffprobe'):
                if not resolved.get(name):
                    missing.insert(0, name)
            self.ffmpeg_degraded = True
            print('警告：FFmpeg 仍不完整（%s）。%s\n'
                  '将继续安装云哨兵网页程序；HEVC 抽帧、转码或水印暂不可用，'
                  '以后可在网页一键修复或重跑 install.sh。'
                  % ('、'.join(dict.fromkeys(missing)) or '未知错误', '；'.join(errors)), flush=True)
            return resolved
        filters = run([resolved['ffmpeg'], '-hide_banner', '-filters'], timeout=60)
        for required in ('scale', 'pad', 'fps', 'xstack', 'setsar', 'subtitles'):
            if not re.search(r'\s' + required + r'\s', filters):
                raise InstallError('FFmpeg 缺少滤镜：%s。请用 `%s` 安装完整构建，'
                                   '或用 --ffmpeg /usr/bin/ffmpeg 指定'
                                   % (required, self.pkg_hint(('ffmpeg',))))
        enc = self.ffmpeg_caps(resolved['ffmpeg'])
        encoder = 'libx264' if enc['x264'] else 'h264_v4l2m2m'
        run([resolved['ffmpeg'], '-v', 'error', '-f', 'lavfi', '-i',
             'color=size=64x64:rate=1', '-frames:v', '1', '-c:v', encoder,
             '-f', 'null', '-'], timeout=120)
        return resolved

    def update_dependency_paths(self, resolved):
        """已安装设备只修依赖: 把 TSF_FFMPEG/TSF_FFPROBE 写回 conf, 不动录像和其他配置。"""
        conf = self.path(CONF)
        try:
            original = conf.read_text(encoding='utf-8')
        except OSError as exc:
            raise InstallError('读取 %s 失败：%s' % (CONF, exc)) from exc
        lines, seen = [], set()
        for line in original.splitlines():
            key = line.split('=', 1)[0].strip()
            if key in ('TSF_FFMPEG', 'TSF_FFPROBE'):
                seen.add(key)
                lines.append('%s=%s' % (key, resolved['ffmpeg' if key == 'TSF_FFMPEG' else 'ffprobe']))
            else:
                lines.append(line)
        for key, name in (('TSF_FFMPEG', 'ffmpeg'), ('TSF_FFPROBE', 'ffprobe')):
            if key not in seen:
                lines.append('%s=%s' % (key, resolved[name]))
        backup = self.backup_conf(conf)
        temporary = conf.with_name('.tsf-conf-' + secrets.token_hex(6))
        write(temporary, '\n'.join(lines) + '\n', 0o644)
        temporary.replace(conf)
        print('已更新 %s（备份 %s）' % (CONF, backup))

    def kernel_release(self):
        try:
            return self.path('/proc/sys/kernel/osrelease').read_text().strip()
        except OSError:
            return platform.release().strip()

    def default_interface(self):
        """从 /proc/net/route 读取默认路由网卡，用于立即设置 qdisc。"""
        try:
            rows = self.path('/proc/net/route').read_text().splitlines()[1:]
        except OSError:
            return ''
        for row in rows:
            fields = row.split()
            if len(fields) < 4 or fields[1] != '00000000':
                continue
            try:
                flags = int(fields[3], 16)
            except ValueError:
                continue
            if flags & 0x1:
                return fields[0]
        return ''

    def load_kernel_module(self, name, bundled_paths):
        """先 modprobe，再回退到随包的 .ko；返回空串表示成功，否则返回可读原因。"""
        detail = ''
        modprobe = self.tool('modprobe')
        if modprobe:
            try:
                run([modprobe, name], timeout=30)
                return ''
            except InstallError as exc:
                detail = str(exc)
        else:
            detail = '未找到 modprobe'
        insmod = self.tool('insmod')
        if insmod:
            for module in bundled_paths:
                if not module.is_file():
                    continue
                try:
                    run([insmod, str(module)], timeout=30)
                    return ''
                except InstallError as exc:
                    detail = str(exc)
        return detail

    def repair_kernel_modules(self):
        """按当前内核重新部署随包外置模块并加载；失败只提示，不阻断安装。

        只处理 vpu-runtime 自带的 VPU / BBR 模块，以及系统已有的文件系统模块；
        不会编译内核，也不会修改内核配置。
        """
        if driver_manager is None:
            print('提示：缺少 driver_manager.py，跳过内核模块检测', flush=True)
            return {}
        try:
            report = driver_manager.repair(
                sources=[self.source / 'vpu-runtime/ko', self.path(APP) / 'vpu-runtime/ko'],
                dest_dir=self.path(APP) / 'vpu-runtime/ko')
        except Exception as exc:  # noqa: BLE001 - 安装不能因驱动诊断中断
            print('提示：内核模块检测/修复失败（%s），安装继续' % exc, flush=True)
            return {}
        for action in report.get('actions') or []:
            print('驱动：%s' % action, flush=True)
        if report.get('ok'):
            print('内核模块检查通过：均为当前内核所需版本且已加载/内建。', flush=True)
        else:
            print('提示：内核模块未全部就绪（%s）；不影响程序安装，'
                  '可在网页「视频编解码 → 内核驱动」再次检测修复。'
                  % (report.get('msg') or '未知原因'), flush=True)
        return report

    def enable_bbr(self):
        """启用 BBR 是增强项：任何异常只提示，绝不影响安装结果。"""
        try:
            return self._enable_bbr()
        except Exception as exc:
            print('提示：启用 BBR 失败（%s），已跳过；安装继续' % exc, flush=True)
            return False

    def _enable_bbr(self):
        release = self.kernel_release()
        # 优先用安装包自带的 ko，避免依赖 /opt/tesla-sentry 已经就绪。
        ko_dirs = (self.source / 'vpu-runtime/ko', self.path(APP) / 'vpu-runtime/ko')
        detail = self.load_kernel_module('tcp_bbr', [d / 'tcp_bbr.ko' for d in ko_dirs])
        try:
            controls = self.path('/proc/sys/net/ipv4/tcp_available_congestion_control').read_text().split()
        except OSError:
            controls = []
        if 'bbr' not in controls:
            print('提示：当前内核 %s 没有可用的 tcp_bbr 模块，已跳过 BBR 启用（不影响安装）%s'
                  % (release, ('：' + detail) if detail else ''), flush=True)
            return False
        # fq 是 BBR 推荐的队列规则；模块或内核不支持时由下面的 tc 提示兜底。
        self.load_kernel_module('sch_fq', [d / 'sch_fq.ko' for d in ko_dirs])

        try:
            self.path('/proc/sys/net/ipv4/tcp_congestion_control').write_text('bbr\n')
        except OSError as exc:
            print('提示：设置 BBR 拥塞控制失败（%s），已跳过 BBR 启用（不影响安装）' % exc, flush=True)
            return False

        qdisc_note = ''
        tc = self.tool('tc')
        if tc:
            iface = self.default_interface()
            if iface:
                try:
                    run([tc, 'qdisc', 'replace', 'dev', iface, 'root', 'fq'], timeout=20)
                    qdisc_note = '已将 %s 的队列规则设为 fq' % iface
                except InstallError as exc:
                    qdisc_note = '设置 %s 的 fq 队列失败（%s）' % (iface, exc)
            else:
                qdisc_note = '未找到默认路由接口，暂未设置 fq'
        else:
            qdisc_note = '未找到 tc，暂未设置 fq'

        try:
            sysctl_dir = self.path('/etc/sysctl.d')
            sysctl_dir.mkdir(parents=True, exist_ok=True)
            self._replace_file(sysctl_dir / '99-tsf-bbr.conf',
                               '# Tesla Sentry: 启用 BBR 拥塞控制与 fq 队列（安装器写入）\n'
                               'net.core.default_qdisc = fq\n'
                               'net.ipv4.tcp_congestion_control = bbr\n', 0o644)
            # 随包模块不在 /lib/modules 时，开机/重连由 hotplug 先 insmod 再应用参数。
            hotplug_dir = self.path('/etc/hotplug.d/iface')
            hotplug_dir.mkdir(parents=True, exist_ok=True)
            self._replace_file(
                hotplug_dir / '99-tsf-bbr',
                '#!/bin/sh\n'
                '[ "$ACTION" = ifup ] || exit 0\n'
                'for m in tcp_bbr sch_fq; do\n'
                '    grep -qw "$m" /proc/modules 2>/dev/null && continue\n'
                '    [ -f /opt/tesla-sentry/vpu-runtime/ko/$m.ko ] && '
                'insmod /opt/tesla-sentry/vpu-runtime/ko/$m.ko 2>/dev/null\n'
                'done\n'
                'if grep -qw bbr /proc/sys/net/ipv4/tcp_available_congestion_control 2>/dev/null; then\n'
                '    echo bbr > /proc/sys/net/ipv4/tcp_congestion_control 2>/dev/null\n'
                '    echo fq > /proc/sys/net/core/default_qdisc 2>/dev/null\n'
                'fi\n'
                'case "$INTERFACE" in loopback|"") exit 0 ;; esac\n'
                'command -v tc >/dev/null 2>&1 && tc qdisc replace dev "$DEVICE" root fq 2>/dev/null\n'
                'exit 0\n', 0o755)
        except OSError as exc:
            print('提示：BBR 持久化配置写入失败（%s）；本次已生效，重启后可能失效' % exc, flush=True)
            print('BBR 已启用：拥塞控制 bbr；%s' % qdisc_note, flush=True)
            return True

        print('BBR 已启用：拥塞控制 bbr；%s；配置已写入 /etc/sysctl.d/99-tsf-bbr.conf，重启后自动生效'
              % qdisc_note, flush=True)
        return True

    def preflight(self):
        self.validate_options()
        if platform.system() != 'Linux' or platform.machine() != 'aarch64':
            raise InstallError('安装目标须为 aarch64 Linux F50')
        if os.geteuid() != 0:
            raise InstallError('请用 root 执行')
        # 硬件编码依赖 F50 的 5.4 内核与配套 VPU 模块；其他内核直接中止，
        # 且在加锁/写文件之前失败，不会留下半装状态。
        release = self.kernel_release()
        if not re.match(r'^5\.4(?:[.\-]|$)', release):
            raise InstallError('当前内核 %s 不是 5.4 系列；硬件编码需要 5.4 内核，安装已中止（未改动系统）'
                               % (release or '未知'))
        if not self.path('/etc/rc.common').is_file() or not self.path('/etc/init.d/cron').is_file():
            raise InstallError('需要 OpenWrt procd 与 cron；本安装器不安装系统固件')
        runtime_files = self.runtime_files()
        resolved = None
        # 正式安装/升级时自动补齐运行库, 不再要求用户手动加 --install-deps;
        # 预检(check)模式保持只读, 只在报告里提示缺少什么。
        repair = self.args.apply and (self.args.install_deps or self.deps_missing())
        if self.args.install_deps and not self.args.apply:
            print('提示：--install-deps 只在 --apply 时真正安装；检查模式不会改动系统', flush=True)
        if repair:
            # 先把 FFmpeg 配好再谈安装: 这不是"用到时才发现"的可选项
            resolved = self.provision_ffmpeg()
            print('%s：%s / %s' % ('FFmpeg 可用（能力不完整，安装继续）'
                                   if self.ffmpeg_degraded else 'FFmpeg 就绪',
                                   resolved.get('ffmpeg') or '不可用',
                                   resolved.get('ffprobe') or '不可用'), flush=True)
        state = self.existing_install()
        self.upgrade = state == 'upgrade'
        if state == 'same':
            if resolved:
                self.update_dependency_paths(resolved)
                try:
                    run([str(self.path('/etc/init.d/tesla-viewer')), 'restart'], timeout=90)
                    print('已重启 tesla-viewer；' +
                          ('FFmpeg 能力仍不完整，请联网后重新修复' if self.ffmpeg_degraded
                           else '缩略图与转码恢复'))
                except InstallError as exc:
                    print('重启服务失败，请手动执行 /etc/init.d/tesla-viewer restart：%s' % exc)
                self.repaired = True
            return False
        if self.upgrade:
            print('检测到已有安装：按升级方式替换程序，镜像、录像、账号与设置保留', flush=True)
        for name in ('blkid', 'flock', 'mount', 'umount', 'readlink', 'setsid'):
            if not self.tool(name):
                raise InstallError('缺少工具：' + name)
        run([self.python(), '-c',
             'import sys,ssl,fcntl,http.server,zipfile,threading; assert sys.version_info >= (3,11)'])
        if self.runtime:
            self.runtime_selftest()
        for dest, src in self.payload().items():
            if not src.is_file():
                raise InstallError('安装包缺少：' + str(src))
            if dest.endswith('.py'):
                compile(src.read_text(encoding='utf-8'), str(src), 'exec')
        mounted = self.data_mount_row()
        if not self.mount_ready(mounted):
            if self.args.apply and self.args.init_card:
                # 只有显式 --init-card 才会格式化并挂载; 默认安装不碰数据盘
                mounted = self.prepare_data_mount()
            else:
                mounted = None
                if self.args.apply:
                    print('提示：数据盘 %s 未以 ext4 读写挂载，安装不会自动挂载或格式化；'
                          '程序安装完成后由开机服务或网页「外置卡管理」挂载，'
                          '首次设置时会创建视频目录。需要在安装时初始化可加 --init-card。'
                          % self.args.data_mount, flush=True)
                else:
                    print('提示：数据盘 %s 尚未以 ext4 读写挂载；安装不会自动挂载，'
                          '请先在系统或网页「外置卡管理」中挂载。' % self.args.data_mount,
                          flush=True)
        uuid = ''
        if mounted is not None:
            if self.path(self.args.data_mount).is_symlink():
                raise InstallError('数据盘挂载路径不能是符号链接')
            uuid = run([self.tool('blkid'), '-o', 'value', '-s', 'UUID', mounted[0]]).strip()
            if not re.fullmatch(r'[A-Za-z0-9-]+', uuid):
                raise InstallError('无法读取数据盘 UUID')
            usage = shutil.disk_usage(self.path(self.args.data_mount))
            # 升级不新建镜像, 也不重新分配空间, 只做只读校验。
            # 全新安装同样不预建镜像或归档目录: 只确认数据盘有最基本的可用空间,
            # 具体容量与归档位置在首次打开网页时到「设置 → 存储分配」里完成。
            if not self.upgrade and usage.free < 256 * 1024 * 1024:
                raise InstallError('数据盘至少需要 256 MiB 空闲空间，用于日志与首次设置')
        else:
            # 未挂载时仍按设备读取 UUID 写入配置, 供开机服务稍后挂载; 读不到就留空由网页设置。
            device = self.card_device()
            if device and self.tool('blkid'):
                try:
                    uuid = run([self.tool('blkid'), '-o', 'value', '-s', 'UUID', device]).strip()
                except InstallError:
                    uuid = ''
            if uuid and not re.fullmatch(r'[A-Za-z0-9-]+', uuid):
                uuid = ''
        package = ffmpeg_package(self.source)
        app_bytes = (sum(info['size'] for info in runtime_files.values()) + 128 * 1024 * 1024
                     + (package['size'] if package else 0))
        try:
            opt_free = shutil.disk_usage(self.path('/opt')).free
        except OSError:
            # 部分精简固件没有 /opt；安装时会创建，空间按根文件系统判断。
            opt_free = shutil.disk_usage(self.path('/')).free
        if opt_free < app_bytes:
            raise InstallError('/opt 至少需要 %d MiB 空闲空间' % ((app_bytes + (1 << 20) - 1) >> 20))
        gadgets = list(self.path('/sys/kernel/config/usb_gadget').glob('*/configs'))
        if len(gadgets) != 1:
            raise InstallError('需要固件预先建立唯一 USB Gadget；请先完成固件 USB 配置')
        gadget = gadgets[0].parent
        configs = [p.name for p in gadgets[0].iterdir() if p.is_dir()]
        controllers = [p.name for p in self.path('/sys/class/udc').iterdir()]
        bound = (gadget / 'UDC').read_text().strip()
        if len(configs) != 1 or not controllers or (not bound and len(controllers) != 1):
            raise InstallError('USB 配置或控制器不唯一；请先在固件中选择正确的 USB Device 控制器')
        udc = bound or controllers[0]
        if udc not in controllers:
            raise InstallError('USB 控制器不可用')
        if not self.upgrade and any(gadget.glob('functions/mass_storage*')):
            raise InstallError('USB 已存在 mass_storage 功能；保留现有导出，停止安装')
        # Do not load modules or mount configfs during a check.
        supported = self.path('/proc/filesystems').read_text().split()
        if 'exfat' not in supported or 'configfs' not in supported:
            raise InstallError('内核须预先启用 exFAT 和 configfs')
        mass_storage = self.path('/sys/module/usb_f_mass_storage').exists()
        if not mass_storage:
            import gzip
            config = self.path('/proc/config.gz')
            if config.is_file():
                with gzip.open(config, 'rt') as stream:
                    mass_storage = 'CONFIG_USB_F_MASS_STORAGE=y' in stream.read()
        if not mass_storage:
            raise InstallError('未确认 USB mass storage 支持；请先加载匹配内核的 usb_f_mass_storage')
        losetup = self.tool('losetup')
        if not losetup and self.path('/opt/mu300/busybox-bin/losetup').is_file():
            losetup = '/opt/mu300/busybox-bin/losetup'
        if not losetup:
            raise InstallError('缺少可执行的 losetup')
        loop = run([losetup, '-f']).strip()
        if not re.fullmatch(r'/dev/loop[0-9]+', loop):
            raise InstallError('没有可用 loop 设备')
        self.device = dict(uuid=uuid, gadget='/' + gadget.relative_to(self.root).as_posix(),
                           gadget_config=configs[0], udc=udc, losetup=losetup, loop=loop)
        for name in ('ffmpeg', 'ffprobe'):
            binary = (resolved or {}).get(name) or self.resolve_binary(name)
            if binary and not self.binary_runs(binary):
                if not self.ffmpeg_degraded:
                    raise InstallError('%s 无法执行（%s）：文件缺失、无执行权限或缺少依赖库；'
                                       '请执行 `%s`，或用 --%s 指定可用的绝对路径'
                                       % (name, binary, self.pkg_hint(('ffmpeg',)), name))
                print('警告：%s 不可执行（%s），安装继续' % (name, binary), flush=True)
                binary = None
            if not binary:
                if not self.ffmpeg_degraded:
                    raise InstallError('缺少 %s；请执行 `%s`，或用 --%s /usr/bin/%s 指定 '
                                       '（--apply 安装时会自动尝试安装）'
                                       % (name, self.pkg_hint(('ffmpeg',)), name, name))
                self.device[name] = ''
                print('警告：%s 暂不可用，安装继续' % name, flush=True)
                continue
            self.device[name] = binary
        if not all(self.device.get(name) for name in ('ffmpeg', 'ffprobe')):
            print('警告：FFmpeg/ffprobe 不完整，本次跳过媒体能力自检；安装后可从网页修复', flush=True)
        else:
            filters = run([self.device['ffmpeg'], '-hide_banner', '-filters'])
            missing_filters = [name for name in ('scale', 'pad', 'fps', 'xstack', 'setsar', 'subtitles')
                               if not re.search(r'\s' + name + r'\s', filters)]
            if missing_filters:
                if not self.ffmpeg_degraded:
                    raise InstallError('FFmpeg 缺少滤镜：' + '、'.join(missing_filters))
                print('警告：FFmpeg 缺少滤镜 %s；安装继续，相关转码/水印功能暂不可用'
                      % '、'.join(missing_filters), flush=True)
            caps = self.ffmpeg_caps(self.device['ffmpeg'])
            encoder = 'libx264' if caps['x264'] else ('h264_v4l2m2m' if caps['v4l2'] else '')
            if not encoder and not self.ffmpeg_degraded:
                raise InstallError('FFmpeg 缺少 H.264 编码器（libx264 或 h264_v4l2m2m）；'
                                   '请执行 `%s`（--apply 安装时会自动补装完整构建）'
                                   % self.pkg_hint(('ffmpeg', 'libx264')))
            print('FFmpeg H.264 编码器：%s；HEVC 解码：%s'
                  % (encoder or '不可用', '可用' if caps['hevc'] else '缺失（抽帧/转码暂不可用）'),
                  flush=True)
            if encoder:
                run([self.device['ffmpeg'], '-v', 'error', '-f', 'lavfi', '-i',
                     'color=size=64x64:rate=1', '-frames:v', '1', '-c:v', encoder,
                     '-f', 'null', '-'])
            elif self.ffmpeg_degraded:
                print('警告：没有 H.264 编码器，本次跳过编码自检；安装后可联网重新修复', flush=True)
        if not self.upgrade:
            with socket.socket() as probe:
                try:
                    probe.bind(('0.0.0.0', self.args.port))
                except OSError as exc:
                    raise InstallError('端口不可用：%s' % self.args.port) from exc
        for value in self.device.values():
            if value and not re.fullmatch(r'[A-Za-z0-9_./-]+', value):
                raise InstallError('设备路径或标识包含不支持的字符')
        return True

    def install(self):
        if not self.preflight():
            print('依赖已修复并重启服务，录像、凭据与容量设置未改动。' if self.repaired
                  else '相同版本已安装，未改动配置、凭据、录像或服务。')
            return False
        lock = self.path('/tmp/tsf-install.lock')
        try:
            lock.mkdir()
        except FileExistsError as exc:
            raise InstallError('另一安装任务正在执行，或上次中断留下 /tmp/tsf-install.lock') from exc
        created = []
        stages = []
        cron_path = self.path('/etc/crontabs/root')
        old_cron = None
        old_cron_mode = 0o600
        cron_changed = False
        try:
            old_cron = cron_path.read_bytes() if cron_path.exists() else None
            old_cron_mode = cron_path.stat().st_mode & 0o777 if cron_path.exists() else 0o600
            # Recheck under the install lock before publishing any files.
            state = self.existing_install()
            if state == 'same':
                return False
            if state == 'upgrade':
                self.upgrade_in_place(old_cron, old_cron_mode)
                return True
            # 全新设备可能没有 /opt；先建好父目录，再在里面暂存程序。
            try:
                self.path('/opt').mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise InstallError('无法创建 %s 的父目录：%s' % (APP, exc)) from exc
            app_stage = Path(tempfile.mkdtemp(prefix='.tsf-app-', dir=self.path('/opt')))
            stages.append(app_stage)
            os.chmod(app_stage, 0o755)
            # 数据盘未挂载时不创建视频目录: 安装器不自动挂载, 由开机服务/网页挂载后首次设置创建
            data_stage = None
            if self.mount_ready(self.data_mount_row()):
                data_stage = Path(tempfile.mkdtemp(prefix='.tsf-data-',
                                                   dir=self.path(self.args.data_mount)))
                stages.append(data_stage)
                os.chmod(data_stage, 0o755)
            self.install_runtime(app_stage)
            for dest, src in self.payload().items():
                if dest.startswith(APP + '/'):
                    target = app_stage / PurePosixPath(dest).relative_to(APP)
                    install_payload(src, target)
            password = ''  # 首次打开网页时引导设置新密码
            write(app_stage / 'auth.conf', 'user=admin\npass=%s\nsecret=%s\nttl=2592000\n' %
                  (password, secrets.token_hex(32)), 0o600)
            write(app_stage / 'settings.json', '{"auto_update": false}\n', 0o600)
            # 全新安装不生成镜像、不预建归档目录: 由网页「存储分配」首次设置时创建
            if data_stage is not None:
                (data_stage / 'logs').mkdir()
            env = os.environ.copy()
            env.update(TSF_ARCHIVE=str((data_stage or app_stage) / 'archive-ota-check'),
                       TSF_AUTH_FILE=str(app_stage / 'auth.conf'),
                       TSF_SETTINGS=str(app_stage / 'settings.json'))
            run([self.python(), '-B', str(app_stage / 'sentry-viewer.py'), '--ota-check'], env=env)
            write(app_stage / MARKER, json.dumps({'files': self.source_hashes(),
                  'options': self.options_record()}, indent=2) + '\n')
            self._fsync_tree(app_stage)
            if data_stage is not None:
                data_stage.rename(self.path(self.data_home))
                created.append(self.path(self.data_home))
            app_stage.rename(self.path(APP))
            self._fsync_dir(app_stage.parent)
            created.append(self.path(APP))
            self.install_apk_key()
            # Exclusive creates protect against unexpected files appearing after preflight.
            for dest, src in self.payload().items():
                if dest.startswith('/etc/init.d/'):
                    target = self.path(dest)
                    write(target, src.read_text(encoding='utf-8'), 0o755, created)
            target = self.path(CONF)
            # 升级场景: 旧 conf 存在时先备份一份用于回滚, 再读旧值合并到新配置
            old_conf_text = None
            if target.exists():
                backup = self.backup_conf(target)
                print('旧配置已备份 -> %s  (回滚: cp %s %s)' % (backup, backup, target))
                old_conf_text = target.read_text(encoding='utf-8')
            write(target, self.configuration(old_conf_text=old_conf_text), created=created)
            # tsf-mount 负责挂卡并拉起各服务; tesla-viewer 另加 S99 自启链接,
            # 即使 tsf-mount 因配置/卡异常提前退出, 网页也能起来
            for name, service in (('S08tsf-mount', 'tsf-mount'), ('K99tsf-mount', 'tsf-mount'),
                                  ('S99tesla-viewer', 'tesla-viewer'),
                                  ('K10tesla-viewer', 'tesla-viewer')):
                link = self.path('/etc/rc.d/' + name)
                link.symlink_to('../init.d/' + service)
                created.append(link)
            cron_new = self.cron_text((old_cron or b'').decode('utf-8'))
            if (cron_path.read_bytes() if cron_path.exists() else None) != old_cron:
                raise InstallError('安装期间定时任务被其他程序修改，停止发布')
            # Replace atomically so cron never reads half a block.
            temporary = cron_path.with_name('.tsf-cron-' + secrets.token_hex(6))
            write(temporary, cron_new, old_cron_mode, created)
            temporary.replace(cron_path)
            cron_changed = True
            # OpenWrt cron observes the crontab directory without a restart.
        except BaseException:
            if cron_changed:
                if old_cron is None:
                    cron_path.unlink()
                else:
                    cron_path.write_bytes(old_cron)
                    os.chmod(cron_path, old_cron_mode)
            for path in reversed(created):
                if path.is_symlink() or path.is_file():
                    path.unlink()
                elif path.is_dir():
                    shutil.rmtree(path)
            raise
        finally:
            for path in stages:
                if path.exists():
                    shutil.rmtree(path)
            lock.rmdir()
        self.repair_kernel_modules()
        self.enable_bbr()
        print('安装完成。账号 admin；默认密码为空，首次打开网页请按提示设置新密码。')
        print('全新安装未创建车机镜像，也未预设归档区位置。')
        if not self.mount_ready(self.data_mount_row()):
            print('数据盘尚未挂载，安装器没有自动挂载；请先挂载 %s（开机服务或网页「外置卡管理」），'
                  '再打开网页完成首次设置。' % self.args.data_mount)
        print('请打开 http://<F50-IP>:%s → 设置 → 存储分配，按向导设置并创建车机 U 盘。' % self.args.port)
        print('启动命令：/etc/init.d/tsf-mount start；网页端口：%s' % self.args.port)
        return True

    @staticmethod
    def _fsync_dir(path):
        """目录项也落盘；断电重启后 rename 出来的文件才不会变成 0 字节。"""
        try:
            fd = os.open(path, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            pass

    def _fsync_tree(self, root):
        for base, _dirs, _files in os.walk(root):
            self._fsync_dir(base)

    def copy_durable(self, source, target, mode, size=None, sha256=None):
        """复制随包运行库并 fsync，再按 manifest 校验大小/哈希。

        不能直接用 shutil.copyfile：它不保证数据落盘，安装后立刻断电/重启时，
        Python 标准库会留下大量 0 字节文件，表现为服务反复 respawn 但网页打不开。
        """
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name('.' + target.name + '.tsf-copy-' + secrets.token_hex(4))
        digest = hashlib.sha256()
        try:
            with source.open('rb') as src, temporary.open('xb') as out:
                while True:
                    chunk = src.read(1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                    digest.update(chunk)
                out.flush()
                os.fsync(out.fileno())
            if size is not None and temporary.stat().st_size != size:
                raise InstallError('离线运行库复制不完整：%s' % source.name)
            if sha256 is not None and digest.hexdigest() != sha256:
                raise InstallError('离线运行库复制校验失败：%s' % source.name)
            os.chmod(temporary, mode)
            temporary.replace(target)
            self._fsync_dir(target.parent)
        finally:
            temporary.unlink(missing_ok=True)

    def install_runtime(self, dest_root):
        if not self.runtime:
            return
        runtime_dir = dest_root / 'runtime'
        for name, info in self.runtime_files().items():
            self.copy_durable(self.runtime / name, runtime_dir / name,
                              info['mode'], info['size'], info['sha256'])
        manifest = self.runtime / 'manifest.json'
        raw = manifest.read_bytes()
        self.copy_durable(manifest, runtime_dir / 'manifest.json', 0o644,
                          len(raw), hashlib.sha256(raw).hexdigest())
        self._fsync_tree(runtime_dir)

    @staticmethod
    def _replace_file(path, content, mode=0o644):
        """原子替换已有文件：同目录写临时文件再 rename，服务不会读到半截内容。"""
        temporary = path.with_name('.' + path.name + '.tsf-' + secrets.token_hex(6))
        with temporary.open('x', encoding='utf-8', newline='\n') as stream:
            os.chmod(temporary, mode)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)

    @staticmethod
    def backup_conf(conf):
        """配置只保留一份备份 /etc/tesla-sentry.conf.bak，顺手清掉历史时间戳备份。"""
        backup = conf.with_name(conf.name + '.bak')
        if conf.exists():
            shutil.copy2(conf, backup)
        for pattern in (conf.name + '.bak-*', conf.name + '.bak.*'):
            for old in conf.parent.glob(pattern):
                if old == backup:
                    continue
                try:
                    old.unlink()
                except OSError:
                    pass
        return backup

    def upgrade_in_place(self, old_cron, old_cron_mode):
        """老版本原地升级：只替换程序、离线运行环境与启动脚本。

        镜像、归档录像、auth.conf、settings.json、通知配置、品牌/字体等目录全部保留，
        视频路径沿用旧 conf，不会因为参数默认值变化把归档改到别的挂载点。
        """
        app = self.path(APP)
        conf_path = self.path(CONF)
        cron_path = self.path('/etc/crontabs/root')
        stamp = time.strftime('%Y%m%d-%H%M%S')
        backup = app.with_name(app.name + '.bak-' + stamp)
        conf_backup = None
        cron_changed = False
        swapped = False
        app.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix='.tsf-upgrade-', dir=app.parent))
        old_conf_text = conf_path.read_text(encoding='utf-8') if conf_path.is_file() else None
        old = self._parse_old_conf(old_conf_text)
        video_root = collapse_dup_sentry(old.get('TSF_VIDEO_ROOT') or '')
        if not video_root and old.get('TSF_ARCHIVE'):
            video_root = collapse_dup_sentry(str(Path(old['TSF_ARCHIVE']).parent))
        if not video_root:
            video_root = self.data_home
        image = collapse_dup_sentry(old.get('TSF_IMG') or video_root + '/teslacam.img')
        archive = collapse_dup_sentry(old.get('TSF_ARCHIVE') or video_root + '/archive')
        if not self.path(image).is_file():
            # 全新安装尚未在网页里创建镜像; 原地升级继续, 不阻止程序更新
            print('提示：当前还没有车机镜像，升级后可在网页「存储分配」里创建', flush=True)
        # /opt/tesla-sentry 可能因为上次异常升级、手工清理或失效符号链接而不存在；
        # 此时仍按升级处理配置与数据，但程序目录从空白重建，不能直接 copytree。
        app_ok = app.is_dir()
        if not app_ok:
            print('提示：%s 不存在或不是有效目录，将重建程序目录（配置与录像保留）' % APP, flush=True)
            if os.path.lexists(app):
                try:
                    app.unlink()
                except OSError as exc:
                    raise InstallError('无法清理无效的 %s：%s' % (APP, exc)) from exc
        try:
            if app_ok:
                # 以现有目录为底复制(排除可再生的 cache 与 runtime)，保留账号、设置与上传素材
                shutil.copytree(app, staging, symlinks=True, dirs_exist_ok=True,
                                ignore=shutil.ignore_patterns('cache', 'runtime', 'vendor'))
            (staging / 'cache').mkdir(exist_ok=True)
            os.chmod(staging, 0o755)
            if self.runtime:
                self.install_runtime(staging)
            else:
                # 从 GitHub 源码包升级时没有 runtime/: 保留设备上已有的离线运行库,
                # 否则 Python/ffmpeg 会被一起删掉, 升级后服务起不来。
                existing_runtime = app / 'runtime'
                if existing_runtime.is_dir():
                    shutil.copytree(existing_runtime, staging / 'runtime', symlinks=True)
                    print('保留现有离线运行库: %s' % existing_runtime, flush=True)
            for dest, src in self.payload().items():
                if dest.startswith(APP + '/'):
                    target = staging / PurePosixPath(dest).relative_to(APP)
                    install_payload(src, target)
            if not (staging / 'auth.conf').is_file():
                if app_ok:
                    # 老用户删除 auth.conf 是主动关闭认证，升级时不能重新打开或强制首次设置。
                    print('提示：未检测到 auth.conf，保留免登录状态；可在网页「账号」中设置密码。')
                else:
                    # 程序目录已缺失，账号文件无法保留；重建并强制首次设置密码，避免无认证启动。
                    write(staging / 'auth.conf',
                          'user=admin\npass=\nsecret=%s\nttl=2592000\n' % secrets.token_hex(32), 0o600)
                    print('程序目录缺失，已重建账号配置；首次打开网页请设置新密码。', flush=True)
            if not (staging / 'settings.json').is_file():
                (staging / 'settings.json').write_text('{"auto_update": false}\n',
                                                       encoding='utf-8', newline='\n')
                os.chmod(staging / 'settings.json', 0o600)
            self._replace_file(staging / MARKER, json.dumps({'files': self.source_hashes(),
                  'options': self.options_record()}, indent=2) + '\n')
            self._fsync_tree(staging)
            env = os.environ.copy()
            env.update(TSF_ARCHIVE=archive,
                       TSF_AUTH_FILE=str(staging / 'auth.conf'),
                       TSF_SETTINGS=str(staging / 'settings.json'))
            run([self.python(), '-B', str(staging / 'sentry-viewer.py'), '--ota-check'], env=env)
            if app_ok:
                app.rename(backup)
            try:
                staging.rename(app)
                self._fsync_dir(app.parent)
            except BaseException:
                if app_ok and backup.exists():
                    backup.rename(app)
                raise
            swapped = True
            self.install_apk_key()
            for dest, src in self.payload().items():
                if dest.startswith('/etc/init.d/'):
                    self._replace_file(self.path(dest), src.read_text(encoding='utf-8'), 0o755)
            for name in ('S08tsf-mount', 'K99tsf-mount'):
                target = self.path('/etc/rc.d/' + name)
                if not os.path.lexists(target):
                    target.symlink_to('../init.d/tsf-mount')
            for name in ('S99tesla-viewer', 'K10tesla-viewer'):
                target = self.path('/etc/rc.d/' + name)
                if not os.path.lexists(target):
                    target.symlink_to('../init.d/tesla-viewer')
            if conf_path.exists():
                conf_backup = self.backup_conf(conf_path)
            self._replace_file(conf_path, self.configuration(old_conf_text=old_conf_text, upgrade=True))
            cron_new = self.cron_text((old_cron or b'').decode('utf-8'))
            if (cron_path.read_bytes() if cron_path.exists() else None) != old_cron:
                raise InstallError('安装期间定时任务被其他程序修改，停止发布')
            self._replace_file(cron_path, cron_new, old_cron_mode)
            cron_changed = True
            if app_ok:
                # 备份只留程序，旧缓存与 FFmpeg 大文件随备份释放，不在卡上多占一份
                shutil.rmtree(backup / 'cache', ignore_errors=True)
                shutil.rmtree(backup / 'vendor', ignore_errors=True)
        except BaseException:
            if swapped:
                if app.exists():
                    shutil.rmtree(app, ignore_errors=True)
                if backup.exists():
                    backup.rename(app)
            if conf_backup and conf_backup.exists():
                shutil.copy2(conf_backup, conf_path)
            if cron_changed:
                if old_cron is None:
                    if cron_path.exists():
                        cron_path.unlink()
                else:
                    cron_path.write_bytes(old_cron)
                    os.chmod(cron_path, old_cron_mode)
            raise
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
        if app_ok:
            print('升级完成，旧程序已备份到 %s' % backup)
            print('若升级后网页打不开，可执行 `sudo ./install.sh rollback` 命令行回滚')
        else:
            print('升级完成，程序目录已重建（原目录不存在，无旧程序备份）')
        if conf_backup:
            print('旧配置已备份到 %s' % conf_backup)
        for service in ('tesla-live', 'tesla-viewer'):
            script = str(self.path('/etc/init.d/' + service))
            try:
                run([script, 'running'], timeout=15)
                run([script, 'restart'], timeout=90)
                print('已重启 %s' % service)
            except InstallError as exc:
                print('提示：%s 未运行或重启失败（%s），可稍后手动启动' % (service, exc))
        self.repair_kernel_modules()
        self.enable_bbr()

    def rollback(self):
        """命令行回滚: 恢复最近一次 install 原地升级前的程序目录与配置备份。

        启动不起来时可以 SSH 上设备执行 `./install.sh rollback`，无需网页。
        """
        app = self.path(APP)
        if os.geteuid() != 0:
            raise InstallError('请用 root 执行回滚')
        backups = sorted(self.path('/opt').glob('tesla-sentry.bak-*'), key=lambda p: p.name)
        if not backups:
            raise InstallError('没有可回滚的程序备份（只有 install 原地升级会生成 '
                               '%s.bak-时间 目录）' % APP)
        backup = backups[-1]
        if not (backup / 'sentry-viewer.py').is_file():
            raise InstallError('备份目录不完整：%s' % backup)
        print('回滚目标：%s' % backup, flush=True)
        stamp = time.strftime('%Y%m%d-%H%M%S')
        broken = app.with_name(app.name + '.broken-' + stamp)
        if app.exists():
            app.rename(broken)
        try:
            backup.rename(app)
        except BaseException:
            if broken.exists() and not app.exists():
                broken.rename(app)
            raise
        try:
            run([self.python(), '-B', str(app / 'sentry-viewer.py'), '--ota-check'], timeout=120)
        except InstallError as exc:
            print('提示：备份程序自检警告（%s），继续恢复' % exc)
        conf = self.path(CONF)
        conf_backup = conf.with_name(conf.name + '.bak')
        if conf_backup.is_file():
            shutil.copy2(conf_backup, conf)
            print('配置已恢复自 %s' % conf_backup)
        for service in ('tesla-live', 'tesla-viewer'):
            script = str(self.path('/etc/init.d/' + service))
            try:
                run([script, 'running'], timeout=15)
                run([script, 'restart'], timeout=90)
                print('已重启 %s' % service)
            except InstallError as exc:
                print('提示：%s 未运行或重启失败（%s）' % (service, exc))
        print('回滚完成，已恢复上一版程序与配置。')
        print('确认新版可用后如需恢复：rm -rf %s；如需回到新版：mv %s %s' % (broken, broken, app))

    def start(self):
        # Installation remains intact if startup fails; no blind reinstall or USB rollback.
        # 数据卡未就绪时 tsf-mount / tesla-live 会按设计返回非 0, 不能当成安装失败;
        # 真正的判断标准是网页能否访问, 旧实现因此把「没插卡的全新安装」误报成启动失败。
        for command in (['/etc/init.d/tsf-mount', 'start'],
                        ['/etc/init.d/tesla-viewer', 'start']):
            try:
                run(command, timeout=120)
            except InstallError as exc:
                print('提示：%s（继续检查网页是否可访问）' % exc, flush=True)
        try:
            run(['/etc/init.d/tesla-live', 'running'])
            print('实时同步服务已启动。')
        except InstallError:
            print('提示：实时同步服务未启动（数据卡未就绪或未挂载时属正常）。')
        expected = self.data_home + '/teslacam.img'
        lun = self.path(self.device['gadget']) / 'functions/mass_storage.0/lun.0/file'
        # 全新安装还没有镜像: 此时不校验 USB 绑定, 等网页首次设置创建镜像后再自动导出
        if os.path.isfile(expected) and lun.read_text().strip() != expected:
            raise InstallError('启动后 USB 镜像绑定校验失败；安装文件已保留')
        for attempt in range(20):
            try:
                with urllib.request.urlopen('http://127.0.0.1:%s/login' % self.args.port, timeout=2) as response:
                    if response.status == 200:
                        print('查看器、同步服务与 USB 镜像绑定检查通过。')
                        return
            except (OSError, urllib.error.URLError):
                pass
            time.sleep(1)
        # 网页没起来时直接附上最近的启动日志, 不用再让用户 SSH 翻 logread
        try:
            tail = run(['sh', '-c', "logread | grep -Ei 'tesla-viewer|tsf-mount|sentry' | tail -n 20 || true"],
                       timeout=30)
        except InstallError:
            tail = ''
        raise InstallError('查看器启动检查超时；安装文件已保留。最近日志：\n%s' % (tail.strip() or '（无相关日志）'))


def main(argv=None):
    installer = Installer(Path(__file__).resolve().parents[1], arguments(argv))
    try:
        if installer.args.rollback:
            installer.rollback()
            return 0
        if installer.args.apply:
            installed = installer.install()
            # 原地升级已重启服务, 不再跑全新安装的启动校验(镜像路径可能沿用旧配置)
            if installed and installer.args.start and not installer.upgrade:
                installer.start()
        elif installer.preflight():
            print('检查通过。全新安装不会预建镜像或归档目录；安装时会自动初始化 TF 卡（如需要），'
                  '安装后在网页「设置 → 存储分配」完成首次设置。')
        else:
            print('相同版本已安装，未改动设备。')
        return 0
    except (InstallError, OSError, UnicodeError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print('安装未完成：%s' % exc, file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
