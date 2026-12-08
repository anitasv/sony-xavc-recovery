"""Small, entirely synthetic AVC/BMFF and DFXML inputs for unittest."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import shutil
import struct
import subprocess
import unittest
from xml.etree import ElementTree as ET


def box(kind: bytes, payload: bytes) -> bytes:
    if len(kind) != 4:
        raise ValueError("BMFF type must be four bytes")
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


def top_level(data: bytes) -> dict[bytes, tuple[int, bytes]]:
    """Find the unique ordinary-size boxes used by the generated fixture."""
    boxes = {}
    pos = 0
    while pos < len(data):
        size, kind = struct.unpack_from(">I4s", data, pos)
        if size < 8 or pos + size > len(data) or kind in boxes:
            raise ValueError(f"unexpected fixture box {kind!r} at {pos}")
        boxes[kind] = (pos, data[pos : pos + size])
        pos += size
    return boxes


def avc_sample(*nals: bytes, length_size: int = 4) -> bytes:
    return b"".join(len(nal).to_bytes(length_size, "big") + nal for nal in nals)


def make_video(path: Path) -> bytes:
    """Encode a tiny clip with repeatable GOP boundaries and no external inputs."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise unittest.SkipTest("real AVC fixture requires ffmpeg with libx264")
    command = [
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
        "-i", "testsrc2=size=96x64:rate=12", "-frames:v", "36", "-an",
        "-c:v", "libx264", "-threads", "1", "-pix_fmt", "yuv420p",
        "-x264-params", "keyint=6:min-keyint=6:scenecut=0:bframes=0",
        "-map_metadata", "-1", "-movflags", "+faststart", str(path),
    ]
    result = subprocess.run(command, capture_output=True, text=True, timeout=30)
    if result.returncode:
        if "Unknown encoder" in result.stderr and "libx264" in result.stderr:
            raise unittest.SkipTest("ffmpeg does not provide libx264")
        raise AssertionError(f"could not encode synthetic AVC fixture: {result.stderr}")
    return path.read_bytes()


@dataclass(frozen=True)
class Run:
    file_offset: int
    img_offset: int
    length: int
    fs_offset: int | None = None


def make_dfxml(path: Path, records: list[tuple[str, list[Run]]], image_size: int) -> None:
    """Write real DFXML byte-run attributes, with a default XML namespace."""
    namespace = "http://www.forensicswiki.org/wiki/Category:Digital_Forensics_XML"
    root = ET.Element("dfxml", {"xmlns": namespace, "xmloutputversion": "1.0"})
    source = ET.SubElement(root, "source")
    ET.SubElement(source, "sectorsize").text = "512"
    ET.SubElement(source, "image_size").text = str(image_size)
    for name, runs in records:
        obj = ET.SubElement(root, "fileobject")
        ET.SubElement(obj, "filename").text = name
        ET.SubElement(obj, "filesize").text = str(
            max((run.file_offset + run.length for run in runs), default=0)
        )
        sequence = ET.SubElement(obj, "byte_runs")
        for run in runs:
            attributes = {
                "offset": str(run.file_offset), "img_offset": str(run.img_offset),
                "len": str(run.length),
            }
            if run.fs_offset is not None:
                attributes["fs_offset"] = str(run.fs_offset)
            ET.SubElement(sequence, "byte_run", attributes)
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)


def words(*values: int) -> bytes:
    return struct.pack(f">{len(values)}I", *values)


def track(handler, entry, chunks, duration, scale, sync=()):
    def table(kind, count, rows):
        return box(kind, words(0, count) + rows)

    sample_count = len(chunks)
    stbl = b"".join([
        table(b"stsd", 1, entry),
        table(b"stco", sample_count, words(*(offset for offset, _ in chunks))),
        table(b"stsc", 1, words(1, 1, 1)),
        table(b"stsz", 0, words(sample_count, *(size for _, size in chunks))),
        table(b"stts", 1, words(sample_count, duration)),
        table(b"stss", len(sync), words(*sync)) if sync else b"",
    ])
    mdia = box(b"mdhd", words(0, 0, 0, scale, sample_count * duration) + b"\0" * 4)
    mdia += box(b"hdlr", words(0, 0) + handler + b"\0" * 13)
    mdia += box(b"minf", box(b"stbl", stbl))
    return box(b"trak", box(b"mdia", mdia))


def profile_clip(seed: int) -> tuple[bytes, bytes, int]:
    """Build an index and structural HEVC/PCM/RTMD test payload, not a movie for decoding."""
    prefix = 128 << 10
    payload = bytearray()
    video, audio, metadata = [], [], []
    marker = bytes.fromhex("060e2b34025301010c02010101010000")

    def append(data, chunks):
        chunks.append((prefix + len(payload), len(data)))
        payload.extend(data)

    for i in range(12):
        sync = i in (0, 6)
        aud = b"\x46\x01\x10" if sync else b"\x46\x01\x50"
        slice_header = b"\x26\x01\x80" if sync else b"\x02\x01\x80"
        coded = bytes([seed ^ i]) * (289 + 7 * i + seed)
        append(avc_sample(aud, slice_header + coded), video)
    for i in range(12):
        append(bytes([i + seed, 0, i + 1, 0]) * 128, audio)
    for _ in range(12):
        append(bytes(28) + marker + bytes(19456 - 28 - len(marker)), metadata)

    visual = b"\0" * 24 + struct.pack(">HH", 96, 64) + b"\0" * 50
    hvcc = bytes([1]) + bytes(20) + bytes([3, 0])
    index = box(b"moov", b"".join([
        track(b"vide", box(b"hvc1", visual + box(b"hvcC", hvcc)), video, 1000, 24000, (1, 7)),
        track(b"soun", box(b"twos", bytes(28)), audio, 128, 48000),
        track(b"meta", box(b"rtmd", bytes(8)), metadata, 1000, 24000),
    ]))
    return sony_media(payload), index, audio[-1][0] + 19


def sony_media(payload: bytes) -> bytes:
    prefix = box(b"ftyp", b"XAVC\0\0\0\0XAVC")
    prefix += box(b"free", b"\0" * ((128 << 10) - len(prefix) - 8 - 16))
    return prefix + struct.pack(">I4sQ", 1, b"mdat", 16 + len(payload)) + payload


def decoded_profile_clip(path: Path) -> tuple[bytes, bytes, int]:
    """Mux genuine HEVC and stereo PCM, then arrange them in the tested profile."""
    from xavc_recovery import bmff

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise unittest.SkipTest("decode fixture requires ffmpeg with libx265")
    command = [
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc2=size=96x64:rate=24:duration=0.5",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=0.5",
        "-c:v", "libx265", "-tag:v", "hvc1", "-pix_fmt", "yuv420p", "-x265-params",
        "aud=1:keyint=6:min-keyint=6:scenecut=0:open-gop=0:bframes=0:pools=none:frame-threads=1",
        "-c:a", "pcm_s16be", "-ac", "2", "-map_metadata", "-1", str(path),
    ]
    result = subprocess.run(command, capture_output=True, text=True, timeout=30)
    if result.returncode:
        if "Unknown encoder" in result.stderr and "libx265" in result.stderr:
            raise unittest.SkipTest("ffmpeg does not provide libx265")
        raise AssertionError(f"could not encode synthetic HEVC fixture: {result.stderr}")

    data = path.read_bytes()
    _, original = top_level(data)[b"moov"]
    moov, tracks = bmff.parse_movie(path)
    rewritten = bytearray(original[8:])
    payload = bytearray()
    prefix = 128 << 10
    for t in tracks:
        table = t["offset_box"]
        fmt = ">Q" if table.kind == b"co64" else ">I"
        width = struct.calcsize(fmt)
        for i, (offset, size, _, _) in enumerate(t["chunks"]):
            pos = table.body + 8 + i * width - moov.body
            struct.pack_into(fmt, rewritten, pos, prefix + len(payload))
            if t["codec"] == b"hvc1" and i == 0 and data[offset + 4] >> 1 != 35:
                # Some MOV muxers move the first AUD into the decoder configuration.
                # The Sony profile needs one immediately before the first coded picture.
                aud = avc_sample(b"\x46\x01\x10")
                stsz = t["table"][b"stsz"]
                struct.pack_into(">I", rewritten, stsz.body + 12 - moov.body,
                                 t["samples"][0][1] + len(aud))
                payload.extend(aud)
            payload.extend(data[offset : offset + size])
        if t["codec"] == b"hvc1":
            video = t
            missing = prefix + len(payload) + 19

    marker = bytes(28) + bytes.fromhex("060e2b34025301010c02010101010000")
    packet = marker.ljust(19456, b"\0")
    metadata = []
    for _ in range(video["count"]):
        metadata.append((prefix + len(payload), len(packet)))
        payload.extend(packet)
    rewritten.extend(track(b"meta", box(b"rtmd", bytes(8)), metadata,
                           video["timing"][0][1], video["scale"]))
    return sony_media(payload), box(b"moov", rewritten), missing


def make_profile_source(source: Path, image: Path, encoded: Path | None = None) -> tuple[int, bytes]:
    """Place two independent clips in a sparse image, omitting one recovered run."""
    prefix, allocation = 128 << 10, 64 << 20
    directory = source / "recup_dir.1"
    directory.mkdir()
    records = []
    image_size = 2 * allocation + 3 * (1 << 20)
    with image.open("xb") as stream:
        stream.truncate(image_size)
        for i in range(2):
            base = (1 << 20) + i * (allocation + 2 * prefix)
            media, index, missing = (decoded_profile_clip(encoded) if i == 0 and encoded is not None
                                     else profile_clip(19 + i * 17))
            index_start = base + prefix + allocation
            stream.seek(base)
            stream.write(media)
            stream.seek(index_start)
            stream.write(index)
            name = f"f{100 + i * 2:07d}.mp4"
            index_name = f"f{101 + i * 2:07d}_moov.mov"
            runs = [Run(0, base, len(media))]
            if i == 0:
                gap_len = 37
                gap = (base + missing, media[missing : missing + gap_len])
                runs = [Run(0, base, missing),
                        Run(missing + gap_len, base + missing + gap_len,
                            len(media) - missing - gap_len)]
                media = media[:missing] + b"\0" * gap_len + media[missing + gap_len :]
            (directory / name).write_bytes(media)
            (directory / index_name).write_bytes(index)
            reports_base = "/omitted-private-report-path/recup_dir.1/"
            records.extend([
                (reports_base + name, runs),
                (reports_base + index_name, [Run(0, index_start, len(index))]),
            ])
    make_dfxml(source / "report.xml", records, image_size)
    return gap
