"""Locate and validate one exFAT volume without mounting or writing its image."""
import argparse
import hashlib
import json
import os
import struct
import sys
import zlib


def pread(fd, size, offset):
    if hasattr(os, 'pread'):
        return os.pread(fd, size, offset)
    # Windows diagnostics use a private descriptor, never a shared file position.
    os.lseek(fd, offset, os.SEEK_SET)
    return os.read(fd, size)


def _read(fd, size, offset, limit):
    if offset < 0 or size < 0 or offset + size > limit:
        raise ValueError('分区或文件系统范围越界')
    data = pread(fd, size, offset)
    if len(data) != size:
        raise ValueError('镜像数据不完整')
    return data


def _volume(fd, offset, available, image_size, sector_size):
    vbr = _read(fd, 512, offset, image_size)
    if vbr[3:11] != b'EXFAT   ':
        return None
    if vbr[:3] != b'\xeb\x76\x90' or vbr[510:512] != b'\x55\xaa' or any(vbr[11:64]):
        raise ValueError('exFAT 引导区无效')
    if not 9 <= vbr[108] <= 12 or vbr[109] > 25 - vbr[108]:
        raise ValueError('exFAT 扇区或簇大小无效')
    bps = 1 << vbr[108]
    spc = 1 << vbr[109]
    part, sectors = struct.unpack_from('<QQ', vbr, 64)
    fat_off, fat_len, heap_off, count, root, serial = struct.unpack_from('<IIIIII', vbr, 80)
    revision, flags = struct.unpack_from('<HH', vbr, 104)
    fats = vbr[110]
    length = sectors * bps
    if (revision != 0x100 or fats not in (1, 2) or flags & ~0xF or
            (fats == 1 and flags & 1) or length < 1 << 20 or length > available or
            fat_off < 24 or fat_len * bps < (count + 2) * 4 or
            heap_off < fat_off + fat_len * fats or
            not 1 <= count <= 0xFFFFFFF5 or not 2 <= root < count + 2 or
            heap_off + count * spc > sectors):
        raise ValueError('exFAT 文件系统参数或范围无效')
    boot = _read(fd, 12 * bps, offset, min(image_size, offset + length))
    checksum = 0
    for index, byte in enumerate(boot[:11 * bps]):
        if index not in (106, 107, 112):
            checksum = (((checksum << 31) | (checksum >> 1)) + byte) & 0xFFFFFFFF
    if boot[11 * bps:] != struct.pack('<I', checksum) * (bps // 4):
        raise ValueError('exFAT 引导区校验失败')
    identity = hashlib.sha256(vbr[:106] + vbr[108:112] + bytes([flags & 1]) +
                              struct.pack('<QQ', offset, length)).hexdigest()
    return dict(offset=offset, length=length, sector_size=sector_size, bps=bps, spc=spc,
                fat_off=fat_off, fat_len=fat_len, heap_off=heap_off, cl_cnt=count,
                root_cl=root, serial=serial, flags=flags, num_fats=fats,
                part_offset=part, identity=identity)


def _ranges(partitions, image_size):
    previous_end = 0
    for offset, length in sorted(partitions):
        if offset <= 0 or length <= 0 or offset + length > image_size or offset < previous_end:
            raise ValueError('分区重叠或范围越界')
        previous_end = offset + length
    return partitions


def _gpt(fd, image_size, sector_size):
    header = _read(fd, sector_size, sector_size, image_size)
    if header[:8] != b'EFI PART':
        raise ValueError('GPT 分区头无效')
    revision, header_size, crc, reserved = struct.unpack_from('<IIII', header, 8)
    if revision != 0x10000 or not 92 <= header_size <= sector_size or reserved:
        raise ValueError('GPT 分区头参数无效')
    checked = bytearray(header[:header_size])
    checked[16:20] = b'\0' * 4
    if zlib.crc32(checked) != crc:
        raise ValueError('GPT 分区头校验失败')
    current, backup, first, last = struct.unpack_from('<QQQQ', header, 24)
    table_lba, count, entry_size, table_crc = struct.unpack_from('<QIII', header, 72)
    sectors = image_size // sector_size
    table_bytes = count * entry_size
    if (image_size % sector_size or current != 1 or backup != sectors - 1 or
            not 2 <= first <= last < backup or table_lba < 2 or
            count < 1 or entry_size < 128 or entry_size % 128 or
            (entry_size // 128) & (entry_size // 128 - 1) or
            table_bytes > 4 << 20 or table_lba * sector_size + table_bytes > first * sector_size or
            last >= backup - (table_bytes + sector_size - 1) // sector_size):
        raise ValueError('GPT 分区表范围无效')
    table = _read(fd, table_bytes, table_lba * sector_size, image_size)
    if zlib.crc32(table) != table_crc:
        raise ValueError('GPT 分区表校验失败')
    partitions = []
    for index in range(count):
        entry = table[index * entry_size:(index + 1) * entry_size]
        if entry[:16] == b'\0' * 16:
            continue
        start, end = struct.unpack_from('<QQ', entry, 32)
        if not first <= start <= end <= last:
            raise ValueError('GPT 分区范围越界')
        partitions.append((start * sector_size, (end - start + 1) * sector_size))
    return _ranges(partitions, image_size)


def detect_volume(fd):
    """Return validated volume geometry, with a byte offset relative to the image."""
    image_size = os.fstat(fd).st_size
    first = _read(fd, 512, 0, image_size)
    if first[3:11] == b'EXFAT   ':
        return _volume(fd, 0, image_size, image_size, 1 << first[108] if 9 <= first[108] <= 12 else 512)
    if first[510:512] != b'\x55\xaa':
        raise ValueError('未找到 exFAT 或有效分区表')
    records = [first[446 + index * 16:462 + index * 16] for index in range(4)]
    protective = [entry for entry in records if entry[4] == 0xEE]
    sector_size = 512
    if protective:
        if len(protective) != 1 or any(entry[4] not in (0, 0xEE) for entry in records):
            raise ValueError('不支持混合 MBR/GPT 分区表')
        sizes = [size for size in (512, 4096)
                 if pread(fd, 8, size) == b'EFI PART']
        if len(sizes) != 1:
            raise ValueError('GPT 逻辑扇区大小无法确定')
        sector_size = sizes[0]
        partitions = _gpt(fd, image_size, sector_size)
    else:
        partitions = []
        for entry in records:
            if not entry[4]:
                continue
            if entry[0] not in (0, 0x80) or entry[4] in (0x05, 0x0F, 0x85):
                raise ValueError('不支持的 MBR 分区结构')
            start, count = struct.unpack_from('<II', entry, 8)
            partitions.append((start * 512, count * 512))
        _ranges(partitions, image_size)
    volumes = []
    for offset, length in partitions:
        if length < 512:
            continue
        volume = _volume(fd, offset, length, image_size, sector_size)
        if volume is not None:
            volumes.append(volume)
    if len(volumes) != 1:
        raise ValueError('存在多个 exFAT 分区' if volumes else '未找到 exFAT 分区')
    return volumes[0]


def read_volume(fd, volume, size, offset):
    if offset < 0 or size < 0 or offset + size > volume['length']:
        raise ValueError('exFAT 读取范围越界')
    return pread(fd, size, volume['offset'] + offset)


_BITCOUNT = bytes(bin(i).count('1') for i in range(256))


def volume_used_bytes(fd, volume=None):
    """Count allocated bytes inside an exFAT volume from its Allocation Bitmap."""
    if volume is None:
        volume = detect_volume(fd)
    bps = volume['bps']
    csize = bps * volume['spc']
    heap = volume['heap_off'] * bps
    ccnt = volume['cl_cnt']
    root = volume['root_cl']
    fat_off = volume['fat_off']
    fat_len = volume['fat_len']
    nfats = volume['num_fats']
    flags = volume['flags']
    fat_at = (fat_off + (fat_len if (nfats > 1 and (flags & 0x1)) else 0)) * bps
    hi = ccnt + 2

    def read_at(size, offset):
        return read_volume(fd, volume, size, offset)

    def nextc(c):
        e = read_at(4, fat_at + c * 4)
        return struct.unpack('<I', e)[0] if len(e) == 4 else 0xFFFFFFFF

    bm_cl = bm_len = 0
    c, guard = root, 0
    while 2 <= c < hi and guard < 8192 and not bm_cl:
        buf = read_at(csize, heap + (c - 2) * csize)
        if not buf:
            break
        for i in range(0, len(buf) - 31, 32):
            et = buf[i]
            if et == 0x00:
                break
            if et == 0x81:
                bm_cl = struct.unpack_from('<I', buf, i + 20)[0]
                bm_len = struct.unpack_from('<Q', buf, i + 24)[0]
                break
        c = nextc(c)
        guard += 1
        if c >= 0xFFFFFFF7:
            break
    if not bm_cl:
        return None
    need = min((ccnt + 7) // 8, bm_len or (ccnt + 7) // 8)
    got, c, guard = 0, bm_cl, 0
    used = 0
    while got < need and 2 <= c < hi and guard < 65536:
        n = min(csize, need - got)
        buf = read_at(n, heap + (c - 2) * csize)
        if not buf:
            break
        for b in buf:
            used += _BITCOUNT[b]
        got += len(buf)
        c = nextc(c)
        guard += 1
        if c >= 0xFFFFFFF7:
            break
    return used * csize if got else None


def collect_refs(fd):
    """Read-only full directory walk of a bare exFAT volume.

    Returns (refs_set, bitmap_chain, fat_tuple, geometry_dict).
    Raises ValueError on any structural inconsistency so callers never write blindly.
    """
    volume = detect_volume(fd)
    # The optional raw metadata writer has only been validated for bare volumes.
    if volume['offset']:
        raise ValueError('分区镜像不支持空间回收')
    g = {
        'bps': volume['bps'],
        'spc': volume['spc'],
        'fat_off': volume['fat_off'],
        'fat_len': volume['fat_len'],
        'heap_off': volume['heap_off'],
        'cl_cnt': volume['cl_cnt'],
        'root_cl': volume['root_cl'],
    }
    g['csz'] = g['bps'] * g['spc']
    g['cl_max'] = g['cl_cnt'] + 2
    fat_raw = pread(fd, g['fat_len'] * g['bps'], g['fat_off'] * g['bps'])
    if len(fat_raw) < g['fat_len'] * g['bps']:
        raise ValueError('short FAT')
    fat = struct.unpack('<%dI' % (len(fat_raw) // 4), fat_raw)

    def rd_cl(c):
        if c < 2 or c >= g['cl_max']:
            raise ValueError('cluster out of range: %d' % c)
        d = pread(fd, g['csz'], (g['heap_off'] + (c - 2) * g['spc']) * g['bps'])
        if len(d) < g['csz']:
            raise ValueError('short cluster read')
        return d

    def chain(c):
        out, seen = [], set()
        while 2 <= c < g['cl_max']:
            if c in seen:
                raise ValueError('FAT loop at %d' % c)
            seen.add(c)
            out.append(c)
            nxt = fat[c]
            if nxt >= 0xFFFFFFF7:
                return out
            if nxt < 2:
                raise ValueError('broken chain at %d' % c)
            c = nxt
        raise ValueError('chain out of range')

    refs = set()

    def add_entry(clusters):
        for c in clusters:
            if not (2 <= c < g['cl_max']):
                raise ValueError('ref cluster out of range: %d' % c)
        refs.update(clusters)

    def handle_entry_set(raw, nsec, depth):
        attrs = struct.unpack_from('<H', raw, 4)[0]
        fc, dl, noch = 0, 0, False
        for j in range(nsec):
            sec = raw[32 * (1 + j):32 * (2 + j)]
            if sec[0] == 0xC0:
                noch = bool(sec[1] & 0x02)
                fc = struct.unpack_from('<I', sec, 20)[0]
                dl = struct.unpack_from('<Q', sec, 24)[0]
        if attrs & 0x10:
            walk_dir(fc, noch, dl, depth + 1)
        else:
            n = (dl + g['csz'] - 1) // g['csz']
            if fc and n:
                if noch:
                    if fc + n > g['cl_max']:
                        raise ValueError('no-chain file beyond volume')
                    add_entry(range(fc, fc + n))
                else:
                    add_entry(chain(fc))

    def walk_dir(cl, nochain, size, depth):
        if depth > 8:
            raise ValueError('dir nesting too deep')
        if nochain:
            n = max(1, (size + g['csz'] - 1) // g['csz'])
            if cl + n > g['cl_max']:
                raise ValueError('no-chain dir beyond volume')
            cls = list(range(cl, cl + n))
        else:
            cls = chain(cl)
        add_entry(cls)
        data = b''.join(rd_cl(c) for c in cls)
        i = 0
        while i + 32 <= len(data):
            t = data[i]
            if t == 0:
                break
            if t in (0x81, 0x82, 0x83):
                i += 32
                continue
            if t == 0x85:
                nsec = data[i + 1]
                end = i + 32 * (1 + nsec)
                if nsec < 2 or end > len(data):
                    raise ValueError('bad entry set')
                handle_entry_set(data[i:end], nsec, depth)
                i = end
            else:
                i += 32

    root_cls = chain(g['root_cl'])
    add_entry(root_cls)
    root_data = b''.join(rd_cl(c) for c in root_cls)
    bm_cls = up_cls = None
    i = 0
    while i + 32 <= len(root_data):
        t = root_data[i]
        if t == 0:
            break
        if t in (0x81, 0x82):
            cl = struct.unpack_from('<I', root_data, i + 20)[0]
            if t == 0x81:
                bm_cls = cl
            else:
                up_cls = cl
            i += 32
            continue
        if t == 0x83:
            i += 32
            continue
        if t == 0x85:
            nsec = root_data[i + 1]
            end = i + 32 * (1 + nsec)
            if nsec < 2 or end > len(root_data):
                raise ValueError('bad root entry set')
            handle_entry_set(root_data[i:end], nsec, 0)
            i = end
        else:
            i += 32
    if bm_cls is None or up_cls is None:
        raise ValueError('root missing bitmap/upcase entry')
    bm_chain = chain(bm_cls)
    up_chain = chain(up_cls)
    refs.update(bm_chain)
    refs.update(up_chain)
    return refs, bm_chain, fat, g


def bitmap_bytes(fd, bm_chain, g):
    data = b''.join(
        pread(fd, g['csz'], (g['heap_off'] + (c - 2) * g['spc']) * g['bps'])
        for c in bm_chain
    )
    if len(data) < len(bm_chain) * g['csz']:
        raise ValueError('short bitmap read')
    return data


def orphan_count(bm_data, refs, g):
    """Count clusters marked allocated in the bitmap but unreferenced by any directory entry."""
    n = 0
    cl_max = g['cl_max']
    for c in range(2, cl_max):
        if (bm_data[(c - 2) >> 3] >> ((c - 2) & 7)) & 1 and c not in refs:
            n += 1
    return n


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--offset', action='store_true')
    parser.add_argument('image')
    args = parser.parse_args()
    try:
        fd = os.open(args.image, os.O_RDONLY | getattr(os, 'O_BINARY', 0))
        try:
            volume = detect_volume(fd)
        finally:
            os.close(fd)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(volume['offset'] if args.offset else json.dumps(volume))
    return 0


if __name__ == '__main__':
    sys.exit(main())
