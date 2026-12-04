"""Compare ViBe and an optional Hub detector on identical local keyframes."""
import argparse
import base64
from contextlib import ExitStack
import csv
import ctypes as ct
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import time

from build_vibe import DEFAULT_LIBRARY


PIXELS = 160 * 120
LEVELS = {"low": (0.9, 180), "medium": (0.9, 42), "high": (0.45, 3)}


def local_file(value):
    if str(value).startswith(("//", "\\\\")) or "://" in str(value):
        raise ValueError("Use a local file, not a network path.")
    path = Path(value).expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError(f"Expected a file: {path}")
    return path


@dataclass
class Interval:
    start: float
    end: float
    label: str


def load_intervals(path, identity, duration):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = csv.DictReader(stream)
        if not {"video_id", "start_s", "end_s", "label"} <= set(rows.fieldnames or []):
            raise ValueError("Expected video_id,start_s,end_s,label in the annotations CSV.")
        intervals = []
        for row in rows:
            # annotate.html escapes spreadsheet-formula-like text fields.
            key = row["video_id"]
            if key != identity and not (key == "'" + identity and identity.lstrip().startswith(("=", "-", "+", "@"))):
                continue
            start, end = float(row["start_s"]), float(row["end_s"])
            if row["label"] not in ("motion", "quiet", "ignore") or not 0 <= start < end <= duration + 0.001:
                raise ValueError(f"Invalid annotation at line {rows.line_num} for {identity}.")
            intervals.append(Interval(start, min(end, duration), row["label"]))
    intervals.sort(key=lambda item: item.start)
    if not intervals or any(b.start < a.end for a, b in zip(intervals, intervals[1:])):
        raise ValueError(f"Missing or overlapping annotations for {identity}.")
    return intervals


def inspect_video(probe, video):
    fields = ("format=start_time,duration:stream=codec_name:stream_disposition=attached_pic:"
              "frame=key_frame,best_effort_timestamp_time")
    data = json.loads(subprocess.check_output([
        probe, "-v", "error", "-protocol_whitelist", "file,pipe", "-threads", "1",
        "-select_streams", "v:0", "-skip_frame", "nokey", "-show_frames", "-show_entries", fields,
        "-of", "json", str(video)]))
    streams = data.get("streams", [])
    if (not streams or streams[0]["codec_name"] not in ("h264", "hevc") or
            streams[0].get("disposition", {}).get("attached_pic")):
        raise ValueError("Expected an H.264 or HEVC first video stream.")
    duration = float(data["format"]["duration"])
    origin = float(data["format"].get("start_time", 0))
    times = [float(row["best_effort_timestamp_time"]) - origin for row in data["frames"] if row["key_frame"]]
    if (not times or not math.isfinite(duration) or duration <= 0 or
            any(not math.isfinite(t) or t < -0.001 or t >= duration + 0.001 for t in times) or
            any(b <= a for a, b in zip(times, times[1:]))):
        raise ValueError("Missing or inconsistent keyframe timestamps on the container timeline.")
    return duration, [max(t, 0.) for t in times]


def frames(ffmpeg, video, timestamps):
    command = [ffmpeg, "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file,pipe",
               "-threads", "1", "-skip_frame", "nokey", "-noautorotate", "-i", str(video),
               "-map", "0:v:0", "-an", "-filter_threads", "1",
               "-vf", "select=key,scale=160:120:flags=area", "-fps_mode", "passthrough",
               "-pix_fmt", "gray", "-threads", "1", "-f", "rawvideo", "pipe:1"]
    with subprocess.Popen(command, stdout=subprocess.PIPE) as proc:
        try:
            for timestamp in timestamps:
                gray = proc.stdout.read(PIXELS)
                if len(gray) != PIXELS:
                    raise ValueError("FFmpeg output ended before the probed keyframe list.")
                yield timestamp, gray
            if proc.stdout.read(1):
                raise ValueError("FFmpeg output exceeded the probed keyframe list.")
            if proc.wait():
                raise RuntimeError("FFmpeg keyframe decoding failed.")
        finally:
            if proc.poll() is None:
                proc.kill()


class Measurement(ct.Structure):
    _fields_ = [(key, ct.c_int) for key in ("foreground_pixels", "largest_core", "global_shift")]


class Vibe:
    def __init__(self, path, args):
        lib = ct.CDLL(str(path))
        lib.nvr_vibe_open.argtypes = [ct.c_uint32] * 3
        lib.nvr_vibe_open.restype = ct.c_void_p
        lib.nvr_vibe_sample.argtypes = [ct.c_void_p, ct.c_char_p, ct.POINTER(Measurement)]
        lib.nvr_vibe_close.argtypes = [ct.c_void_p]
        lib.nvr_vibe_sample.restype = lib.nvr_vibe_close.restype = None
        self.lib = lib
        self.handle = lib.nvr_vibe_open(args.threshold, args.update_factor, args.seed)
        if not self.handle:
            raise MemoryError("ViBe allocation failed")
        self.min_core = args.min_core
        self.ready = False

    def sample(self, gray):
        result = Measurement()
        started = time.perf_counter_ns()
        self.lib.nvr_vibe_sample(self.handle, gray, ct.byref(result))
        elapsed = time.perf_counter_ns() - started
        compared, self.ready = self.ready, True
        return {"compared": compared, "changed": compared and result.largest_core >= self.min_core,
                "detector_ns": elapsed, "raw_foreground_pixels": result.foreground_pixels,
                "largest_core": result.largest_core, "light_step": bool(result.global_shift)}

    def close(self):
        self.lib.nvr_vibe_close(self.handle)


class Hub:
    def __init__(self, path, level):
        self.proc = subprocess.Popen([str(path), "--level", level], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, text=True, encoding="utf-8")

    def sample(self, timestamp, gray):
        req = {"time_s": timestamp, "gray_base64": base64.b64encode(gray).decode("ascii")}
        self.proc.stdin.write(json.dumps(req, separators=(",", ":")) + "\n")
        self.proc.stdin.flush()
        result = json.loads(self.proc.stdout.readline())
        if (type(result["changed"]) is not bool or type(result["compared"]) is not bool or
                type(result["detector_ns"]) is not int or result["detector_ns"] < 0):
            raise ValueError("Invalid Hub detector response.")
        return {key: result[key] for key in ("changed", "compared", "detector_ns")}

    def close(self):
        try:
            self.proc.stdin.close()
            if self.proc.wait(timeout=10):
                raise RuntimeError("Hub detector failed.")
        finally:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait()
            self.proc.stdout.close()


def score(name, rows, intervals):
    hits = [r["time_s"] for r in rows if r["compared"] and r["changed"]]
    events = []
    for interval in intervals:
        if interval.label == "motion":
            first = next((t for t in hits if interval.start <= t < interval.end), None)
            events.append({"detector": name, "start_s": interval.start, "end_s": interval.end,
                           "detected": first is not None, "first_trigger_s": first,
                           "latency_s": None if first is None else first - interval.start})
    # A quiet comparison requires both endpoints and the whole interval to
    # have been labelled quiet. A departure-only trigger is not a quiet FP.
    quiet = []
    for interval in intervals:
        if interval.label != "quiet":
            continue
        if quiet and quiet[-1].end == interval.start:
            quiet[-1] = Interval(quiet[-1].start, interval.end, "quiet")
        else:
            quiet.append(interval)
    quiet_pairs = [now for prev, now in zip(rows, rows[1:]) if now["compared"] and
                   any(i.start <= prev["time_s"] and now["time_s"] < i.end for i in quiet)]
    false_hits = sum(r["changed"] for r in quiet_pairs)
    return events, {"event_count": len(events), "detected_events": sum(e["detected"] for e in events),
                    "missed_events": sum(not e["detected"] for e in events),
                    "quiet_pairs": len(quiet_pairs), "false_quiet_pairs": false_hits,
                    "quiet_pair_fpr": false_hits / len(quiet_pairs) if quiet_pairs else None}


def write_table(path, keys, rows):
    with path.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=keys)
        writer.writeheader()
        writer.writerows(rows)


def merge_spans(spans):
    merged = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1] + 0.000001:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def recorded_coverage(probe, index, annotations):
    """Measure actual decoded output on the source timeline (first frame of each file aligned by the caller)."""
    media = []
    with index.open(encoding="utf-8-sig", newline="") as stream:
        rows = csv.DictReader(stream)
        if not {"file", "start_s"} <= set(rows.fieldnames or []):
            raise ValueError("Expected file,start_s in the recording index CSV.")
        for row in rows:
            aligned = float(row["start_s"])
            if not math.isfinite(aligned):
                raise ValueError(f"Invalid recording alignment on line {rows.line_num}.")
            clip = local_file(index.parent / row["file"])
            info = json.loads(subprocess.check_output([probe, "-v", "error", "-protocol_whitelist", "file,pipe",
                "-threads", "1", "-select_streams", "v:0", "-show_frames", "-show_entries",
                "frame=best_effort_timestamp_time,duration_time,pkt_duration_time", "-of", "json", str(clip)]))
            spans = []
            for frame in info.get("frames", []):
                pts = float(frame["best_effort_timestamp_time"])
                duration = float(frame.get("duration_time", frame.get("pkt_duration_time", 0)))
                if not math.isfinite(pts) or not math.isfinite(duration) or duration <= 0:
                    raise ValueError(f"Missing presentation timestamp or duration in {clip.name}.")
                spans.append((pts, pts + duration))
            if not spans:
                raise ValueError(f"No decoded video frames in {clip.name}.")
            start_pts = min(start for start, _ in spans)
            for start, end in merge_spans(spans):
                media.append({"file": clip.name, "start_s": aligned + start - start_pts, "end_s": aligned + end - start_pts})
    available = merge_spans((row["start_s"], row["end_s"]) for row in media)
    events = []
    for interval in annotations:
        if interval.label == "ignore":
            continue
        covered = sum(max(0, min(interval.end, end) - max(interval.start, start)) for start, end in available)
        events.append({"label": interval.label, "start_s": interval.start, "end_s": interval.end,
                       "covered_s": covered, "coverage": covered / (interval.end - interval.start)})
    totals = {}
    for label in ("motion", "quiet"):
        group = [event for event in events if event["label"] == label]
        duration = sum(event["end_s"] - event["start_s"] for event in group)
        covered = sum(event["covered_s"] for event in group)
        totals[label] = {"annotated_s": duration, "covered_s": covered, "coverage": covered / duration if duration else None}
    return media, events, totals


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def evaluate(args):
    video = local_file(args.video)
    annotation = local_file(args.annotations)
    library = local_file(args.vibe_library)
    detector = local_file(args.detector) if args.detector else None
    ffmpeg, probe = (shutil.which(s) for s in (args.ffmpeg, args.ffprobe))
    if not ffmpeg or not probe:
        raise ValueError("Install FFmpeg / FFprobe or specify their paths.")
    args.min_core = LEVELS[args.level][1] if args.min_core is None else args.min_core
    if not (1 <= args.min_core <= PIXELS and 1 <= args.threshold <= 255 and
            1 <= args.update_factor <= 65535 and 0 <= args.seed <= 0xffffffff):
        raise ValueError("min-core: 1..19200, threshold: 1..255, update-factor: 1..65535, seed: uint32.")
    out = args.out.resolve()
    if out.exists():
        raise ValueError(f"Choose a new report directory: {out}")
    duration, timestamps = inspect_video(probe, video)
    intervals = load_intervals(annotation, args.video_id or video.stem, duration)
    results = {"vibe": []}
    sample_digest = hashlib.sha256()
    with ExitStack() as stack:
        vibe = Vibe(library, args)
        stack.callback(vibe.close)
        hub = None
        if detector:
            hub = Hub(detector, args.level)
            stack.callback(hub.close)
            results["hub"] = []
        last = -math.inf
        source = frames(ffmpeg, video, timestamps)
        stack.callback(source.close)
        for t, gray in source:
            if t - last + 1e-8 < LEVELS[args.level][0]:
                continue
            sample_digest.update(struct.pack(">d", t))
            sample_digest.update(gray)
            results["vibe"].append({"time_s": t, **vibe.sample(gray)})
            if hub:
                results["hub"].append({"time_s": t, **hub.sample(t, gray)})
            last = t
    metrics = {}
    events = []
    samples = []
    for name, rows in results.items():
        scored, metrics[name] = score(name, rows, intervals)
        events.extend(scored)
        samples.extend({"detector": name, **row} for row in rows)
    summary = {"video": video.name, "video_id": args.video_id or video.stem, "duration_s": duration,
               "keyframes": len(timestamps), "sample_count": len(results["vibe"]), "level": args.level,
               "input_samples_sha256": sample_digest.hexdigest(),
               "ffmpeg_version": subprocess.check_output([ffmpeg, "-version"]).decode("utf-8", "replace").splitlines()[0],
               "vibe_config": {"min_core": args.min_core, "threshold": args.threshold,
                               "update_factor": args.update_factor, "seed": args.seed},
               "library_sha256": digest(library), "detector_sha256": digest(detector) if detector else None,
               "annotation_sha256": digest(annotation), "metrics": metrics}
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as scratch:
        folder = Path(scratch) / "report"
        folder.mkdir()
        write_table(folder/"samples.csv", ["detector", "time_s", "compared", "changed", "detector_ns",
                    "raw_foreground_pixels", "largest_core", "light_step"], samples)
        write_table(folder/"events.csv", ["detector", "start_s", "end_s", "detected", "first_trigger_s", "latency_s"], events)
        if args.recordings:
            media, coverage, totals = recorded_coverage(probe, local_file(args.recordings), intervals)
            write_table(folder/"recorded-spans.csv", ["file", "start_s", "end_s"], media)
            write_table(folder/"recorded-coverage.csv", ["label", "start_s", "end_s", "covered_s", "coverage"], coverage)
            summary["recorded_coverage"] = totals
        (folder/"summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
        folder.rename(out)
    print(json.dumps(metrics, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--video", required=True)
    parser.add_argument("--annotations", required=True)
    parser.add_argument("--recordings", help="Optional CSV of actual recording files and aligned first-frame times (file,start_s)")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--video-id", help="CSV identifier (default: filename stem)")
    parser.add_argument("--detector", help="Optional local Hub JSONL detector executable")
    parser.add_argument("--vibe-library", type=Path, default=DEFAULT_LIBRARY)
    parser.add_argument("--level", choices=LEVELS, default="high")
    parser.add_argument("--threshold", type=int, default=10, help="ViBe pixel matching distance")
    parser.add_argument("--update-factor", type=int, default=8, help="ViBe update subsampling factor")
    parser.add_argument("--min-core", type=int, help="Min. connected eroded area; defaults low/medium/high 180/42/3")
    parser.add_argument("--seed", type=int, default=741)
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--ffprobe", default="ffprobe")
    args = parser.parse_args()
    try:
        evaluate(args)
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Evaluation failed: {exc}\n")


if __name__ == "__main__":
    main()
