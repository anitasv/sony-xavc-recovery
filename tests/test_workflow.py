"""Black-box CLI and focused binary validation with synthetic inputs only."""

from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from fixture import Run, avc_sample, make_dfxml, make_profile_source, make_video, top_level
from xavc_recovery import bmff
from xavc_recovery.evidence import Evidence


HAS_DECODER = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


class NALTests(unittest.TestCase):
    def test_length_prefixed_avc_types_and_offset(self):
        payload = avc_sample(b"\x09\xf0", b"\x65\x8a\x80", length_size=2)
        self.assertEqual(
            bmff.nal_info(BytesIO(b"prefix" + payload + b"suffix"), 6, len(payload), 2, False),
            [9, 5],
        )

    def test_hevc_header_and_coded_picture_required(self):
        aud = b"\x46\x01\x50"
        idr = b"\x26\x01\x80"
        payload = avc_sample(aud, idr)
        self.assertEqual(bmff.nal_info(BytesIO(payload), 0, len(payload), 4), [35, 19])
        for nals in [(aud,), (aud, b"\x26\x00\x80"), (b"\xa6\x01\x80",)]:
            with self.subTest(nals=nals):
                malformed = avc_sample(*nals)
                self.assertIsNone(bmff.nal_info(BytesIO(malformed), 0, len(malformed), 4))

    def test_truncation_and_annex_b_are_not_valid_samples(self):
        good = avc_sample(b"\x65\x8a\x80")
        malformed = [
            (good[:-1], len(good)),  # declared sample overruns the available file bytes
            (good[:-1], len(good) - 1),  # a NAL overruns its sample
            (good + b"\0", len(good) + 1),  # partial trailing length field
            (b"\x00\x00\x00\x01\x65\x8a\x80", 7),  # Annex B, not length prefixed
        ]
        for data, size in malformed:
            with self.subTest(data=data, size=size):
                self.assertIsNone(bmff.nal_info(BytesIO(data), 0, size, 4, False))

    def test_ffmpeg_avc_sample_table_points_to_real_coded_samples(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "synthetic.mp4"
            _, mdat = top_level(make_video(path))[b"mdat"]
            self.assertGreater(len(mdat), 8)
            _, movie = bmff.parse_movie(path)
            video, width, hevc = bmff.video(movie)
            self.assertFalse(hevc)
            self.assertEqual(video["dims"], (96, 64))
            self.assertEqual(video["count"], 36)
            self.assertEqual(video["sync"], [0, 6, 12, 18, 24, 30])
            with path.open("rb") as stream:
                for i, (offset, size) in enumerate(video["samples"]):
                    with self.subTest(sample=i):
                        types = bmff.nal_info(stream, offset, size, width, hevc)
                        self.assertIsNotNone(types)
                        self.assertIn(5 if i in video["sync"] else 1, types)


class PhysicalMappingTests(unittest.TestCase):
    def test_dfxml_uses_physical_offsets_and_does_not_fill_holes(self):
        with TemporaryDirectory() as temp:
            source = Path(temp)
            recovered = source / "recup_dir.1"
            recovered.mkdir()
            media = recovered / "f0000200.mp4"
            media.write_bytes(b"abcdefghijkl")
            make_dfxml(source / "report.xml", [
                (r"X:\synthetic\recup_dir.1\f0000200.mp4", [
                    Run(0, 800, 4, fs_offset=90),
                    Run(4, 700, 4, fs_offset=12),
                    Run(8, 804, 10, fs_offset=28),  # final run clipped to the carved file size
                ]),
                ("/not-recovered/f0000300.mp4", [Run(0, 704, 96)]),
            ], 4096)
            evidence = Evidence(source)
            self.assertEqual(evidence.locate(media.name, 4, 4), 700)
            self.assertEqual(evidence.locate(media.name, 9, 2), 805)
            self.assertIsNone(evidence.locate(media.name, 3, 2))
            with evidence.physical() as physical:
                self.assertEqual(physical.read_at(802, 5), b"cdijk")
                self.assertEqual(physical.read_at(702, 100), b"gh")
                self.assertFalse(physical.covered(702, 100))
                self.assertFalse(physical.covered(808, 1))
                with self.assertRaises(OSError):
                    physical.copy(702, 100, BytesIO())

    def test_dfxml_rejects_ranges_outside_declared_image(self):
        with TemporaryDirectory() as temp:
            source = Path(temp)
            recovered = source / "recup_dir.1"
            recovered.mkdir()
            media = recovered / "f0000200.mp4"
            media.write_bytes(b"test")
            make_dfxml(source / "report.xml", [(media.name, [Run(0, 4094, 4)])], 4096)
            with self.assertRaisesRegex(ValueError, "out-of-range DFXML run"):
                Evidence(source)


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "unpublished synthetic source"
        self.source.mkdir()
        self.image = self.root / "unpublished synthetic image.bin"
        self.gap_start, self.gap_bytes = make_profile_source(self.source, self.image)
        self.gap_end = self.gap_start + len(self.gap_bytes)

    def cli(self, *args):
        project = Path(__file__).resolve().parents[1]
        env = dict(os.environ, PYTHONPATH=str(project / "src"), PYTHONDONTWRITEBYTECODE="1")
        return subprocess.run(
            [sys.executable, "-m", "xavc_recovery", *map(str, args)],
            cwd=self.root, env=env, capture_output=True, text=True, timeout=30,
        )

    def assert_rejected(self, result):
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("Traceback (most recent call last)", result.stderr)

    def test_plan_does_not_overwrite_an_existing_output_directory(self):
        existing = self.root / "already there"
        existing.mkdir()
        sentinel = existing / "plan.json"
        sentinel.write_bytes(b"must stay unchanged\n")
        self.assert_rejected(self.cli("plan", self.source, "--output", existing))
        self.assertEqual(list(existing.iterdir()), [sentinel])
        self.assertEqual(sentinel.read_bytes(), b"must stay unchanged\n")

    def plan(self, name="plan-output"):
        output = self.root / name
        result = self.cli("plan", self.source, "--output", output)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        path = output / "plan.json"
        return path, json.loads(path.read_text(encoding="utf-8"))

    def acquire(self, plan, output, *args):
        return self.cli(
            "acquire", self.source, "--plan", plan, "--output", output,
            "--image", self.image, *args,
        )

    def test_plan_certifies_layout_with_controls_and_no_private_paths(self):
        plan_path, plan = self.plan()
        self.assertEqual(plan["image_size"], self.image.stat().st_size)
        self.assertEqual(plan["sector_size"], 512)
        self.assertEqual(len(plan["clips"]), 2)
        self.assertEqual(plan["clips"][0]["missing"], [[self.gap_start, self.gap_end]])
        self.assertEqual(plan["clips"][1]["missing"], [])
        self.assertTrue(all(clip["anchor_verified"] for clip in plan["clips"]))
        self.assertGreaterEqual(len(plan["anchors"]), 2)
        self.assertTrue(all(anchor["model_match"] for anchor in plan["anchors"]))
        self.assertGreaterEqual(len(plan["controls"]), 2)
        with self.image.open("rb") as image:
            for control in plan["controls"]:
                image.seek(control["start"])
                self.assertEqual(sha256(image.read(control["length"])).hexdigest(), control["sha256"])
        text = plan_path.read_text(encoding="utf-8")
        for private in (str(self.root), self.source.name, self.image.name, "omitted-private-report-path"):
            self.assertNotIn(private, text)

    def test_acquire_rejects_unanchored_plans_wrong_images_and_budget_overruns(self):
        path, plan = self.plan()
        untrusted = self.root / "untrusted-plan.json"
        untrusted.write_text(json.dumps(dict(plan, anchors=[])), encoding="utf-8")
        output = self.root / "capture"
        unanchored = self.acquire(untrusted, output)
        self.assert_rejected(unanchored)
        self.assertIn("anchor", unanchored.stderr.lower())
        self.assertFalse(output.exists())
        cap = self.acquire(path, output, "--max-bytes", len(self.gap_bytes))
        self.assert_rejected(cap)
        self.assertIn("cap", cap.stderr.lower())
        self.assertFalse(output.exists())
        with self.image.open("r+b") as image:
            offset = plan["controls"][0]["start"]
            image.seek(offset)
            first_byte = image.read(1)
            image.seek(offset)
            image.write(bytes([first_byte[0] ^ 1]))
        mismatch = self.acquire(path, output)
        self.assert_rejected(mismatch)
        self.assertIn("control", mismatch.stderr.lower())
        self.assertFalse(output.exists())

    def test_acquire_refuses_plan_claiming_anchors_no_longer_in_evidence(self):
        trusted_path, trusted = self.plan()
        self.assertTrue(trusted["anchors"])
        aud = b"\x00\x00\x00\x03\x46\x01"
        for carved in self.source.glob("recup_dir.*/*.mp4"):
            carved.write_bytes(carved.read_bytes().replace(aud, bytes(len(aud))))
        _, updated = self.plan("updated-plan-output")
        self.assertEqual(updated["source_digest"], trusted["source_digest"])
        self.assertEqual(updated["anchors"], [])
        self.assertEqual(updated["controls"], [])
        self.assertEqual(updated["clips"][0]["missing"], trusted["clips"][0]["missing"])
        output = self.root / "refused-capture"
        result = self.acquire(trusted_path, output)
        self.assert_rejected(result)
        self.assertIn("anchor", result.stderr.lower())
        self.assertFalse(output.exists())

    def test_acquire_writes_only_needed_sectors_and_checks_capture_integrity(self):
        path, plan = self.plan()
        output = self.root / "capture-output"
        sector = plan["sector_size"]
        start = self.gap_start // sector * sector
        end = (self.gap_end + sector - 1) // sector * sector
        before = self.image.stat()
        result = self.acquire(path, output, "--clip", plan["clips"][0]["id"], "--max-bytes", end - start)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        manifest_path = output / "capture.json"
        text = manifest_path.read_text(encoding="utf-8")
        self.assertNotIn(self.image.name, text)
        self.assertNotIn(str(self.source), text)
        manifest = json.loads(text)
        self.assertEqual(manifest["source_digest"], plan["source_digest"])
        self.assertEqual(manifest["errors"], [])
        self.assertEqual(len(manifest["ranges"]), 1)
        (span,) = manifest["ranges"]
        self.assertEqual((span["start"], span["end"], span["bytes"]), (start, end, end - start))
        payload = output / span["file"]
        self.assertCountEqual(output.iterdir(), [manifest_path, payload])
        data = payload.read_bytes()
        self.assertEqual(sha256(data).hexdigest(), span["sha256"])
        self.assertEqual(data[self.gap_start - start : self.gap_end - start], self.gap_bytes)
        with self.image.open("rb") as image:
            image.seek(start)
            self.assertEqual(data, image.read(end - start))
        self.assertEqual(self.image.stat().st_mtime_ns, before.st_mtime_ns)

        with self.subTest("verify captured data on recovery"):
            if not HAS_DECODER:
                self.skipTest("recover requires ffmpeg and ffprobe")
            payload.write_bytes(bytes([data[0] ^ 1]) + data[1:])
            recovery = self.root / "refused-recover-output"
            result = self.cli("recover", self.source, "--capture", output, "--output", recovery)
            self.assert_rejected(result)
            self.assertIn("hash mismatch", result.stderr.lower())
            self.assertFalse(recovery.exists())

    @unittest.skipUnless(HAS_DECODER, "recover requires ffmpeg and ffprobe")
    def test_recover_no_excerpts_reports_missing_clip_without_claiming_success(self):
        output = self.root / "recover-output"
        result = self.cli("recover", self.source, "--output", output, "--limit", 1, "--no-excerpts")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        with (output / "results.jsonl").open(encoding="utf-8") as log:
            rows = [json.loads(line) for line in log]
        self.assertEqual([row["status"] for row in rows], ["not_recovered"])
        self.assertEqual(list((output / "clips").iterdir()), [])

    @unittest.skipUnless(HAS_DECODER, "complete recovery requires ffmpeg and ffprobe")
    def test_acquired_hevc_clip_decodes_completely(self):
        self.source = self.root / "encoded-source"
        self.source.mkdir()
        self.image = self.root / "encoded-image.bin"
        gap, data = make_profile_source(self.source, self.image, self.root / "generated.mov")
        path, plan = self.plan()
        clip = plan["clips"][0]
        self.assertTrue(clip["anchor_verified"])
        self.assertEqual(clip["missing"], [[gap, gap + len(data)]])

        capture = self.root / "capture-output"
        result = self.acquire(path, capture, "--clip", clip["id"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        output = self.root / "recovered-output"
        result = self.cli("recover", self.source, "--output", output, "--capture", capture,
                          "--limit", 1, "--no-excerpts")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        row = json.loads((output / "results.jsonl").read_text(encoding="utf-8"))
        self.assertEqual(row["status"], "complete", row)
        self.assertTrue(row["verified"])
        self.assertTrue(row["audio"])
        self.assertEqual(row["decoded_frames"], 12)
        self.assertTrue((output / row["output"]).is_file())


if __name__ == "__main__":
    unittest.main()
