#!/usr/bin/env python3
"""Move owner-approved paths to the Trash. Never deletes; never touches anything it refuses.

Only for paths the owner approved by exact path. Each path must still exist, lie inside one of the
configured roots (after resolving `..` and symlinks), not be a root itself, not be a symlink, and not be
or contain a protected file (.env, .secret.key, *.db, settings.json, settings.local.json).
A name already in the Trash gets a " (1)", " (2)" ... suffix; nothing is overwritten.

Usage: python3 trash_items.py PATH [PATH ...]    (Trash: ~/.Trash, roots from config.json)
Prints JSON {"moved", "refused", "missing", "freed_bytes"}; exit 0 even when some are refused.
"""
import json
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PROTECTED_NAMES = {".env", ".secret.key", "settings.json", "settings.local.json"}


def _is_protected_name(name: str) -> bool:
    return name in PROTECTED_NAMES or name.endswith(".db")


def _holds_protected(path: str) -> bool:
    if _is_protected_name(os.path.basename(path)):
        return True
    if os.path.isdir(path):
        for _dirpath, _dirs, files in os.walk(path, followlinks=False):
            if any(_is_protected_name(f) for f in files):
                return True
    return False


def _size(path: str) -> int:
    def one(st):
        return st.st_blocks * 512 if hasattr(st, "st_blocks") else st.st_size
    if not os.path.isdir(path):
        return one(os.lstat(path))
    total = 0
    for dirpath, _dirs, files in os.walk(path, followlinks=False):
        for f in files:
            try:
                total += one(os.lstat(os.path.join(dirpath, f)))
            except OSError:
                pass
    return total


def _inside(path: str, root: str) -> bool:
    return os.path.commonpath([path, root]) == root and path != root


def _free_name(trash_dir: str, name: str) -> str:
    dest = os.path.join(trash_dir, name)
    stem, ext = os.path.splitext(name)
    n = 1
    while os.path.lexists(dest):
        dest = os.path.join(trash_dir, f"{stem} ({n}){ext}")
        n += 1
    return dest


def trash(paths: list, roots: list, trash_dir: str) -> dict:
    roots = [os.path.realpath(os.path.expanduser(r)) for r in roots]
    out = {"moved": [], "refused": [], "missing": [], "freed_bytes": 0}
    for p in paths:
        if not os.path.lexists(p):
            out["missing"].append(p)
            continue
        if os.path.islink(p):
            out["refused"].append({"path": p, "reason": "symlink"})
            continue
        norm, real = os.path.abspath(p), os.path.realpath(p)
        if real in roots or norm in roots:
            out["refused"].append({"path": p, "reason": "is a root"})
            continue
        if not any(_inside(norm, r) and _inside(real, r) for r in roots):
            out["refused"].append({"path": p, "reason": "outside roots"})
            continue
        if _holds_protected(real):
            out["refused"].append({"path": p, "reason": "protected"})
            continue
        size = _size(real)
        os.makedirs(trash_dir, exist_ok=True)
        dest = _free_name(trash_dir, os.path.basename(real))
        shutil.move(real, dest)
        out["moved"].append({"path": p, "to": dest, "bytes": size})
        out["freed_bytes"] += size
    return out


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        print(__doc__)
        return 2
    with open(os.path.join(HERE, "config.json")) as f:
        roots = json.load(f)["roots"]
    result = trash(argv, roots, os.path.expanduser("~/.Trash"))
    json.dump(result, sys.stdout, indent=1)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
