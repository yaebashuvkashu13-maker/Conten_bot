"""Conservative player K/D/A verification for banner candidates only."""

import re
import subprocess
from dataclasses import dataclass
from itertools import groupby
from functools import lru_cache
import math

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


def _glyph(img):
    """Digit shape, independent of aspect ratio and stroke width."""
    x, y, w, h = cv2.boundingRect((img > 100).astype(np.uint8))
    small = cv2.resize(img[y : y + h, x : x + w], (14, 22)).astype(np.float32)
    small -= small.mean()
    return small.flatten() / (np.linalg.norm(small) + 1e-6)


@lru_cache(maxsize=1)
def _templates():
    # Normalized 14x22 masks for small HUD digits 0..9 (Liberation Sans,
    # 20 px, soft edges). Keep inference independent of OS fonts and Pillow.
    masks = (
        "0fc07f83ff1ffeffffffff87fe1ff87fe1ff87fe1ff87fe1ff87fe1ffffdfff7ff8ffc1fe03f00",
        "03003e01fc0ff87fe0ff83fe03f807e01f807e01f807e01f807e01f80ff07fe3fffffffffdffe0",
        "0fc07f83ff1ffe7ffdfff78fc03f00fc07f03f81fc0fe07f03f81fc07fe1ffcfffbffefff9ffe0",
        "0fc07f83ff1ffe7ffdfff78fc07f07f81fe07f81fe03fc07f007de1ffffffff7ff8ffe1ff03f00",
        "004007803f00fe03f81fe0ff83fe1ff8ffe3ff9ffefffbffefffbffffffffff03f807e01f003c0",
        "3ff0ffc7ffbffeffe3ff0fe03ff0fff3ffefff9fff00fc01f007de1f7ffdfff7ff9ffc3fe03f00",
        "07c07f83ff0ffe3ff9ffc7ef3ffcfff3ffefffbffffcffe1ff87ff1ffffdfff7ff8ffc1fe01f00",
        "fffbfffffffffffffcfff03f80fe03f01f807e03f00fc07f01f807e01f007c01f007c01f007800",
        "0fc07f83ff1ffeffffffffcfffbf7ff9ffe7ff9ffeffffffff87fe1ffffffff7ff8ffe1ff03f00",
        "0f807f83ff1ffefffbffef87fe1ff87ff3ffffdfff3ffcfff3ffcf7f3ffdffe7ff8ffc1fe03e00",
    )
    shapes = [
        _glyph(
            np.unpackbits(np.frombuffer(bytes.fromhex(code), np.uint8))[:308].reshape(
                22, 14
            )
            * 255
        )
        for code in masks
    ]
    for face in (cv2.FONT_HERSHEY_SIMPLEX, cv2.FONT_HERSHEY_DUPLEX):
        for thickness in (1, 2):
            for n in range(10):
                im = np.zeros((32, 28), np.uint8)
                cv2.putText(im, str(n), (2, 25), face, 1, 255, thickness, cv2.LINE_AA)
                shapes.append(_glyph(im))
    return np.array(shapes).reshape(-1, 10, 14 * 22)


# The in-game digit one has a long diagonal flag and no horizontal foot.
# Restrict the extra template to narrow components inside anchored KDA fields.
_HUD_ONE = np.stack([
    _glyph(np.unpackbits(np.frombuffer(bytes.fromhex(code),np.uint8))[:308].reshape(22,14)*255)
    for code in (
        "00600fc07f8ffe7ff9ffefffdfff1ffc0fe03f807e01f80fe03f80fe03f80fe03f80fe03f807c0",
        "00781fe1ff8fff7fffffefff9ffe3ff80fe01fc07f01fc07f01fc07f01fc07f01fc07f01f801c0",
        "03c07fc3ff8fff7fffffffffbffe3ffc1ff07fc0ff03fc1ff07fc1ff07fc1ff07fc1fe03f80fc0",
    )
])


def _number(patch):
    """Read only a complete one- or two-digit field between two HUD icons."""
    ink = 255 - patch
    stats = cv2.connectedComponentsWithStats(ink)[2][1:]
    digits = []
    for x, y, w, h, _ in sorted(stats, key=lambda s: s[0]):
        if h < 14:
            continue
        if not (22 <= h <= 44 and 6 <= w <= 43 and 15 <= y + h / 2 <= 31):
            return None
        glyph = _glyph(ink[y : y + h, x : x + w])
        scores = (_templates() @ glyph).max(axis=0)
        if .36 <= w/h <= .68:
            one = (_HUD_ONE @ glyph).max()
            if one >= .74:
                scores[1] = max(scores[1], one)
        first, second = np.argsort(-scores)[:2]
        if (
            scores[first] < (0.62 if first == 1 else 0.69)
            or scores[first] - scores[second] < 0.075
        ):
            return None
        digits.append(int(first))
    if len(digits) == 1:
        return digits[0]
    if len(digits) == 2 and digits[0]:
        return digits[0] * 10 + digits[1]


def icon_fields(gray):
    """Locate sword/skull/assist anchors before reading numbers in the gaps."""
    best = None
    for anchors in ANCHORS:
        # The global peak for a skull may be the assist icon or a skill button.
        # Search relative to a sword; require all three icons on that line.
        scores = [
            cv2.matchTemplate(gray, anchor, cv2.TM_CCOEFF_NORMED) for anchor in anchors
        ]
        sword = scores[0]
        for _ in range(3):
            _, peak, _, (x0, y0) = cv2.minMaxLoc(sword)
            if peak < 0.60:
                break
            sword[max(0, y0 - 6) : y0 + 7, max(0, x0 - 7) : x0 + 8] = 0
            found = [(x0 + 8, y0 + 9, peak)]
            for score in scores[1:]:
                left = found[-1][0] - 8 + 36
                top = max(0, y0 - 3)
                strip = score[top : y0 + 4, left : left + 30]
                if not strip.size:
                    break
                _, value, _, (dx, dy) = cv2.minMaxLoc(strip)
                if value < 0.57:
                    break
                found.append((left + dx + 8, top + dy + 9, value))
            if len(found) != 3:
                continue
            (a, y, _), (b, z, _), (c, w, _) = found
            if max(y, z, w) - min(y, z, w) > 3:
                continue
            strength = sum(v for _, _, v in found)
            if strength < 1.99:
                continue
            if best and best[0] >= strength:
                continue
            top = int(np.median([y, z, w])) - 12
            if top < 0 or top + 23 > gray.shape[0] or c + 36 > gray.shape[1]:
                continue
            digits = []
            for left, right in ((a, b), (b, c), (c, c + 46)):
                patch = gray[top : top + 23, left + 10 : right - 10]
                patch = cv2.resize(
                    patch, None, fx=3, fy=2, interpolation=cv2.INTER_CUBIC
                )
                digits.append(
                    cv2.threshold(
                        patch, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU
                    )[1]
                )
            best = strength, digits
    return best[1] if best else None


def read_sheet(crops):
    """One bounded OCR process per sheet. Require a complete, aligned triple."""
    answers = [None] * len(crops)
    lines = []
    indices = []
    for index, crop in enumerate(crops):
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        mask = cv2.threshold(gray, 162, 255, cv2.THRESH_BINARY_INV)[1]
        big = cv2.resize(mask, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
        fields = icon_fields(gray)
        if fields is not None:
            values = tuple(map(_number, fields))
            if None not in values:
                answers[index] = values
                continue
            sep = np.full((46, 24), 255, np.uint8)
            cv2.line(sep, (5, 39), (19, 5), 0, 3)
            line = np.hstack([fields[0], sep, fields[1], sep, fields[2]])
            big.fill(255)
            big[10 : 10 + line.shape[0], : line.shape[1]] = line
        indices.append(index)
        lines.append(
            cv2.copyMakeBorder(big, 16, 16, 10, 10, cv2.BORDER_CONSTANT, value=255)
        )
    if not lines:
        yield from answers
        return
    height = len(lines[0])
    out = subprocess.check_output(
        ["tesseract", "stdin", "stdout", "-l", "eng", "--psm", "11", "tsv"],
        input=cv2.imencode(".png", np.vstack(lines))[1].tobytes(),
        stderr=subprocess.DEVNULL,
        timeout=18,
    )
    boxes = [[] for _ in lines]
    for line in out.decode(errors="replace").splitlines()[1:]:
        c = line.split("\t", 11)
        if len(c) != 12 or c[0] != "5":
            continue
        x, y, w, h = map(int, c[6:10])
        i = (y + h // 2) // height
        if i >= len(lines) or not re.search(r"\d", c[11]):
            continue
        boxes[i].append((x, y, h, float(c[10]), c[11]))
    for index, row in zip(indices, boxes):
        row.sort()
        if (
            not row
            or min(r[3] for r in row) < 60
            or np.ptp([r[1] + r[2] / 2 for r in row]) > 12
        ):
            continue
        text = " ".join(r[4] for r in row)
        match = re.fullmatch(
            r"(\d{1,2})(?:\s*/\s*| +)(\d{1,2})(?:\s*/\s*| +)(\d{1,2})", text
        )
        if match and text.count("/") == 2:
            answers[index] = tuple(map(int, match.groups()))
    yield from answers


def banner_side(hsv):
    """960x540 game, crop x=280 y=32. Inspect the ribbon between portraits."""
    # The red version can have a black centre with only thin scarlet borders.
    patch = hsv[58:116, 135:265]
    h, s, v = cv2.split(patch)
    red = ((h <= 10) | (h >= 171)) & (s >= 95) & (v >= 65)
    blue = (h >= 95) & (h <= 135) & (s >= 75) & (v >= 60)
    # Require colour on both sides of the lettering, not just one portrait.
    def bands(mask):
        return np.minimum(mask[:, :46].mean(1), mask[:, -46:].mean(1))
    r, b = bands(red), bands(blue)
    if (r > .34).sum() >= 3 and r.sum() > b.sum() * .75:
        return "red"
    if (b > .38).sum() >= 9 and b.sum() > 2 * r.sum():
        return "blue"
    return "unknown"


def decision(samples, event, tier, banners, colours):
    # First observation is closest to the OCR hit. Mixed colours never relax KDA.
    if colours and (colours[0] == "red" or colours.count("red") >= 2):
        return Evidence("reject", "красный баннер противника")
    strict = confirm(samples, event, tier, banners)
    if (strict.state != "review" or len(colours) < 2 or colours[0] != "blue"
            or colours.count("blue") < 2 or "red" in colours
            or (event, tier) not in map(tuple, banners)):
        return strict
    return confirm(samples, event, tier, banners, blue=True)


def verify(samples, event, tier, banners=(), *, blue=False):
    """Samples: (timestamp, {layout: triple or None}, discontinuity)."""

    def review(reason):
        return Evidence("review", reason)

    if not samples or any(s[2] for s in samples):
        return review("монтаж или разрыв")
    if tier not in (3, 4, 5) or not math.isfinite(event):
        return review("неверная серия")
    if any(not math.isfinite(s[0]) for s in samples) or any(
        b[0] <= a[0] for a, b in zip(samples, samples[1:])
    ):
        return review("ошибка таймкодов")
    layouts = {k for _, reads, _ in samples for k, v in reads.items() if v is not None}
    if len(layouts) != 1 or not layouts.issubset(REGIONS):
        return review("неоднозначный интерфейс")
    mode = layouts.pop()
    seen = [(t, d[mode]) for t, d, _ in samples if d.get(mode) is not None]
    if any(
        len(v) != 3 or any(type(n) is not int or not 0 <= n <= 99 for n in v)
        for _, v in seen
    ):
        return review("ошибка KDA")
    coverage = len(seen) / len(samples)
    if coverage < (0.55 if blue else 0.75) or any(b[0] - a[0] > (2.05 if blue else 1.05) for a, b in zip(seen, seen[1:])):
        return review("пропуски OCR")
    runs = [list(g) for _, g in groupby(seen, key=lambda x: x[1])]
    if (
        any(len(g) < 2 for g in runs if not blue or g is runs[0] or g is runs[-1])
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
    if not changes or changes[-1] < event - 1.5 or changes[-1] > event + 0.75:
        return Evidence("reject", "нет прироста убийств у баннера", mode)
    if len(changes) != tier or any(b - a > 9 for a, b in zip(changes, changes[1:])):
        return review("не подтверждена полная серия")
    # Extra evidence may veto a match, never substitute for a missing personal kill.
    # An assist concurrent with the final banner could be the teammate's kill.
    if any(
        b[0][1][2] != a[-1][1][2] and event - 1.5 <= b[0][0] <= event + 0.75
        for a, b in zip(runs, runs[1:])
    ):
        return review("ассист у баннера")
    for level in range(2, tier):
        hits = [t for t, n in banners if n == level and changes[0] - 0.5 <= t <= event]
        if hits and not any(-1.5 <= changes[level - 1] - t <= 0.75 for t in hits):
            return review("баннеры не совпадают с личной серией")
    start, end = seen[0][1][0], seen[-1][1][0]
    return Evidence(
        "ready", f"личные убийства {start} → {end}", mode, tuple(changes), coverage
    )


def confirm(samples, event, tier, banners=(), *, blue=False):
    """Ignore unrelated action before the fight. Never splice across a missing kill."""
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
                        return verify(window, event, tier, banners, blue=blue)
                    break
            later = t, value[0]
    return verify(samples, event, tier, banners, blue=blue)


def retry_icons(images, reads, name, motion):
    """Retry actual pixels at another HUD scale. Never infer missing kills."""
    if len(images)<4:
        return
    def read(image, scale):
        gray=cv2.cvtColor(image,cv2.COLOR_BGR2GRAY)
        if scale!=1:
            gray=cv2.resize(gray,None,fx=scale,fy=scale,interpolation=cv2.INTER_CUBIC)
        fields=icon_fields(gray)
        if fields is not None:
            v=tuple(map(_number,fields))
            if None not in v:
                return v

    # Choose one scale for the entire fight, never cherry-pick individual numbers.
    if sum(bool(r.get(name)) for r in reads)>=.95*len(reads):
        return
    subset = range(0,len(images),max(1,len(images)//7))
    best=1
    score=1
    for scale in (1,1.12,.90,1.25,.80):
        votes=[read(images[i],scale) for i in subset]
        if sum(bool(v) for v in votes)>score:
            score=sum(bool(v) for v in votes)
            best=scale
    if best==1:
        return
    values=[read(im,best) for im in images]
    if any(v and row.get(name) and row[name]!=v for v,row in zip(values,reads)):
        return
    for i,v in enumerate(values):
        if not v or reads[i].get(name) is not None:
            continue
        if ((i and values[i-1]==v and motion[i]<=50) or
                (i+1<len(values) and values[i+1]==v and motion[i+1]<=50)):
            reads[i][name]=v


def inspect(path, event, tier, pulse, visual=None, *, crop=None, colours=None):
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
        "fps=2," + (f"crop=iw:{crop}:(iw-ow)/2:(ih-oh)/2," if crop else "") + "scale=1280:720",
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
            if colours is not None and 0 <= start + .25 + len(tiny)/2 - event <= 1:
                roi = cv2.resize(frame[43:197,373:907], (400,116))
                colours.append(banner_side(cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)))
            if visual is not None and 0 <= start + .25 + len(tiny)/2 - event <= 1:
                import mlbb_night
                visual.append(mlbb_night.features(frame))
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
        retry_icons(images,reads,name,motion)
    times = [start + 0.25 + i / 2 for i in range(len(reads))]
    samples = [(t, r, m > 50) for t, r, m in zip(times, reads, motion)]
    return confirm(samples, event, tier), times, motion, tiny, reads
