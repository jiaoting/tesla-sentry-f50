"""Read-only zero-copy exFAT media index, MP4 remuxing, SEI telemetry, and PNG utilities."""
import array
import calendar
import datetime
import hashlib
import json
import math
import os
import re
import statistics
import struct
import threading
import time
import urllib.parse
import zlib

import exfat_volume

CATS = ("SentryClips", "SavedClips", "RecentClips")
TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})-")
_CAM_SUFFIX = {
    0: "front", 3: "left_pillar", 4: "right_pillar",
    5: "left_repeater", 6: "right_repeater", 7: "back",
}
O_BINARY = getattr(os, "O_BINARY", 0)
_READY_CACHE_MAX = 4096
_META_CACHE_MAX = 512
_DIR_CACHE_MAX = 512
_FADV_DONTNEED = getattr(os, "POSIX_FADV_DONTNEED", None)
_COPY_FADV_STEP = 8 * 1024 * 1024


def fadvise_dontneed(fd, offset=0, length=0):
    """Best-effort hint to kernel to drop pages from page cache (Linux POSIX)."""
    fn = getattr(os, "posix_fadvise", None)
    if fn is None or _FADV_DONTNEED is None or fd is None or fd < 0:
        return
    try:
        fn(fd, max(0, int(offset)), max(0, int(length)), _FADV_DONTNEED)
    except OSError:
        pass


def dos_time(raw, utc_off=0):
    """exFAT 32-bit DOS timestamp (+ optional LastModifiedUtcOffset byte) -> epoch seconds.

    Per the exFAT specification, byte 23 (LastModifiedUtcOffset) has bit 7 = OffsetValid
    and bits 0..6 = signed 7-bit 15-minute offset from UTC. Tesla writes UTC timestamps
    with utc_off=0x80 (valid, UTC+0); when bit 7 is clear, treat as local time.
    """
    if not raw:
        return 0
    sec = (raw & 0x1F) * 2
    minute = (raw >> 5) & 0x3F
    hour = (raw >> 11) & 0x1F
    day = (raw >> 16) & 0x1F
    month = (raw >> 21) & 0x0F
    year = ((raw >> 25) & 0x7F) + 1980
    try:
        if utc_off and (int(utc_off) & 0x80):
            off15 = int(utc_off) & 0x7F
            if off15 >= 64:
                off15 -= 128
            return int(calendar.timegm((year, month, day, hour, minute, sec, 0, 0, 0))) - off15 * 900
        return int(time.mktime((year, month, day, hour, minute, sec, 0, 0, -1)))
    except Exception:
        return 0


def _set_checksum(buf):
    cs = 0
    for i, b in enumerate(buf):
        if i in (2, 3):
            continue
        cs = ((cs << 15) | (cs >> 1)) & 0xFFFF
        cs = (cs + b) & 0xFFFF
    return cs


def _parse_mp4_boxes(read_at, size):
    """Verify MP4 has both mdat and moov boxes and extract mvhd duration if present."""
    media = False
    moov_range = None
    offset = 0
    for _ in range(128):
        if offset + 8 > size:
            break
        head = read_at(offset, 8)
        if len(head) != 8:
            return False, None
        length, kind = struct.unpack(">I4s", head)
        header = 8
        if length == 1:
            ext = read_at(offset + 8, 8)
            if len(ext) != 8:
                return False, None
            length = struct.unpack(">Q", ext)[0]
            header = 16
        elif length == 0:
            length = size - offset
        if length < header or offset + length > size:
            return False, None
        if kind == b"moov" and length >= header + 8:
            moov_range = (offset + header, offset + length)
        elif kind == b"mdat" and length > header:
            media = True
        if media and moov_range is not None:
            break
        offset += length
    if not (media and moov_range is not None):
        return False, None

    # Extract duration from moov -> mvhd (same formula as movie_duration).
    pos, end = moov_range
    duration = None
    for _ in range(128):
        if pos + 8 > end:
            break
        head = read_at(pos, 8)
        if len(head) != 8:
            break
        length, kind = struct.unpack(">I4s", head)
        header = 8
        if length == 1:
            ext = read_at(pos + 8, 8)
            if len(ext) != 8:
                break
            length = struct.unpack(">Q", ext)[0]
            header = 16
        elif length == 0:
            length = end - pos
        if length < header or pos + length > end:
            break
        if kind == b"mvhd":
            payload = pos + header
            ver = read_at(payload, 1)
            if ver in (b"\x00", b"\x01"):
                wide = ver == b"\x01"
                raw = read_at(payload + (20 if wide else 12), 12 if wide else 8)
                if len(raw) == (12 if wide else 8):
                    scale, count = struct.unpack(">IQ" if wide else ">II", raw)
                    if scale and 0 < count < (2 ** (64 if wide else 32) - 1):
                        duration = count / scale
            break
        pos += length
    return True, duration


def mp4_has_index(read_at, size):
    ok, _ = _parse_mp4_boxes(read_at, size)
    return ok


class ImageEntry:
    """Descriptor for one complete read-only file inside an exFAT USB image."""
    __slots__ = (
        "cat", "event", "name", "img_path", "img_ino", "vol_id",
        "size", "vdl", "mtime", "first_cluster", "no_fat_chain",
        "extents", "duration",
    )

    def __init__(self, cat, event, name, img_path, img_ino, vol_id,
                 size, vdl, mtime, first_cluster, no_fat_chain, extents, duration=None):
        self.cat = cat
        self.event = event
        self.name = name
        self.img_path = img_path
        self.img_ino = img_ino
        self.vol_id = vol_id
        self.size = size
        self.vdl = vdl
        self.mtime = mtime
        self.first_cluster = first_cluster
        self.no_fat_chain = no_fat_chain
        self.extents = extents
        self.duration = duration

    @property
    def mtime_ns(self):
        return int(self.mtime) * 1_000_000_000

    @property
    def is_contiguous(self):
        return len(self.extents) == 1

    @property
    def revision(self):
        return "img:%s:%d:%d:%d" % (self.vol_id[:12], self.first_cluster, self.size, self.mtime)

    @property
    def cache_id(self):
        return "img|%s|%s/%s/%s|%d|%d" % (
            self.vol_id[:16], self.cat, self.event, self.name, self.size, self.first_cluster
        )

    @property
    def url(self):
        return "/media/%s/%s/%s" % (self.cat, self.event, self.name)

    def _identity(self):
        return (self.cat, self.event, self.name, self.vol_id, self.first_cluster, self.size, self.mtime)

    def __hash__(self):
        return hash(self._identity())

    def __eq__(self, other):
        return isinstance(other, ImageEntry) and self._identity() == other._identity()

    def subfile_uri(self):
        if not self.is_contiguous:
            return None
        start, length = self.extents[0]
        return "subfile,,start,%d,end,%d,,:%s" % (start, start + length, self.img_path)

    def __repr__(self):
        return "<ImageEntry %s/%s/%s size=%d runs=%d>" % (
            self.cat, self.event, self.name, self.size, len(self.extents)
        )


def _read_extents(fd, extents, total_size, offset, count):
    """Read [offset, offset+count) across coalesced (abs_off, length) extents."""
    if offset < 0 or count <= 0 or offset >= total_size:
        return b""
    remain = min(count, total_size - offset)
    out = bytearray()
    cur = 0
    for ext_off, ext_len in extents:
        ext_end = cur + ext_len
        if offset < ext_end:
            delta = max(0, offset - cur)
            take = min(remain, ext_len - delta)
            chunk = exfat_volume.pread(fd, take, ext_off + delta)
            if not chunk:
                break
            out.extend(chunk)
            offset += len(chunk)
            remain -= len(chunk)
            if remain <= 0 or len(chunk) < take:
                break
        cur = ext_end
    return bytes(out)


class ImageStream:
    """Thread-safe random-access file-like reader over an ImageEntry."""

    def __init__(self, entry):
        self.entry = entry
        self.fd = os.open(entry.img_path, os.O_RDONLY | O_BINARY)
        try:
            st = os.fstat(self.fd)
            if st.st_ino != entry.img_ino:
                raise FileNotFoundError("镜像已更换")
        except BaseException:
            os.close(self.fd)
            self.fd = -1
            raise
        self._pos = 0

    def seek(self, offset, whence=os.SEEK_SET):
        if whence == os.SEEK_SET:
            target = offset
        elif whence == os.SEEK_CUR:
            target = self._pos + offset
        elif whence == os.SEEK_END:
            target = self.entry.size + offset
        else:
            raise ValueError("invalid whence")
        if target < 0:
            raise OSError("negative seek")
        self._pos = target
        return self._pos

    def tell(self):
        return self._pos

    def pread(self, offset, count):
        if self.fd < 0:
            raise ValueError("I/O operation on closed stream")
        return _read_extents(self.fd, self.entry.extents, self.entry.size, offset, count)

    def iter_fd_ranges(self, offset, count):
        """Yield (fd, abs_file_offset, length) tuples covering [offset, offset+count) for zero-copy sendfile."""
        if self.fd < 0 or offset < 0 or count <= 0 or offset >= self.entry.size:
            return
        remain = min(int(count), self.entry.size - int(offset))
        pos = int(offset)
        cur = 0
        for ext_off, ext_len in self.entry.extents:
            ext_end = cur + ext_len
            if pos < ext_end:
                delta = max(0, pos - cur)
                take = min(remain, ext_len - delta)
                if take > 0:
                    yield (self.fd, ext_off + delta, take)
                    pos += take
                    remain -= take
                    if remain <= 0:
                        break
            cur = ext_end

    def read(self, size=-1):
        if self.fd < 0:
            raise ValueError("I/O operation on closed stream")
        if size is None or size < 0:
            size = max(0, self.entry.size - self._pos)
        if size == 0 or self._pos >= self.entry.size:
            return b""
        data = _read_extents(self.fd, self.entry.extents, self.entry.size, self._pos, size)
        self._pos += len(data)
        return data

    def close(self):
        if self.fd >= 0:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = -1

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class _ExFatScanner:
    """Short-lived read-only scanner over an already-opened image fd."""

    def __init__(self, fd, volume, dir_cache=None):
        self.fd = fd
        self.volume = volume
        self.vol_id = volume.get("identity", "")
        self._dir_cache = dir_cache
        self.bps = volume["bps"]
        self.csz = self.bps * volume["spc"]
        self.cl_cnt = volume["cl_cnt"]
        self.root_cl = volume["root_cl"]
        self.heap_byte = volume["heap_off"] * self.bps
        active_fat = volume["fat_off"]
        if volume["num_fats"] > 1 and (volume["flags"] & 0x1):
            active_fat += volume["fat_len"]
        self.fat_byte = active_fat * self.bps
        self.base_off = volume["offset"]
        self.vol_len = volume["length"]
        self._fat_cache = {}

    def _fat_next(self, cluster):
        block = cluster >> 10  # 1024 entries = 4096 bytes per cached FAT page
        page = self._fat_cache.get(block)
        if page is None:
            off = self.fat_byte + block * 4096
            take = min(4096, max(0, self.vol_len - off))
            page = exfat_volume.read_volume(self.fd, self.volume, take, off) if take > 0 else b""
            self._fat_cache[block] = page
        pos = (cluster & 1023) * 4
        if pos + 4 > len(page):
            return 0xFFFFFFFF
        return struct.unpack_from("<I", page, pos)[0]

    def _cluster_abs(self, cluster):
        return self.base_off + self.heap_byte + (cluster - 2) * self.csz

    def _read_cluster(self, cluster):
        if not 2 <= cluster < self.cl_cnt + 2:
            return b""
        off = self.heap_byte + (cluster - 2) * self.csz
        if off + self.csz > self.vol_len:
            return b""
        return exfat_volume.read_volume(self.fd, self.volume, self.csz, off)

    def _chain(self, first, limit):
        if first < 2:
            return []
        out = []
        c = first
        hi = self.cl_cnt + 2
        while 2 <= c < hi and len(out) < limit:
            out.append(c)
            nxt = self._fat_next(c)
            if nxt >= 0xFFFFFFF7 or nxt < 2 or nxt == c:
                break
            c = nxt
        return out

    def extents_for(self, first, size, no_fat_chain):
        """Return coalesced tuple of (abs_byte_offset, byte_length) covering size."""
        n = (size + self.csz - 1) // self.csz
        if n <= 0 or first < 2:
            return ()
        hi = self.cl_cnt + 2
        if no_fat_chain:
            if first + n > hi:
                return ()
            start = self._cluster_abs(first)
            if start + size > self.base_off + self.vol_len:
                return ()
            return ((start, size),)
        clusters = self._chain(first, n)
        if len(clusters) < n:
            return ()
        runs = []
        remain = size
        run_start = clusters[0]
        run_len = 1
        for c in clusters[1:]:
            if c == run_start + run_len:
                run_len += 1
            else:
                byte_len = min(remain, run_len * self.csz)
                runs.append((self._cluster_abs(run_start), byte_len))
                remain -= byte_len
                run_start = c
                run_len = 1
        if remain > 0:
            runs.append((self._cluster_abs(run_start), min(remain, run_len * self.csz)))
        for off, ln in runs:
            if off + ln > self.base_off + self.vol_len:
                return ()
        return tuple(runs)

    def list_dir(self, cluster, size=0, no_fat_chain=False):
        if size > 0:
            n = min(256, (size + self.csz - 1) // self.csz)
            if no_fat_chain:
                clusters = list(range(cluster, min(cluster + n, self.cl_cnt + 2)))
            else:
                clusters = self._chain(cluster, n)
        else:
            clusters = self._chain(cluster, 256)
        data = b"".join(self._read_cluster(c) for c in clusters)
        dkey = None
        if self._dir_cache is not None:
            dkey = (self.vol_id, cluster, len(data), hashlib.blake2b(data, digest_size=16).digest())
            cached_dir = self._dir_cache.get(dkey)
            if cached_dir is not None:
                return cached_dir
        entries = []
        i = 0
        total = len(data)
        while i + 32 <= total:
            et = data[i]
            if et == 0x00:
                break
            if et != 0x85:
                i += 32
                continue
            sec_count = data[i + 1]
            set_end = i + 32 * (1 + sec_count)
            if sec_count < 2 or set_end > total:
                break
            raw = data[i:set_end]
            ok = _set_checksum(raw) == struct.unpack_from("<H", raw, 2)[0]
            attrs = struct.unpack_from("<H", raw, 4)[0]
            mtime = dos_time(struct.unpack_from("<I", raw, 12)[0], raw[23])
            name = ""
            first = size_ = vdl = 0
            no_chain = False
            for j in range(sec_count):
                sec = raw[32 * (1 + j):32 * (2 + j)]
                st = sec[0]
                if st == 0xC0:
                    flags = sec[1]
                    vdl = struct.unpack_from("<Q", sec, 8)[0]
                    first = struct.unpack_from("<I", sec, 20)[0]
                    size_ = struct.unpack_from("<Q", sec, 24)[0]
                    no_chain = bool(flags & 0x02)
                elif st == 0xC1:
                    name += sec[2:32].decode("utf-16-le", "ignore")
            name = name.split("\x00")[0]
            if not name or name in (".", ".."):
                i = set_end
                continue
            entries.append((name, bool(attrs & 0x10), first, size_, vdl, mtime, no_chain, ok))
            i = set_end
        out = tuple(entries)
        if dkey is not None:
            self._dir_cache[dkey] = out
        return out

    @staticmethod
    def find(entries, name):
        low = name.lower()
        for item in entries:
            if item[0].lower() == low:
                return item
        return None


class ImageIndex:
    """Thread-safe cached directory & readiness index over teslacam.img."""

    def __init__(self, img_path_fn, busy_fn=None, mounted_fn=None, ttl=1.0):
        self._img_path_fn = img_path_fn if callable(img_path_fn) else (lambda: img_path_fn)
        self._busy_fn = busy_fn or (lambda: False)
        self._mounted_fn = mounted_fn or (lambda: False)
        self.ttl = ttl
        self._lock = threading.RLock()
        self._refresh_cond = threading.Condition(self._lock)
        self._refreshing = False
        self._refresh_gen = 0
        self._version = 0
        self._last_refresh_ok = False
        self._checked_at = 0.0
        self._img_sig = None
        self._vol_id = ""
        self._img_ino = 0
        self._cats = {c: {} for c in CATS}
        self._ready_cache = {}
        self._meta_cache = {}
        self._dir_cache = {}
        self._verify_cache = None

    def invalidate(self):
        with self._lock:
            self._checked_at = 0.0
            self._img_sig = None
            self._verify_cache = None
            self._version += 1

    def _clear_locked(self):
        if self._vol_id or any(self._cats.values()):
            self._version += 1
        self._cats = {c: {} for c in CATS}
        self._vol_id = ""
        self._img_ino = 0
        self._img_sig = None
        self._verify_cache = None

    def snapshot_version(self):
        """Ensure index freshness (fast-path within TTL) and return an immutable cache key."""
        self.refresh(force=False)
        with self._lock:
            return (self._version, self._vol_id, self._img_sig)

    def _trim_caches_locked(self):
        if len(self._ready_cache) > _READY_CACHE_MAX:
            for k in list(self._ready_cache.keys())[:len(self._ready_cache) - _READY_CACHE_MAX // 2]:
                self._ready_cache.pop(k, None)
        if len(self._meta_cache) > _META_CACHE_MAX:
            for k in list(self._meta_cache.keys())[:len(self._meta_cache) - _META_CACHE_MAX // 2]:
                self._meta_cache.pop(k, None)
        if len(self._dir_cache) > _DIR_CACHE_MAX:
            for k in list(self._dir_cache.keys())[:len(self._dir_cache) - _DIR_CACHE_MAX // 2]:
                self._dir_cache.pop(k, None)

    def refresh(self, force=False):
        if self._busy_fn() or self._mounted_fn():
            with self._lock:
                self._clear_locked()
            return False
        img_path = self._img_path_fn()
        if not img_path:
            return False
        try:
            st = os.stat(img_path)
        except OSError:
            with self._lock:
                self._clear_locked()
            return False
        sig = (img_path, st.st_ino, st.st_size, st.st_mtime_ns)
        now = time.monotonic()
        with self._refresh_cond:
            if not force:
                if self._vol_id and now - self._checked_at < self.ttl:
                    return True
                if sig == self._img_sig and self._vol_id and now - self._checked_at < 15.0:
                    return True
            # Single-flight coalescing: only one thread scans teslacam.img at a time;
            # concurrent callers wait on the leader and share the freshly-built index.
            while self._refreshing:
                gen = self._refresh_gen
                self._refresh_cond.wait(timeout=30.0)
                if self._refresh_gen != gen:
                    if not force or self._checked_at >= now:
                        return self._last_refresh_ok
            now2 = time.monotonic()
            if not force:
                if self._vol_id and now2 - self._checked_at < self.ttl:
                    return True
                if sig == self._img_sig and self._vol_id and now2 - self._checked_at < 15.0:
                    return True
            self._refreshing = True
            ready_cache = dict(self._ready_cache)
            meta_cache = dict(self._meta_cache)
            dir_cache = dict(self._dir_cache)

        fd = -1
        ok = False
        try:
            fd = os.open(img_path, os.O_RDONLY | O_BINARY)
            fst = os.fstat(fd)
            volume = exfat_volume.detect_volume(fd)
            vol_id = volume["identity"]
            scanner = _ExFatScanner(fd, volume, dir_cache=dir_cache)
            root = scanner.list_dir(scanner.root_cl)
            cam = scanner.find(root, "TeslaCam")
            new_cats = {c: {} for c in CATS}
            if cam and cam[1]:
                cat_list = scanner.list_dir(cam[2], cam[3], cam[6])
                for cat in CATS:
                    cdir = scanner.find(cat_list, cat)
                    if not cdir or not cdir[1]:
                        continue
                    cat_map = new_cats[cat]
                    if cat == "RecentClips":
                        for name, is_dir, first, size, vdl, mtime, nfc, valid in scanner.list_dir(cdir[2], cdir[3], cdir[6]):
                            if is_dir or not valid or size <= 0 or vdl < size or not name.lower().endswith(".mp4"):
                                continue
                            m = TS_RE.match(name)
                            if not m:
                                continue
                            event = m.group(1)
                            extents = scanner.extents_for(first, size, nfc)
                            if not extents:
                                continue
                            rkey = (vol_id, first, size, vdl, mtime)
                            cached = ready_cache.get(rkey)
                            if cached is None:
                                cached = _parse_mp4_boxes(
                                    lambda off, cnt, _e=extents, _s=size: _read_extents(fd, _e, _s, off, cnt),
                                    size,
                                )
                                ready_cache[rkey] = cached
                            if not cached[0]:
                                continue
                            ev = cat_map.setdefault(event, {"videos": {}, "meta": {}})
                            ev["videos"][name] = ImageEntry(
                                cat, event, name, img_path, fst.st_ino, vol_id,
                                size, vdl, mtime, first, nfc, extents, duration=cached[1],
                            )
                    else:
                        for ev_name, is_dir, ev_cl, ev_sz, _, _, ev_nfc, ev_ok in scanner.list_dir(cdir[2], cdir[3], cdir[6]):
                            if not is_dir or not ev_ok:
                                continue
                            vids = {}
                            meta = {}
                            meta_entry = None
                            thumb_entry = None
                            for name, f_dir, first, size, vdl, mtime, nfc, valid in scanner.list_dir(ev_cl, ev_sz, ev_nfc):
                                if f_dir or not valid or size <= 0:
                                    continue
                                low = name.lower()
                                if low == "event.json" and size <= 65536:
                                    extents = scanner.extents_for(first, size, nfc)
                                    if extents:
                                        meta_entry = ImageEntry(
                                            cat, ev_name, name, img_path, fst.st_ino, vol_id,
                                            size, vdl, mtime, first, nfc, extents,
                                        )
                                    mkey = (vol_id, first, size, mtime)
                                    cached_meta = meta_cache.get(mkey)
                                    if cached_meta is None:
                                        if extents:
                                            raw = _read_extents(fd, extents, size, 0, size)
                                            try:
                                                parsed = json.loads(raw.decode("utf-8", errors="ignore"))
                                                cached_meta = parsed if isinstance(parsed, dict) else {}
                                            except Exception:
                                                cached_meta = {}
                                        else:
                                            cached_meta = {}
                                        meta_cache[mkey] = cached_meta
                                    meta = cached_meta
                                elif low == "thumb.png" and size <= 2 * 1024 * 1024 and vdl >= size:
                                    extents = scanner.extents_for(first, size, nfc)
                                    if extents:
                                        thumb_entry = ImageEntry(
                                            cat, ev_name, name, img_path, fst.st_ino, vol_id,
                                            size, vdl, mtime, first, nfc, extents,
                                        )
                                elif low.endswith(".mp4") and vdl >= size:
                                    extents = scanner.extents_for(first, size, nfc)
                                    if not extents:
                                        continue
                                    rkey = (vol_id, first, size, vdl, mtime)
                                    cached = ready_cache.get(rkey)
                                    if cached is None:
                                        cached = _parse_mp4_boxes(
                                            lambda off, cnt, _e=extents, _s=size: _read_extents(fd, _e, _s, off, cnt),
                                            size,
                                        )
                                        ready_cache[rkey] = cached
                                    if not cached[0]:
                                        continue
                                    vids[name] = ImageEntry(
                                        cat, ev_name, name, img_path, fst.st_ino, vol_id,
                                        size, vdl, mtime, first, nfc, extents, duration=cached[1],
                                    )
                            if vids:
                                cat_map[ev_name] = {
                                    "videos": vids, "meta": meta,
                                    "meta_entry": meta_entry, "thumb_entry": thumb_entry,
                                }
            with self._refresh_cond:
                if self._busy_fn() or self._mounted_fn():
                    self._clear_locked()
                    ok = False
                else:
                    self._cats = new_cats
                    self._vol_id = vol_id
                    self._img_ino = fst.st_ino
                    self._img_sig = (img_path, fst.st_ino, fst.st_size, fst.st_mtime_ns)
                    self._checked_at = time.monotonic()
                    self._version += 1
                    self._ready_cache.update(ready_cache)
                    self._meta_cache.update(meta_cache)
                    self._dir_cache.update(dir_cache)
                    self._trim_caches_locked()
                    ok = True
        except (OSError, ValueError):
            with self._refresh_cond:
                self._clear_locked()
                self._checked_at = time.monotonic()
                ok = False
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            with self._refresh_cond:
                self._refreshing = False
                self._refresh_gen += 1
                self._last_refresh_ok = ok
                self._refresh_cond.notify_all()
        return ok

    def list_category(self, cat, event=None, force=False):
        if cat not in CATS:
            return {}
        self.refresh(force=force)
        with self._lock:
            cmap = self._cats.get(cat) or {}
            if event is not None:
                item = cmap.get(event)
                if not item:
                    return {}
                return {event: {
                    "videos": dict(item["videos"]),
                    "meta": dict(item["meta"]),
                    "meta_entry": item.get("meta_entry"),
                    "thumb_entry": item.get("thumb_entry"),
                }}
            return {k: {
                "videos": dict(v["videos"]),
                "meta": dict(v["meta"]),
                "meta_entry": v.get("meta_entry"),
                "thumb_entry": v.get("thumb_entry"),
            } for k, v in cmap.items()}

    def get_event_files(self, cat, event, force=False):
        info = self.list_category(cat, event=event, force=force).get(event)
        return dict(info["videos"]) if info else {}

    def get_event_meta(self, cat, event, force=False):
        info = self.list_category(cat, event=event, force=force).get(event)
        return dict(info["meta"]) if info else {}

    def get_event_meta_entry(self, cat, event, force=False):
        info = self.list_category(cat, event=event, force=force).get(event)
        return info.get("meta_entry") if info else None

    def get_event_thumb(self, cat, event, max_bytes=2 * 1024 * 1024):
        """Read Tesla's event thumb.png directly from the USB exFAT image (even before MP4s finish)."""
        if cat not in CATS or cat == "RecentClips" or not event:
            return None
        if self._busy_fn() or self._mounted_fn():
            return None
        with self._lock:
            item = (self._cats.get(cat) or {}).get(event)
            entry = item.get("thumb_entry") if item else None
        if isinstance(entry, ImageEntry) and 0 < entry.size <= max_bytes and self.verify_entry(entry):
            try:
                with ImageStream(entry) as src:
                    data = src.read(max_bytes + 1)
                if data and len(data) == entry.size:
                    return data
            except OSError:
                pass
        img_path = self._img_path_fn()
        if not img_path or not os.path.isfile(img_path):
            return None
        fd = -1
        try:
            fd = os.open(img_path, os.O_RDONLY | O_BINARY)
            volume = exfat_volume.detect_volume(fd)
            scanner = _ExFatScanner(fd, volume)
            root = scanner.list_dir(scanner.root_cl)
            cam = scanner.find(root, "TeslaCam")
            if not cam or not cam[1]:
                return None
            cat_list = scanner.list_dir(cam[2], cam[3], cam[6])
            cdir = scanner.find(cat_list, cat)
            if not cdir or not cdir[1]:
                return None
            ev_list = scanner.list_dir(cdir[2], cdir[3], cdir[6])
            edir = scanner.find(ev_list, event)
            if not edir or not edir[1]:
                return None
            for fname, f_dir, first, size, vdl, _mtime, nfc, valid in scanner.list_dir(edir[2], edir[3], edir[6]):
                if f_dir or not valid or size <= 0 or size > max_bytes or vdl < size:
                    continue
                if fname.lower() == "thumb.png":
                    extents = scanner.extents_for(first, size, nfc)
                    if not extents:
                        return None
                    data = _read_extents(fd, extents, size, 0, size)
                    return data if len(data) == size else None
            return None
        except (OSError, ValueError):
            return None
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def scan_event_metas(self, cats=("SentryClips", "SavedClips")):
        """Lightweight read-only scan of TeslaCam/<cat>/<event>/event.json directly from USB image.
        Returns {cat: {ev_name: {'meta': dict, 'mtime': int, 'newest_mtime': int, 'video_count': int}}}
        or None if the USB image is unavailable/busy/mounted.
        Skips MP4 box parsing and RecentClips so 5s polling stays fast and low-overhead."""
        if self._busy_fn() or self._mounted_fn():
            return None
        img_path = self._img_path_fn()
        if not img_path or not os.path.isfile(img_path):
            return None
        result = {c: {} for c in cats if c in CATS and c != "RecentClips"}
        if not result:
            return result
        fd = -1
        try:
            fd = os.open(img_path, os.O_RDONLY | O_BINARY)
            volume = exfat_volume.detect_volume(fd)
            vol_id = volume["identity"]
            with self._lock:
                meta_cache = dict(self._meta_cache)
                dir_cache = dict(self._dir_cache)
            scanner = _ExFatScanner(fd, volume, dir_cache=dir_cache)
            root = scanner.list_dir(scanner.root_cl)
            cam = scanner.find(root, "TeslaCam")
            if not cam or not cam[1]:
                return result
            cat_list = scanner.list_dir(cam[2], cam[3], cam[6])
            new_meta_cache = {}
            for cat in result:
                cdir = scanner.find(cat_list, cat)
                if not cdir or not cdir[1]:
                    continue
                cmap = result[cat]
                for ev_name, is_dir, ev_cl, ev_sz, _, ev_mtime, ev_nfc, ev_ok in scanner.list_dir(cdir[2], cdir[3], cdir[6]):
                    if not is_dir or not ev_ok:
                        continue
                    meta = None
                    meta_mtime = 0
                    newest_mtime = ev_mtime or 0
                    video_count = 0
                    has_thumb = False
                    mp4_mtimes = {}
                    for fname, f_dir, first, size, vdl, mtime, nfc, valid in scanner.list_dir(ev_cl, ev_sz, ev_nfc):
                        if f_dir or not valid or size <= 0:
                            continue
                        if mtime > newest_mtime:
                            newest_mtime = mtime
                        low = fname.lower()
                        if low == "event.json" and size <= 65536 and vdl >= size:
                            meta_mtime = mtime
                            mkey = (vol_id, first, size, mtime)
                            cached_meta = meta_cache.get(mkey)
                            if cached_meta is None:
                                extents = scanner.extents_for(first, size, nfc)
                                if extents:
                                    raw = _read_extents(fd, extents, size, 0, size)
                                    try:
                                        parsed = json.loads(raw.decode("utf-8", errors="ignore"))
                                        cached_meta = parsed if isinstance(parsed, dict) else {}
                                    except Exception:
                                        cached_meta = {}
                                else:
                                    cached_meta = {}
                            if cached_meta:
                                new_meta_cache[mkey] = cached_meta
                                meta = cached_meta
                        elif low == "thumb.png" and size <= 2 * 1024 * 1024 and vdl >= size:
                            has_thumb = True
                        elif low.endswith(".mp4") and vdl >= size:
                            video_count += 1
                            mp4_mtimes[fname] = mtime
                    if meta:
                        trigger_ready = False
                        trigger_mtime = 0
                        if mp4_mtimes:
                            cam_raw = str(meta.get("camera", "")).strip()
                            cam_key = _CAM_SUFFIX.get(int(cam_raw)) if cam_raw.isdigit() else None
                            ts_dt = None
                            try:
                                ts_dt = datetime.datetime.strptime(str(meta.get("timestamp"))[:19], "%Y-%m-%dT%H:%M:%S")
                            except Exception:
                                ts_dt = None
                            if ts_dt is not None and cam_key:
                                for mf in sorted(mp4_mtimes):
                                    try:
                                        ms = datetime.datetime.strptime(mf[:19], "%Y-%m-%d_%H-%M-%S")
                                    except ValueError:
                                        continue
                                    off_s = (ts_dt - ms).total_seconds()
                                    if 0 <= off_s <= 70 and mf.rsplit("-", 1)[-1][:-4].lower() == cam_key:
                                        trigger_ready = True
                                        trigger_mtime = mp4_mtimes[mf]
                                        break
                            else:
                                fronts = [mf for mf in sorted(mp4_mtimes) if mf.lower().endswith("-front.mp4")]
                                pick_mf = fronts[0] if fronts else sorted(mp4_mtimes)[0]
                                trigger_ready = True
                                trigger_mtime = mp4_mtimes[pick_mf]
                        cmap[ev_name] = {
                            "meta": dict(meta),
                            "mtime": meta_mtime or newest_mtime,
                            "newest_mtime": newest_mtime,
                            "video_count": video_count,
                            "has_thumb": has_thumb,
                            "trigger_ready": trigger_ready,
                            "trigger_mtime": trigger_mtime,
                        }
            if new_meta_cache or dir_cache:
                with self._lock:
                    if new_meta_cache:
                        self._meta_cache.update(new_meta_cache)
                    self._dir_cache.update(dir_cache)
                    self._trim_caches_locked()
            return result
        except (OSError, ValueError):
            return None
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def get_file(self, cat, event, filename):
        if cat not in CATS:
            return None
        if not (self._busy_fn() or self._mounted_fn()):
            img_path = self._img_path_fn()
            if img_path:
                try:
                    st = os.stat(img_path)
                    sig = (img_path, st.st_ino, st.st_size, st.st_mtime_ns)
                    now = time.monotonic()
                    with self._lock:
                        same_img = self._img_sig is not None and self._img_sig[:3] == sig[:3]
                        hit_ttl = 60.0 if (sig == self._img_sig or cat != "RecentClips") else 15.0
                        if self._vol_id and same_img and now - self._checked_at < hit_ttl:
                            ev = (self._cats.get(cat) or {}).get(event)
                            found = ev["videos"].get(filename) if ev else None
                            if found is not None:
                                return found
                except OSError:
                    pass
        self.refresh(force=False)
        with self._lock:
            ev = (self._cats.get(cat) or {}).get(event)
            found = ev["videos"].get(filename) if ev else None
            stale = time.monotonic() - self._checked_at >= 0.25
        if found is None and stale:
            self.refresh(force=True)
            with self._lock:
                ev = (self._cats.get(cat) or {}).get(event)
                found = ev["videos"].get(filename) if ev else None
        return found

    def verify_entry(self, entry):
        """Fast check that the underlying image & exFAT volume identity are unchanged."""
        if not isinstance(entry, ImageEntry):
            return False
        if self._busy_fn() or self._mounted_fn():
            return False
        fd = -1
        try:
            fd = os.open(entry.img_path, os.O_RDONLY | O_BINARY)
            st = os.fstat(fd)
            if st.st_ino != entry.img_ino:
                self.invalidate()
                return False
            now = time.monotonic()
            with self._lock:
                vc = self._verify_cache
            if (vc is not None and (now - vc[0]) < 2.0
                    and vc[1] == entry.img_path and vc[2] == entry.img_ino
                    and vc[3] == st.st_size and vc[4] == entry.vol_id):
                # Fast 128-byte VBR signature check (catches any in-place reformat/serial change
                # without running the 5,632-iteration full exFAT boot checksum every request).
                hdr = exfat_volume.pread(fd, 128, vc[5])
                if hdr == vc[6]:
                    return True
            vol = exfat_volume.detect_volume(fd)
            if vol["identity"] != entry.vol_id:
                self.invalidate()
                return False
            voff = int(vol.get("offset", 0))
            vbr_sig = exfat_volume.pread(fd, 128, voff)
            if len(vbr_sig) == 128:
                with self._lock:
                    self._verify_cache = (now, entry.img_path, entry.img_ino, st.st_size, entry.vol_id, voff, vbr_sig)
            return True
        except (OSError, ValueError):
            self.invalidate()
            return False
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def copy_to_file(self, entry, dest_path, throttle_fn=None, drop_cache=False, drop_src_cache=False):
        """Atomically copy an ImageEntry to a regular archive file with optional throttling & page-cache eviction."""
        if not self.verify_entry(entry):
            raise FileNotFoundError("镜像卷已变更或不可用")
        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
        tmp = dest_path + ".%d.part" % os.getpid()
        written = 0
        flushed_off = 0
        try:
            with ImageStream(entry) as src, open(tmp, "wb") as dst:
                dst_fd = dst.fileno()
                while True:
                    t0 = time.monotonic() if throttle_fn is not None else 0.0
                    chunk = src.read(262144)
                    if not chunk:
                        break
                    dst.write(chunk)
                    clen = len(chunk)
                    written += clen
                    if drop_cache and written - flushed_off >= _COPY_FADV_STEP:
                        dst.flush()
                        fadvise_dontneed(dst_fd, flushed_off, written - flushed_off)
                        flushed_off = written
                    if throttle_fn is not None:
                        delay = throttle_fn(clen, time.monotonic() - t0)
                        if delay and delay > 0:
                            time.sleep(delay)
                if written != entry.size:
                    raise IOError("镜像读取不完整 %d/%d" % (written, entry.size))
                dst.flush()
                os.fsync(dst_fd)
                if drop_cache:
                    fadvise_dontneed(dst_fd, 0, written)
                if drop_src_cache and src.fd >= 0:
                    for ext_off, ext_len in entry.extents:
                        fadvise_dontneed(src.fd, ext_off, ext_len)
            if not self.verify_entry(entry):
                raise IOError("复制期间镜像卷发生变更")
            if entry.mtime > 0:
                try:
                    os.utime(tmp, (entry.mtime, entry.mtime))
                except OSError:
                    pass
            os.replace(tmp, dest_path)
            return written
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass


# ---------------- MP4 Box / FastStart / Lossless Orig-HLS ----------------

MP4_FASTSTART_CONTAINERS = frozenset((b"moov", b"trak", b"mdia", b"minf", b"stbl"))
MP4_IDENTITY_MATRIX = struct.pack(">9I", 0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000)


def mp4_box(box_type, payload):
    return struct.pack(">I4s", 8 + len(payload), box_type) + payload


def mp4_iter_boxes(buf, start, end):
    pos = start
    while pos + 8 <= end:
        ln, typ = struct.unpack_from(">I4s", buf, pos)
        hdr = 8
        if ln == 1:
            if pos + 16 > end:
                return
            ln = struct.unpack_from(">Q", buf, pos + 8)[0]
            hdr = 16
        elif ln == 0:
            ln = end - pos
        if ln < hdr or pos + ln > end:
            return
        yield typ, pos + hdr, pos + ln, pos, pos + ln
        pos += ln


def mp4_duration_from_stream(stream, size):
    """Read only MP4 box headers from a seekable binary stream and return mvhd duration in seconds."""
    def box(pos, limit):
        stream.seek(pos)
        length, kind = struct.unpack(">I4s", stream.read(8))
        header = 8
        if length == 1:
            length, = struct.unpack(">Q", stream.read(8))
            header = 16
        if length == 0:
            length = limit - pos
        if length < header or pos + length > limit:
            raise ValueError("invalid MP4 box")
        return kind, pos + header, pos + length

    pos, end = 0, size
    while pos + 8 <= end:
        kind, payload, nxt = box(pos, end)
        if kind == b"moov":
            pos, end = payload, nxt
            while pos + 8 <= end:
                kind, payload, pos = box(pos, end)
                if kind == b"mvhd":
                    stream.seek(payload)
                    version = stream.read(1)
                    if version not in (b"\x00", b"\x01"):
                        return None
                    wide = version == b"\x01"
                    stream.seek(payload + (20 if wide else 12))
                    scale, count = struct.unpack(
                        ">IQ" if wide else ">II",
                        stream.read(12 if wide else 8),
                    )
                    if scale and 0 < count < (2 ** (64 if wide else 32) - 1):
                        return count / scale
                    return None
            return None
        pos = nxt
    return None


class FastStartPlan:
    __slots__ = ("header", "mdat_orig_start", "moov_orig_end", "moov_size", "total_size")

    def __init__(self, header, mdat_orig_start, moov_orig_end, moov_size, total_size):
        self.header = header
        self.mdat_orig_start = mdat_orig_start
        self.moov_orig_end = moov_orig_end
        self.moov_size = moov_size
        self.total_size = total_size


class FastStartStream:
    """零拷贝虚拟 FastStart MP4 流：将文件尾部的 moov 动态前移到 mdat 之前，
    总文件长度不变、不写磁盘、不转码，兼容普通归档文件与 U 盘镜像直读流。"""
    __slots__ = ("_raw", "_plan", "_pos", "faststart")

    def __init__(self, raw_stream, plan):
        self._raw = raw_stream
        self._plan = plan
        self._pos = 0
        self.faststart = True

    def seek(self, pos, whence=os.SEEK_SET):
        if whence == os.SEEK_SET:
            npos = pos
        elif whence == os.SEEK_CUR:
            npos = self._pos + pos
        elif whence == os.SEEK_END:
            npos = self._plan.total_size + pos
        else:
            raise ValueError("unsupported whence")
        self._pos = max(0, min(self._plan.total_size, int(npos)))
        return self._pos

    def read(self, n=-1):
        p = self._plan
        pos = self._pos
        if pos >= p.total_size:
            return b""
        rem = (p.total_size - pos) if (n is None or n < 0) else min(int(n), p.total_size - pos)
        if rem <= 0:
            return b""
        out = bytearray()
        hdr_end = len(p.header)
        mdat_virt_end = p.moov_orig_end
        while rem > 0 and pos < p.total_size:
            if pos < hdr_end:
                take = min(rem, hdr_end - pos)
                out.extend(p.header[pos:pos + take])
                pos += take
                rem -= take
            elif pos < mdat_virt_end:
                take = min(rem, mdat_virt_end - pos)
                self._raw.seek(pos - p.moov_size)
                chunk = self._raw.read(take)
                if not chunk:
                    break
                out.extend(chunk)
                pos += len(chunk)
                rem -= len(chunk)
            else:
                take = min(rem, p.total_size - pos)
                self._raw.seek(pos)
                chunk = self._raw.read(take)
                if not chunk:
                    break
                out.extend(chunk)
                pos += len(chunk)
                rem -= len(chunk)
        self._pos = pos
        return bytes(out)

    def iter_segments(self, start, length):
        """Yield zero-copy transfer segments for [start, start+length):
        ('bytes', memoryview) for the patched moov header and ('file', fd, abs_off, seg_len)
        for file/image-backed mdat/tail ranges (or None if the raw stream is not fd-backed)."""
        p = self._plan
        pos = max(0, int(start))
        rem = min(max(0, int(length)), max(0, p.total_size - pos))
        hdr_end = len(p.header)
        mdat_virt_end = p.moov_orig_end
        raw = self._raw
        raw_is_img = hasattr(raw, "iter_fd_ranges")
        raw_fd = -1
        if not raw_is_img:
            fileno_fn = getattr(raw, "fileno", None)
            if callable(fileno_fn):
                try:
                    raw_fd = fileno_fn()
                except (OSError, ValueError, AttributeError):
                    raw_fd = -1
        if not raw_is_img and raw_fd < 0:
            return None
        segs = []
        hdr_view = memoryview(p.header)
        while rem > 0 and pos < p.total_size:
            if pos < hdr_end:
                take = min(rem, hdr_end - pos)
                segs.append(("bytes", hdr_view[pos:pos + take]))
                pos += take
                rem -= take
            elif pos < mdat_virt_end:
                take = min(rem, mdat_virt_end - pos)
                raw_off = pos - p.moov_size
                if raw_is_img:
                    for fd, abs_off, seg_len in raw.iter_fd_ranges(raw_off, take):
                        segs.append(("file", fd, abs_off, seg_len))
                else:
                    segs.append(("file", raw_fd, raw_off, take))
                pos += take
                rem -= take
            else:
                take = min(rem, p.total_size - pos)
                if raw_is_img:
                    for fd, abs_off, seg_len in raw.iter_fd_ranges(pos, take):
                        segs.append(("file", fd, abs_off, seg_len))
                else:
                    segs.append(("file", raw_fd, pos, take))
                pos += take
                rem -= take
        return segs

    def close(self):
        self._raw.close()


def patch_moov_chunk_offsets(buf, delta, start, end, mdat_orig_start, moov_orig_start):
    """递归遍历 moov 内部容器，将指向 [mdat_orig_start, moov_orig_start) 的 stco/co64 偏移加上 +delta。"""
    pos = start
    patched = 0
    while pos + 8 <= end:
        ln, typ = struct.unpack_from(">I4s", buf, pos)
        hdr = 8
        if ln == 1:
            if pos + 16 > end:
                return None
            ln = struct.unpack_from(">Q", buf, pos + 8)[0]
            hdr = 16
        elif ln == 0:
            ln = end - pos
        if ln < hdr or pos + ln > end:
            return None
        body_start = pos + hdr
        body_end = pos + ln
        if typ in MP4_FASTSTART_CONTAINERS:
            sub = patch_moov_chunk_offsets(buf, delta, body_start, body_end, mdat_orig_start, moov_orig_start)
            if sub is None:
                return None
            patched += sub
        elif typ == b"stco":
            if body_start + 8 > body_end:
                return None
            count = struct.unpack_from(">I", buf, body_start + 4)[0]
            if body_start + 8 + count * 4 > body_end:
                return None
            off = body_start + 8
            for _ in range(count):
                val = struct.unpack_from(">I", buf, off)[0]
                if mdat_orig_start <= val < moov_orig_start:
                    nval = val + delta
                    if nval > 0xFFFFFFFF:
                        return None
                    struct.pack_into(">I", buf, off, nval)
                    patched += 1
                off += 4
        elif typ == b"co64":
            if body_start + 8 > body_end:
                return None
            count = struct.unpack_from(">I", buf, body_start + 4)[0]
            if body_start + 8 + count * 8 > body_end:
                return None
            off = body_start + 8
            for _ in range(count):
                val = struct.unpack_from(">Q", buf, off)[0]
                if mdat_orig_start <= val < moov_orig_start:
                    struct.pack_into(">Q", buf, off, val + delta)
                    patched += 1
                off += 8
        pos = body_end
    return patched


def build_faststart_plan(raw_stream, size):
    """解析顶层 MP4 Box，仅当 moov 位于 mdat 之后时生成零拷贝 FastStart 映射计划。"""
    if size < 64:
        return None
    pos = 0
    mdat_start = None
    moov_start = None
    moov_end = None
    boxes_seen = 0
    while pos + 8 <= size and boxes_seen < 64:
        raw_stream.seek(pos)
        hdr = raw_stream.read(16)
        if len(hdr) < 8:
            return None
        ln, typ = struct.unpack_from(">I4s", hdr, 0)
        hdr_len = 8
        if ln == 1:
            if len(hdr) < 16:
                return None
            ln = struct.unpack_from(">Q", hdr, 8)[0]
            hdr_len = 16
        elif ln == 0:
            ln = size - pos
        if ln < hdr_len or pos + ln > size:
            return None
        if typ == b"moof":
            return None  # 已经是分片 fMP4，无需重写
        if typ == b"mdat" and mdat_start is None:
            mdat_start = pos
        elif typ == b"moov":
            if mdat_start is None:
                return None  # moov 已在 mdat 之前，本身就是 faststart
            if moov_start is not None:
                return None  # 异常多 moov，原样回退
            moov_start = pos
            moov_end = pos + ln
        pos += ln
        boxes_seen += 1
    if mdat_start is None or moov_start is None:
        return None
    moov_size = moov_end - moov_start
    if mdat_start <= 0 or mdat_start > 65536 or moov_size <= 16 or moov_size > 2 * 1024 * 1024:
        return None
    raw_stream.seek(0)
    prefix = raw_stream.read(mdat_start)
    if len(prefix) != mdat_start:
        return None
    raw_stream.seek(moov_start)
    moov_buf = bytearray(raw_stream.read(moov_size))
    if len(moov_buf) != moov_size:
        return None
    patched = patch_moov_chunk_offsets(moov_buf, moov_size, 0, moov_size, mdat_start, moov_start)
    if not patched:
        return None
    return FastStartPlan(prefix + bytes(moov_buf), mdat_start, moov_end, moov_size, size)


class OrigHlsIndex:
    """纯 Python 无损原画 fMP4 HLS 切片索引（零转码、零落盘，供 iOS Safari MSE 原画秒播/秒跳）。"""
    __slots__ = (
        "rev", "timescale", "total_ticks", "duration", "codec", "init_bytes",
        "sizes", "durs", "offsets", "cto", "sync_set", "segments", "target_duration",
    )

    def __init__(self, rev, timescale, total_ticks, codec, init_bytes,
                 sizes, durs, offsets, cto, sync_set, segments):
        self.rev = rev
        self.timescale = timescale
        self.total_ticks = total_ticks
        self.duration = total_ticks / float(timescale)
        self.codec = codec
        self.init_bytes = init_bytes
        self.sizes = sizes
        self.durs = durs
        self.offsets = offsets
        self.cto = cto
        self.sync_set = sync_set
        self.segments = tuple(segments)
        max_dur = max((seg[3] / float(timescale) for seg in segments), default=1.0)
        self.target_duration = max(1, int(math.ceil(max_dur)))


def build_orig_hls_index(raw_stream, size, rev, target_sec=1.5):
    """解析常规 MP4 的 moov 元数据，生成 CMAF init.mp4 与按关键帧对齐的 ~1.5s 无损分片表。"""
    if size < 64:
        return None
    pos = 0
    moov_start = None
    moov_end = None
    boxes_seen = 0
    while pos + 8 <= size and boxes_seen < 64:
        raw_stream.seek(pos)
        hdr = raw_stream.read(16)
        if len(hdr) < 8:
            return None
        ln, typ = struct.unpack_from(">I4s", hdr, 0)
        hdr_len = 8
        if ln == 1:
            if len(hdr) < 16:
                return None
            ln = struct.unpack_from(">Q", hdr, 8)[0]
            hdr_len = 16
        elif ln == 0:
            ln = size - pos
        if ln < hdr_len or pos + ln > size:
            return None
        if typ == b"moof":
            return None  # 已是分片 MP4
        if typ == b"moov":
            if moov_start is not None:
                return None
            moov_start = pos
            moov_end = pos + ln
        pos += ln
        boxes_seen += 1
    if moov_start is None:
        return None
    moov_size = moov_end - moov_start
    if moov_size <= 16 or moov_size > 4 * 1024 * 1024:
        return None
    raw_stream.seek(moov_start)
    moov_buf = raw_stream.read(moov_size)
    if len(moov_buf) != moov_size:
        return None
    # 找到第一个视频轨道 (hdlr == 'vide')
    moov_body_start = 16 if struct.unpack_from(">I", moov_buf, 0)[0] == 1 else 8
    video_trak = None
    for typ, bs, be, _, _ in mp4_iter_boxes(moov_buf, moov_body_start, moov_size):
        if typ != b"trak":
            continue
        is_vide = False
        for t2, bs2, be2, _, _ in mp4_iter_boxes(moov_buf, bs, be):
            if t2 == b"mdia":
                for t3, bs3, be3, _, _ in mp4_iter_boxes(moov_buf, bs2, be2):
                    if t3 == b"hdlr" and be3 - bs3 >= 12 and moov_buf[bs3 + 8:bs3 + 12] == b"vide":
                        is_vide = True
                        break
                break
        if is_vide:
            video_trak = (bs, be)
            break
    if video_trak is None:
        return None

    tkhd_matrix = MP4_IDENTITY_MATRIX
    width_fp = 0
    height_fp = 0
    timescale = 0
    stbl_span = None
    for typ, bs, be, _, _ in mp4_iter_boxes(moov_buf, video_trak[0], video_trak[1]):
        if typ == b"tkhd" and be - bs >= 84:
            ver = moov_buf[bs]
            if ver == 0 and be - bs >= 84:
                tkhd_matrix = moov_buf[bs + 36:bs + 72]
                width_fp, height_fp = struct.unpack_from(">II", moov_buf, bs + 76)
            elif ver == 1 and be - bs >= 96:
                tkhd_matrix = moov_buf[bs + 48:bs + 84]
                width_fp, height_fp = struct.unpack_from(">II", moov_buf, bs + 88)
        elif typ == b"mdia":
            for t2, bs2, be2, _, _ in mp4_iter_boxes(moov_buf, bs, be):
                if t2 == b"mdhd" and be2 - bs2 >= 20:
                    ver = moov_buf[bs2]
                    if ver == 0 and be2 - bs2 >= 20:
                        timescale = struct.unpack_from(">I", moov_buf, bs2 + 12)[0]
                    elif ver == 1 and be2 - bs2 >= 32:
                        timescale = struct.unpack_from(">I", moov_buf, bs2 + 20)[0]
                elif t2 == b"minf":
                    for t3, bs3, be3, _, _ in mp4_iter_boxes(moov_buf, bs2, be2):
                        if t3 == b"stbl":
                            stbl_span = (bs3, be3)
                            break
    if not (0 < timescale <= 10000000) or stbl_span is None:
        return None

    stbl_boxes = {}
    for typ, bs, be, _, _ in mp4_iter_boxes(moov_buf, stbl_span[0], stbl_span[1]):
        if typ not in stbl_boxes:
            stbl_boxes[typ] = (bs, be)
    for req in (b"stsd", b"stsz", b"stts", b"stsc"):
        if req not in stbl_boxes:
            return None
    if b"stco" not in stbl_boxes and b"co64" not in stbl_boxes:
        return None

    # 1) stsd: 校验编码并保留首条视频描述（HW4 hev1 改写为 iOS 兼容的 hvc1）
    s_bs, s_be = stbl_boxes[b"stsd"]
    if s_be - s_bs < 16:
        return None
    stsd_cnt = struct.unpack_from(">I", moov_buf, s_bs + 4)[0]
    if stsd_cnt < 1:
        return None
    e_len, e_typ = struct.unpack_from(">I4s", moov_buf, s_bs + 8)
    if e_len < 86 or s_bs + 8 + e_len > s_be:
        return None
    if e_typ not in (b"avc1", b"avc3", b"hvc1", b"hev1"):
        return None
    entry_bytes = bytearray(moov_buf[s_bs + 8:s_bs + 8 + e_len])
    want_cfg = b"avcC" if e_typ in (b"avc1", b"avc3") else b"hvcC"
    cfg_payload = None
    for c_typ, c_bs, c_be, _, _ in mp4_iter_boxes(entry_bytes, 86, len(entry_bytes)):
        if c_typ == want_cfg:
            cfg_payload = bytes(entry_bytes[c_bs:c_be])
            break
    if not cfg_payload:
        return None
    if e_typ == b"hev1":
        entry_bytes[4:8] = b"hvc1"
        e_typ = b"hvc1"
    if want_cfg == b"avcC" and len(cfg_payload) >= 4:
        codec_str = "avc1.%02x%02x%02x" % (cfg_payload[1], cfg_payload[2], cfg_payload[3])
    else:
        codec_str = e_typ.decode("ascii", "ignore")
    if width_fp == 0 or height_fp == 0:
        w16, h16 = struct.unpack_from(">HH", entry_bytes, 32)
        if w16 > 0 and h16 > 0:
            width_fp, height_fp = w16 << 16, h16 << 16
    stsd_box = mp4_box(b"stsd", struct.pack(">II", 0, 1) + bytes(entry_bytes))

    # 2) stsz: 帧大小表
    z_bs, z_be = stbl_boxes[b"stsz"]
    if z_be - z_bs < 12:
        return None
    uniform_sz, sample_count = struct.unpack_from(">II", moov_buf, z_bs + 4)
    if sample_count < 1 or sample_count > 300000:
        return None
    if uniform_sz != 0:
        sizes = array.array("I", [uniform_sz]) * sample_count
    else:
        if z_bs + 12 + sample_count * 4 > z_be:
            return None
        sizes = array.array("I", struct.unpack_from(">%dI" % sample_count, moov_buf, z_bs + 12))

    # 3) stts: 解码时长表
    t_bs, t_be = stbl_boxes[b"stts"]
    if t_be - t_bs < 8:
        return None
    t_cnt = struct.unpack_from(">I", moov_buf, t_bs + 4)[0]
    if t_bs + 8 + t_cnt * 8 > t_be:
        return None
    durs = array.array("I")
    for i in range(t_cnt):
        cnt, delta = struct.unpack_from(">II", moov_buf, t_bs + 8 + i * 8)
        rem = sample_count - len(durs)
        if rem <= 0:
            break
        if cnt > rem:
            cnt = rem
        if cnt > 0:
            durs.extend([delta] * cnt)
    if len(durs) != sample_count:
        return None
    last_nz = 0
    for i in range(sample_count):
        dv = durs[i]
        if dv > 0:
            last_nz = dv
        else:
            durs[i] = last_nz if (i == sample_count - 1 and last_nz > 0) else 1

    # 4) ctts (可选): 渲染偏移表 (B 帧视频)
    cto = None
    if b"ctts" in stbl_boxes:
        c_bs, c_be = stbl_boxes[b"ctts"]
        if c_be - c_bs < 8:
            return None
        c_ver = moov_buf[c_bs]
        c_cnt = struct.unpack_from(">I", moov_buf, c_bs + 4)[0]
        if c_bs + 8 + c_cnt * 8 > c_be:
            return None
        c_fmt = ">Ii" if c_ver == 1 else ">II"
        cto_arr = array.array("i")
        has_nonzero = False
        for i in range(c_cnt):
            cnt, val = struct.unpack_from(c_fmt, moov_buf, c_bs + 8 + i * 8)
            if val > 0x7FFFFFFF or val < -0x80000000:
                return None
            rem = sample_count - len(cto_arr)
            if rem <= 0:
                break
            if cnt > rem:
                cnt = rem
            if cnt > 0:
                if val != 0:
                    has_nonzero = True
                cto_arr.extend([val] * cnt)
        if len(cto_arr) != sample_count:
            return None
        if has_nonzero:
            cto = cto_arr

    # 5) stco / co64 + stsc: 每帧精确文件偏移
    if b"co64" in stbl_boxes:
        o_bs, o_be = stbl_boxes[b"co64"]
        if o_be - o_bs < 8:
            return None
        o_cnt = struct.unpack_from(">I", moov_buf, o_bs + 4)[0]
        if o_cnt < 1 or o_bs + 8 + o_cnt * 8 > o_be:
            return None
        chunk_offsets = struct.unpack_from(">%dQ" % o_cnt, moov_buf, o_bs + 8)
    else:
        o_bs, o_be = stbl_boxes[b"stco"]
        if o_be - o_bs < 8:
            return None
        o_cnt = struct.unpack_from(">I", moov_buf, o_bs + 4)[0]
        if o_cnt < 1 or o_bs + 8 + o_cnt * 4 > o_be:
            return None
        chunk_offsets = struct.unpack_from(">%dI" % o_cnt, moov_buf, o_bs + 8)

    sc_bs, sc_be = stbl_boxes[b"stsc"]
    if sc_be - sc_bs < 8:
        return None
    sc_cnt = struct.unpack_from(">I", moov_buf, sc_bs + 4)[0]
    if sc_cnt < 1 or sc_bs + 8 + sc_cnt * 12 > sc_be:
        return None
    stsc_entries = [
        struct.unpack_from(">III", moov_buf, sc_bs + 8 + i * 12)
        for i in range(sc_cnt)
    ]
    offsets = array.array("Q", [0]) * sample_count
    s_idx = 0
    n_chunks = len(chunk_offsets)
    for k, (first_c, spc, _sdi) in enumerate(stsc_entries):
        if first_c < 1 or spc < 1:
            return None
        c_start = first_c - 1
        c_end = (stsc_entries[k + 1][0] - 1) if (k + 1 < sc_cnt) else n_chunks
        if c_start > c_end or c_end > n_chunks:
            return None
        for ci in range(c_start, c_end):
            off = chunk_offsets[ci]
            for _ in range(spc):
                if s_idx >= sample_count:
                    break
                sz = sizes[s_idx]
                if off + sz > size:
                    return None
                offsets[s_idx] = off
                off += sz
                s_idx += 1
            if s_idx >= sample_count:
                break
        if s_idx >= sample_count:
            break
    if s_idx != sample_count:
        return None

    # 6) stss: 关键帧表 (无 stss 代表全关键帧)
    if b"stss" in stbl_boxes:
        k_bs, k_be = stbl_boxes[b"stss"]
        if k_be - k_bs < 8:
            return None
        k_cnt = struct.unpack_from(">I", moov_buf, k_bs + 4)[0]
        if k_cnt < 1 or k_bs + 8 + k_cnt * 4 > k_be:
            return None
        raw_sync = struct.unpack_from(">%dI" % k_cnt, moov_buf, k_bs + 8)
        sync_indices = sorted({s - 1 for s in raw_sync if 1 <= s <= sample_count})
        if not sync_indices:
            return None
        if sync_indices[0] > 0:
            first_sync = sync_indices[0]
            lead_ticks = 0
            for si in range(first_sync):
                lead_ticks += durs[si]
            if lead_ticks > int(round(5.0 * timescale)) or durs[first_sync] + lead_ticks > 0xFFFFFFFF:
                return None
            durs[first_sync] += lead_ticks
        sync_set = frozenset(sync_indices)
    else:
        sync_indices = list(range(sample_count))
        sync_set = None

    # 7) 按关键帧边界聚合 ~target_sec (默认 1.5s) 切片，尾部 <0.35s 并入前片
    gops = []
    dts = 0
    n_gops = len(sync_indices)
    for gi in range(n_gops):
        g0 = sync_indices[gi]
        g1 = sync_indices[gi + 1] if (gi + 1 < n_gops) else sample_count
        gdur = 0
        for si in range(g0, g1):
            gdur += durs[si]
        gops.append((g0, g1, dts, gdur))
        dts += gdur
    total_ticks = dts
    if total_ticks <= 0:
        return None
    target_ticks = max(1, int(round(float(target_sec) * timescale)))
    min_tail_ticks = max(1, int(round(0.35 * timescale)))
    segments = []
    seg_s0, seg_s1, seg_dts, seg_dur = gops[0]
    for g0, g1, _gdts, gdur in gops[1:]:
        if seg_dur >= target_ticks:
            segments.append((seg_s0, seg_s1, seg_dts, seg_dur))
            seg_s0, seg_s1, seg_dts, seg_dur = g0, g1, _gdts, gdur
        else:
            seg_s1 = g1
            seg_dur += gdur
    if segments and seg_dur < min_tail_ticks:
        p0, _p1, pdts, pdur = segments[-1]
        segments[-1] = (p0, seg_s1, pdts, pdur + seg_dur)
    else:
        segments.append((seg_s0, seg_s1, seg_dts, seg_dur))

    # 8) 预构造 CMAF init.mp4 (ftyp + empty moov + mvex/trex)
    ftyp = mp4_box(b"ftyp", b"isom" + struct.pack(">I", 512) + b"isomiso5iso6mp41cmfc")
    mvhd = mp4_box(
        b"mvhd",
        struct.pack(">IIIIIIH10s", 0, 0, 0, timescale, 0, 0x00010000, 0x0100, b"\x00" * 10)
        + MP4_IDENTITY_MATRIX
        + b"\x00" * 24
        + struct.pack(">I", 2),
    )
    tkhd = mp4_box(
        b"tkhd",
        struct.pack(">IIIIII8sHHHH", 3, 0, 0, 1, 0, 0, b"\x00" * 8, 0, 0, 0, 0)
        + tkhd_matrix
        + struct.pack(">II", width_fp, height_fp),
    )
    mdhd = mp4_box(b"mdhd", struct.pack(">IIIIIHH", 0, 0, 0, timescale, 0, 0x55C4, 0))
    hdlr = mp4_box(b"hdlr", struct.pack(">II4s12s", 0, 0, b"vide", b"\x00" * 12) + b"VideoHandler\x00")
    vmhd = mp4_box(b"vmhd", struct.pack(">IHHHH", 1, 0, 0, 0, 0))
    dinf = mp4_box(b"dinf", mp4_box(b"dref", struct.pack(">II", 0, 1) + mp4_box(b"url ", struct.pack(">I", 1))))
    stbl = mp4_box(
        b"stbl",
        stsd_box
        + mp4_box(b"stts", struct.pack(">II", 0, 0))
        + mp4_box(b"stsc", struct.pack(">II", 0, 0))
        + mp4_box(b"stsz", struct.pack(">III", 0, 0, 0))
        + mp4_box(b"stco", struct.pack(">II", 0, 0)),
    )
    minf = mp4_box(b"minf", vmhd + dinf + stbl)
    mdia = mp4_box(b"mdia", mdhd + hdlr + minf)
    trak = mp4_box(b"trak", tkhd + mdia)
    mvex = mp4_box(b"mvex", mp4_box(b"trex", struct.pack(">IIIIII", 0, 1, 1, 0, 0, 0)))
    init_bytes = ftyp + mp4_box(b"moov", mvhd + trak + mvex)

    return OrigHlsIndex(
        rev, timescale, total_ticks, codec_str, init_bytes,
        sizes, durs, offsets, cto, sync_set, segments,
    )


def build_orig_hls_segment(raw_stream, idx, seg_idx):
    """按切片索引直读原片 mdat 对应字节，零转码封装为标准 CMAF styp+moof+mdat 分片。"""
    start_idx, end_idx, base_dts, _dur_ticks = idx.segments[seg_idx]
    count = end_idx - start_idx
    sizes = idx.sizes
    durs = idx.durs
    offsets = idx.offsets
    cto = idx.cto
    sync_set = idx.sync_set

    has_cto = False
    cto_signed = False
    if cto is not None:
        for i in range(start_idx, end_idx):
            cv = cto[i]
            if cv != 0:
                has_cto = True
                if cv < 0:
                    cto_signed = True
                    break

    styp = mp4_box(b"styp", b"msdh" + struct.pack(">I", 0) + b"msdhmsixcmfc")
    mfhd = mp4_box(b"mfhd", struct.pack(">II", 0, seg_idx + 1))
    tfhd = mp4_box(b"tfhd", struct.pack(">II", 0x020000, 1))
    tfdt = mp4_box(b"tfdt", struct.pack(">IQ", 0x01000000, base_dts))

    trun_flags = 0x000001 | 0x000100 | 0x000200 | 0x000400 | (0x000800 if has_cto else 0)
    trun_ver = 1 if cto_signed else 0
    entry_size = 16 if has_cto else 12
    trun_box_len = 20 + count * entry_size
    traf_box_len = 8 + len(tfhd) + len(tfdt) + trun_box_len
    moof_box_len = 8 + len(mfhd) + traf_box_len
    data_offset = moof_box_len + 8

    trun_buf = bytearray(trun_box_len)
    struct.pack_into(">I4sIIi", trun_buf, 0, trun_box_len, b"trun", (trun_ver << 24) | trun_flags, count, data_offset)
    pos = 20
    if has_cto:
        efmt = ">IIIi" if cto_signed else ">IIII"
        for i in range(start_idx, end_idx):
            sflags = 0x02000000 if (sync_set is None or i in sync_set) else 0x01010000
            struct.pack_into(efmt, trun_buf, pos, durs[i], sizes[i], sflags, cto[i])
            pos += 16
    else:
        for i in range(start_idx, end_idx):
            sflags = 0x02000000 if (sync_set is None or i in sync_set) else 0x01010000
            struct.pack_into(">III", trun_buf, pos, durs[i], sizes[i], sflags)
            pos += 12

    moof = mp4_box(b"moof", mfhd + mp4_box(b"traf", tfhd + tfdt + bytes(trun_buf)))

    # 合并连续字节区间: TeslaCam stco_cnt=1 时整个分片合并为 1 次 seek + 1 次顺序 read
    runs = []
    total_payload = 0
    cur_off = -1
    cur_len = 0
    for i in range(start_idx, end_idx):
        off = offsets[i]
        sz = sizes[i]
        total_payload += sz
        if cur_len > 0 and off == cur_off + cur_len:
            cur_len += sz
        else:
            if cur_len > 0:
                runs.append((cur_off, cur_len))
            cur_off = off
            cur_len = sz
    if cur_len > 0:
        runs.append((cur_off, cur_len))

    chunks = [styp, moof, struct.pack(">I4s", 8 + total_payload, b"mdat")]
    for run_off, run_len in runs:
        raw_stream.seek(run_off)
        buf = raw_stream.read(run_len)
        if len(buf) != run_len:
            raise OSError("short read building orig-hls segment")
        chunks.append(buf)
    return b"".join(chunks)


def orig_hls_playlist(idx, file_url, watch="", at=0.0):
    fields = {"file": file_url, "rev": idx.rev}
    if watch:
        fields["watch"] = watch
    base_q = urllib.parse.urlencode(fields)
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:7",
        "#EXT-X-PLAYLIST-TYPE:VOD",
        "#EXT-X-TARGETDURATION:%d" % idx.target_duration,
        "#EXT-X-MEDIA-SEQUENCE:0",
        "#EXT-X-INDEPENDENT-SEGMENTS",
    ]
    if at and at > 0.0:
        clamped = max(0.0, min(float(at), max(0.0, idx.duration - 0.01)))
        if clamped > 0.0:
            lines.append("#EXT-X-START:TIME-OFFSET=%.4f,PRECISE=YES" % clamped)
    lines.append('#EXT-X-MAP:URI="init.mp4?%s"' % base_q)
    ts = float(idx.timescale)
    for seg_i, (_s0, _s1, _dts, dur_ticks) in enumerate(idx.segments):
        lines.append("#EXTINF:%.6f," % (dur_ticks / ts))
        lines.append("part.m4s?%s&seg=%d" % (base_q, seg_i))
    lines.append("#EXT-X-ENDLIST")
    return ("\n".join(lines) + "\n").encode("utf-8")


# ---------------- Tesla SEI Protobuf & MP4 Sample Telemetry ----------------

def pb_varint(b, i):
    r = 0
    s = 0
    while True:
        x = b[i]
        i += 1
        r |= (x & 0x7F) << s
        if not x & 0x80:
            return r, i
        s += 7


def pb_decode(b):
    out = {}
    i = 0
    n = len(b)
    while i < n:
        try:
            key, i = pb_varint(b, i)
        except (IndexError, ValueError):
            break
        fn, wt = key >> 3, key & 7
        try:
            if wt == 0:
                out[fn], i = pb_varint(b, i)
            elif wt == 5:
                out[fn] = struct.unpack("<f", b[i:i + 4])[0]
                i += 4
            elif wt == 1:
                out[fn] = struct.unpack("<d", b[i:i + 8])[0]
                i += 8
            elif wt == 2:
                ln, j = pb_varint(b, i)
                i = j + ln
            else:
                return None
        except (IndexError, struct.error, ValueError):
            return None
    return out if i == n else None


def strip_emulation(b):
    out = bytearray()
    zeros = 0
    for x in b:
        if zeros >= 2 and x == 3:
            zeros = 0
            continue
        out.append(x)
        zeros = zeros + 1 if x == 0 else 0
    return bytes(out)


def mp4_video_samples(stream, max_samples=4000, with_duration=False, with_timing=False):
    """解析 MP4 moov, 返回 [(offset, size), ...] 与 lenSize; 失败返回 None"""
    stream.seek(0, 2)
    fsize = stream.tell()
    pos = 0
    moov_rng = None
    while pos + 8 <= fsize:
        stream.seek(pos)
        hdr = stream.read(8)
        if len(hdr) < 8:
            break
        size = struct.unpack(">I", hdr[:4])[0]
        typ = hdr[4:8]
        hsz = 8
        if size == 1:
            ext = stream.read(8)
            if len(ext) < 8:
                break
            size = struct.unpack(">Q", ext)[0]
            hsz = 16
        elif size == 0:
            size = fsize - pos
        if size < hsz:
            break
        if typ == b"moov":
            moov_rng = (pos + hsz, pos + size)
            break
        pos += size
    if not moov_rng:
        return None
    stream.seek(moov_rng[0])
    moov = stream.read(moov_rng[1] - moov_rng[0])

    def find1(name, s, e):
        for typ, cs, ce, _, _ in mp4_iter_boxes(moov, s, e):
            if typ == name:
                return cs, ce
        return None

    mv_s, mv_e = 0, len(moov)
    duration = 0.0
    if with_duration:
        mvhd = find1(b"mvhd", mv_s, mv_e)
        if mvhd:
            start = mvhd[0]
            if moov[start] == 0:
                scale, ticks = struct.unpack_from(">II", moov, start + 12)
            else:
                scale, ticks = struct.unpack_from(">IQ", moov, start + 20)
            if scale and 0 < ticks <= scale * 120:
                duration = ticks / scale

    stbl = None
    video_trak = None
    video_mdia = None
    for typ, ts, te, _, _ in mp4_iter_boxes(moov, mv_s, mv_e):
        if typ != b"trak":
            continue
        r = find1(b"mdia", ts, te)
        if not r:
            continue
        r2 = find1(b"minf", r[0], r[1])
        if not r2:
            continue
        r3 = find1(b"stbl", r2[0], r2[1])
        if not r3:
            continue
        stsd = find1(b"stsd", r3[0], r3[1])
        if stsd and moov.find(b"avcC", stsd[0], stsd[1]) > 0:
            stbl = r3
            video_trak = (ts, te)
            video_mdia = r
            break
    if not stbl:
        if with_timing:
            return None
        return ([], 0, duration) if with_duration else None
    s, e = stbl
    stsd = find1(b"stsd", s, e)
    avc = moov.find(b"avcC", stsd[0], stsd[1])
    len_size = (moov[avc + 8] & 3) + 1
    a = find1(b"stsz", s, e)[0]
    uniform = struct.unpack(">I", moov[a + 4:a + 8])[0]
    n = struct.unpack(">I", moov[a + 8:a + 12])[0]
    if uniform:
        sizes = [uniform] * n
    else:
        take = min(n, max_samples * 2)
        sizes = list(struct.unpack(">%dI" % take, moov[a + 12:a + 12 + 4 * take]))
    ca = find1(b"stco", s, e)[0]
    nch = struct.unpack(">I", moov[ca + 4:ca + 8])[0]
    chunks = struct.unpack(">%dI" % nch, moov[ca + 8:ca + 8 + 4 * nch])
    sa = find1(b"stsc", s, e)[0]
    ns = struct.unpack(">I", moov[sa + 4:sa + 8])[0]
    stsc = struct.unpack(">%dIII" % ns, moov[sa + 8:sa + 8 + 12 * ns])
    offs = []
    si = 0
    for ci in range(nch):
        run = None
        for k in range(ns):
            if stsc[k * 3] - 1 <= ci:
                run = stsc[k * 3:k * 3 + 3]
        per = run[1] if run else 1
        o = chunks[ci]
        for _ in range(per):
            if si >= len(sizes) or len(offs) >= max_samples:
                break
            offs.append((o, sizes[si]))
            o += sizes[si]
            si += 1
    if with_timing:
        mdhd = find1(b"mdhd", video_mdia[0], video_mdia[1])
        stts = find1(b"stts", s, e)
        ctts = find1(b"ctts", s, e)
        if len(offs) != n or not mdhd or not stts or ctts or moov[mdhd[0]] not in (0, 1):
            return None
        scale = struct.unpack_from(">I", moov, mdhd[0] + (20 if moov[mdhd[0]] else 12))[0]
        if not scale:
            return None
        edts = find1(b"edts", video_trak[0], video_trak[1])
        elst = find1(b"elst", *edts) if edts else None
        if elst:
            version = moov[elst[0]]
            entries = struct.unpack_from(">I", moov, elst[0] + 4)[0]
            if version not in (0, 1) or entries != 1:
                return None
            media_time = struct.unpack_from(">q" if version else ">i", moov, elst[0] + (16 if version else 12))[0]
            if media_time != 0:
                return None
        deltas = []
        count = struct.unpack_from(">I", moov, stts[0] + 4)[0]
        for index in range(count):
            samples, ticks = struct.unpack_from(">II", moov, stts[0] + 8 + index * 8)
            if samples > n - len(deltas):
                return None
            deltas.extend([ticks / scale] * samples)
        if len(deltas) != n:
            return None
        return offs, len_size, deltas
    return (offs, len_size, duration) if with_duration else (offs, len_size)


def tesla_sei(nal):
    if not nal or nal[0] & 31 != 6:
        return None
    for i in range(3, min(len(nal), 100)):
        if nal[i] == 0x42:
            continue
        if nal[i] == 0x69:
            return pb_decode(strip_emulation(nal[i + 1:-1]))
        break
    return None


def sample_tesla_sei(stream, offset, length, len_size, sei_fn=None):
    """Read only the leading NAL headers of an MP4 video sample to extract Tesla SEI without loading the full slice."""
    sei_parser = sei_fn or tesla_sei
    stream.seek(offset)
    head = stream.read(min(1024, length))
    if not head:
        return None
    pos = 0
    while pos + len_size < length:
        if pos + len_size + 1 <= len(head):
            n2 = int.from_bytes(head[pos:pos + len_size], "big")
            nal_hdr = head[pos + len_size]
        elif pos < 4096:
            stream.seek(offset + pos)
            hdr = stream.read(len_size + 1)
            if len(hdr) != len_size + 1:
                break
            n2 = int.from_bytes(hdr[:-1], "big")
            nal_hdr = hdr[-1]
        else:
            break
        payload_off = pos + len_size
        next_pos = payload_off + n2
        if n2 <= 0 or next_pos > length:
            break
        nal_type = nal_hdr & 0x1F
        if nal_type == 6 and n2 <= 4096:
            if next_pos <= len(head):
                nal = head[payload_off:next_pos]
            else:
                stream.seek(offset + payload_off)
                nal = stream.read(n2)
            msg = sei_parser(nal)
            if msg and (1 in msg or 3 in msg):
                return msg
        elif nal_type in (1, 5) and n2 > 4096:
            break
        pos = next_pos
    return None


def clip_continuity_from_indexed(stream, indexed, sei_fn=None):
    """Extract head/tail SEI sequence continuity and frame step medians from pre-indexed MP4 samples."""
    sei_parser = sei_fn or tesla_sei
    offsets, prefix, deltas = indexed
    if len(offsets) < 8:
        return None
    edges = []
    for indexes in (range(min(32, len(offsets))), range(max(0, len(offsets) - 32), len(offsets))):
        sequences = []
        for index in indexes:
            pos, length = offsets[index]
            end = pos + length
            sequence = None
            while pos + prefix < end:
                stream.seek(pos)
                header = stream.read(prefix + 1)
                if len(header) != prefix + 1:
                    return None
                length = int.from_bytes(header[:prefix], "big")
                payload = pos + prefix
                pos = payload + length
                if not length or pos > end:
                    return None
                if header[-1] & 31 != 6 or length > 65536:
                    continue
                stream.seek(payload)
                message = sei_parser(stream.read(length))
                if message and message.get(1) == 1:
                    sequence = message.get(3, 0)
                    break
            if not isinstance(sequence, int) or sequence < 0:
                return None
            sequences.append(sequence)
        if any(b != a + 1 for a, b in zip(sequences, sequences[1:])):
            return None
        steps = [deltas[i] for i in indexes if deltas[i] > 0]
        if len(steps) < 7:
            return None
        step = statistics.median(steps)
        if not .005 <= step <= 1:
            return None
        edges.append((sequences[0], sequences[-1], step))
    return {"first": edges[0][0], "last": edges[1][1],
            "head_step": edges[0][2], "tail_step": edges[1][2]}


def drive_clip_gears_from_indexed(stream, indexed, moving_kmh=0.5, sei_fn=None):
    """Sample SEI gear transitions from a seekable MP4 stream using pre-indexed sample offsets."""
    sei_parser = sei_fn or tesla_sei
    offsets, prefix, duration = indexed
    gears = []
    if not duration or not offsets:
        return duration or 60, gears
    stride = max(1, int(len(offsets) / duration / 4))
    indexes = list(range(0, len(offsets) - 1, stride)) + [len(offsets) - 1]
    for i in indexes:
        start, size = offsets[i]
        stop = start + size
        pos = start
        stream.seek(start)
        head = stream.read(min(1024, size))
        while pos + prefix < stop:
            idx = pos - start
            if idx + prefix + 1 <= len(head):
                length = int.from_bytes(head[idx:idx + prefix], "big")
                nal_type = head[idx + prefix] & 31
            else:
                stream.seek(pos)
                header = stream.read(prefix + 1)
                if len(header) != prefix + 1:
                    break
                length = int.from_bytes(header[:-1], "big")
                nal_type = header[-1] & 31
            payload = pos + prefix
            pos = payload + length
            if not length or pos > stop:
                break
            if nal_type != 6 or length > 4096:
                continue
            if pos - start <= len(head):
                nal = head[payload - start:pos - start]
            else:
                stream.seek(payload)
                nal = stream.read(length)
            msg = sei_parser(nal)
            if msg and 3 in msg:
                gear = msg.get(2, 0)
                if gear in (1, 2) and abs(msg.get(4, 0.0)) * 3.6 <= moving_kmh:
                    gear = 4
                if gear in (0, 1, 2, 4) and (not gears or gears[-1][1] != gear):
                    gears.append([round(i * duration / len(offsets), 3), gear])
                break
    return round(duration, 3), gears


def parse_telemetry_from_indexed(stream, offs, len_size, fsize, duration, stride=3, sei_fn=None):
    """Extract frame-by-frame Tesla SEI telemetry dict from an open MP4 stream."""
    if not duration or len(offs) < 2:
        return None
    fps = len(offs) / float(duration)
    frames = []
    gear_map = {0: "P", 1: "D", 2: "R", 3: "N"}
    checked = 0
    for k in range(0, len(offs), stride):
        o, ln = offs[k]
        if o + ln > fsize:
            continue
        checked += 1
        msg = sample_tesla_sei(stream, o, ln, len_size, sei_fn=sei_fn)
        if not msg:
            if not frames and checked == 12:
                has_later = False
                for probe_k in (len(offs) // 2, len(offs) - 1):
                    if probe_k <= k:
                        continue
                    po, pln = offs[probe_k]
                    if po + pln <= fsize and sample_tesla_sei(stream, po, pln, len_size, sei_fn=sei_fn):
                        has_later = True
                        break
                if not has_later:
                    return None
            continue
        spd = msg.get(4, 0.0) * 3.6
        frames.append([
            round(k / fps, 2),
            gear_map.get(msg.get(2, 0), "P"),
            round(spd, 1),
            int(round(msg.get(5, 0.0))),
            round(msg.get(6, 0.0), 1),
            1 if msg.get(9) else 0,
            1 if msg.get(7) else (2 if msg.get(8) else 0),
            int(msg.get(10, 0)),
            round(msg.get(11, 0.0), 6),
            round(msg.get(12, 0.0), 6),
            round(msg.get(13, 0.0), 1),
            round(msg.get(14, 0.0), 2),
            round(msg.get(15, 0.0), 2),
            round(msg.get(16, 0.0), 2),
        ])
    if not frames:
        return None
    speeds = [f[2] for f in frames]
    brakes = sum(1 for f in frames if f[5])
    return {
        "fps": round(fps, 2),
        "count": len(offs),
        "duration": round(duration, 2),
        "max_speed": max(speeds),
        "avg_speed": round(sum(speeds) / len(speeds), 1),
        "brake_ratio": round(brakes * 100.0 / len(frames), 1),
        "frames": frames,
    }


# ---------------- PNG Binary Helpers (Apple Touch Icon / Manifest) ----------------

def png_chunk(typ, payload):
    return struct.pack(">I", len(payload)) + typ + payload + struct.pack(">I", zlib.crc32(typ + payload) & 0xFFFFFFFF)


def flatten_rgba_png_on_white(data):
    """将非隔行 8-bit RGBA PNG 合成到纯白不透明底 (RGB color_type=2)，避免 iOS 主屏幕把透明四角涂黑。
    其他格式或超大图像直接原样返回，绝不抛错。"""
    try:
        if not data or len(data) < 33 or data[:8] != b"\x89PNG\r\n\x1a\n":
            return data
        pos = 8
        w = h = bit_depth = color_type = comp = filt = interlace = None
        idat_parts = []
        while pos + 8 <= len(data):
            ln, typ = struct.unpack(">I4s", data[pos:pos + 8])
            pos += 8
            if pos + ln + 4 > len(data):
                return data
            payload = data[pos:pos + ln]
            pos += ln + 4
            if typ == b"IHDR" and ln == 13:
                w, h, bit_depth, color_type, comp, filt, interlace = struct.unpack(">IIBBBBB", payload)
            elif typ == b"IDAT":
                idat_parts.append(payload)
            elif typ == b"IEND":
                break
        if w is None or bit_depth != 8 or color_type != 6 or comp != 0 or filt != 0 or interlace != 0:
            return data
        if w <= 0 or h <= 0 or w * h > 1024 * 1024:
            return data
        raw = zlib.decompress(b"".join(idat_parts))
        stride = w * 4
        if len(raw) < h * (stride + 1):
            return data
        prev = bytearray(stride)
        out = bytearray()
        idx = 0
        for _ in range(h):
            ftype = raw[idx]
            idx += 1
            line = raw[idx:idx + stride]
            idx += stride
            row = bytearray(stride)
            if ftype == 0:
                row[:] = line
            elif ftype == 1:
                for i in range(stride):
                    a = row[i - 4] if i >= 4 else 0
                    row[i] = (line[i] + a) & 0xFF
            elif ftype == 2:
                for i in range(stride):
                    row[i] = (line[i] + prev[i]) & 0xFF
            elif ftype == 3:
                for i in range(stride):
                    a = row[i - 4] if i >= 4 else 0
                    row[i] = (line[i] + ((a + prev[i]) >> 1)) & 0xFF
            elif ftype == 4:
                for i in range(stride):
                    a = row[i - 4] if i >= 4 else 0
                    b = prev[i]
                    c = prev[i - 4] if i >= 4 else 0
                    p = a + b - c
                    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                    pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                    row[i] = (line[i] + pr) & 0xFF
            else:
                return data
            prev = row
            out.append(0)
            for i in range(0, stride, 4):
                a = row[i + 3]
                if a == 255:
                    out.extend(row[i:i + 3])
                elif a == 0:
                    out.extend((255, 255, 255))
                else:
                    inv = 255 - a
                    out.append((row[i] * a + 255 * inv + 127) // 255)
                    out.append((row[i + 1] * a + 255 * inv + 127) // 255)
                    out.append((row[i + 2] * a + 255 * inv + 127) // 255)
        ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
        return (b"\x89PNG\r\n\x1a\n"
                + png_chunk(b"IHDR", ihdr)
                + png_chunk(b"IDAT", zlib.compress(bytes(out), 6))
                + png_chunk(b"IEND", b""))
    except Exception:
        return data


def png_size_str(data, fallback="180x180"):
    if data and len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        w, h = struct.unpack(">II", data[16:24])
        if w > 0 and h > 0:
            return "%dx%d" % (w, h)
    return fallback
