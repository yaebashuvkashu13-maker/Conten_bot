"""Conservative Metro HUD candidates. Input BGR, center 300x360 at width 960.

For offline validation only. A reward and elimination banner alone cannot
identify a human victim or prove that the preceding action was interesting.
"""

import cv2
import numpy as np


def banner(frame):
    """Return center row of a cyan personal feed with reward and red count."""
    b, g, r = cv2.split(frame.astype(np.int16))
    cyan = (np.minimum(g, b) - r > 35) & (g > 115)
    red = (r - g > 40) & (r - b > 55) & (r > 130)
    gold = (r > 150) & (g > 95) & (r - b > 60) & (g - b > 25)
    white = np.minimum(np.minimum(b, g), r) > 160
    stats = cv2.connectedComponentsWithStats(cyan.astype(np.uint8))[2]
    for x, y, w, h, area in stats[1:]:
        # Upright gravestone. Crawling knock icons are wide and sparse.
        if not (
            145 <= x <= 208
            and 6 <= h <= 23
            and 0.62 * h <= w <= 1.35 * h
            and area >= 0.54 * w * h
        ):
            continue
        mid = int(y + h // 2)
        if mid < 2 * h or mid + 2 * h >= len(frame):
            continue
        line = cyan[y : y + h]
        if min(line[:, 35:130].sum(), line[:, x + w + 2 : 280].sum()) < 2 * h:
            continue
        above = slice(mid - 2 * h, mid - h // 2)
        if gold[above, 50:125].sum() < h or white[above, 110:192].sum() < h:
            continue
        if red[mid + h // 2 : mid + 2 * h, 95:205].sum() >= 3 * h:
            return mid
    return None


def events(frames, fps=3):
    """Require consecutive matches and suppress repeats of a lingering banner."""
    previous = None
    last = -10 * fps
    for i, frame in enumerate(frames):
        row = banner(frame)
        if row is not None and previous is not None and abs(row - previous) <= 5:
            if i - last > 2 * fps:
                yield (i - 1) / fps
            last = i
        previous = row


def scan_video(path):
    """Stream fixed-size patches for standard landscape or centered letterbox."""
    import subprocess
    from contextlib import closing

    size = 300 * 360 * 3
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-i",
        str(path),
        "-an",
        "-vf",
        "fps=3,scale=960:-2,crop=300:360:330:(ih-360)/2+80",
        "-pix_fmt",
        "bgr24",
        "-f",
        "rawvideo",
        "-",
    ]
    with subprocess.Popen(cmd, stdout=subprocess.PIPE) as proc:
        with closing(proc.stdout) as stream:
            frames = (
                np.frombuffer(raw, np.uint8).reshape(360, 300, 3)
                for raw in iter(lambda: stream.read(size), b"")
            )
            yield from events(frames)
        if proc.wait():
            raise RuntimeError("HUD scan failed")


if __name__ == "__main__":
    import sys

    for source in sys.argv[1:]:
        for seconds in scan_video(source):
            if seconds < 8:  # no full lead-in to review the fight
                continue
            print(source, round(seconds, 2), flush=True)
