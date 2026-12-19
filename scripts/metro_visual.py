"""Rank short Metro Royale scenes. A HUD signal is only a proxy for a kill."""

import subprocess
import tempfile
from pathlib import Path

import cv2
import numpy as np
from pubg_kill_notification import load_config, score_kill_notification_segment


def combat_audio(samples, onset):
    """Require transient audio near the event. This alone cannot establish a kill."""
    audio = samples[: len(samples) // 220 * 220].astype(float) / 32768
    if len(audio) < 440:
        return False
    rms = np.sqrt(np.mean(audio.reshape(-1, 220) ** 2, axis=1))
    attacks = np.flatnonzero((rms[1:] > 2 * rms[:-1]) & (rms[1:] > 0.035)) + 1
    if len(attacks) < 3:
        return False
    seconds = attacks * 220 / 11025
    return bool(np.any((seconds >= onset - 3) & (seconds <= onset + 0.7)))


def visual_candidates(path, pcm, settings):
    duration = len(pcm) / 11025
    config = load_config()
    cache = (
        duration <= 180
        and float(config.get("sample_fps", 1.5)) == 1.5
        and int(config.get("max_frames", 18)) >= 12
    )
    with tempfile.TemporaryDirectory() as tmp:
        yield from scan(path, pcm, settings, Path(tmp) if cache else None)


def scan(path, pcm, settings, cache, offset=0, exhaustive=False, observe=None):
    weights, pre, post = settings
    duration = len(pcm) / 11025
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-threads", "3", "-filter_threads", "1"]
    if cache is None:
        cmd.extend(["-skip_frame", "noref"])
    cmd.extend(
        [
            "-ss",
            str(offset),
            "-t",
            str(duration),
            "-i",
            str(path),
            "-map",
            "0:v:0",
            "-vf",
            "fps=3,scale=96:54",
            "-pix_fmt",
            "gray",
            "-f",
            "rawvideo",
            "-",
        ]
    )
    if cache is not None:
        cmd.extend(
            [
                "-map",
                "0:v:0",
                "-vf",
                "fps=1.5",
                "-q:v",
                "5",
                "-threads",
                "1",
                "-frames:v",
                "270",
                "-start_number",
                "0",
                str(cache / "%04d.jpg"),
            ]
        )
    try:
        raw = subprocess.check_output(cmd, timeout=1200)
    except subprocess.CalledProcessError:
        # Keep standard decoding available on codecs without skip-frame support.
        if cache is not None:
            raise
        n = cmd.index("-skip_frame")
        raw = subprocess.check_output(cmd[:n] + cmd[n + 2 :], timeout=1200)
    if not raw:
        raise RuntimeError("No motion frames")
    frames = np.frombuffer(raw, np.uint8).reshape(-1, 54, 96)
    ranked = []
    for start in range(0, int(duration), 8):
        window = frames[start * 3 : start * 3 + 24, 18:36, 20:76]
        if len(window) < 8:
            continue
        motion = float(np.abs(np.diff(window.astype(float), axis=0)).mean())
        if motion < 18:
            continue
        sound = pcm[start * 11025 : (start + 8) * 11025].astype(float) / 32768
        rms = float(np.sqrt(np.mean(sound**2)))
        ranked.append((motion + min(rms * 100, 10), start, motion, rms))
    for _, start, motion, rms in sorted(ranked, reverse=True)[
        : None if exhaustive else 12
    ]:
        samples = None
        if cache is not None:
            images = []
            first = start * 3 // 2
            for index in range(first, first + 12):
                file = cache / f"{index:04d}.jpg"
                if not file.exists():
                    break
                frame = cv2.imread(str(file))
                if frame is None:
                    break
                images.append(frame)
            if len(images) == 12:
                samples = images
        score, meta = score_kill_notification_segment(
            path,
            offset + start,
            min(8, duration - start),
            full_frame=True,
            sample_frames=samples,
        )
        if not meta.get("notification_frames"):
            raise RuntimeError("Cannot decode notification frames")
        if not meta.get("notification_hit") or meta.get("notification_class") in (
            "knock",
            "teammate_kill",
            "hud_fp",
            "map_blue",
        ):
            continue
        index = meta.get("notification_event_index")
        if index is None or not combat_audio(
            pcm[start * 11025 : (start + 8) * 11025],
            index / float(load_config().get("sample_fps", 1.5)),
        ):
            continue
        x = np.minimum([score, motion / 45, rms / 0.12, len(ranked) / 12], 1.0) - 0.5
        if observe and duration - start >= 8:
            observe(offset + start, x.tolist())
        length = np.clip(11 + pre + post, 12.1, 16.4)
        left = max(0.0, min(start - 2 - pre, duration - length))
        yield (
            float(score + motion / 200 + weights @ x),
            float(left),
            float(min(duration, left + length)),
            x.tolist(),
        )
