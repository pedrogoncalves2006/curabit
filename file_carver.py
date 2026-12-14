#!/usr/bin/env python3
"""Recovers deleted files by signature (data carving).

Scans a disk image (.img, .dd, .iso) or a block device, finds known file
headers, works out where each file ends and copies it to an output folder. The
source is only ever opened for reading.

Examples:
    python file_carver.py --source usb.img --output recovered
    python file_carver.py --source usb.img --output photos --types jpg,png
    sudo python3 file_carver.py --source /dev/sdb --output /mnt/other/rec
    python file_carver.py --source \\\\.\\E: --output D:\\rec
    python file_carver.py --source \\\\.\\E: --create-image D:\\usb.img

Physical devices require sudo (Linux/macOS) or an Administrator terminal
(Windows).

Only files stored contiguously can be fully recovered. Original names are
recovered from FAT32 directory entries when those still exist.

To add a simple format (header + footer), register it:
    SIGNATURES["rtf"] = Signature("rtf", b"{\\\\rtf1", footer=b"}\\x00")
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import lzma
import os
import re
import shutil
import stat
import struct
import sys
import time
import zipfile
import zlib
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable, Dict, Iterator, List, Optional, Set, Tuple

from fat32 import NameIndex

try:
    from tqdm import tqdm
except ImportError:
    tqdm = None

KIB = 1024
MIB = 1024 * KIB

ALIGNMENT = 4096          # Valid multiple for both 512 and 4096-byte sectors.
CACHE_WINDOW = 64 * KIB   # Window used for the small reads made by extractors.
SEARCH_WINDOW = 256 * KIB # Step of the footer search.
COPY_BLOCK = MIB
MAX_CONSECUTIVE_BAD_BLOCKS = 4096  # 16 MiB unreadable in a row: give up.
MAX_ZIP_CHECK = 1024 * MIB  # Decompressed data checked per ZIP (zip bombs).

DEFAULT_CHUNK_SIZE = 4 * MIB
DEFAULT_MAX_SIZE = 50 * MIB
LOG_NAME = "recovery_log.csv"


class CarverError(Exception):
    """Expected error, shown to the user without a traceback."""


# ---------------------------------------------------------------------------
# Windows helpers
# ---------------------------------------------------------------------------

def _is_windows_device(path: str) -> bool:
    return os.name == "nt" and path.startswith(("\\\\.\\", "\\\\?\\Volume{"))


def _windows_ioctl(handle: int, code: int, out_size: int) -> Optional[bytes]:
    """Runs a query DeviceIoControl; returns None on failure."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.DeviceIoControl.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
        wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    buffer = ctypes.create_string_buffer(out_size)
    returned = wintypes.DWORD()
    ok = kernel32.DeviceIoControl(
        handle, code, None, 0, buffer, out_size, ctypes.byref(returned), None)
    return buffer.raw if ok else None


def _windows_device_number(device: str) -> Optional[Tuple[int, int, int]]:
    """Returns (type, disk number, partition) of a disk or volume.

    The device is opened with zero access (attribute queries only), which does
    not require administrator rights.
    """
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    share_read_write, open_existing = 0x3, 3
    handle = kernel32.CreateFileW(
        device, 0, share_read_write, None, open_existing, 0, None)
    if handle is None or handle == wintypes.HANDLE(-1).value:
        return None
    try:
        ioctl_storage_get_device_number = 0x2D1080
        raw = _windows_ioctl(handle, ioctl_storage_get_device_number, 12)
    finally:
        kernel32.CloseHandle(handle)
    return struct.unpack("<III", raw) if raw else None


def _windows_volume_of(path: Path) -> Optional[str]:
    """Returns the volume (\\\\?\\Volume{GUID}) holding an existing path."""
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    mount = ctypes.create_unicode_buffer(32768)
    if not kernel32.GetVolumePathNameW(ctypes.c_wchar_p(str(path)), mount, len(mount)):
        return None
    volume = ctypes.create_unicode_buffer(64)
    if not kernel32.GetVolumeNameForVolumeMountPointW(mount, volume, len(volume)):
        return None
    return volume.value.rstrip("\\")


# ---------------------------------------------------------------------------
# Source protection
# ---------------------------------------------------------------------------

def _linux_backing_devices(dev: int) -> Set[str]:
    """Devices (from sysfs) on which `dev` is stored."""
    found: Set[str] = set()
    pending = [os.path.realpath(f"/sys/dev/block/{os.major(dev)}:{os.minor(dev)}")]
    while pending:
        path = pending.pop()
        if path in found or not os.path.isdir(path):
            continue
        found.add(path)
        if os.path.exists(os.path.join(path, "partition")):
            pending.append(os.path.dirname(path))
        slaves = os.path.join(path, "slaves")  # LVM, LUKS, RAID.
        if os.path.isdir(slaves):
            pending.extend(os.path.realpath(os.path.join(slaves, s))
                           for s in os.listdir(slaves))
    return found


def output_is_on_source(source: str, output: Path) -> Optional[bool]:
    """Tells whether `output` is inside the `source` device.

    Writing to the scanned disk would destroy the very data being recovered.
    Returns None when it cannot be determined.
    """
    existing = output.absolute()
    while not existing.exists() and existing != existing.parent:
        existing = existing.parent

    if _is_windows_device(source):
        volume = _windows_volume_of(existing)
        src = _windows_device_number(source)
        dst = _windows_device_number(volume) if volume else None
        if src is None or dst is None:
            return None
        same_disk = src[:2] == dst[:2]
        whole_disk = src[2] in (0, 0xFFFFFFFF)
        return same_disk and (whole_disk or src[2] == dst[2])

    info = os.stat(source)
    if stat.S_ISREG(info.st_mode):
        return False
    out_dev = os.stat(existing).st_dev
    if stat.S_ISBLK(info.st_mode) and info.st_rdev == out_dev:
        return True
    if sys.platform.startswith("linux") and stat.S_ISBLK(info.st_mode):
        backing = _linux_backing_devices(out_dev)
        if backing:
            src_path = os.path.realpath(
                f"/sys/dev/block/{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}")
            return src_path in backing
    return None


def check_destination(source: str, destination: Path) -> None:
    """Refuses any destination stored on the source itself."""
    on_source = output_is_on_source(source, destination)
    if on_source:
        raise CarverError(
            "The destination is on the source device itself. Writing there "
            "would overwrite the deleted data; use another disk.")
    if on_source is None:
        print("WARNING: could not confirm that the destination is on another "
              "disk. Check it before continuing.", file=sys.stderr)


def prepare_output(source: str, output: Path) -> None:
    """Validates and creates the output folder, which must be new or empty."""
    if output.exists() and not output.is_dir():
        raise CarverError(f"The output is not a folder: {output}")
    check_destination(source, output)
    try:
        output.mkdir(parents=True, exist_ok=True)
        if any(output.iterdir()):
            raise CarverError(
                f"The output folder is not empty: {output}. "
                "Use a new folder so that recoveries are not mixed.")
    except OSError as exc:
        raise CarverError(f"Could not use the output {output}: {exc}") from exc


# ---------------------------------------------------------------------------
# Reading the source
# ---------------------------------------------------------------------------

@dataclass
class _SearchIndex:
    """Known occurrences of a pattern within [lo, hi)."""
    lo: int
    hi: int
    hits: List[int]


class SourceReader:
    """Read-only random access to a disk image or device.

    Reads are aligned, as raw devices require on Windows. Unreadable sectors
    are replaced with zeros and counted in `bad_bytes`, so that a physical
    defect does not stop the scan.
    """

    def __init__(self, path: str):
        self.path = path
        self.bad_bytes = 0
        self._consecutive_bad = 0
        self._cache_start = 0
        self._cache = b""
        self._indexes: Dict[bytes, _SearchIndex] = {}

        if not _is_windows_device(path) and os.path.isdir(path):
            hint = (f" To read the whole drive, use \\\\.\\{path[:2]}"
                    if re.fullmatch(r"[A-Za-z]:[\\/]?", path) else "")
            raise CarverError(f"The source is a folder: {path}.{hint}")
        try:
            self._fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        except PermissionError as exc:
            how = ("run as Administrator" if os.name == "nt"
                   else "run with sudo")
            raise CarverError(
                f"Permission denied reading {path}. "
                f"For physical devices, {how}.") from exc
        except FileNotFoundError as exc:
            raise CarverError(f"Source not found: {path}") from exc
        except OSError as exc:
            raise CarverError(f"Could not open {path}: {exc}") from exc
        self.size = self._detect_size()

    def __enter__(self) -> "SourceReader":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self) -> None:
        os.close(self._fd)

    def _detect_size(self) -> Optional[int]:
        """Total size in bytes, or None if the system does not report it."""
        if _is_windows_device(self.path):
            import msvcrt
            ioctl_disk_get_length_info = 0x7405C
            raw = _windows_ioctl(
                msvcrt.get_osfhandle(self._fd), ioctl_disk_get_length_info, 8)
            return struct.unpack("<q", raw)[0] if raw else None
        try:
            size = os.lseek(self._fd, 0, os.SEEK_END)
        except OSError:
            return None
        if size == 0 and not stat.S_ISREG(os.fstat(self._fd).st_mode):
            return None  # E.g. /dev/diskN on macOS.
        return size

    def read_at(self, offset: int, size: int) -> bytes:
        """Reads up to `size` bytes at `offset`; returns fewer only at the end."""
        if size <= 0 or offset < 0:
            return b""
        if size > CACHE_WINDOW:
            return self._read(offset, size)
        rel = offset - self._cache_start
        if rel < 0 or rel + size > len(self._cache):
            self._cache_start = offset - offset % ALIGNMENT
            self._cache = self._read(self._cache_start, CACHE_WINDOW + ALIGNMENT)
            rel = offset - self._cache_start
        return self._cache[rel:rel + size]

    def _read(self, offset: int, size: int) -> bytes:
        begin = offset - offset % ALIGNMENT
        end = -(-(offset + size) // ALIGNMENT) * ALIGNMENT
        if self.size is not None:
            end = min(end, self.size)
        if end <= begin:
            return b""
        data = self._read_aligned(begin, end - begin)
        skip = offset - begin
        if skip == 0 and len(data) <= size:
            return data
        return data[skip:skip + size]

    def _read_aligned(self, offset: int, size: int) -> bytes:
        try:
            os.lseek(self._fd, offset, os.SEEK_SET)
            parts = []
            remaining = size
            while remaining:
                part = os.read(self._fd, remaining)
                if not part:
                    break
                parts.append(part)
                remaining -= len(part)
            self._consecutive_bad = 0
            return b"".join(parts)
        except OSError as exc:
            if self.size is None:
                return b""  # Size unknown: the error marks the end.
            if size > ALIGNMENT:
                # Split in half until the unreadable sectors are isolated.
                half = -(-(size // 2) // ALIGNMENT) * ALIGNMENT
                return (self._read_aligned(offset, half)
                        + self._read_aligned(offset + half, size - half))
            self._consecutive_bad += 1
            if self._consecutive_bad > MAX_CONSECUTIVE_BAD_BLOCKS:
                raise CarverError(
                    f"Reads keep failing near offset {offset} "
                    f"({exc}). The device was disconnected or is badly "
                    "damaged; create an image with ddrescue first.") from exc
            self.bad_bytes += size
            return bytes(size)

    def find(self, pattern: bytes, start: int, end: int) -> Optional[int]:
        """First occurrence of `pattern` contained in [start, end).

        Results are indexed, so many orphan headers in the same region do not
        cause tens of megabytes to be read over and over.
        """
        index = self._indexes.get(pattern)
        if index is None or not index.lo <= start <= index.hi:
            index = self._indexes[pattern] = _SearchIndex(start, start, [])
        while True:
            i = bisect_left(index.hits, start)
            if i < len(index.hits):
                hit = index.hits[i]
                return hit if hit + len(pattern) <= end else None
            if index.hi + len(pattern) > end:
                return None
            data = self.read_at(index.hi, SEARCH_WINDOW + len(pattern) - 1)
            if len(data) < len(pattern):
                return None
            index.hits.extend(index.hi + p for p in iter_find(data, pattern))
            index.hi += len(data) - len(pattern) + 1


def iter_find(data: bytes, pattern: bytes) -> Iterator[int]:
    """Positions of every occurrence of `pattern` in `data`."""
    pos = data.find(pattern)
    while pos != -1:
        yield pos
        pos = data.find(pattern, pos + 1)


# ---------------------------------------------------------------------------
# Signatures and extractors
# ---------------------------------------------------------------------------

NO_FOOTER = "end of file not found within the size limit"
TOO_BIG = "larger than the size limit"
BROKEN = "corrupted or fragmented structure"
BAD_CHECKSUM = "checksum mismatch"


@dataclass(frozen=True)
class CarveResult:
    """Outcome of analysing a candidate.

    `end` is the absolute end offset (exclusive). `problem` is None when the
    structure is complete. `kind` refines the type (e.g. a zip that is a docx).
    `verified` tells that the checksums stored in the file were confirmed.
    """
    end: int
    problem: Optional[str] = None
    kind: Optional[str] = None
    verified: bool = False


# Receives (reader, signature, start, limit) and returns None when the header
# is a coincidence, that is, when the bytes after it make no sense.
Extractor = Callable[[SourceReader, "Signature", int, int], Optional[CarveResult]]


def extract_by_footer(reader: SourceReader, sig: "Signature",
                      start: int, limit: int) -> Optional[CarveResult]:
    """Generic extractor: ends at the first footer found."""
    body = start + sig.header_offset + len(sig.header)
    hit = reader.find(sig.footer, body, limit)
    if hit is None:
        return CarveResult(limit, NO_FOOTER)
    return CarveResult(hit + len(sig.footer))


_JPEG_SCAN_END = re.compile(rb"\xff[^\x00\xd0-\xd7\xff]", re.DOTALL)
_JPEG_SOF = frozenset(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}
_JPEG_SEGMENTS = _JPEG_SOF | {0xC4, 0xCC} | set(range(0xDA, 0xF0)) | {0xFE}


def extract_jpeg(reader: SourceReader, sig: "Signature",
                 start: int, limit: int) -> Optional[CarveResult]:
    """Walks the JPEG segments up to the EOI marker (FF D9).

    Looking for the first FF D9 would cut almost every camera or phone photo,
    because the thumbnail embedded in the EXIF data has its own FF D9.
    """
    pos = start + 2
    seen_sof = in_scan = False
    while pos < limit:
        if in_scan:
            data = reader.read_at(pos, CACHE_WINDOW)
            match = _JPEG_SCAN_END.search(data)
            if match is None:
                if len(data) < 2:
                    break
                pos += len(data) - 1  # Keep 1 byte: FF may be at the edge.
                continue
            pos += match.start()
            in_scan = False

        head = reader.read_at(pos, 4)
        if len(head) < 2:
            break
        marker = head[1]
        if head[0] == 0xFF and marker == 0xFF:  # Fill byte.
            pos += 1
            continue
        if head[0] == 0xFF and marker == 0xD9 and seen_sof:
            if pos + 2 > limit:
                break
            return CarveResult(pos + 2)
        length = int.from_bytes(head[2:4], "big")
        if head[0] != 0xFF or marker not in _JPEG_SEGMENTS or length < 2:
            return CarveResult(pos, BROKEN) if seen_sof else None
        if marker in _JPEG_SOF:
            seen_sof = True
        elif marker == 0xDA:
            if not seen_sof:
                return None
            in_scan = True
        pos += 2 + length
    return CarveResult(limit, NO_FOOTER) if seen_sof else None


def _crc32_of(reader: SourceReader, start: int, end: int) -> int:
    crc = 0
    while start < end:
        block = reader.read_at(start, min(COPY_BLOCK, end - start))
        if not block:
            break
        crc = zlib.crc32(block, crc)
        start += len(block)
    return crc


def extract_png(reader: SourceReader, sig: "Signature",
                start: int, limit: int) -> Optional[CarveResult]:
    """Walks the PNG chunks up to IEND, checking the CRC of each one."""
    pos = start + len(sig.header)
    if reader.read_at(pos, 8) != b"\x00\x00\x00\rIHDR":
        return None
    intact = True
    while True:
        head = reader.read_at(pos, 8)
        if len(head) < 8:
            return CarveResult(limit, NO_FOOTER)
        length, kind = struct.unpack(">I4s", head)
        if not kind.isalpha() or length > 0x7FFFFFFF:
            return CarveResult(pos, BROKEN)
        next_pos = pos + 12 + length  # length + type + data + CRC
        if next_pos > limit:
            return CarveResult(limit, TOO_BIG)
        if kind == b"IEND":
            if reader.read_at(pos + 4, 8) != sig.footer:
                return CarveResult(pos, BROKEN)
            return CarveResult(next_pos, None if intact else BAD_CHECKSUM,
                               verified=intact)
        stored = int.from_bytes(reader.read_at(next_pos - 4, 4), "big")
        intact = intact and _crc32_of(reader, pos + 4, next_pos - 4) == stored
        pos = next_pos


def extract_gif(reader: SourceReader, sig: "Signature",
                start: int, limit: int) -> Optional[CarveResult]:
    """Walks the GIF blocks up to the trailer (3B).

    The trailer is a single byte, far too common to be searched for.
    """
    head = reader.read_at(start, 13)
    if len(head) < 13 or head[4:6] not in (b"7a", b"9a"):
        return None

    def color_table(flags: int) -> int:
        return 3 << ((flags & 7) + 1) if flags & 0x80 else 0

    pos = start + 13 + color_table(head[10])
    has_image = False
    while pos < limit:
        block = reader.read_at(pos, 10)
        if block[:1] == b"\x3b" and has_image:
            return CarveResult(pos + 1)
        if block[:1] == b"\x21":
            pos += 2
        elif block[:1] == b"\x2c" and len(block) == 10:
            pos += 10 + color_table(block[9]) + 1
            has_image = True
        else:
            return CarveResult(pos, BROKEN) if has_image else None
        while pos < limit:  # Data sub-blocks, ended by an empty one.
            size = reader.read_at(pos, 1)
            pos += 1 + (size[0] if size else 0)
            if not size or not size[0]:
                break
    return CarveResult(limit, NO_FOOTER) if has_image else None


_PDF_CONTINUES = re.compile(rb"\s*(?:\d+\s+\d+\s+obj\b|xref\b)")


def extract_pdf(reader: SourceReader, sig: "Signature",
                start: int, limit: int) -> Optional[CarveResult]:
    """Finds the last %%EOF that belongs to the document.

    Linearized ("fast web view") and incrementally updated PDFs have several
    %%EOF marks. If another object follows one, the file goes on.
    """
    if not re.match(rb"%PDF-\d\.\d", reader.read_at(start, 8)):
        return None
    pos = start + len(sig.header)
    last_end = None
    while True:
        eof = reader.find(sig.footer, pos, limit)
        # A new header at the start of a sector before %%EOF is another file:
        # the current document was overwritten.
        stop = limit if eof is None else eof
        other = reader.find(sig.header, pos, stop)
        while other is not None and other % 512:
            other = reader.find(sig.header, other + 1, stop)
        if eof is None or other is not None:
            return CarveResult(last_end or other or limit, NO_FOOTER)
        pos = eof + len(sig.footer)
        after = reader.read_at(pos, 1024)
        newline = re.match(rb"\r\n|\r|\n", after)
        last_end = min(pos + (newline.end() if newline else 0), limit)
        if not _PDF_CONTINUES.match(after):
            return CarveResult(last_end)


class _SourceWindow(io.RawIOBase):
    """Presents the range [start, end) of the source as a file."""

    def __init__(self, reader: SourceReader, start: int, end: int):
        super().__init__()
        self._reader, self._start, self._size = reader, start, end - start
        self._pos = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        base = {os.SEEK_SET: 0, os.SEEK_CUR: self._pos, os.SEEK_END: self._size}
        self._pos = max(0, base[whence] + offset)
        return self._pos

    def readinto(self, buffer) -> int:
        size = min(len(buffer), self._size - self._pos)
        data = self._reader.read_at(self._start + self._pos, size)
        buffer[:len(data)] = data
        self._pos += len(data)
        return len(data)


def _check_zip(reader: SourceReader, start: int, end: int) -> Optional[bool]:
    """Checks the CRC of every entry; None when that is not possible."""
    budget = MAX_ZIP_CHECK
    unknown = False
    try:
        with zipfile.ZipFile(_SourceWindow(reader, start, end)) as archive:
            for info in archive.infolist():
                if info.flag_bits & 1:  # Encrypted.
                    unknown = True
                    continue
                try:
                    with archive.open(info) as entry:
                        while block := entry.read(COPY_BLOCK):
                            budget -= len(block)
                            if budget < 0:
                                return None
                except NotImplementedError:  # Unsupported compression.
                    unknown = True
    except (zipfile.BadZipFile, zlib.error, lzma.LZMAError, EOFError, OSError,
            ValueError, struct.error):
        return False
    except (NotImplementedError, RuntimeError):
        return None
    return None if unknown else True


_OOXML_PARTS = {
    "docx": b"word/document.xml",
    "xlsx": b"xl/workbook.xml",
    "pptx": b"ppt/presentation.xml",
}


def extract_zip(reader: SourceReader, sig: "Signature",
                start: int, limit: int) -> Optional[CarveResult]:
    """Finds the end of central directory (EOCD) that matches this ZIP.

    The EOCD states where the central directory starts and how long it is;
    checking those values rules out nested ZIPs and fragmented files.
    """
    local = reader.read_at(start, 30)
    if len(local) < 30:
        return None
    version, _flags, method = struct.unpack_from("<HHH", local, 4)
    name_len = struct.unpack_from("<H", local, 26)[0]
    if version & 0xFF > 63 or method > 99 or not 0 < name_len <= 4096:
        return None

    pos = start + 30
    while True:
        eocd = reader.find(sig.footer, pos, limit)
        if eocd is None:
            return CarveResult(limit, NO_FOOTER)
        pos = eocd + 1
        record = reader.read_at(eocd, 22)
        if len(record) < 22:
            return CarveResult(limit, NO_FOOTER)
        cd_size, cd_offset, comment_len = struct.unpack_from("<IIH", record, 12)
        directory = start + cd_offset
        if directory + cd_size != eocd or cd_size == 0:
            continue
        if reader.read_at(directory, 4) != b"PK\x01\x02":
            continue
        end = eocd + 22 + comment_len
        if end > limit:
            return CarveResult(limit, TOO_BIG)
        names = reader.read_at(directory, min(cd_size, 4 * MIB))
        kind = next((k for k, part in _OOXML_PARTS.items() if part in names), None)
        intact = _check_zip(reader, start, end)
        return CarveResult(end, BAD_CHECKSUM if intact is False else None, kind,
                           verified=bool(intact))


_MP4_BOXES = frozenset((
    b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide", b"udta", b"meta",
    b"uuid", b"pdin", b"moof", b"mfra", b"sidx", b"ssix", b"styp", b"prft",
    b"emsg", b"pnot",
))
_HEIC_BRANDS = frozenset((b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx"))


def extract_mp4(reader: SourceReader, sig: "Signature",
                start: int, limit: int) -> Optional[CarveResult]:
    """Adds up the top-level box sizes (ftyp, moov, mdat...).

    These files have no footer: they end where the next box is no longer
    recognisable. A video is only complete with `moov` (the index, without
    which nothing plays) and media data; a HEIC photo, with `meta` and data.
    """
    seen: Set[bytes] = set()
    subtype = None
    pos = start
    while True:
        head = reader.read_at(pos, 16)
        size, kind = struct.unpack_from(">I4s", head) if len(head) >= 8 else (0, b"")
        if kind not in _MP4_BOXES or (kind == b"ftyp" and seen):
            break
        header_len = 8
        if size == 1 and len(head) == 16:  # 64-bit extended size.
            size, header_len = struct.unpack_from(">Q", head, 8)[0], 16
        if kind == b"ftyp":
            if not 16 <= size <= 1024:
                return None
            box = reader.read_at(pos, size)
            brands = {box[8:12], *(box[i:i + 4] for i in range(16, size, 4))}
            if brands & _HEIC_BRANDS:
                subtype = "heic"
            elif box[8:12] == b"qt  ":
                subtype = "mov"
        if size == 0 and kind == b"mdat":  # "Until the end of the file".
            return CarveResult(limit, NO_FOOTER, subtype)
        if size < header_len:
            break
        if pos + size > limit:
            return CarveResult(limit, TOO_BIG, subtype)
        seen.add(kind)
        pos += size
    has_media = seen & {b"mdat", b"moof"}
    if has_media and (b"moov" in seen or (subtype == "heic" and b"meta" in seen)):
        # Another header at the start of a sector means the last box was
        # overwritten; without this check it would swallow the next file.
        other = reader.find(sig.header, start + 8, pos)
        while other is not None:
            if (other - sig.header_offset) % 512 == 0:
                return CarveResult(other - sig.header_offset, BROKEN, subtype)
            other = reader.find(sig.header, other + 1, pos)
        return CarveResult(pos, kind=subtype)
    return CarveResult(pos, BROKEN, subtype) if len(seen) > 1 else None


_MP3_BITRATES = {  # kbit/s of Layer III, by "is MPEG 1".
    True: (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
    False: (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
}
_MP3_RATES = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000),
              0: (11025, 12000, 8000)}
_MP3_MIN_FRAMES = 10


def _mp3_frame_size(head: bytes) -> int:
    """Size of the MPEG Layer III frame starting with `head`, or 0."""
    if len(head) < 4 or head[0] != 0xFF or head[1] & 0xE6 != 0xE2:
        return 0
    version, bitrate, rate = head[1] >> 3 & 3, head[2] >> 4, head[2] >> 2 & 3
    if version == 1 or bitrate in (0, 15) or rate == 3:
        return 0
    mpeg1 = version == 3
    return ((144000 if mpeg1 else 72000) * _MP3_BITRATES[mpeg1][bitrate]
            // _MP3_RATES[version][rate] + (head[2] >> 1 & 1))


def extract_mp3(reader: SourceReader, sig: "Signature",
                start: int, limit: int) -> Optional[CarveResult]:
    """Skips the ID3v2 tag and walks the audio frames while they are valid.

    MP3 stores neither its size nor an end mark, so a file that was partly
    overwritten is indistinguishable from a shorter one.
    """
    head = reader.read_at(start, 10)
    if (len(head) < 10 or head[3] not in (2, 3, 4) or head[4] == 0xFF
            or any(b & 0x80 for b in head[6:10])):
        return None
    tag = head[6] << 21 | head[7] << 14 | head[8] << 7 | head[9]
    pos = start + 10 + tag + (10 if head[5] & 0x10 else 0)
    frames = 0
    while size := _mp3_frame_size(reader.read_at(pos, 4)):
        if pos + size > limit:
            return CarveResult(limit, NO_FOOTER) if frames >= _MP3_MIN_FRAMES else None
        pos += size
        frames += 1
    if frames < _MP3_MIN_FRAMES:
        return None
    if reader.read_at(pos, 3) == b"TAG" and pos + 128 <= limit:  # ID3v1.
        pos += 128
    return CarveResult(pos)


@dataclass(frozen=True)
class Signature:
    """Description of a recoverable format.

    Attributes:
        name: type, also used as extension and output subfolder.
        header: leading magic bytes.
        footer: trailing magic bytes (empty if the format has none).
        header_offset: position of the header relative to the file start.
        extractor: function that determines the end of the file.
        subtypes: more specific types the extractor can identify.
    """
    name: str
    header: bytes
    footer: bytes = b""
    header_offset: int = 0
    extractor: Extractor = extract_by_footer
    subtypes: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.header:
            raise ValueError("The signature needs a header")
        if self.extractor is extract_by_footer and not self.footer:
            raise ValueError("The generic extractor needs a footer")


SIGNATURES: Dict[str, Signature] = {
    "jpg": Signature("jpg", b"\xff\xd8\xff", b"\xff\xd9", extractor=extract_jpeg),
    "png": Signature("png", b"\x89PNG\r\n\x1a\n", b"IEND\xaeB`\x82",
                     extractor=extract_png),
    "gif": Signature("gif", b"GIF8", extractor=extract_gif),
    "pdf": Signature("pdf", b"%PDF-", b"%%EOF", extractor=extract_pdf),
    "zip": Signature("zip", b"PK\x03\x04", b"PK\x05\x06", extractor=extract_zip,
                     subtypes=tuple(_OOXML_PARTS)),
    "mp4": Signature("mp4", b"ftyp", header_offset=4, extractor=extract_mp4,
                     subtypes=("mov", "heic")),
    "mp3": Signature("mp3", b"ID3", extractor=extract_mp3),
}
TYPE_ALIASES = {"jpeg": "jpg"}

# Extensions accepted for each type when matching original names.
EXTENSIONS = {
    "jpg": ("jpg", "jpeg", "jpe", "jfif"),
    "mp4": ("mp4", "m4v", "m4a", "3gp"),
    "mov": ("mov", "qt"),
    "heic": ("heic", "heif"),
    "zip": ("zip", "jar", "apk", "epub", "odt", "ods", "odp", "cbz"),
    "docx": ("docx", "docm", "dotx"),
    "xlsx": ("xlsx", "xlsm", "xltx"),
    "pptx": ("pptx", "pptm", "ppsx"),
}


def available_types() -> List[str]:
    """Every name accepted by --types."""
    return [t for s in SIGNATURES.values() for t in (s.name, *s.subtypes)]


def resolve_types(names: Optional[List[str]]) -> Tuple[List[Signature], Set[str]]:
    """Turns names into (signatures to look for, types to save).

    "zip" also saves the documents based on it (docx, xlsx, pptx), while
    "docx" saves only docx. The same goes for "mp4" with mov and heic.
    """
    if not names:
        return list(SIGNATURES.values()), set(available_types())
    signatures: List[Signature] = []
    wanted: Set[str] = set()
    for raw in names:
        name = TYPE_ALIASES.get(raw.lower(), raw.lower())
        sig = next((s for s in SIGNATURES.values()
                    if name == s.name or name in s.subtypes), None)
        if sig is None:
            raise CarverError(f"Unknown type: {raw}. "
                              f"Available: {', '.join(available_types())}")
        if sig not in signatures:
            signatures.append(sig)
        wanted.update((name, *sig.subtypes) if name == sig.name else (name,))
    return signatures, wanted


# ---------------------------------------------------------------------------
# Progress
# ---------------------------------------------------------------------------

class SimpleProgress:
    """Minimal tqdm replacement with the same interface used here."""

    def __init__(self, total: Optional[int]):
        self.total = total
        self.n = 0
        self._started = time.monotonic()
        self._last = 0.0

    def update(self, amount: int) -> None:
        self.n += amount
        now = time.monotonic()
        if now - self._last >= 0.5:
            self._last = now
            self._draw(now)

    def _draw(self, now: float) -> None:
        speed = self.n / MIB / max(now - self._started, 1e-6)
        if self.total:
            ratio = min(self.n / self.total, 1.0)
            bar = ("#" * int(ratio * 30)).ljust(30, "-")
            text = f"[{bar}] {ratio:6.1%}"
        else:
            text = "Read"
        sys.stderr.write(f"\r{text} {self.n / MIB:,.0f} MiB  {speed:,.0f} MiB/s   ")
        sys.stderr.flush()

    def close(self) -> None:
        self._draw(time.monotonic())
        sys.stderr.write("\n")


def make_progress(total: Optional[int], label: str):
    """A tqdm bar if it is installed, or the simple fallback."""
    if tqdm is not None:
        return tqdm(total=total, unit="B", unit_scale=True, unit_divisor=1024,
                    desc=label)
    return SimpleProgress(total)


# Called with (start, end, data) for every block read. `end` goes beyond the
# data when the rest of an already identified file is skipped. An exception
# raised by it stops the operation.
BlockCallback = Callable[[int, int, bytes], None]


# ---------------------------------------------------------------------------
# Disk image
# ---------------------------------------------------------------------------

def create_image(reader: SourceReader, target: Path,
                 chunk_size: int = DEFAULT_CHUNK_SIZE,
                 show_progress: bool = True,
                 on_block: Optional[BlockCallback] = None) -> None:
    """Copies the whole source to a new file, so it only has to be read once.

    Unreadable sectors become zeros. An incomplete image is deleted.
    """
    check_destination(reader.path, target.parent)
    if target.exists():
        raise CarverError(f"The file already exists: {target}")
    progress = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(target.parent).free
        if reader.size is not None and reader.size > free:
            raise CarverError(
                f"Not enough space in {target.parent}: {reader.size / MIB:,.0f} MiB "
                f"needed, {free / MIB:,.0f} MiB free.")
        if show_progress:
            progress = make_progress(reader.size, "Copying")
        with open(target, "xb") as out:
            try:
                pos = 0
                while chunk := reader.read_at(pos, chunk_size):
                    out.write(chunk)
                    pos += len(chunk)
                    if progress:
                        progress.update(len(chunk))
                    if on_block:
                        on_block(pos - len(chunk), pos, chunk)
                if reader.size is not None and pos != reader.size:
                    raise CarverError(f"The source ended early, at byte {pos}.")
            except BaseException:
                out.close()
                target.unlink(missing_ok=True)
                raise
    except OSError as exc:
        raise CarverError(
            f"Could not create {target}: {exc}. Note that FAT32 disks do not "
            "accept files of 4 GB or more.") from exc
    finally:
        if progress:
            progress.close()


# ---------------------------------------------------------------------------
# Scan
# ---------------------------------------------------------------------------

VERIFIED, COMPLETE = "verified", "complete"
DELETED, EXISTING = "deleted", "existing"


@dataclass(frozen=True)
class RecoveredFile:
    """One line of the report.

    `status` is "verified" (checksums confirmed), "complete" (valid structure,
    in files without checksums to confirm), "damaged: ..." or "partial: ...".
    `original_name` and `origin` ("deleted" or "existing") are only known when
    the FAT32 directory entry of the file was found.
    """
    path: str
    kind: str
    offset: int
    size: int
    sha256: str
    status: str
    original_name: str = ""
    origin: str = ""


class RecoveryLog:
    """CSV report written item by item, so it survives interruptions."""

    COLUMNS = ("file", "type", "start_offset", "size", "sha256", "status",
               "original_name", "origin")

    def __init__(self, path: Path):
        self._file = open(path, "x", newline="", encoding="utf-8-sig")
        self._writer = csv.writer(self._file)
        self._writer.writerow(self.COLUMNS)
        self._file.flush()

    def add(self, item: RecoveredFile) -> None:
        self._writer.writerow([item.path, item.kind, item.offset, item.size,
                               item.sha256, item.status, item.original_name,
                               item.origin])
        self._file.flush()

    def __enter__(self) -> "RecoveryLog":
        return self

    def __exit__(self, *_exc) -> None:
        self._file.close()


def load_report(folder: Path) -> List[RecoveredFile]:
    """Reads the report of an earlier scan.

    Columns are read by position, which also covers the first version of the
    report (in Portuguese and without the last two columns). Paths leading out
    of the folder are ignored.
    """
    items = []
    try:
        root = folder.resolve()
        with open(folder / LOG_NAME, newline="", encoding="utf-8-sig") as handle:
            rows = csv.reader(handle)
            next(rows, None)
            for row in rows:
                path, kind, offset, size, sha256, status = row[:6]
                name, origin = (row[6:8] + ["", ""])[:2]
                if not (root / path).resolve().is_relative_to(root):
                    continue
                if min(int(offset), int(size)) < 0:
                    continue
                status = status.replace("completo", COMPLETE)
                items.append(RecoveredFile(path, kind, int(offset), int(size),
                                           sha256, status, name, origin))
    except FileNotFoundError as exc:
        raise CarverError(f"There is no {LOG_NAME} in {folder}") from exc
    except (OSError, ValueError, csv.Error) as exc:
        raise CarverError(f"Could not read the report in {folder}: {exc}") from exc
    return items


_RESERVED_NAMES = re.compile(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\.|$)")


def safe_file_name(original: str, kind: str) -> str:
    """Turns a name read from the disk into one that is safe to create.

    The extension always matches the detected type, so that content is never
    opened as something else (e.g. as a program).
    """
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", PurePosixPath(original).name)
    stem, _, extension = name.rpartition(".")
    if not stem or extension.lower() not in EXTENSIONS.get(kind, (kind,)):
        stem, extension = name, kind
    stem = stem[:120].rstrip(". ") or "unnamed"
    if _RESERVED_NAMES.match(stem):
        stem = "_" + stem
    return f"{stem}.{extension}"


class FileCarver:
    """Finds and recovers files from a SourceReader.

    Items are kept in `recovered` and rejected candidates, grouped by reason,
    in `discarded`; both are valid even after an interruption.
    """

    def __init__(self, reader: SourceReader, output: Path,
                 types: Optional[List[str]] = None,
                 chunk_size: int = DEFAULT_CHUNK_SIZE,
                 max_size: int = DEFAULT_MAX_SIZE,
                 keep_partial: bool = False,
                 show_progress: bool = True,
                 on_block: Optional[BlockCallback] = None,
                 on_recovered: Optional[Callable[[RecoveredFile], None]] = None):
        self.reader = reader
        self.output = output
        self.signatures, self.wanted = resolve_types(types)
        self.chunk_size = chunk_size
        self.max_size = max_size
        self.keep_partial = keep_partial
        self.show_progress = show_progress
        self.on_block = on_block
        self.on_recovered = on_recovered
        self.recovered: List[RecoveredFile] = []
        self.discarded: Counter = Counter()
        self._partial_until: Dict[str, int] = {}
        self._names: Optional[NameIndex] = None

    def run(self) -> List[RecoveredFile]:
        """Scans the whole source and returns the recovered files."""
        overlap = max(1, max(len(s.header) for s in self.signatures) - 1)
        self._names = NameIndex(self.reader)
        progress = (make_progress(self.reader.size, "Scanning")
                    if self.show_progress else None)
        pos = 0        # Next byte to read.
        resume = 0     # Everything before this belongs to recovered files.
        tail = b""     # Overlap with the previous block.
        try:
            with RecoveryLog(self.output / LOG_NAME) as log:
                while True:
                    chunk = self.reader.read_at(pos, self.chunk_size)
                    if not chunk:
                        break
                    data = tail + chunk
                    base = pos - len(tail)
                    for hit, sig in self._headers(data, len(tail)):
                        start = base + hit - sig.header_offset
                        if start >= resume:
                            resume = max(resume, self._carve(sig, start, log))
                    previous, pos = pos, pos + len(chunk)
                    if resume > pos:  # Skip the rest of the recovered file.
                        pos, tail = resume, b""
                    else:
                        tail = data[-overlap:]
                    if progress:
                        progress.update(pos - previous)
                    if self.on_block:
                        self.on_block(previous, pos, chunk)
        finally:
            if progress:
                progress.close()
        return self.recovered

    def _headers(self, data: bytes, tail_len: int) -> List[Tuple[int, Signature]]:
        """Headers in `data`, in order, without repeating the previous block's."""
        hits = [(p, sig) for sig in self.signatures
                for p in iter_find(data, sig.header)
                if p + len(sig.header) > tail_len]
        hits.sort(key=lambda item: item[0])
        return hits

    def _carve(self, sig: Signature, start: int, log: RecoveryLog) -> int:
        """Handles a candidate and returns the offset where the scan resumes.

        Only an intact file makes the scan jump. After a bad candidate it goes
        on right there, since there may be good files inside that range.
        """
        limit = start + self.max_size
        if self.reader.size is not None:
            limit = min(limit, self.reader.size)
        result = sig.extractor(self.reader, sig, start, limit)
        if result is None:
            return 0
        kind = result.kind or sig.name
        if result.problem is None:
            if kind in self.wanted:
                self._save(kind, start, result.end,
                           VERIFIED if result.verified else COMPLETE, log)
            return result.end

        # Headers inside a bad candidate (e.g. each entry of a ZIP) must not
        # produce further bad candidates from the same range.
        if start < self._partial_until.get(sig.name, 0):
            return 0
        self._partial_until[sig.name] = result.end
        if kind not in self.wanted:
            return 0
        if result.problem == BAD_CHECKSUM:
            # The size is right and only part of the content is bad, so the
            # file often still opens: always worth saving.
            self._save(kind, start, result.end, f"damaged: {result.problem}", log)
        elif self.keep_partial and result.end > start:
            self._save(kind, start, result.end, f"partial: {result.problem}", log)
        else:
            self.discarded[result.problem] += 1
        return 0

    def _target(self, kind: str, start: int, status: str, original: str) -> Path:
        """Relative path, not yet in use, for a new file."""
        name = safe_file_name(original, kind) if original else f"{start:014d}.{kind}"
        stem, extension = name.rsplit(".", 1)
        mark = status.partition(":")[0]
        if mark not in (VERIFIED, COMPLETE):
            stem += f"_{mark}"
        target = Path(kind) / f"{stem}.{extension}"
        copy = 2
        while (self.output / target).exists():
            target = Path(kind) / f"{stem} ({copy}).{extension}"
            copy += 1
        return target

    def _save(self, kind: str, start: int, end: int, status: str,
              log: RecoveryLog) -> None:
        """Copies [start, end) to the output in blocks, computing its SHA-256."""
        entry = self._names.lookup(start, end - start, EXTENSIONS.get(kind, (kind,)))
        original = entry.path if entry else ""
        origin = (DELETED if entry.deleted else EXISTING) if entry else ""
        relative = self._target(kind, start, status, original)
        target = self.output / relative
        digest = hashlib.sha256()
        pos = start
        try:
            target.parent.mkdir(exist_ok=True)
            with open(target, "xb") as out:
                while pos < end:
                    block = self.reader.read_at(pos, min(COPY_BLOCK, end - pos))
                    if not block:
                        break
                    out.write(block)
                    digest.update(block)
                    pos += len(block)
        except BaseException as exc:
            target.unlink(missing_ok=True)  # Leave no half-written copies.
            if isinstance(exc, OSError):
                raise CarverError(f"Could not write {target}: {exc}") from exc
            raise
        item = RecoveredFile(relative.as_posix(), kind, start, pos - start,
                             digest.hexdigest(), status, original, origin)
        log.add(item)
        self.recovered.append(item)
        if self.on_recovered:
            self.on_recovered(item)


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def parse_size(text: str) -> int:
    """Converts '4M', '512K', '2G' or a number of bytes to an integer."""
    match = re.fullmatch(r"(\d+)\s*([KMG]?)(?:I?B)?", text.strip().upper())
    if not match:
        raise argparse.ArgumentTypeError(
            f"invalid size: {text!r} (examples: 4M, 512K, 1048576)")
    value = int(match[1]) * {"": 1, "K": KIB, "M": MIB, "G": 1024 * MIB}[match[2]]
    if value < ALIGNMENT:
        raise argparse.ArgumentTypeError(f"the minimum is {ALIGNMENT} bytes")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Recovers deleted files from a disk image or device, "
                    "without ever writing to the source.",
        epilog="Physical devices require sudo (Linux/macOS) or an "
               "Administrator terminal (Windows).")
    parser.add_argument("--source", "-s", required=True,
                        help=r"image (.img, .dd, .iso) or device "
                             r"(/dev/sdX, \\.\PhysicalDriveX, \\.\E:)")
    parser.add_argument("--output", "-o", type=Path,
                        help="output folder, new or empty, on another disk")
    parser.add_argument("--create-image", type=Path, metavar="FILE",
                        help="copy the source to this image file; with "
                             "--output, the image is then scanned")
    parser.add_argument("--types", "-t", nargs="+", metavar="TYPE",
                        help="types separated by commas or spaces (default: "
                             f"all): {', '.join(available_types())}")
    parser.add_argument("--chunk-size", "-c", type=parse_size,
                        default=DEFAULT_CHUNK_SIZE, metavar="SIZE",
                        help="read block size (default: 4M)")
    parser.add_argument("--max-size", "-m", type=parse_size,
                        default=DEFAULT_MAX_SIZE, metavar="SIZE",
                        help="maximum size per file (default: 50M); increase "
                             "it to recover long videos")
    parser.add_argument("--keep-partial", action="store_true",
                        help="also save truncated or corrupted files")
    return parser


def print_summary(carver: FileCarver) -> None:
    """Prints the outcome of the recovery."""
    print(f"\nRecovered files: {len(carver.recovered)}")
    for kind, count in sorted(Counter(i.kind for i in carver.recovered).items()):
        print(f"  {kind}: {count}")
    named = sum(bool(i.original_name) for i in carver.recovered)
    if named:
        print(f"Original names found: {named}")
    if carver.discarded:
        print("Incomplete candidates discarded:")
        for problem, count in carver.discarded.items():
            print(f"  {problem}: {count}")
        print("  (--max-size raises the limit; --keep-partial saves them anyway)")
    if carver.reader.bad_bytes:
        print(f"WARNING: bad sectors found; {carver.reader.bad_bytes} bytes were "
              "replaced with zeros.")
    print(f"Report: {carver.output / LOG_NAME}")


def scan(reader: SourceReader, args: argparse.Namespace, types: List[str]) -> None:
    """Runs a scan from the command line."""
    carver = FileCarver(reader, args.output, types, args.chunk_size,
                        args.max_size, args.keep_partial)
    try:
        carver.run()
    except (KeyboardInterrupt, CarverError):
        print("\nScan interrupted; results so far:")
        print_summary(carver)
        raise
    print_summary(carver)


def main(argv: Optional[List[str]] = None) -> int:
    """Entry point; returns the process exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.output and not args.create_image:
        parser.error("use --output, --create-image or both")
    types = [t for group in args.types or [] for t in group.split(",") if t]
    source = args.source
    if _is_windows_device(source):
        source = source.rstrip("\\")  # "\\.\E:\" would be the root folder.
    try:
        resolve_types(types)  # Validate before creating anything.
        with SourceReader(source) as reader:
            if args.output:
                prepare_output(source, args.output)
            if not args.create_image:
                scan(reader, args, types)
                return 0
            create_image(reader, args.create_image, args.chunk_size)
            print(f"Image created: {args.create_image}")
            if reader.bad_bytes:
                print(f"WARNING: {reader.bad_bytes} unreadable bytes were "
                      "replaced with zeros.")
        if args.output:
            with SourceReader(str(args.create_image)) as reader:
                scan(reader, args, types)
    except CarverError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"I/O ERROR: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
