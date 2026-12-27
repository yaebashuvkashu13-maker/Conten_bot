"""Conservative player K/D/A verification for banner candidates only."""

import re
import subprocess
from dataclasses import dataclass
from itertools import groupby

import cv2
import numpy as np

# Normalized 16:9 regions. Deliberately exclude the central team score.
REGIONS = {"live": (0.72, 0.0, 0.975, 0.072), "replay": (0.37, 0.84, 0.80, 0.995)}


@dataclass(frozen=True)
class Evidence:
    state: str
    reason: str
    layout: str = ""
    times: tuple = ()
    confidence: float = 0


ANCHORS = [
    [
        np.unpackbits(np.frombuffer(bytes.fromhex(code), np.uint8)).reshape(18, 16)
        for code in group
    ]
    for group in [
        [
            "0000000000001000180c1e3c1e380f780ff807f003e007e00ff00f701e380c3800000000",
            "0000000003c00ff00ff81ff81ff81ffc0ffc03ec01c40ffc0ffc0ff807e003e003c00000",
            "000000000600078007e00ff80efc1e7c1e7c1e381ff81ff80ff80ff807f807f807f00000",
        ],
        [
            "000000001000380c3e3c1e7c1f780ff80ff807f003c007f00ff80f781e380e1800000000",
            "000001e007f00ff80ffc1ffc1ffc1ffc0be401e001e41ffc0ffc07f803f003e000000000",
            "00000600078007c00de01ff81ef81c783c783ef83ff01ff00ff00ff00ff00ff000000000",
        ],
        [
            "0000000018061e1e1f3c0f3c0ffc0ff803f003e003f007f80ffc0f3c0e1c000000000000",
            "01c007f00ff81ff81ffc1ffc1ffc03e001c001c01ffc1ffc07f003e003e001c000000000",
            "0000038000c004f00e380e3c1e3c1c3c1e081ff80ff80ff807f807f807f803f000000000",
        ],
    ]
]


def icon_line(gray):
    """Locate sword/skull/assist anchors before reading numbers in the gaps."""
    best = None
    for anchors in ANCHORS:
        found = []
        for anchor in anchors:
            corr = cv2.matchTemplate(gray, anchor, cv2.TM_CCOEFF_NORMED)
            _, peak, _, (x, y) = cv2.minMaxLoc(corr)
            if peak < 0.57:
                break
            found.append((x + anchor.shape[1] // 2, y + anchor.shape[0] // 2, peak))
        if len(found) != 3:
            continue
        (a, y, _), (b, z, _), (c, w, _) = found
        if (
            max(y, z, w) - min(y, z, w) > 3
            or not 38 <= b - a <= 64
            or not 38 <= c - b <= 64
        ):
            continue
        strength = sum(r[-1] for r in found)
        if best and best[0] >= strength:
            continue
        top = int(np.median([y, z, w])) - 12
        if top < 0 or top + 23 > gray.shape[0] or c + 36 > gray.shape[1]:
            continue
        digits = []
        for left, right in ((a, b), (b, c), (c, c + 46)):
            patch = gray[top : top + 23, left + 10 : right - 10]
            patch = cv2.resize(patch, None, fx=3, fy=2, interpolation=cv2.INTER_CUBIC)
            digits.append(
                cv2.threshold(patch, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)[1]
            )
        sep = np.full((46, 24), 255, np.uint8)
        cv2.line(sep, (5, 39), (19, 5), 0, 3)
        best = strength, np.hstack([digits[0], sep, digits[1], sep, digits[2]])
    return best[1] if best else None


def read_sheet(crops):
    """One bounded OCR process per sheet. Require a complete, aligned triple."""
    lines = []
    for crop in crops:
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        mask = cv2.threshold(gray, 162, 255, cv2.THRESH_BINARY_INV)[1]
        big = cv2.resize(mask, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
        line = icon_line(gray)
        if line is not None:
            big.fill(255)
            big[10 : 10 + line.shape[0], : line.shape[1]] = line
        lines.append(
            cv2.copyMakeBorder(big, 16, 16, 10, 10, cv2.BORDER_CONSTANT, value=255)
        )
    height = len(lines[0])
    out = subprocess.check_output(
        ["tesseract", "stdin", "stdout", "-l", "eng", "--psm", "11", "tsv"],
        input=cv2.imencode(".png", np.vstack(lines))[1].tobytes(),
        stderr=subprocess.DEVNULL,
        timeout=18,
    )
    boxes = [[] for _ in crops]
    for line in out.decode(errors="replace").splitlines()[1:]:
        c = line.split("\t", 11)
        if len(c) != 12 or c[0] != "5":
            continue
        x, y, w, h = map(int, c[6:10])
        i = (y + h // 2) // height
        if i >= len(crops) or not re.search(r"\d", c[11]):
            continue
        boxes[i].append((x, y, h, float(c[10]), c[11]))
    for row in boxes:
        row.sort()
        if (
            not row
            or min(r[3] for r in row) < 60
            or np.ptp([r[1] + r[2] / 2 for r in row]) > 12
        ):
            yield None
            continue
        text = " ".join(r[4] for r in row)
        match = re.fullmatch(
            r"(\d{1,2})(?:\s*/\s*| +)(\d{1,2})(?:\s*/\s*| +)(\d{1,2})", text
        )
        if match and text.count("/") == 2:
            yield tuple(map(int, match.groups()))
        else:
            yield None


def verify(samples, event, tier):
    """Samples: (timestamp, {layout: triple or None}, discontinuity)."""

    def review(reason):
        return Evidence("review", reason)

    if not samples or any(s[2] for s in samples):
        return review("монтаж или разрыв")
    layouts = {k for _, reads, _ in samples for k, v in reads.items() if v is not None}
    if len(layouts) != 1:
        return review("неоднозначный интерфейс")
    mode = layouts.pop()
    seen = [(t, d[mode]) for t, d, _ in samples if d.get(mode) is not None]
    coverage = len(seen) / len(samples)
    if coverage < 0.75 or any(b[0] - a[0] > 1.05 for a, b in zip(seen, seen[1:])):
        return review("пропуски OCR")
    runs = [list(g) for _, g in groupby(seen, key=lambda x: x[1])]
    if (
        any(len(g) < 2 for g in runs)
        or seen[0][0] > event - 2
        or seen[-1][0] < event + 1
    ):
        return review("нестабильный счётчик")
    changes = []
    for a, b in zip(runs, runs[1:]):
        k, d, h = a[-1][1]
        n, e, j = b[0][1]
        if e != d or j - h not in (0, 1) or n - k not in (0, 1):
            return review("скачок KDA или смена игрока")
        if n > k:
            changes.append(b[0][0])
    if not changes or changes[-1] < event - 2 or changes[-1] > event + 1:
        return Evidence("reject", "нет прироста убийств у баннера", mode)
    times = changes[-tier:]
    if len(times) < tier or any(b - a > 9 for a, b in zip(times, times[1:])):
        return review("не подтверждена полная серия")
    return Evidence("ready", "рост личного KDA", mode, tuple(times), coverage)


def inspect(path, event, tier, pulse):
    start = max(0, event - (45 if tier >= 4 else 9 * (tier - 1) + 7))
    # Decode once at 2 Hz. Keep only the two KDA crops and small motion samples.
    width, height = 1280, 720
    command = [
        "ffmpeg",
        "-v",
        "error",
        "-nostdin",
        "-threads",
        "2",
        "-ss",
        str(start),
        "-i",
        str(path),
        "-t",
        str(event + 3 - start),
        "-vf",
        "fps=2,scale=1280:720",
        "-an",
        "-pix_fmt",
        "bgr24",
        "-f",
        "rawvideo",
        "-",
    ]
    crops = {name: [] for name in REGIONS}
    motion = []
    tiny = []
    with subprocess.Popen(command, stdout=subprocess.PIPE) as proc:
        while True:
            data = proc.stdout.read(width * height * 3)
            if not data:
                break
            frame = np.frombuffer(data, np.uint8).reshape(height, width, 3)
            for name, (x, y, r, b) in REGIONS.items():
                crops[name].append(
                    frame[
                        int(y * height) : int(b * height),
                        int(x * width) : int(r * width),
                    ].copy()
                )
            thumb = cv2.resize(
                cv2.cvtColor(frame[100:620, 180:1100], cv2.COLOR_BGR2GRAY),
                (48, 27),
                interpolation=cv2.INTER_AREA,
            )
            motion.append(float(cv2.absdiff(thumb, tiny[-1]).mean()) if tiny else 0)
            tiny.append(thumb)
        if proc.wait(timeout=10):
            raise ValueError("counter decode failed")
    reads = [{} for _ in motion]
    for name, images in crops.items():
        for i in range(0, len(images), 10):
            pulse()
            for j, value in enumerate(read_sheet(images[i : i + 10])):
                reads[i + j][name] = value
    times = [start + 0.25 + i / 2 for i in range(len(reads))]
    samples = [(t, r, m > 50) for t, r, m in zip(times, reads, motion)]
    # Walk back from the banner. Ignore unrelated fights before the lead-in.
    result = verify(samples, event, tier)
    for name in REGIONS:
        later = None
        changes = []
        for t, row, cut in reversed(samples):
            value = row.get(name)
            if value is None:
                continue
            if later and later[1] == value[0] + 1:
                changes.append(later[0])
                if len(changes) == tier:
                    window = [s for s in samples if s[0] >= changes[-1] - 4.5]
                    if window and window[0][0] <= changes[-1] - 4:
                        result = verify(window, event, tier)
                    break
            later = t, value[0]
    return result, times, motion, tiny, reads
