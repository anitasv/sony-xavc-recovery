# Sony XAVC Recovery

`xavc-recover` reconstructs Sony XAVC video from PhotoRec artifacts and, optionally, targeted sector reads. It matches video sample boundaries against the recording's index, keeps unsupported and failed cases visible, and requires an actual decode before labeling an output playable. It does not re-encode recovered video.

This is a forensic recovery tool for the **Sony HEVC (`hvc1`) + PCM (`twos`) + timed metadata (`rtmd`) layout** documented below. It does not support every Sony camera, XAVC mode, or fragmented MP4 layout. A correct prediction is not proof that the bytes are still on the card.

## Why PhotoRec alone can fall short

PhotoRec carves files by looking for recognizable signatures on disk. That is useful after a quick format, when the original filesystem can no longer tell you which sectors belonged to each file. But on the Sony layout this project targets, PhotoRec can recover an MP4's index (`moov`) separately from its media (`mdat`), omit some media sectors, or produce a carve whose media bytes belong to a different recording. Two nearby filenames are not proof that their contents belong together. Appending an index can make FFprobe list a codec and duration even though the video fails to decode.

This toolkit **uses PhotoRec's results rather than replacing PhotoRec**. It maps carved bytes back to their original sector positions using the DFXML report, matches candidate video bytes against exact HEVC sample lengths and Sony timed-metadata markers, and rebuilds MP4s only from the matching data. If a range is missing from the carves, it can read just the relevant sectors from an image or a write-blocked card. It verifies the output with a full FFmpeg decode and can export independently decodable excerpts when a complete clip isn't available. It cannot recover bytes that are no longer readable or find every recording whose index is gone.

## Install

Install these tools before running the workflow on macOS or Linux:

| Dependency | When it is needed |
|---|---|
| **Python 3.9+** with `pip` and `venv` | Required for all commands. There are no third-party Python runtime packages. |
| **FFmpeg** (`ffmpeg` and `ffprobe` on `PATH`) | Required for `recover` to decode and validate video and audio. FFprobe ships with FFmpeg. Not required for `plan` or `acquire`. |
| **PhotoRec** (`photorec` on `PATH`, shipped with **TestDisk**) | Required only for `carve` or if you need to produce PhotoRec results yourself. Skip it if you already have the PhotoRec fragments and their DFXML `report.xml`. |

**macOS (Homebrew):**

```sh
brew install python ffmpeg
brew install testdisk  # optional: installs PhotoRec
```

**Debian/Ubuntu:**

```sh
sudo apt update
sudo apt install python3 python3-venv python3-pip ffmpeg
sudo apt install testdisk  # optional: installs PhotoRec
```

From the project directory, install the CLI in a virtual environment:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
xavc-recover --help
```

There are no third-party Python runtime dependencies. Each command wants a **new output directory** whose parent already exists. Keep evidence, run directories, and video outputs outside the source-code repository.

## Workflow

1. **Carve or import PhotoRec output.** Use an existing directory containing PhotoRec's `recup_dir.*` and one `report.xml` DFXML file. If starting with an independently acquired flat image, the optional `carve` command invokes [PhotoRec's scripted mode](https://www.cgsecurity.org/wiki/Scripted_run) for MOV-like formats. It accepts a regular flat image only, never a raw device. Supply `--partition` with the PhotoRec partition number for a partitioned image; omit it for an unpartitioned image. Alternatively run PhotoRec separately and retain its DFXML report and corrupt/split carves. Image and PhotoRec output should live on separate storage from the original card. Carving may require substantial output space; the initial space check is not a quota for PhotoRec.
2. **Plan.** Build `plan.json` from the sample indexes and absolute DFXML byte runs. Compare fingerprint distances between HEVC Access Unit Delimiters (AUDs) and Sony timed metadata at the predicted locations. The tested layout has a 128 KiB logical prefix and uses 64 MiB allocation rounding; these are assumptions to test, not generic MP4 rules. The plan lists anchors, rejected indexes, and physical gaps. It refuses to authorize acquisition if no layout anchor can be independently reproduced.
3. **Recover from existing bytes first.** Verify length-prefixed access units and RTMD markers, rebuild MP4s using the original sample coordinates, and decode each candidate completely with FFmpeg. Independently decodable excerpts are attempted when a complete recording is unavailable. PCM is copied when present; missing PCM sections, if silent-filled to preserve timing, are reported explicitly. A three-frame luma sample flags nearly black or unreviewable outputs. Confirm footage visually before relying on automated results.
4. **Acquire gaps and recover again, if needed.** `acquire` copies only mapped gaps rounded to sectors. The input can be a regular whole-device image or a confirmed write-blocked, unmounted macOS whole raw device. Before capturing bytes, the tool verifies geometry and compares independent local controls with the source. The default cap is **1 GiB**; use repeated `--clip ID` options or explicitly set `--max-bytes`. Run `recover` again using the plan and one or more capture directories. The tool checks captured files against their manifest and hashes before using them.

### Examples

Replace every angle-bracket placeholder. Each command's output directory must be distinct and not exist yet.

```sh
# Skip this command if you already have PhotoRec results.
xavc-recover carve --image '<WHOLE_DEVICE_IMAGE>' --partition '<PARTITION_NUMBER>' \
  --output '<NEW_PHOTOREC_DIR>'

xavc-recover plan '<PHOTOREC_DIR>' --output '<NEW_PLAN_DIR>'
xavc-recover recover '<PHOTOREC_DIR>' --plan '<NEW_PLAN_DIR>/plan.json' \
  --output '<FIRST_RECOVERY_DIR>'

# Read missing sectors for one recording from an existing whole-device image.
xavc-recover acquire '<PHOTOREC_DIR>' --plan '<NEW_PLAN_DIR>/plan.json' \
  --image '<WHOLE_DEVICE_IMAGE>' --clip '<CLIP_ID>' --max-bytes '<BYTE_LIMIT>' \
  --output '<NEW_CAPTURE_DIR>'

xavc-recover recover '<PHOTOREC_DIR>' --plan '<NEW_PLAN_DIR>/plan.json' \
  --capture '<NEW_CAPTURE_DIR>' --output '<SECOND_RECOVERY_DIR>'
```

For direct device mode, first verify the physical device and unmount every partition using your operating system. In a trusted local macOS terminal, if device access requires it, invoke the installed CLI with appropriate privileges:

```sh
sudo '<ABSOLUTE_PATH_TO_INSTALLED_XAVC_RECOVER>' acquire '<PHOTOREC_DIR>' \
  --plan '<NEW_PLAN_DIR>/plan.json' --device '<MACOS_WHOLE_RAW_DEVICE>' \
  --confirm-write-blocked --clip '<CLIP_ID>' --max-bytes '<BYTE_LIMIT>' \
  --output '<NEW_CAPTURE_DIR>'
```

`--confirm-write-blocked` is an **operator attestation**, not a software test of the hardware. The toolkit opens the card with `O_RDONLY`; it never mounts, ejects, repairs, formats, or writes to the source. Do not run acquisition from untrusted code or with an unverified device. Raw acquisition is macOS-only; Linux uses a regular whole-device image. Outputs must be on different storage from the source card.

## How it works

### 1. Map the carves back to the source

PhotoRec’s DFXML report describes a recovered file as one or more **byte runs**. Each run maps a local file offset to an absolute offset in the original device or image. The toolkit maps those runs individually: two ranges adjacent in a carved file aren’t necessarily adjacent on the card. It doesn’t use PhotoRec filename numbers as source offsets or treat uncovered bytes as zeros. See [the DFXML reader and range map](src/xavc_recovery/evidence.py).

### 2. Predict and verify the clip layout

The MP4 `moov` box is the index; `mdat` contains the actual samples. For each supported index, the toolkit expands the chunk offsets (`stco`/`co64`), sample-to-chunk mapping (`stsc`), and sample sizes (`stsz`) into exact logical byte ranges. It also reads timing (`stts`, and `ctts` when reconstructing excerpts), sync frames (`stss`), and the NAL length format from `hvcC`.

The supported Sony layout places the first indexed media byte at **128 KiB** in the logical file and rounds the media allocation up to **64 MiB** slots on the source. Given the absolute position of the recovered index, the planner tests this model:

```text
payload length = last indexed sample's end offset − 128 KiB
rounded span  = round payload length up to a multiple of 64 MiB
inferred base = absolute moov position − (128 KiB + rounded span)
absolute sample position = inferred base + the sample's logical file offset
```

For example, a synthetic payload of **70 MiB** rounds to **128 MiB** for locating it on the source, but the rebuilt file does not need that unused padding. The inferred base is a coordinate for mapping samples; it does **not** imply that a valid MP4 header survives there.

To test the model, the planner looks for HEVC **Access Unit Delimiters** (AUDs, markers commonly found at the start of coded pictures), compares consecutive distances to indexed sample sizes, checks the length-prefixed NAL units, and checks Sony **RTMD** packet markers at their expected positions. A consistent match provides a verified anchor. The plan records confirmed matches, conflicting positions, and byte ranges not covered by the existing carves. Missing coverage is not the same as proven erasure. See [the planner and sample matcher](src/xavc_recovery/core.py).

### 3. Optionally read only the gaps

The acquisition command checks that the plan still matches the local evidence and that it can reproduce a layout anchor. It compares known index and RTMD bytes against the supplied source before copying anything. It then aligns missing ranges to whole sectors, merges adjacent or overlapping reads, and saves only those ranges within the requested byte limit. Each range gets a SHA-256 checksum; `recover` checks the capture manifest and hashes before combining those bytes with the PhotoRec carves. See [the acquisition implementation](src/xavc_recovery/acquire.py).

### 4. Rebuild, decode, then classify

- **Complete:** Restore the verified media to the offsets expected by the original index, write the correct `mdat` size, and attach the index. The original HEVC, PCM and RTMD tracks remain intact; the media is not transcoded.
- **Partial:** Start at an independently decodable HEVC picture and retain a verified run of frames. Rebuild the excerpt’s sample and timing tables, preserve available PCM, and report any missing audio replaced with silence. See [the excerpt writer](src/xavc_recovery/partial.py).
- **Validation:** Use FFprobe to check the output’s stream metadata, then FFmpeg to decode all exported video frames and any audio. The expected frame count must match. Sample three points for near-black content and optionally save JPEGs for review. Files that fail these checks or need review are kept out of `clips/`. See [the validation code](src/xavc_recovery/verify.py).

## Results and limitations

- `recover` puts verified MP4s in `clips/`, rejected or review-needed candidates in `review_candidates/`, and optional JPEGs in `review/`.
- `recordings.csv` has per-output status and source sample ranges; `results.jsonl` has more detailed validation results; `summary.json` counts outcomes by index. Keep these files private: they describe your media and evidence.
- `--no-excerpts` skips partial video exports. `--no-thumbnails` skips writing JPEGs but still samples frame brightness. `--limit N` is for a quick recovery test. `--skip-stills` omits the HEIF-labeled carves from discovery, which can miss real video anchors present in those bytes.
- The code tests the observed allocation model and handles known DFXML discontinuities. It does not reconstruct arbitrary allocation chains, search unacquired regions, or guarantee discovery of a clip for which no index survives. Your card may also have unreadable or overwritten sectors.
- A clean decode does not prove the original scene was in focus or that audio was intelligible. Review important outputs in a player. Use regular backups rather than relying on recovery.

## Tests and publishing

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

The tests generate synthetic fixtures in temporary directories; the full decode test uses FFmpeg with `libx265`. Before publishing, inspect the staged files and ensure they contain only source code, documentation, and synthetic test generators. Do not publish carves, media, images, acquisition logs, drive identifiers, file lists, or generated reports. The ignore file is a guardrail, not a substitute for checking the staged diff.

[MIT License](LICENSE)
