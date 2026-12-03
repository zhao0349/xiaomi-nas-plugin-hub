"""Create two local H.264 clips with identical lighting, clock and noise."""
import argparse
import csv
from pathlib import Path
import subprocess


WIDTH, HEIGHT, FPS, SECONDS = 1280, 720, 10, 20
PALETTE = [(150, 68, 42), (49, 85, 171), (65, 106, 70), (132, 110, 68)]
SEGMENTS = ("abcdef", "bc", "abdeg", "abcdg", "bcfg", "acdfg", "acdefg", "abc", "abcdefg", "abcdfg")
STROKES = dict(a=(3, 0, 9, 3), b=(12, 3, 3, 9), c=(12, 15, 3, 9), d=(3, 24, 9, 3),
               e=(0, 15, 3, 9), f=(0, 3, 3, 9), g=(3, 12, 9, 3))
EVENTS = [(4.0, 7.0, "24x32, 4 px/s, beside clock"),
          (10.0, 10.9, "160x240, appears with exposure step"),
          (16.0, 16.9, "160x240, appears with red/blue gain change")]


def background(offset=0, red_gain=1.0, blue_gain=1.0):
    rows = []
    for y in range(HEIGHT):
        parts = []
        for x in range(0, WIDTH, 8):
            r, g, b = PALETTE[(x//160 + y//180) % len(PALETTE)]
            texture = ((x//8)*7 + (y//6)*11) % 25 - 12
            color = [round(r*red_gain), g, round(b*blue_gain)]
            parts.append(bytes(min(255, max(0, value+offset+texture)) for value in color) * 8)
        rows.append(b"".join(parts))
    return b"".join(rows)


def rectangle(frame, x, y, width, height, rgb):
    row = bytes(rgb) * width
    for yy in range(y, y+height):
        start = 3 * (yy*WIDTH + x)
        frame[start:start+len(row)] = row


def frame_at(index, moving, scenes):
    t = index / FPS
    normal, bright, cool = scenes
    frame = bytearray(bright if 10 <= t < 13 else cool if t >= 16 else normal)
    rectangle(frame, 12, 12, 80, 35, (28, 28, 28))
    for pos, digit in enumerate(f"{(56+int(t))%60:02d}"):
        for segment in SEGMENTS[int(digit)]:
            x, y, w, h = STROKES[segment]
            rectangle(frame, 18+22*pos+x, 16+y, w, h, (234, 234, 234))
    if moving and 4 <= t < 7:
        rectangle(frame, 104+round((t-4)*4), 16, 24, 32, (222, 222, 222))
    elif moving and (10 <= t < 10.9 or 16 <= t < 16.9):
        rectangle(frame, 480+round((t-int(t))*96), 230, 160, 240, (220, 220, 220))
    return frame


def make_clip(path, scenes, moving, ffmpeg):
    cmd = [ffmpeg, "-n", "-nostdin", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
           "-s", f"{WIDTH}x{HEIGHT}", "-r", str(FPS), "-i", "pipe:0", "-an",
           "-vf", "format=yuv420p,noise=alls=8:allf=t+u:all_seed=741", "-filter_threads", "1",
           "-c:v", "libx264", "-threads", "1", "-preset", "veryfast", "-crf", "20",
           "-g", "5", "-keyint_min", "5", "-sc_threshold", "0", "-bf", "0", str(path)]
    with subprocess.Popen(cmd, stdin=subprocess.PIPE) as process:
        for index in range(FPS*SECONDS):
            process.stdin.write(frame_at(index, moving, scenes))
        process.stdin.close()
        if process.wait():
            raise SystemExit(f"FFmpeg failed to create {path}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="new output directory")
    parser.add_argument("--ffmpeg", default="ffmpeg")
    args = parser.parse_args()
    args.out.mkdir(parents=True)
    scenes = (background(), background(offset=40), background(red_gain=0.75, blue_gain=1.25))
    for name in ("quiet", "motion"):
        make_clip(args.out / f"{name}.mp4", scenes, name == "motion", args.ffmpeg)
    with (args.out / "annotations.csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["video_id", "start_s", "end_s", "label", "notes"])
        writer.writerow(["quiet", 0, SECONDS, "quiet", "matched control"])
        cursor = 0
        for start, end, note in EVENTS:
            writer.writerow(["motion", cursor, start, "quiet", ""])
            writer.writerow(["motion", start, end, "motion", note])
            cursor = end
        writer.writerow(["motion", cursor, SECONDS, "quiet", ""])
    print(args.out.resolve())


if __name__ == "__main__":
    main()
