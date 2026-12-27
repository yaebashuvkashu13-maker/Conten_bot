"""Normalize scenes and join complete triples from one recording."""

import json
import subprocess
from pathlib import Path

import numpy as np
from metro_visual import MAX_SCENE, visual_candidates


def probe(path):
    return json.loads(
        subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration:stream=codec_type,width,height,duration,avg_frame_rate",
                "-of",
                "json",
                str(path),
            ],
            timeout=30,
        )
    )


def series_overlay(uid, hero, times, start, duration, width, height):
    """Stable 50/50 comparison; never cover the horizontal playfield."""
    import re
    font = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
    if (not uid or int(uid[0], 16) % 2 or width < height or
            not re.fullmatch(r"[A-Za-z0-9 .-]{1,20}", hero) or
            not Path(font).is_file() or not 3 <= len(times) <= 5):
        return ""
    points = [t-start for t in times]
    if not (2 <= points[0] and points[-1] < duration) or any(
        not 0 < b-a <= 9 for a,b in zip(points,points[1:])
    ):
        return ""
    def label(text, y, size, color, a, b):
        return (f",drawtext=fontfile={font}:text='{text}':expansion=none:"
                f"fontcolor={color}:fontsize={size}:x=(w-tw)/2:y={y}:"
                f"enable='gte(t,{a:.3f})*lt(t,{b:.3f})'")
    end = min(points[0], 3.2)
    result = label(hero.upper(), 215, 54, "0x67E8F9", 0, end)
    result += label("Сколько успеет забрать?", 290, 62, "white", 0, end)
    for n, (a,b) in enumerate(zip(points, points[1:]+[duration]), 1):
        result += label(f"СЕРИЯ  ×{n}", 1450, 68, "0x67E8F9", a, b)
    return result


def render(path, target, start, duration, *, lead_in=0, long_series=False, overlay=""):
    fps = "30"
    if lead_in:
        from fractions import Fraction
        video = next(v for v in probe(path)["streams"] if v["codec_type"] == "video")
        try:
            rate = Fraction(video["avg_frame_rate"])
            if rate > 0:
                fps = str(min(60, rate.limit_denominator(1001)))
        except (ValueError, KeyError, ZeroDivisionError):
            pass
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-ss",
            str(start),
            "-i",
            str(path),
            "-t",
            str(duration),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-vf",
            f"fps={fps},scale=1080:1920:force_original_aspect_ratio=decrease:force_divisible_by=2,pad=1080:1920:(ow-iw)/2:(oh-ih)/2,setsar=1{overlay}",
            "-c:v",
            "libx264",
            "-threads",
            "3",
            "-pix_fmt",
            "yuv420p",
            "-preset",
            "veryfast",
            "-crf",
            "16" if lead_in else "20",
            "-maxrate",
            "18M" if lead_in else "4700k",
            "-bufsize",
            "24M" if lead_in else "6M",
            "-c:a",
            "aac",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-b:a",
            "128k",
            "-shortest",
            str(target),
        ],
        check=True,
        timeout=300,
    )
    streams = probe(target)["streams"]
    return len(streams) == 2 and all(
        12 <= float(s.get("duration", 0)) <= (55 if long_series else MAX_SCENE + lead_in) + 0.2 for s in streams
    )


def collect(path, folder, settings, count=3, accept=None):
    raw = subprocess.check_output(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "11025",
            "-f",
            "s16le",
            "-",
        ],
        timeout=300,
    )
    candidates = visual_candidates(path, np.frombuffer(raw, dtype="<i2"), settings)
    selected = []
    for score, start, end, x in sorted(candidates, reverse=True):
        if accept is not None and not accept(x):
            continue
        if end - start < 12 or any(
            start < b + 1 and end > a - 1 for a, b, *_ in selected
        ):
            continue
        target = folder / f"scene{len(selected)}.mp4"
        if render(path, target, start, end - start):
            selected.append((start, end, x, target))
        if len(selected) == count:
            break
    return selected


def join(paths, target, flexible=False, *, long_series=False):
    if not (1 if flexible else 3) <= len(paths) <= 3:
        raise ValueError("Need three scenes")
    # Only use internal numeric names in the concat manifest.
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        for i, path in enumerate(paths):
            (folder / f"{i}.mp4").symlink_to(path.resolve())
        manifest = folder / "list.txt"
        manifest.write_text("".join(f"file {i}.mp4\n" for i in range(len(paths))))
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-y",
                "-f",
                "concat",
                "-i",
                str(manifest),
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(target),
            ],
            check=True,
            timeout=120,
        )
    duration = float(probe(target)["format"]["duration"])
    if flexible and target.stat().st_size > 49_000_000 and 0 < duration <= 85:
        # Keep the same full-resolution file for Telegram documents and publishers.
        fitted = target.with_suffix(".fit.mp4")
        rate = int(46_000_000 * 8 / duration / 1000) - 160
        try:
            subprocess.run(["ffmpeg","-nostdin","-v","error","-y","-i",str(target),
                "-c:v","libx264","-threads","3","-preset","veryfast","-crf","17",
                "-maxrate",f"{rate}k","-bufsize",f"{rate}k","-c:a","copy",
                "-movflags","+faststart",str(fitted)],check=True,timeout=420)
            fitted.replace(target)
        finally:
            fitted.unlink(missing_ok=True)
    if (
        not (12 * len(paths) - 0.1 if flexible else 35)
        <= duration
        <= (55 if long_series and len(paths)==1 else len(paths)*(MAX_SCENE+(4 if flexible else 0))) + 0.5
        or target.stat().st_size > 49_000_000
    ):
        raise ValueError("Invalid montage")
    return duration


def window(
    path,
    folder,
    settings,
    accept,
    offset,
    span,
    start,
    stop,
    last,
    pulse,
    observe=None,
    training=False,
):
    """Bound memory and decode only this part of the recording."""
    from metro_visual import scan

    raw = subprocess.check_output(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-ss",
            str(offset),
            "-t",
            str(span),
            "-i",
            str(path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "11025",
            "-f",
            "s16le",
            "-",
        ],
        timeout=180,
    )
    if not raw:
        raise ValueError("Missing audio")
    candidates = scan(
        path,
        np.frombuffer(raw, dtype="<i2"),
        settings,
        None,
        offset=offset,
        exhaustive=True,
        observe=observe,
    )
    selected = []
    if training:
        for _ in candidates:
            pass
        return []
    # Maximize the count first, then use learned scores to break ties.
    plans = [(0, 0.0, [])]
    for score, a, b, x in sorted(candidates, key=lambda row: row[2]):
        a, b = offset + a, offset + b
        if not start <= a < stop or a < last + 1 or b - a < 12 or not accept(x):
            continue
        count, quality, items = max(
            (plan for plan in plans if not plan[2] or plan[2][-1][1] + 1 <= a),
            key=lambda plan: plan[:2],
        )
        plans.append((count + 1, quality + score, items + [(a, b, x)]))
    for a, b, x in max(plans, key=lambda plan: plan[:2])[2]:
        pulse()
        target = folder / f"scene{len(selected)}.mp4"
        if render(path, target, a, b - a):
            selected.append((a, b, x, target))
    return selected

def make_preview(source, target):
    subprocess.run(["ffmpeg","-nostdin","-v","error","-y","-i",str(source),
        "-vf","fps=30,scale=540:960","-c:v","libx264","-threads","2",
        "-preset","veryfast","-crf","24","-maxrate","1600k","-bufsize","2M",
        "-c:a","copy","-movflags","+faststart",str(target)],check=True,timeout=240)
