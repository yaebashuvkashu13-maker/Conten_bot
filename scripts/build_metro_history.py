import json, re, collections


def build(base):
    d = json.loads((base / "pubg_owner_labels.json").read_text())["videos"]
    s = json.loads((base / "vod_segment_labels.json").read_text())
    votes = collections.defaultdict(set)
    deny = set()
    for k, vs in d.items():
        if k.startswith("seg_") or not re.fullmatch("[a-zA-Z0-9_-]{11}", k):
            continue
        for v in vs:
            if v.get("role"):
                continue
            if (
                "metro" in v.get("note", "").lower()
                or "classic" in v.get("note", "").lower()
            ):
                deny.add(k)
            votes[k, round(float(v["time_sec"]), 1)].add(v["label"])
    for lbl in ("good", "bad"):
        for v in s[lbl]:
            m = re.fullmatch(
                r"(?:seg_)?([\w-]{11})_\d+(?:_p8)?(?:_\d+_p8)?", v["segment_id"]
            )
            if not m or v.get("game") != "pubg" or v.get("peak_start") is None:
                continue
            k = m[1]
            if "metro" in v.get("reason", "") or "classic" in v.get("reason", ""):
                deny.add(k)
            votes[k, round(float(v["peak_start"]), 1)].add(lbl)
    clean = collections.defaultdict(list)
    for (k, t), v in sorted(votes.items()):
        if k in deny or t < 4 or t > 14396 or len(v) != 1:
            continue
        if any(
            vid == k and abs(t - t2) < 8 and v != v2 for (vid, t2), v2 in votes.items()
        ):
            continue
        if clean[k] and t - clean[k][-1][0] < 8:
            continue
        clean[k].append((t, 1 if v == {"good"} else -1))
    return dict(clean)
