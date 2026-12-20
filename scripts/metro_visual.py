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


MAX_SCENE = 24


def fight_bounds(pcm, t, left, right):
    """Expand only along connected bursts near the confirmed event."""
    rate = 11025
    duration = len(pcm) / rate
    start = max(0, int((t - MAX_SCENE) * rate))
    samples = pcm[start : int((t + MAX_SCENE) * rate)].astype(float) / 32768
    if len(samples) < 440:
        return left, right
    rms = np.sqrt(
        np.mean(samples[: len(samples) // 220 * 220].reshape(-1, 220) ** 2, axis=1)
    )
    hits = (
        np.flatnonzero(
            (rms[1:] > 1.8 * rms[:-1]) & (rms[1:] > max(0.015, 1.6 * np.median(rms)))
        )
        + 1
    )
    times = (start + hits * 220) / rate
    # Ignore isolated impacts and stop at a break in the firefight.
    bursts = [v for v in times if np.count_nonzero(abs(times - v) <= 0.8) >= 3]
    before, after = t, t
    for v in reversed(bursts):
        if v <= before and before - v <= 2:
            before = v
    for v in bursts:
        if v >= after and v - after <= 2:
            after = v
    if after > t:
        right = min(duration, left + MAX_SCENE, max(right, after + 1.5))
    if before < t:
        left = max(0.0, right - MAX_SCENE, min(left, before - 1.0))
    return float(left), float(right)


def hud_candidates(path, pcm, settings, offset, observe):
    """Use notification time, independent of the old eight-second motion bins."""
    from metro_hud import scan_video

    weights, pre, post = settings
    duration = len(pcm) / 11025
    length = float(np.clip(9.2 + pre + post, 12.1, 16.4))
    if duration < length:
        return
    for t in scan_video(path, offset, duration):
        if t < 3 or t + 1 > duration:
            continue
        sound = pcm[max(0, int((t - 6) * 11025)) : int(t * 11025)].astype(float) / 32768
        rms = np.sqrt(
            np.mean(sound[: len(sound) // 220 * 220].reshape(-1, 220) ** 2, axis=1)
        )
        peaks = np.flatnonzero(
            (rms[1:] > 1.6 * rms[:-1]) & (rms[1:] > max(0.008, np.median(rms) * 1.25))
        )
        # Require action before the notification, not just its reward chime.
        if len(peaks) < 2 or peaks[-1] < len(rms) - 201:
            continue
        left = float(np.clip(t - (length - post), 0, duration - length))
        x = (
            np.array(
                [
                    0.95,
                    min(len(peaks) / 12, 1),
                    min(float(rms.mean()) / 0.12, 1),
                    min(duration / 240, 1),
                ]
            )
            - 0.5
        )
        if observe:
            observe(offset + left, x.tolist())
        score = float(1 + weights @ x)
        a, b = fight_bounds(pcm, t, left, left + length)
        if b - a > length + 0.25:
            # Prefer the full fight, retain the compact alternative for close events.
            yield score + 0.1, a, b, x.tolist()
        yield score, left, left + length, x.tolist()


def scan(path, pcm, settings, cache, offset=0, exhaustive=False, observe=None):
    if exhaustive:
        yield from hud_candidates(path, pcm, settings, offset, observe)
        return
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
