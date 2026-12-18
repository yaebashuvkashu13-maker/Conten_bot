"""Rank short Metro Royale scenes. A HUD signal is only a proxy for a kill."""

import subprocess

import numpy as np
from pubg_kill_notification import score_kill_notification_segment


def visual_candidates(path, pcm, settings):
    weights, pre, post = settings
    duration = len(pcm) / 11025
    raw = subprocess.check_output(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-threads",
            "2",
            "-i",
            str(path),
            "-vf",
            "fps=3,scale=96:54",
            "-pix_fmt",
            "gray",
            "-f",
            "rawvideo",
            "-",
        ],
        timeout=1200,
    )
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
    for _, start, motion, rms in sorted(ranked, reverse=True)[:12]:
        score, meta = score_kill_notification_segment(
            path, start, min(8, duration - start), full_frame=True
        )
        if not meta.get("notification_frames"):
            raise RuntimeError("Cannot decode notification frames")
        if not meta.get("notification_hit"):
            continue
        x = np.minimum([score, motion / 45, rms / 0.12, len(ranked) / 12], 1.0) - 0.5
        length = np.clip(11 + pre + post, 12.1, 16.4)
        left = max(0.0, min(start - 2 - pre, duration - length))
        yield (
            float(score + motion / 200 + weights @ x),
            float(left),
            float(min(duration, left + length)),
            x.tolist(),
        )
