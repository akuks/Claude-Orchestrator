#!/usr/bin/env python3
"""Move owner-approved paths to the Trash. Never deletes; never touches anything it refuses.

Only for paths the owner approved by exact path. Each path must still exist, lie inside one of the
configured roots (after resolving `..` and symlinks), not be a root itself, not be a symlink, and not be
or contain a protected file (any case: .env*, *.db, *.db-*, *.sqlite*, keys, Claude settings,
credentials), a git repository, or anything it cannot read. A path through a symlinked folder is refused.
A name already in the Trash gets a " (1)", " (2)" ... suffix; nothing is overwritten.

Usage: python3 trash_items.py PATH [PATH ...]    (Trash: ~/.Trash, roots from config.json)
Prints JSON {"moved", "refused", "missing", "freed_bytes"}; exit 0 even when some are refused.
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PROTECTED_EXACT = {".secret.key", "settings.json", "settings.local.json", ".credentials.json",
                   "credentials.json", ".npmrc", ".netrc", ".pgpass"}
PROTECTED_SUFFIXES = (".db", ".sqlite", ".sqlite3", ".pem", ".key", ".p12", ".pfx", ".keychain-db")
PROTECTED_INFIXES = (".db-", ".sqlite-")
PROTECTED_PREFIXES = (".env", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa")


class Refuse(Exception):
    pass


def _is_protected_name(name: str) -> bool:
    n = name.lower()
    return (n in PROTECTED_EXACT or n.endswith(PROTECTED_SUFFIXES) or n.startswith(PROTECTED_PREFIXES)
            or any(i in n for i in PROTECTED_INFIXES))


def _check_contents(path: str) -> None:
    """Raise Refuse when path is or holds a protected file, a git repository, or anything unreadable."""
    if _is_protected_name(os.path.basename(path)):
        raise Refuse("protected")
    if os.path.basename(path) == ".git":
        raise Refuse("git repository")
    if not os.path.isdir(path):
        return
    errors = []
    for _dirpath, dirs, files in os.walk(path, followlinks=False, onerror=errors.append):
        if ".git" in dirs or ".git" in files:
            raise Refuse("git repository")
        if any(_is_protected_name(x) for x in files + dirs):
            raise Refuse("protected")
    if errors:
        raise Refuse("cannot read all of it")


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


def _check(p: str, roots: list) -> str:
    """The normalised path to move, or raise Refuse. p must exist (caller checks)."""
    stripped = p.rstrip(os.sep) or p
    norm = os.path.abspath(stripped)
    if os.path.islink(norm):
        raise Refuse("symlink")
    if os.path.realpath(norm) != norm:
        raise Refuse("path goes through a symlink")
    if norm in roots:
        raise Refuse("is a root")
    if not any(_inside(norm, r) for r in roots):
        raise Refuse("outside roots")
    _check_contents(norm)
    return norm


def trash(paths: list, roots: list, trash_dir: str) -> dict:
    roots = [os.path.realpath(os.path.expanduser(r)) for r in roots]
    out = {"moved": [], "refused": [], "missing": [], "freed_bytes": 0}
    for p in paths:
        if not os.path.lexists(p):
            out["missing"].append(p)
            continue
        try:
            norm = _check(p, roots)
            size = _size(norm)
            try:
                os.makedirs(trash_dir, exist_ok=True)
                if os.stat(trash_dir).st_dev != os.lstat(norm).st_dev:
                    raise Refuse("on another disk than the Trash")
                dest = _free_name(trash_dir, os.path.basename(norm))
                os.rename(norm, dest)
            except OSError as e:
                raise Refuse(f"move failed: {e.strerror or e}")
        except Refuse as e:
            out["refused"].append({"path": p, "reason": str(e)})
            continue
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
