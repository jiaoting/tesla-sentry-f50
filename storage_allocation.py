"""Shared storage budgets and durable settings; sizes are integer G."""
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile

GIB = 1 << 30
MIB = 1 << 20
CACHE_GIB = 5
INTERNAL_OS_RESERVE_GIB = 8
STORAGE_MODES = ('card', 'internal', 'hybrid')
POOL_NAMES = ('card', 'internal')
ROLE_KEYS = ('img', 'archive', 'cache')
FIELDS = ('archive_gib', 'drive_gib', 'free_min_gib', 'free_target_gib')
# 0 = 不设上限: 归档/驾驶记录只受磁盘空闲保护线约束, 不再按总量清理
UNLIMITED = ('archive_gib', 'drive_gib')
_BUDGET_TOLERANCE_BYTES = 65536


def budget_gib_tenths(budget_bytes):
    """把可用字节向下取整到 0.1 GiB，拖动到 100% 时不会因浮点误差溢出。"""
    tenths = (max(0, int(budget_bytes)) * 10) // GIB
    return round(tenths / 10.0, 1)


def normalize_storage_layout(storage_mode='card', roles=None):
    """归一化存储模式与三类落点 (img/archive/cache)，用于 256G 双存储分工。"""
    mode = str(storage_mode or 'card').strip().lower()
    if mode == 'local':
        mode = 'internal'
    if mode not in STORAGE_MODES:
        raise ValueError('无效的存储模式（支持 card / internal / hybrid）')
    if mode == 'card':
        return 'card', {'img': 'card', 'archive': 'card', 'cache': 'card'}
    if mode == 'internal':
        return 'internal', {'img': 'internal', 'archive': 'internal', 'cache': 'internal'}
    src = roles if isinstance(roles, dict) else {}
    defaults_map = {'img': 'internal', 'archive': 'card', 'cache': 'internal'}
    norm = {}
    for key in ROLE_KEYS:
        val = str(src.get(key) or defaults_map[key]).strip().lower()
        if val not in POOL_NAMES:
            raise ValueError('无效的存储位置（%s=%s），仅支持 internal 或 card' % (key, val))
        norm[key] = val
    uniq = set(norm.values())
    if uniq == {'internal'}:
        return 'internal', norm
    if uniq == {'card'}:
        return 'card', norm
    return 'hybrid', norm


def settings_path():
    return Path(os.environ.get('TSF_STORAGE_SETTINGS') or
                Path(__file__).resolve().with_name('storage.json'))


def defaults():
    return dict(archive_gib=int(os.environ.get('TSF_ARCHIVE_TOTAL_GB', '30')),
                drive_gib=int(os.environ.get('TSF_DRIVE_MAX_GB', '12')),
                free_min_gib=int(os.environ.get('TSF_FREE_MIN_MB', '4096')) / 1024,
                free_target_gib=int(os.environ.get('TSF_FREE_TARGET_MB', '10240')) / 1024)


def validate_values(values, usb_gib):
    if set(values) != set(FIELDS):
        raise ValueError('存储参数不完整')
    for value in (*values.values(), usb_gib):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError('容量须为整数 G')
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError('容量须为整数 G')
        if int(value) != value:
            raise ValueError('容量须为整数 G')
    for name in FIELDS:
        low = 0 if name in UNLIMITED else 1
        if not low <= values[name] <= 4096:
            raise ValueError('归档与驾驶记录可填 0 表示无限制；其他容量须为 1～4096 G')
    if usb_gib > 128:
        raise ValueError('U 盘容量须在 1～128 G 范围内')
    if values['archive_gib'] and values['drive_gib'] > values['archive_gib']:
        raise ValueError('驾驶记录容量不能超过归档总容量')
    if values['free_min_gib'] > values['free_target_gib']:
        raise ValueError('最低空闲空间不能超过安全预留空间')
    return {name: int(values[name]) for name in FIELDS}


def required_bytes(values, usb_gib, cache_gib=5):
    # 归档设成 0 表示不设上限, 空间由空闲保护线兜底, 不再计入预留预算。
    # 转码缓存虽然落在归档目录内, 但统计归档用量时被单独排除, 所以必须单独预留,
    # 否则「归档上限 + 镜像 + 安全预留」刚好占满时, 缓存增长仍会把盘写满。
    cache_gib = max(0, cache_gib or 0)
    return (usb_gib + values['archive_gib'] + values['free_target_gib'] + cache_gib) * GIB


def load(path=None):
    values = defaults()
    try:
        saved = json.loads(Path(path or settings_path()).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return values
    return validate_values(saved, 1)


def revision(values, image):
    try:
        info = Path(image).stat()
    except FileNotFoundError:
        # 全新安装还没有车机镜像: 用固定值参与 revision, 首次创建镜像后自动变化
        body = json.dumps([values, 0, 0, 0], sort_keys=True)
        return hashlib.sha256(body.encode()).hexdigest()
    body = json.dumps([values, info.st_dev, info.st_ino, info.st_size], sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()


def sync_directory(path):
    if os.name == 'nt':
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def save(values, path=None):
    destination = Path(path or settings_path())
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.storage-', dir=destination.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(values, stream, ensure_ascii=False, sort_keys=True)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
        sync_directory(destination.parent)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def tree_usage(path, seen=None, skip=None):
    """Count hardlinked files once; exclude symlinks; skip dirs whose realpath is in skip.

    skip 用于把落在归档区内的转码缓存排除在归档用量之外 (它单独计入缓存预算)。
    """
    seen = seen if seen is not None else set()
    skip = skip or set()
    logical = allocated = 0
    if not Path(path).exists():
        return logical, allocated
    for root, dirs, files in os.walk(path):
        kept = []
        for name in dirs:
            sub = Path(root, name)
            if sub.is_symlink():
                continue
            if skip:
                try:
                    if os.path.realpath(sub) in skip:
                        continue
                except OSError:
                    pass
            kept.append(name)
        dirs[:] = kept
        for name in files:
            target = Path(root, name)
            try:
                info = target.lstat()
            except FileNotFoundError:
                continue
            if target.is_symlink() or not target.is_file() or (info.st_dev, info.st_ino) in seen:
                continue
            seen.add((info.st_dev, info.st_ino))
            logical += info.st_size
            allocated += getattr(info, 'st_blocks', (info.st_size + 511) // 512) * 512
    return logical, allocated


def locked_usage(archive, locks):
    """统计已锁定录像目录的逻辑占用（同一 inode 只算一次）。"""
    root = Path(archive)
    seen = set()
    total = 0
    for key in locks or ():
        if not isinstance(key, str) or '/' not in key:
            continue
        cat, name = key.split('/', 1)
        if cat not in ('SentryClips', 'SavedClips', 'DriveClips', 'RecentClips'):
            continue
        if not name or '/' in name or name in ('.', '..'):
            continue
        folder = root / cat / name
        if folder.is_symlink() or not folder.is_dir():
            continue
        total += tree_usage(folder, seen)[0]
    return total


def _existing_anchor(path):
    cur = Path(path)
    while not cur.exists() and cur != cur.parent:
        cur = cur.parent
    return cur


def _pool_snapshot(pool_name, anchor, image, archive, cache, roles,
                   os_reserve_gib=0, skip_cache=None):
    fs = os.statvfs(str(anchor))
    total_bytes = fs.f_blocks * fs.f_frsize
    free_bytes = fs.f_bavail * fs.f_frsize
    seen = set()
    img_alloc = 0
    usb_bytes = 0
    if roles['img'] == pool_name:
        try:
            info = image.stat()
        except OSError:
            info = None
        if info is not None:
            usb_bytes = info.st_size
            img_alloc = getattr(info, 'st_blocks', (info.st_size + 511) // 512) * 512
            seen.add((info.st_dev, info.st_ino))
    arc_used = arc_alloc = drive_used = 0
    if roles['archive'] == pool_name:
        skip = skip_cache
        if skip is None:
            skip = set()
            if roles['cache'] == pool_name:
                try:
                    skip.add(os.path.realpath(cache))
                except OSError:
                    pass
        arc_used, arc_alloc = tree_usage(archive, seen, skip)
        drive_used = tree_usage(archive / 'DriveClips', set(seen))[0]
    cache_alloc = 0
    cache_on_pool = roles['cache'] == pool_name
    if cache_on_pool:
        cache_alloc = tree_usage(cache, seen)[1]
    os_reserve_bytes = max(0, int(os_reserve_gib)) * GIB
    raw_budget = free_bytes + img_alloc + arc_alloc + cache_alloc
    budget_bytes = max(0, raw_budget - os_reserve_bytes)
    return dict(
        pool=pool_name,
        anchor=str(anchor),
        total_bytes=total_bytes,
        free_bytes=free_bytes,
        os_reserve_gib=max(0, int(os_reserve_gib)),
        budget_bytes=budget_bytes,
        budget_gib=budget_gib_tenths(budget_bytes),
        usb_bytes=usb_bytes,
        archive_bytes=arc_used,
        drive_bytes=drive_used,
        cache_bytes=cache_alloc,
        cache_gib=CACHE_GIB if cache_on_pool else 0,
        roles=[k for k in ROLE_KEYS if roles[k] == pool_name],
    )


def snapshot(image, archive, cache, storage_mode=None, roles=None,
             internal_reserve_gib=INTERNAL_OS_RESERVE_GIB, skip_cache=None):
    image, archive, cache = Path(image), Path(archive), Path(cache)
    if storage_mode is not None or roles is not None:
        mode, norm_roles = normalize_storage_layout(storage_mode or 'card', roles)
    else:
        mode, norm_roles = 'card', {'img': 'card', 'archive': 'card', 'cache': 'card'}

    if mode in ('internal', 'hybrid'):
        pool_anchors = {}
        for role_key, target_path in (('img', image.parent), ('archive', archive),
                                      ('cache', cache)):
            pname = norm_roles[role_key]
            if pname not in pool_anchors:
                pool_anchors[pname] = _existing_anchor(target_path)
        pools = {}
        for pname, anchor in pool_anchors.items():
            pools[pname] = _pool_snapshot(
                pname, anchor, image, archive, cache, norm_roles,
                os_reserve_gib=internal_reserve_gib if pname == 'internal' else 0,
                skip_cache=skip_cache)
        arc_pool = pools[norm_roles['archive']]
        return dict(
            storage_mode=mode,
            roles=norm_roles,
            pools=pools,
            split_img_archive=(norm_roles['img'] != norm_roles['archive']),
            os_reserve_gib=max(0, int(internal_reserve_gib)),
            total_bytes=arc_pool['total_bytes'],
            free_bytes=arc_pool['free_bytes'],
            budget_bytes=arc_pool['budget_bytes'],
            budget_gib=arc_pool['budget_gib'],
            usb_bytes=arc_pool['usb_bytes'],
            archive_bytes=arc_pool['archive_bytes'],
            drive_bytes=arc_pool['drive_bytes'],
            cache_bytes=arc_pool['cache_bytes'],
            cache_gib=arc_pool['cache_gib'],
        )

    try:
        info = image.stat()
    except FileNotFoundError:
        info = None
    try:
        archive_info = archive.stat()
    except FileNotFoundError:
        archive_info = None
    if info is not None and archive_info is not None and archive_info.st_dev != info.st_dev:
        raise ValueError('镜像和归档须位于同一数据盘')
    # 转码缓存落在归档区内: 统计归档用量时排除它, 再单独计入缓存预算
    if skip_cache is None:
        skip_cache = set()
        try:
            skip_cache.add(os.path.realpath(cache))
        except OSError:
            pass
    # 镜像/归档目录可能还没建: 用最近的存在祖先探测文件系统
    filesystem = os.statvfs(str(_existing_anchor(image.parent)))
    image_allocated = 0 if info is None else getattr(
        info, 'st_blocks', (info.st_size + 511) // 512) * 512
    seen = set() if info is None else {(info.st_dev, info.st_ino)}
    archive_used, archive_allocated = tree_usage(archive, seen, skip_cache)
    cache_parent = _existing_anchor(cache)
    try:
        if info is not None:
            ref_dev = info.st_dev
        elif archive_info is not None:
            ref_dev = archive_info.st_dev
        else:
            ref_dev = image.parent.stat().st_dev
        cache_on_card = cache_parent.stat().st_dev == ref_dev
    except OSError:
        cache_on_card = False
    cache_allocated = 0
    if cache_on_card:
        cache_allocated = tree_usage(cache, seen)[1]
    free = filesystem.f_bavail * filesystem.f_frsize
    os_res_gib = max(0, int(internal_reserve_gib)) if mode == 'internal' else 0
    budget = max(0, free + image_allocated + archive_allocated + cache_allocated - os_res_gib * GIB)
    return dict(storage_mode=mode, roles=norm_roles, os_reserve_gib=os_res_gib,
                total_bytes=filesystem.f_blocks * filesystem.f_frsize, free_bytes=free,
                budget_bytes=budget, budget_gib=budget_gib_tenths(budget),
                usb_bytes=info.st_size if info is not None else 0,
                archive_bytes=archive_used,
                drive_bytes=tree_usage(archive / 'DriveClips')[0],
                cache_bytes=cache_allocated,
                cache_gib=CACHE_GIB if cache_on_card else 0)


def _pool_budgets(disk):
    pools = disk.get('pools') if isinstance(disk, dict) else None
    roles = disk.get('roles') if isinstance(disk, dict) else None
    if isinstance(pools, dict) and isinstance(roles, dict):
        return pools, roles
    return None, None


def check_budget(values, usb_gib, disk, cache_gib=5):
    pools, roles = _pool_budgets(disk)
    if pools and roles:
        for pname, pool in pools.items():
            need_gib = 0.0
            if roles.get('img') == pname:
                need_gib += float(usb_gib)
            if roles.get('archive') == pname:
                need_gib += float(values['archive_gib']) + float(values.get('free_target_gib', 0))
            if roles.get('cache') == pname:
                need_gib += float(pool.get('cache_gib', cache_gib))
            if int(round(need_gib * GIB)) > int(pool['budget_bytes']) + _BUDGET_TOLERANCE_BYTES:
                if pname == 'internal':
                    raise ValueError('机身内部存储容量分配超过可用预算（已扣留 %d GiB 系统保留空间）'
                                     % pool.get('os_reserve_gib', INTERNAL_OS_RESERVE_GIB))
                raise ValueError('外置 TF 卡容量分配超过可用预算')
        return
    need = required_bytes(values, usb_gib, cache_gib)
    if need > disk['budget_bytes']:
        raise ValueError(
            '容量分配超过归档所在盘的可用容量 %.1f G：需要 %.1f（镜像 %d + 归档上限 %d + 安全预留 %d + 缓存 %d），'
            '可用 %.1f。规则：归档区上限 + 镜像容量 + 缓存上限 + 安全预留 不得超过归档区所在盘；'
            '可把归档总上限、缓存上限、镜像容量或安全预留调小，或将视频存储改到更大的盘。'
            % ((need - disk['budget_bytes']) / GIB, need / GIB, usb_gib,
               values['archive_gib'], values['free_target_gib'], int(cache_gib or 0),
               disk['budget_bytes'] / GIB))


def check_resize_budget(values, usb_gib, disk, cache_gib=5):
    """调整镜像容量时按「归档实际占用」评估，而不是归档上限。

    归档上限是长期清理策略，随时可以下调；把上限全额预留会让「调大 U 盘」
    在还有很多未分配空间时也被误判为超出安全容量。安全预留与缓存上限仍然全额预留。
    """
    archive_actual = max(0, disk.get('archive_bytes', 0))
    if values['archive_gib']:
        archive_need = min(values['archive_gib'] * GIB, archive_actual)
    else:
        archive_need = archive_actual
    pools, roles = _pool_budgets(disk)
    if pools and roles:
        img_pool = pools.get(roles.get('img'))
        if img_pool:
            need = usb_gib * GIB
            if roles.get('img') == roles.get('archive'):
                need += archive_need
            if roles.get('img') == roles.get('cache'):
                need += max(0, cache_gib or 0) * GIB
            if need > int(img_pool['budget_bytes']) + _BUDGET_TOLERANCE_BYTES:
                raise ValueError('U 盘容量调整超出所在存储的可用空间（%.1f G）'
                                 % (int(img_pool['budget_bytes']) / GIB))
        arc_pool = pools.get(roles.get('archive'))
        if arc_pool and roles.get('img') != roles.get('archive'):
            need = archive_need + values['free_target_gib'] * GIB
            if roles.get('archive') == roles.get('cache'):
                need += max(0, cache_gib or 0) * GIB
            if need > int(arc_pool['budget_bytes']) + _BUDGET_TOLERANCE_BYTES:
                raise ValueError('归档区容量超出所在存储的可用空间（%.1f G）'
                                 % (int(arc_pool['budget_bytes']) / GIB))
        return
    need = usb_gib * GIB + archive_need + values['free_target_gib'] * GIB + max(0, cache_gib or 0) * GIB
    if need > disk['budget_bytes']:
        raise ValueError(
            '容量调整超出可用空间 %.1f G：需要 %.1f G（U 盘 %d + 归档实际 %.1f + 安全预留 %d + 缓存 %d），'
            '可用 %.1f G。请减小 U 盘容量，或先清理归档/降低安全预留后重试。'
            % ((need - disk['budget_bytes']) / GIB, need / GIB, usb_gib, archive_need / GIB,
               values['free_target_gib'], int(cache_gib or 0), disk['budget_bytes'] / GIB))
