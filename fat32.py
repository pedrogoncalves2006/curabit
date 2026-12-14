"""Original file names from FAT32 directory entries.

Deleting a file on FAT32 only marks its directory entry as free: most of the
name, the size and the first cluster are still there until the entry is reused.
This module reads those entries so that carved files can be given their names.

Everything is read through an object with `read_at(offset, size)`; nothing is
ever written.
"""

from __future__ import annotations

import struct
from collections import defaultdict
from dataclasses import dataclass
from typing import Collection, Dict, List, Optional, Tuple

ENTRY = 32
ATTR_VOLUME, ATTR_DIRECTORY, ATTR_LONG_NAME = 0x08, 0x10, 0x0F
DELETED_MARK = 0xE5
MAX_DIRECTORIES = 100_000
MAX_DIRECTORY_CLUSTERS = 4096


@dataclass(frozen=True)
class FatFile:
    """A file found in a directory, either existing or deleted."""
    path: str
    cluster: int
    size: int
    deleted: bool


@dataclass(frozen=True)
class _Entry:
    name: str
    cluster: int
    size: int
    is_dir: bool
    deleted: bool


def _short_name(raw: bytes) -> str:
    """Decodes an 8.3 name; the first letter of deleted ones is lost ('_')."""
    first = {DELETED_MARK: b"_", 0x05: b"\xe5"}.get(raw[0], raw[:1])
    base = (first + raw[1:8]).decode("cp437").rstrip()
    ext = raw[8:11].decode("cp437").rstrip()
    if raw[12] & 0x08:
        base = base.lower()
    if raw[12] & 0x10:
        ext = ext.lower()
    return f"{base}.{ext}" if ext else base


def _short_checksum(raw: bytes) -> int:
    total = 0
    for byte in raw[:11]:
        total = ((total & 1) << 7) + (total >> 1) + byte & 0xFF
    return total


def parse_directory(data: bytes) -> List[_Entry]:
    """Decodes directory entries, joining long file names."""
    entries: List[_Entry] = []
    long_name, long_key = b"", None
    for pos in range(0, len(data) - ENTRY + 1, ENTRY):
        raw = data[pos:pos + ENTRY]
        if raw[0] == 0:
            break
        deleted = raw[0] == DELETED_MARK
        if raw[11] & 0x3F == ATTR_LONG_NAME:
            # The pieces are stored last to first and share one checksum.
            key = (deleted, raw[13])
            if key != long_key or (not deleted and raw[0] & 0x40):
                long_name = b""
            long_key = key
            long_name = raw[1:11] + raw[14:26] + raw[28:32] + long_name
            continue
        name = ""
        if long_key and long_key[0] == deleted and (
                deleted or long_key[1] == _short_checksum(raw)):
            name = long_name.decode("utf-16-le", "replace").split("\0")[0]
        long_name, long_key = b"", None
        if raw[11] & ATTR_VOLUME or raw[:2] in (b". ", b".."):
            continue
        high, low, size = struct.unpack("<H4xHI", raw[20:32])
        entries.append(_Entry(name or _short_name(raw), high << 16 | low, size,
                              bool(raw[11] & ATTR_DIRECTORY), deleted))
    return entries


class Fat32Volume:
    """One FAT32 file system located at byte `start` of the source."""

    def __init__(self, reader, start: int):
        boot = reader.read_at(start, 512)
        if len(boot) < 512 or boot[510:] != b"\x55\xaa":
            raise ValueError("no boot sector")
        sector, per_cluster, reserved, fats = struct.unpack_from("<HBHB", boot, 11)
        root_entries, fat16_size = struct.unpack_from("<H3xH", boot, 17)
        sectors, fat_size = struct.unpack_from("<II", boot, 32)
        self.root = struct.unpack_from("<I", boot, 44)[0]
        if (sector not in (512, 1024, 2048, 4096) or not per_cluster
                or per_cluster & (per_cluster - 1) or not reserved or not fats
                or root_entries or fat16_size or not fat_size):
            raise ValueError("not FAT32")
        self.reader = reader
        self.cluster_size = sector * per_cluster
        self.fat_start = start + reserved * sector
        self.data_start = self.fat_start + fats * fat_size * sector
        data_bytes = start + sectors * sector - self.data_start
        self.clusters = min(data_bytes // self.cluster_size, fat_size * sector // 4 - 2)
        if not self._valid(self.root):
            raise ValueError("invalid root directory")
        self._by_low_cluster: Dict[int, List[FatFile]] = defaultdict(list)
        self._index_files()

    def _valid(self, cluster: int) -> bool:
        return 2 <= cluster < self.clusters + 2

    def _offset(self, cluster: int) -> int:
        return self.data_start + (cluster - 2) * self.cluster_size

    def _next(self, cluster: int) -> int:
        """FAT value for a cluster: 0 means it is free."""
        raw = self.reader.read_at(self.fat_start + cluster * 4, 4)
        return int.from_bytes(raw, "little") & 0x0FFFFFFF

    def _is_directory(self, cluster: int) -> bool:
        """A subdirectory always starts with a '.' entry pointing to itself."""
        raw = self.reader.read_at(self._offset(cluster), ENTRY)
        if len(raw) < ENTRY or raw[:11] != b".".ljust(11) or not raw[11] & ATTR_DIRECTORY:
            return False
        high, low = struct.unpack("<H4xH", raw[20:28])
        return high << 16 | low == cluster

    def _locate_directory(self, entry: _Entry) -> Optional[int]:
        """First cluster of a subdirectory.

        Windows clears the upper 16 bits of the first cluster when deleting, so
        every cluster with the same lower bits is a candidate.
        """
        if not entry.deleted or entry.cluster >> 16:
            candidates = range(entry.cluster, entry.cluster + 1)
        else:
            candidates = range(entry.cluster, self.clusters + 2, 0x10000)
        for cluster in candidates:
            if (self._valid(cluster) and self._is_directory(cluster)
                    and (self._next(cluster) == 0) == entry.deleted):
                return cluster
        return None

    def _read_directory(self, cluster: int, deleted: bool) -> bytes:
        data = bytearray()
        seen = set()
        while (self._valid(cluster) and cluster not in seen
               and len(seen) < MAX_DIRECTORY_CLUSTERS):
            block = self.reader.read_at(self._offset(cluster), self.cluster_size)
            if deleted and seen and any(a & 0xC0 for a in block[11::ENTRY]):
                break  # Not directory data any more.
            seen.add(cluster)
            data += block
            if 0 in block[::ENTRY]:  # End-of-directory marker.
                break
            if deleted:  # The chain is gone: assume contiguous free clusters.
                cluster += 1
                if self._valid(cluster) and self._next(cluster):
                    break
            else:
                cluster = self._next(cluster)
        return bytes(data)

    def _index_files(self) -> None:
        pending: List[Tuple[int, str, bool]] = [(self.root, "", False)]
        visited = {self.root}
        while pending and len(visited) < MAX_DIRECTORIES:
            directory, prefix, in_deleted = pending.pop()
            for entry in parse_directory(self._read_directory(directory, in_deleted)):
                path = prefix + entry.name
                if entry.is_dir:
                    cluster = self._locate_directory(entry)
                    if cluster is not None and cluster not in visited:
                        visited.add(cluster)
                        pending.append((cluster, path + "/", in_deleted or entry.deleted))
                elif entry.size:
                    self._by_low_cluster[entry.cluster & 0xFFFF].append(FatFile(
                        path, entry.cluster, entry.size, in_deleted or entry.deleted))

    def lookup(self, offset: int, size: int,
               extensions: Collection[str]) -> Optional[FatFile]:
        """Directory entry of the file carved at `offset`, if one matches."""
        cluster, remainder = divmod(offset - self.data_start, self.cluster_size)
        cluster += 2
        if remainder or not self._valid(cluster):
            return None  # Embedded in another file.
        is_free = self._next(cluster) == 0
        best = None
        for item in self._by_low_cluster.get(cluster & 0xFFFF, ()):
            if item.deleted != is_free:
                continue
            missing = item.size - size
            if missing:
                extension = item.path.rpartition(".")[2].lower()
                if missing < 0 or extension not in extensions:
                    continue
            if item.cluster != cluster:
                # Only the lower 16 bits are known, so the size must agree too.
                if not item.deleted or item.cluster >> 16:
                    continue
                if missing > max(4096, item.size // 10):
                    continue
            if best is None or item.size < best.size:
                best = item
        return best


def _partition_starts(reader) -> List[int]:
    """Possible file system positions: the source itself, MBR and GPT."""
    starts = [0]
    mbr = reader.read_at(0, 512)
    if len(mbr) < 512 or mbr[510:] != b"\x55\xaa":
        return starts
    for pos in range(446, 510, 16):
        first = struct.unpack_from("<I", mbr, pos + 8)[0]
        if mbr[pos + 4] and first:
            starts.append(first * 512)
    for sector in (512, 4096):
        header = reader.read_at(sector, 92)
        if header[:8] != b"EFI PART":
            continue
        table, count, size = struct.unpack_from("<QII", header, 72)
        if size < 128:
            continue
        for i in range(min(count, 128)):
            entry = reader.read_at(table * sector + i * size, 40)
            if len(entry) == 40 and any(entry[:16]):
                starts.append(struct.unpack_from("<Q", entry, 32)[0] * sector)
    return starts


class NameIndex:
    """Finds original names across every FAT32 volume of a source."""

    def __init__(self, reader):
        self.volumes: List[Fat32Volume] = []
        for start in dict.fromkeys(_partition_starts(reader)):
            try:
                self.volumes.append(Fat32Volume(reader, start))
            except (ValueError, struct.error):
                continue  # Another file system, or a damaged one.

    def lookup(self, offset: int, size: int,
               extensions: Collection[str]) -> Optional[FatFile]:
        for volume in self.volumes:
            found = volume.lookup(offset, size, extensions)
            if found:
                return found
        return None
