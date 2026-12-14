#!/usr/bin/env python3
"""Tests for file_carver.py, fat32.py and carver_gui.py with synthetic images.

No real device is ever accessed. Run with:
    python test_carver.py
"""

import contextlib
import csv
import hashlib
import io
import random
import struct
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest import mock
from xml.etree import ElementTree

import carver_gui as gui
import fat32
import file_carver as fc


# --- Sample file generators ------------------------------------------------

def make_jpeg(rng, scan_size=20_000, thumbnail=True):
    """Structurally valid JPEG with a thumbnail (and its FF D9) in the EXIF."""
    def segment(marker, payload):
        return bytes((0xFF, marker)) + struct.pack(">H", len(payload) + 2) + payload

    exif = b"Exif\x00\x00"
    if thumbnail:
        exif += make_jpeg(rng, 500, thumbnail=False)
    scan = rng.randbytes(scan_size).replace(b"\xff", b"\xff\x00") + b"\x11"
    return (b"\xff\xd8" + segment(0xE1, exif)
            + segment(0xDB, bytes(65))
            + segment(0xC0, b"\x08\x00\x10\x00\x10\x01\x01\x11\x00")
            + segment(0xDA, b"\x01\x01\x00\x00\x3f\x00") + scan + b"\xff\xd9")


def make_png(rng, side=64):
    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data)))

    pixels = b"".join(b"\x00" + rng.randbytes(side * 3) for _ in range(side))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", side, side, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))


def make_gif(rng):
    """GIF with global and local color tables, and 3B bytes in the data."""
    blocks = b"".join(b"\xff" + b"\x3b" + rng.randbytes(254) for _ in range(20))
    return (b"GIF89a" + struct.pack("<HHBBB", 16, 16, 0x81, 0, 0) + rng.randbytes(12)
            + b"\x21\xf9\x04\x00\x00\x00\x00\x00"
            + b"\x2c" + struct.pack("<HHHHB", 0, 0, 16, 16, 0x80) + rng.randbytes(6)
            + b"\x02" + blocks + b"\x00\x3b")


def make_pdf(rng, updated=True):
    """PDF; when `updated`, it has an incremental update (two %%EOF)."""
    body = b"%PDF-1.4\n1 0 obj\n<< >>\nstream\n" + rng.randbytes(8000)
    body += b"\nendstream\nendobj\ntrailer\n<< >>\nstartxref\n0\n%%EOF\n"
    if updated:
        body += b"2 0 obj\n<< /New true >>\nendobj\nstartxref\n9\n%%EOF\n"
    return body


def make_zip(entries, comment=b"", compression=zipfile.ZIP_STORED):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
        archive.comment = comment
    return buffer.getvalue()


def box(kind, data):
    return struct.pack(">I", len(data) + 8) + kind + data


def make_mp4(rng, media_size=30_000, brand=b"isom"):
    large = rng.randbytes(1000)  # Box with a 64-bit size.
    return (box(b"ftyp", brand + b"\x00\x00\x02\x00" + brand + b"mp41")
            + struct.pack(">I4sQ", 1, b"mdat", len(large) + 16) + large
            + box(b"mdat", rng.randbytes(media_size)) + box(b"moov", bytes(300)))


def make_heic(rng):
    return (box(b"ftyp", b"mif1\x00\x00\x00\x00mif1heic") + box(b"meta", bytes(200))
            + box(b"mdat", rng.randbytes(9000)))


def make_mp3(rng, frames=40):
    """ID3v2 tag, 128 kbit/s frames (417 or 418 bytes) and ID3v1 tag."""
    audio = b"".join(
        bytes((0xFF, 0xFB, 0x90 | (n % 2) << 1, 0x00)) + rng.randbytes(413 + n % 2)
        for n in range(frames))
    return (b"ID3\x03\x00\x00\x00\x00\x02\x00" + bytes(256) + audio
            + b"TAG" + bytes(125))


def build_image(rng, items, gap=10_000):
    """Mixes the items with random junk; returns (image, offsets)."""
    image = bytearray(rng.randbytes(gap))
    offsets = []
    for data in items:
        offsets.append(len(image))
        image += data + rng.randbytes(rng.randrange(gap // 2, gap))
    return bytes(image), offsets


class FatImage:
    """Minimal FAT32 writer, imitating how Windows deletes files."""

    SECTOR = 512

    def __init__(self, clusters=70_000):
        self.fat_sectors = -(-(clusters + 2) * 4 // self.SECTOR)
        self.reserved = 32
        self.data_start = (self.reserved + self.fat_sectors) * self.SECTOR
        self.data = bytearray(self.data_start + clusters * self.SECTOR)
        boot = bytearray(512)
        struct.pack_into("<HBHB", boot, 11, self.SECTOR, 1, self.reserved, 1)
        struct.pack_into("<II", boot, 32, len(self.data) // self.SECTOR, self.fat_sectors)
        struct.pack_into("<I", boot, 44, 2)
        boot[510:] = b"\x55\xaa"
        self.data[:512] = boot
        self.used = {}
        self.link(2, 1)

    def offset(self, cluster):
        return self.data_start + (cluster - 2) * self.SECTOR

    def link(self, first, count):
        """Writes the FAT chain of a contiguous file."""
        for i in range(count):
            value = first + i + 1 if i < count - 1 else 0x0FFFFFFF
            self.set_fat(first + i, value)

    def set_fat(self, cluster, value):
        struct.pack_into("<I", self.data, self.reserved * self.SECTOR + cluster * 4, value)

    def write(self, cluster, content, deleted):
        self.data[self.offset(cluster):self.offset(cluster) + len(content)] = content
        if not deleted:
            self.link(cluster, -(-len(content) // self.SECTOR))

    def entry(self, directory, name, cluster, size, deleted, is_dir=False):
        """Adds a directory entry with a long name."""
        short = b"SHORT~1 " + name.rpartition(".")[2][:3].upper().encode().ljust(3)
        checksum = fat32._short_checksum(short)
        chars = name.encode("utf-16-le")
        if len(chars) % 26:
            chars += b"\0\0"
        chars = chars.ljust(-(-len(chars) // 26) * 26, b"\xff")
        pieces = [chars[i:i + 26] for i in range(0, len(chars), 26)]
        raw = b""
        for number, piece in reversed(list(enumerate(pieces, 1))):
            order = number | (0x40 if number == len(pieces) else 0)
            raw += (bytes((0xE5 if deleted else order,)) + piece[:10] + b"\x0f\x00"
                    + bytes((checksum,)) + piece[10:22] + b"\0\0" + piece[22:])
        raw += self.short_entry((b"\xe5" + short[1:]) if deleted else short, cluster,
                                size, is_dir, clear_high=deleted)
        at = self.offset(directory) + self.used.get(directory, 0)
        self.data[at:at + len(raw)] = raw
        self.used[directory] = self.used.get(directory, 0) + len(raw)

    @staticmethod
    def short_entry(name, cluster, size, is_dir, clear_high=False):
        high = 0 if clear_high else cluster >> 16
        return (name + bytes((0x10 if is_dir else 0x20,)) + bytes(8)
                + struct.pack("<H4xHI", high, cluster & 0xFFFF, size))

    def directory(self, parent, name, cluster, deleted):
        self.entry(parent, name, cluster, 0, deleted, is_dir=True)
        self.set_fat(cluster, 0 if deleted else 0x0FFFFFFF)
        dots = (self.short_entry(b".".ljust(11), cluster, 0, True)
                + self.short_entry(b"..".ljust(11), 0, 0, True))
        self.data[self.offset(cluster):self.offset(cluster) + 64] = dots
        self.used[cluster] = 64


# --- Tests -----------------------------------------------------------------

class CarverTest(unittest.TestCase):
    def setUp(self):
        self.rng = random.Random(1234)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.image = self.dir / "disk.img"
        self._runs = 0

    def carve(self, data, **options):
        """Runs the carver; returns (items, contents, carver)."""
        self.image.write_bytes(data)
        self._runs += 1
        out = self.dir / f"out{self._runs}"
        out.mkdir()
        with fc.SourceReader(str(self.image)) as reader:
            carver = fc.FileCarver(reader, out, show_progress=False, **options)
            items = carver.run()
        return items, [(out / i.path).read_bytes() for i in items], carver

    def run_cli(self, *arguments):
        """Runs main(); returns (exit code, stdout, stderr)."""
        with contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            code = fc.main([str(a) for a in arguments])
        return code, out.getvalue(), err.getvalue()

    def samples(self):
        rng = self.rng
        inner = make_zip({"inner.txt": b"abc"})
        return [
            ("jpg", make_jpeg(rng)),
            ("png", make_png(rng)),
            ("gif", make_gif(rng)),
            ("pdf", make_pdf(rng)),
            ("zip", make_zip({"a.bin": rng.randbytes(5000), "nested.zip": inner},
                             comment=b"comment")),
            ("docx", make_zip({"[Content_Types].xml": b"<x/>",
                               "word/document.xml": rng.randbytes(3000)},
                              compression=zipfile.ZIP_DEFLATED)),
            ("xlsx", make_zip({"xl/workbook.xml": rng.randbytes(3000)})),
            ("mp4", make_mp4(rng)),
            ("mov", make_mp4(rng, brand=b"qt  ")),
            ("heic", make_heic(rng)),
            ("mp3", make_mp3(rng)),
        ]

    # -- Carving --

    def test_cli_recovers_everything_byte_for_byte(self):
        kinds, files = zip(*self.samples())
        data, offsets = build_image(self.rng, files)
        self.image.write_bytes(data)
        out = self.dir / "cli"
        code, _, _ = self.run_cli("--source", self.image, "--output", out,
                                  "--chunk-size", "64K")
        self.assertEqual(code, 0)
        with open(out / fc.LOG_NAME, newline="", encoding="utf-8-sig") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(
            [(r["type"], int(r["start_offset"]), int(r["size"]), r["sha256"])
             for r in rows],
            [(k, o, len(f), hashlib.sha256(f).hexdigest())
             for k, o, f in zip(kinds, offsets, files)])
        for row, original in zip(rows, files):
            self.assertEqual((out / row["file"]).read_bytes(), original)
        self.assertEqual(self.image.read_bytes(), data, "the source was changed")

    def test_headers_split_across_chunks(self):
        chunk = 4096
        for kind, content in self.samples():
            for shift in range(0, 13):
                with self.subTest(kind=kind, shift=shift):
                    data = bytes(2 * chunk - shift) + content + bytes(5000)
                    items, contents, _ = self.carve(data, chunk_size=chunk)
                    self.assertEqual(contents, [content])
                    self.assertEqual(items[0].offset, 2 * chunk - shift)

    def test_adjacent_files_and_end_of_source(self):
        files = [f for _, f in self.samples()]
        _, contents, _ = self.carve(b"".join(files))
        self.assertEqual(contents, files)

    def test_truncated_file_does_not_hide_the_next(self):
        for kind, content in self.samples():
            if kind == "mp3":  # Cannot be told apart from a shorter file.
                continue
            with self.subTest(kind=kind):
                cut = content[:len(content) // 2]
                cut += bytes(-len(cut) % 512)
                _, contents, carver = self.carve(cut + content + bytes(600))
                self.assertIn(content, contents)
                self.assertNotIn(cut, contents)
                self.assertTrue(carver.discarded)

    def test_size_limit(self):
        limit = 8192
        pdf = b"%PDF-1.4\n" + bytes(50_000)
        items, _, carver = self.carve(pdf, max_size=limit)
        self.assertEqual(items, [])
        self.assertEqual(carver.discarded[fc.NO_FOOTER], 1)

        items, contents, _ = self.carve(pdf, max_size=limit, keep_partial=True)
        self.assertEqual(contents, [pdf[:limit]])
        self.assertTrue(items[0].status.startswith("partial"))

        _, _, carver = self.carve(make_mp4(self.rng) + bytes(100), max_size=limit)
        self.assertEqual(carver.discarded[fc.TOO_BIG], 1)
        self.assertIn("8K limit", gui.App._scan_notice(carver, "8K"))

    def test_partial_zip_is_saved_once(self):
        archive = make_zip({f"{n}.txt": bytes(100) for n in range(50)})
        items, _, _ = self.carve(archive[:5000], keep_partial=True)
        self.assertEqual(len(items), 1)

    def test_checksums(self):
        for kind, content in self.samples():
            with self.subTest(kind=kind):
                expected = fc.VERIFIED if kind in (
                    "png", "zip", "docx", "xlsx") else fc.COMPLETE
                self.assertEqual(self.carve(content)[0][0].status, expected)
                if expected == fc.VERIFIED:  # Same size, one wrong byte.
                    bad = bytearray(content)
                    bad[len(bad) // 3] ^= 1
                    items, contents, _ = self.carve(bytes(bad))
                    self.assertEqual(contents[0], bad)
                    self.assertTrue(items[0].status.startswith("damaged"))
                    self.assertIn("_damaged.", items[0].path)

    def test_random_noise_yields_nothing(self):
        noise = bytearray(self.rng.randbytes(2 * fc.MIB))
        for sig in fc.SIGNATURES.values():  # Headers by coincidence.
            for _ in range(20):
                pos = self.rng.randrange(len(noise) - 16)
                noise[pos:pos + len(sig.header)] = sig.header
        self.assertEqual(self.carve(bytes(noise))[0], [])

    def test_type_filter(self):
        data, _ = build_image(self.rng, [f for _, f in self.samples()])
        for types, expected in ((["docx"], ["docx"]), (["jpeg"], ["jpg"]),
                                (["zip"], ["zip", "docx", "xlsx"]),
                                (["heic"], ["heic"])):
            items, _, _ = self.carve(data, types=types)
            self.assertEqual([i.kind for i in items], expected)
        with self.assertRaises(fc.CarverError):
            fc.resolve_types(["exe"])

    def test_custom_signature(self):
        rtf = b"{\\rtf1" + b"x" * 100 + b"}\x00"
        with mock.patch.dict(fc.SIGNATURES,
                             rtf=fc.Signature("rtf", b"{\\rtf1", b"}\x00")):
            _, contents, _ = self.carve(bytes(99) + rtf + b"junk", types=["rtf"])
        self.assertEqual(contents, [rtf])

    # -- Source and destination --

    def test_bad_sector_is_skipped(self):
        files = [f for _, f in self.samples()]
        self.image.write_bytes(bytes(3 * 4096) + b"".join(files))
        real_lseek, real_read, position = fc.os.lseek, fc.os.read, [0]

        def lseek(fd, offset, whence):
            position[0] = real_lseek(fd, offset, whence)
            return position[0]

        def read(fd, size):
            if position[0] < 8192 and position[0] + size > 4096:
                raise OSError(5, "simulated I/O error")
            return real_read(fd, size)

        out = self.dir / "bad"
        out.mkdir()
        with mock.patch.object(fc.os, "lseek", lseek), \
                mock.patch.object(fc.os, "read", read), \
                fc.SourceReader(str(self.image)) as reader:
            items = fc.FileCarver(reader, out, show_progress=False).run()
            self.assertGreaterEqual(reader.bad_bytes, 4096)
        self.assertEqual(len(items), len(files))

    def test_refuses_unsafe_or_invalid_arguments(self):
        self.image.write_bytes(bytes(4096))
        used = self.dir / "used"
        used.mkdir()
        (used / "something.txt").write_text("x")
        cases = [(self.image, used), (self.image, self.image),
                 (self.dir / "missing.img", self.dir / "x"),
                 (self.dir, self.dir / "x")]
        for source, output in cases:
            with self.subTest(source=source.name, output=output.name):
                code, _, err = self.run_cli("--source", source, "--output", output)
                self.assertEqual(code, 1)
                self.assertIn("ERROR", err)
        self.assertEqual(self.image.read_bytes(), bytes(4096))
        self.assertFalse((self.dir / "x").exists())

    def test_create_image(self):
        data, _ = build_image(self.rng, [make_png(self.rng)])
        self.image.write_bytes(data)
        copy = self.dir / "copy.img"
        arguments = ("--source", self.image, "--create-image", copy,
                     "--output", self.dir / "scan")
        code, out, _ = self.run_cli(*arguments)
        self.assertEqual(code, 0)
        self.assertEqual(copy.read_bytes(), data)
        self.assertIn("png: 1", out)
        code, _, err = self.run_cli(*arguments[:4])  # Never overwrites.
        self.assertEqual(code, 1)
        self.assertIn("already exists", err)

        def stop(*_):
            raise gui.Cancelled

        with fc.SourceReader(str(self.image)) as reader, \
                self.assertRaises(gui.Cancelled):
            fc.create_image(reader, self.dir / "half.img", show_progress=False,
                            on_block=stop)
        self.assertFalse((self.dir / "half.img").exists())

    # -- Original names --

    def test_fat32_names(self):
        far = 0x10000 + 500  # Windows clears the upper bits when deleting.
        fat = FatImage()
        files = {
            "holiday photo with a long name.jpg": (1000, make_jpeg(self.rng), True),
            "Trip/beach.jpg": (far, make_jpeg(self.rng), True),
            "current.png": (2000, make_png(self.rng), False),
            "invoice.exe": (3000, make_pdf(self.rng), False),
        }
        fat.directory(2, "Trip", 0x10000 + 40, deleted=True)
        for name, (cluster, content, deleted) in files.items():
            folder, _, base = name.rpartition("/")
            fat.write(cluster, content, deleted)
            fat.entry(0x10000 + 40 if folder else 2, base, cluster, len(content), deleted)
        fat.write(4000, make_gif(self.rng), deleted=True)  # No directory entry.
        fat.entry(2, "replaced.png", 2000, 999_999, deleted=True)

        for start in (0, 2048 * 512):  # Bare volume, and a disk with an MBR.
            with self.subTest(start=start):
                data = bytearray(start) + fat.data
                if start:
                    data[446:462] = struct.pack("<4xB3xII", 0x0C, 2048, 1)
                    data[510:512] = b"\x55\xaa"
                items, contents, _ = self.carve(bytes(data))
                found = {i.original_name: (i.origin, c) for i, c in zip(items, contents)}
                self.assertEqual(len(items), 5)
                for name, (_, content, deleted) in files.items():
                    self.assertEqual(
                        found[name], ("deleted" if deleted else "existing", content))
                self.assertEqual(found[""][0], "")
        paths = {i.original_name: i.path for i in items}
        self.assertEqual(paths["Trip/beach.jpg"], "jpg/beach.jpg")
        self.assertEqual(paths["invoice.exe"], "pdf/invoice.exe.pdf")

    def test_damaged_fat32_is_harmless(self):
        fat = FatImage(clusters=3000)
        fat.entry(2, "a.png", 50, 10, deleted=False)
        png = make_png(self.rng)
        for seed in range(30):
            rng = random.Random(seed)
            data = bytearray(fat.data)
            for _ in range(200):
                data[rng.randrange(11, 90)] = rng.randrange(256)
                data[rng.randrange(fat.data_start, fat.data_start + 600)] = rng.randrange(256)
            _, contents, _ = self.carve(bytes(data) + png)
            self.assertEqual(contents, [png])

    def test_safe_file_name(self):
        for original, kind, expected in (
                ("DCIM/IMG_1.JPG", "jpg", "IMG_1.JPG"), ("photo.jpeg", "jpg", "photo.jpeg"),
                ("virus.exe", "jpg", "virus.exe.jpg"), ("a/..\\b:c.pdf", "pdf", ".._b_c.pdf"),
                ("con.png", "png", "_con.png"), ("...", "gif", "unnamed.gif"),
                ("x" * 300 + ".zip", "zip", "x" * 120 + ".zip")):
            self.assertEqual(fc.safe_file_name(original, kind), expected)

    # -- Window support --

    def test_block_map(self):
        cell = 100_000
        data = bytes(cell) + b"\xff" * cell + b"text".ljust(cell, b"\0") + make_jpeg(self.rng)
        data = data.ljust(10 * cell, b"\0")
        block_map = gui.BlockMap(len(data), cells=10)
        self.assertEqual(block_map.state(0), gui.UNREAD)
        self.carve(data, chunk_size=8192, on_block=block_map.add,
                   on_recovered=lambda i: block_map.add_file(i.offset, i.size))
        self.assertEqual([block_map.state(i) for i in range(10)],
                         [gui.EMPTY, gui.EMPTY, gui.DATA, gui.RECOVERED]
                         + [gui.EMPTY] * 6)
        self.assertEqual(block_map.seen, [cell] * 10)

    def test_saved_scan_can_be_reopened(self):
        data, _ = build_image(self.rng, [make_png(self.rng)])
        block_map = gui.BlockMap(len(data))
        items, _, carver = self.carve(
            data, on_block=block_map.add,
            on_recovered=lambda i: block_map.add_file(i.offset, i.size))
        gui.save_state(carver.output, block_map, "notice")
        loaded, loaded_map, notice = gui.load_scan(carver.output)
        self.assertEqual((loaded, notice), (items, "notice"))
        self.assertEqual(vars(loaded_map), vars(block_map))

        # First version of the report, plus a path trying to leave the folder.
        old = self.dir / "old"
        old.mkdir()
        (old / fc.LOG_NAME).write_text(
            "arquivo,tipo,offset_inicial,tamanho,sha256,status\n"
            "png/1.png,png,512,10,ab,completo\n"
            "../../evil.exe,png,512,10,ab,completo\n", encoding="utf-8-sig")
        loaded, loaded_map, _ = gui.load_scan(old)
        self.assertEqual(loaded, [fc.RecoveredFile("png/1.png", "png", 512, 10, "ab",
                                                   fc.COMPLETE)])
        self.assertIsNone(loaded_map)
        with self.assertRaises(fc.CarverError):
            gui.load_scan(self.dir)

    def test_export_xlsx(self):
        items = [fc.RecoveredFile("jpg/1.jpg", "jpg", 5_000_000_000, 2048, "ab", "complete"),
                 fc.RecoveredFile("pdf/2.pdf", "pdf", 9, 10, "cd", "complete",
                                  "<&>\x01.pdf", "deleted"),
                 fc.RecoveredFile("jpg/3.jpg", "jpg", 99, 2048, "ab", "complete")]
        self.assertEqual(gui.find_duplicates(items), {2})
        path = self.dir / "list.xlsx"
        gui.export_xlsx(path, items)
        with zipfile.ZipFile(path) as archive:
            texts = {}
            for name in archive.namelist():  # Every XML must be well formed.
                texts[name] = list(ElementTree.fromstring(archive.read(name)).itertext())
        self.assertIn("<&>.pdf", texts["xl/worksheets/sheet1.xml"])
        self.assertIn("5000000000", texts["xl/worksheets/sheet1.xml"])
        self.assertEqual(texts["xl/worksheets/sheet2.xml"][-3:], ["TOTAL", "3", "4106"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
