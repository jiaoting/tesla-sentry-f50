"""Recreate an empty exFAT image with power-loss recovery markers.

调整/格式化会清空车机 U 盘内容。为了在断电时仍能回到一个可用的镜像，这里
不再「先删旧镜像再重建」，而是：

1. 写入 ``.resize-state`` 标记，断开车机导出；
2. 在新文件 ``.resize-new`` 里创建并校验空白 exFAT；
3. 把旧镜像硬链接为 ``.resize-backup``（同一 inode，不复制录像数据）；
4. 原子替换 ``.resize-new`` -> 正式镜像，重新导出；
5. 成功后删除备份与标记。

任何一步掉电，下次启动由 :func:`recover_interrupted_resize` 处理：
备份有效就恢复备份（保留旧录像），正式镜像有效就清理残骸，两者都无效才
提示人工处理。恢复过程只做非破坏性操作。
"""
import errno
import os
from pathlib import Path
import subprocess
import sys
import time

from storage_allocation import GIB, sync_directory

# configfs 写入会因平台 USB 看门狗/控制器重新注册而短暂失败 (ENODEV/EBUSY/EAGAIN),
# 这些是瞬时错误, 重试几秒基本都能过; 其它错误立刻上报, 不要盖住真实原因。
TRANSIENT = (errno.ENODEV, errno.EBUSY, errno.EAGAIN, errno.ENOENT)
RETRY_DELAY = float(os.environ.get('TSF_RESIZE_DELAY', '0.4'))
BIND_TRIES = 6


class ResizeError(RuntimeError):
    def __init__(self, message, needs_recovery=False):
        super().__init__(message)
        self.needs_recovery = needs_recovery


def command(args, label=None, timeout=300):
    result = subprocess.run([str(arg) for arg in args], capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        detail = (result.stderr or result.stdout or '').strip()[-200:]
        raise ResizeError('%s 失败：%s' % (label or args[0], detail))
    return result.stdout.strip()


def pending_recovery(image):
    return any(Path(str(image) + suffix).exists() for suffix in ('.resize-state', '.resize-new', '.resize-backup'))


def write_retry(target, value, attempts=8, delay=None):
    """写 configfs 属性, 瞬时错误等一会儿再试 (控制器重新注册时就是 ENODEV)。"""
    delay = RETRY_DELAY if delay is None else delay
    last = None
    for index in range(attempts):
        try:
            target.write_text(value, encoding='utf-8')
            return
        except OSError as exc:
            last = exc
            if exc.errno not in TRANSIENT:
                raise
            if index + 1 < attempts:
                time.sleep(delay)
    raise last


def read_attr(target):
    try:
        return target.read_text().strip()
    except OSError:
        return ''


def bind_controller(binding, udc):
    """A platform USB watchdog may already have rebound the same controller.

    写入 UDC 时若控制器正被平台摘掉会报 ENODEV, 这不是终局: 每次写完都回读一次,
    只要已经是目标值就算成功; 瞬时错误重试 BIND_TRIES 轮再放弃。"""
    last = None
    for attempt in range(BIND_TRIES):
        fatal = None
        try:
            write_retry(binding, udc + '\n', attempts=2)
        except OSError as exc:
            last = exc
            if exc.errno not in TRANSIENT:     # 不是瞬时错误, 重试也没用
                fatal = exc
        if read_attr(binding) == udc:          # 写完回读: 看门狗抢先绑好也算成功
            return
        if fatal is not None:
            break
        if attempt + 1 < BIND_TRIES:
            time.sleep(RETRY_DELAY)
    raise ResizeError('USB 控制器绑定失败：%s' % (last or 'UDC 未就绪'))


def attach(lun, image):
    write_retry(lun, str(image) + '\n')
    if read_attr(lun) != str(image):
        raise ResizeError('录像镜像绑定失败')


def remove_retry(path, attempts=12, delay=0.5):
    """删除旧镜像/残骸; 刚解绑时可能还被旧句柄短暂占用, EBUSY 时多等一会儿。"""
    path = Path(path)
    last = None
    busy_errors = (errno.EBUSY, errno.EPERM, errno.EACCES, getattr(errno, 'ETXTBSY', 26))
    for index in range(attempts):
        try:
            path.unlink()
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            last = exc
            if exc.errno not in busy_errors or index + 1 >= attempts:
                raise
            time.sleep(delay)
    raise last


def _is_valid_exfat_file(path):
    """只校验 exFAT 引导签名；用于区分「完整镜像」与「断电留下的半成品」。"""
    try:
        with open(path, 'rb') as stream:
            header = stream.read(11)
        return len(header) >= 11 and header[3:11] == b'EXFAT   '
    except OSError:
        return False


def _try_reexport(gadget, udc, image):
    """恢复后尽力把镜像重新交给车机；失败由调用方/网页再处理。"""
    if not gadget or not udc or not Path(image).is_file():
        return False
    g = Path(gadget)
    binding = g / 'UDC'
    lun = g / 'functions/mass_storage.0/lun.0/file'
    if not binding.parent.is_dir():
        return False
    try:
        attach(lun, image)
        bind_controller(binding, udc)
        return read_attr(binding) == udc and read_attr(lun) == str(image)
    except Exception:
        return False


def recover_interrupted_resize(image, gadget=None, udc=None):
    """恢复上次断电留下的 .resize-* 文件，返回 (recovered, pending, action, message)。

    规则（非破坏性）：
    - 备份有效：把备份换回正式镜像，保留旧录像；
    - 备份不存在/无效但正式镜像有效：说明新镜像已发布或只是残骸，清掉临时文件；
    - 两者都无效：保持标记不动，提示人工处理。
    """
    image = Path(image)
    if not pending_recovery(image):
        return False, False, 'none', ''
    temporary = image.with_name(image.name + '.resize-new')
    backup = image.with_name(image.name + '.resize-backup')
    marker = image.with_name(image.name + '.resize-state')

    def unlink_if_exists(path):
        try:
            if path.exists() or path.is_symlink():
                path.unlink()
        except OSError:
            pass

    backup_ok = backup.exists() and not backup.is_symlink() and _is_valid_exfat_file(backup)
    image_ok = image.exists() and not image.is_symlink() and _is_valid_exfat_file(image)

    if backup_ok:
        try:
            os.replace(backup, image)
        except OSError as exc:
            return False, True, 'manual_required', '恢复备份失败：%s' % exc
        unlink_if_exists(temporary)
        unlink_if_exists(marker)
        sync_directory(image.parent)
        _try_reexport(gadget, udc, image)
        return True, False, 'restored_backup', '检测到断电中断的容量调整，已恢复调整前的镜像（录像保留）'
    if image_ok:
        unlink_if_exists(backup)
        unlink_if_exists(temporary)
        unlink_if_exists(marker)
        sync_directory(image.parent)
        _try_reexport(gadget, udc, image)
        return True, False, 'cleaned_valid_image', '已清理上次容量调整留下的临时文件（镜像正常）'
    return False, True, 'manual_required', '容量调整残留文件无法自动恢复，请检查镜像后重新设置容量'


def repair(image, gadget, udc):
    """兼容旧调用：能自愈就返回说明文字，不能自愈返回空串（由页面提示人工处理）。"""
    recovered, _pending, _action, message = recover_interrupted_resize(image, gadget, udc)
    return message if recovered else ''


def resize(image, size_gib, gadget, udc, mkexfat, progress, action='调整容量'):
    """在保留旧镜像可回滚的前提下，用空白 exFAT 替换车机 U 盘。

    - 不做录像文件拷贝，归档区完全不动；
    - 新镜像在 ``.resize-new`` 中创建并校验，成功后原子替换；
    - 旧镜像通过硬链接保留为 ``.resize-backup``，失败或断电可恢复；
    - 断电残留由 :func:`recover_interrupted_resize` 在下次启动处理。
    """
    image, gadget = Path(image), Path(gadget)
    temporary = image.with_name(image.name + '.resize-new')
    backup = image.with_name(image.name + '.resize-backup')
    marker = image.with_name(image.name + '.resize-state')
    binding = gadget / 'UDC'
    lun = gadget / 'functions/mass_storage.0/lun.0/file'
    if pending_recovery(image):
        raise ResizeError('发现上次调整留下的镜像，请先检查恢复文件', needs_recovery=True)
    if image.is_symlink() or not image.is_file():
        raise ResizeError('镜像不存在，请先设置车机 U 盘容量')
    if not Path(mkexfat).is_file():
        raise ResizeError('创建工具不可用')
    if not binding.is_file() or not lun.is_file():
        raise ResizeError('USB 导出状态不可用，请先恢复车机导出')
    if read_attr(binding) != udc or read_attr(lun) != str(image):
        raise ResizeError('USB 导出状态不匹配，未%s' % action)

    marked = False
    created = False
    published = False
    success = False
    disconnected = False
    progress('准备%s' % action, 0)
    try:
        with marker.open('x', encoding='utf-8') as stream:
            marked = True
            stream.write('recreate\n')
            stream.flush()
            os.fsync(stream.fileno())
        sync_directory(image.parent)
        # 先摘控制器让主机侧看到拔出, 再清 LUN; 同时保留其它 USB 功能。
        write_retry(binding, '\n')
        time.sleep(RETRY_DELAY)
        for attempt in range(4):
            try:
                write_retry(lun, '\n', attempts=1)
                break
            except OSError as exc:
                if exc.errno == errno.EBUSY and attempt < 3:
                    time.sleep(1.0)
                    continue
                raise ResizeError('未能解除车机 U 盘占用：%s' % exc)
        if read_attr(binding) or read_attr(lun):
            raise ResizeError('车机 U 盘仍被占用，未能开始%s' % action)
        disconnected = True
        # F50 平台可能在控制器解绑后自动重绑；先绑回去，避免其它 USB 功能中断。
        bind_controller(binding, udc)

        progress('创建空白 U 盘', 20)
        with temporary.open('xb'):
            created = True
        command([sys.executable, '-B', mkexfat, temporary, str(size_gib)], label='创建 exFAT 镜像')
        if not _is_valid_exfat_file(temporary) or temporary.stat().st_size != size_gib * GIB:
            raise ResizeError('新镜像校验失败')
        progress('完成校验', 90)
        with temporary.open('r+b') as stream:
            os.fsync(stream.fileno())

        # 硬链接不复制录像数据；同一文件系统内瞬间完成。
        try:
            os.link(image, backup)
            sync_directory(image.parent)
        except OSError as exc:
            raise ResizeError('无法保留旧镜像用于回滚：%s' % exc)
        os.replace(temporary, image)
        published = True
        sync_directory(image.parent)

        progress('恢复车机导出', 96)
        write_retry(binding, '\n')
        time.sleep(RETRY_DELAY)
        attach(lun, image)
        bind_controller(binding, udc)
        if read_attr(binding) != udc or read_attr(lun) != str(image):
            raise ResizeError('USB 导出恢复失败')
        disconnected = False
        remove_retry(backup)
        success = True
        progress('%s完成' % action, 100)
    except Exception as exc:
        # 失败/断电前能恢复就恢复：已发布则回滚备份，未发布则删掉半成品。
        try:
            if published and backup.exists():
                write_retry(binding, '\n')
                time.sleep(RETRY_DELAY)
                os.replace(backup, image)
                sync_directory(image.parent)
                disconnected = True
            elif created:
                remove_retry(temporary)
            # 已建备份但尚未发布：正式镜像还是旧的且完整，直接删备份解除 recovery 状态。
            if not published and backup.exists() and _is_valid_exfat_file(image):
                remove_retry(backup)
        except Exception:
            pass
        if disconnected:
            try:
                attach(lun, image)
                bind_controller(binding, udc)
            except Exception:
                pass
        if isinstance(exc, ResizeError):
            raise
        raise ResizeError('%s失败：%s' % (action, exc)) from exc
    finally:
        if success:
            for path in (marker, backup):
                try:
                    path.unlink()
                except OSError:
                    pass
            sync_directory(image.parent)
        elif not pending_recovery(image):
            # 已完全回滚/清理；标记也一并删掉。
            try:
                marker.unlink()
            except OSError:
                pass
        elif (_is_valid_exfat_file(image) and not backup.exists()
              and not temporary.exists()):
            # 回滚后只可能剩下标记：镜像完整就不要再把用户锁在 recovery 状态。
            try:
                marker.unlink()
            except OSError:
                pass
