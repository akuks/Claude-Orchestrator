#!/usr/bin/env python3
"""Disk growth check: measure folder sizes under the configured roots, compare with the last snapshot.

Read-only: it never deletes, moves or edits anything except its own snapshot file.
Sizes are allocated bytes (st_blocks * 512). Symlinks are never followed. Folders it cannot read are
listed under "skipped" and the run carries on.

Usage: python3 disk_check.py [--config PATH] [--snapshots DIR]
Prints one JSON object and writes snapshots/YYYY-MM-DD.json.
"""
import argparse
import datetime as dt
import json
import os
import shutil
import stat
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def _allocated(st) -> int:
    blocks = getattr(st, "st_blocks", None)
    return blocks * 512 if blocks is not None else st.st_size


def scan(roots: list, depth: int, big_file_bytes: int) -> dict:
    """Return {"sizes": {folder: bytes}, "big_files": {file: bytes}, "skipped": [path]}.

    sizes holds each root (level 0) and every folder down to `depth` levels; deeper bytes count
    toward their nearest recorded ancestor."""
    sizes, big_files, skipped = {}, {}, []

    def walk(path: str, level: int) -> int:
        total = 0
        try:
            entries = list(os.scandir(path))
        except OSError:
            skipped.append(path)
            return 0
        for e in entries:
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                skipped.append(e.path)
                continue
            if stat.S_ISLNK(st.st_mode):
                continue
            if stat.S_ISDIR(st.st_mode):
                total += walk(e.path, level + 1)
            elif stat.S_ISREG(st.st_mode):
                n = _allocated(st)
                total += n
                if n >= big_file_bytes:
                    big_files[e.path] = n
        if level <= depth:
            sizes[path] = total
        return total

    for root in roots:
        root = os.path.expanduser(root).rstrip(os.sep) or os.sep
        if not os.path.isdir(root) or os.path.islink(root):
            skipped.append(root)
            continue
        walk(root, 0)
    return {"sizes": sizes, "big_files": big_files, "skipped": skipped}


def compare(old, new: dict, top: int) -> dict:
    """Growth since `old` (None on the first run), largest folders now, and new big files."""
    sizes = new["sizes"]
    largest = [{"path": p, "bytes": b} for p, b in sorted(sizes.items(), key=lambda kv: (-kv[1], kv[0]))[:top]]
    if old is None:
        return {"baseline": True, "growers": [], "largest": largest, "new_big_files": []}
    before = old.get("sizes", {})
    growers = []
    for p, after in sizes.items():
        change = after - before.get(p, 0)
        if change > 0:
            growers.append({"path": p, "before": before.get(p, 0), "after": after, "change": change})
    # One growing item shows once: drop a folder when a single child folder explains 90% of its growth.
    by_path = {g["path"]: g for g in growers}
    explained = set()
    for g in growers:
        parent = os.path.dirname(g["path"])
        if parent in by_path and g["change"] >= 0.9 * by_path[parent]["change"]:
            explained.add(parent)
    growers = [g for g in growers if g["path"] not in explained]
    growers.sort(key=lambda g: (-g["change"], g["path"]))
    old_big = old.get("big_files", {})
    new_big = [{"path": p, "bytes": b} for p, b in sorted(new["big_files"].items(), key=lambda kv: -kv[1])
               if p not in old_big]
    return {"baseline": False, "growers": growers[:top], "largest": largest, "new_big_files": new_big[:top]}


def _latest_before(snap_dir: str, today: str):
    """(date, data) of the newest readable snapshot before today, else (None, None). Unreadable ones are skipped."""
    if not os.path.isdir(snap_dir):
        return None, None
    names = sorted((n for n in os.listdir(snap_dir) if n.endswith(".json") and n[:-5] < today), reverse=True)
    for n in names:
        try:
            with open(os.path.join(snap_dir, n)) as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("sizes"), dict):
                return n[:-5], data
        except (OSError, ValueError):
            continue
    return None, None


def _write_snapshot(snap_dir: str, day: str, data: dict) -> None:
    """Write atomically: a crash never leaves a half-written snapshot."""
    os.makedirs(snap_dir, exist_ok=True)
    tmp = os.path.join(snap_dir, f".{day}.json.tmp")
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, os.path.join(snap_dir, day + ".json"))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", default=os.path.join(HERE, "config.json"))
    ap.add_argument("--snapshots", default=os.path.join(HERE, "snapshots"))
    args = ap.parse_args(argv)
    with open(args.config) as f:
        cfg = json.load(f)
    today = dt.date.today().isoformat()
    roots = [os.path.expanduser(r) for r in cfg["roots"]]
    new = scan(roots, int(cfg.get("depth", 3)), int(cfg.get("big_file_mb", 100)) * 1024 * 1024)
    old_date, old = _latest_before(args.snapshots, today)
    result = compare(old, new, int(cfg.get("top", 20)))
    _write_snapshot(args.snapshots, today, new)
    out = {"date": today, "free_bytes": shutil.disk_usage(os.path.expanduser("~")).free,
           "compared_with": old_date, **result,
           "skipped": new["skipped"]}
    json.dump(out, sys.stdout, indent=1)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
