"""Conservative Metro HUD candidates. Input BGR, center 300x360 at width 960.

A reward and elimination banner alone cannot
identify a human victim or prove that the preceding action was interesting.
"""

import cv2
import numpy as np


def banner(frame):
    """Match three aligned rows: honor reward, personal feed and red counter."""
    # At width 960 the banner is normally 60-140px below the viewport center.
    patch = frame[118:310, 20:280]
    cyan = cv2.inRange(
        cv2.cvtColor(patch, cv2.COLOR_BGR2HSV), (77, 48, 105), (103, 255, 255)
    )
    if cv2.countNonZero(cyan) < 70:
        return None
    b, g, r = cv2.split(patch.astype(np.int16))
    red = (r - g > 36) & (r - b > 48) & (r > 120)
    gold = (r > 140) & (g > 90) & (r - b > 55) & (g - b > 20)
    white = np.minimum(np.minimum(b, g), r) > 145

    def totals(mask, left, right, width=9):
        return np.convolve(
            np.count_nonzero(mask[:, left:right], axis=1), np.ones(width), "same"
        )

    # Require both names and the weapon in the same row.
    feed = np.minimum.reduce(
        [totals(cyan, 32, 93), totals(cyan, 98, 133), totals(cyan, 165, 228)]
    )
    reward = np.minimum(totals(gold, 48, 100), totals(white, 101, 161))
    count = totals(red, 90, 170)
    for gap in (12, 16, 20, 24, 28):
        scores = np.minimum.reduce(
            [feed[gap:-gap] / 14, reward[: -2 * gap] / 15, count[2 * gap :] / 32]
        )
        if scores.max() >= 1:
            return int(scores.argmax()) + gap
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


def scan_video(path, offset=0, duration=None):
    """Stream fixed-size patches for standard landscape or centered letterbox."""
    import subprocess
    from contextlib import closing

    size = 300 * 360 * 3
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-threads",
        "3",
        "-filter_threads",
        "1",
        "-ss",
        str(offset),
        *([] if duration is None else ["-t", str(duration)]),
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
