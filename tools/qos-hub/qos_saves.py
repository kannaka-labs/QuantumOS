#!/usr/bin/env python3
"""qos-saves: the host side of QuantumOS off-site saves (ADR-0034 slice 2, issue #281).

A guest seals a save with a key it got from its kernel and hands the sealed blob to the hub
(`/bin/qsave push`). The hub runs this tool, which keeps the blob in a directory. That
directory is what leaves the machine: sync it to private object storage with whatever the host
already uses (see tools/qos-hub/README.md). The storage credentials therefore stay with the
host's sync job and never enter the VM or this tool.

    qos_saves.py put  --dir D --name hello.txt --hex <sealed blob as hex>
    qos_saves.py get  --dir D --id <64 hex>
    qos_saves.py list --dir D
    qos_saves.py rm   --dir D --id <64 hex>          (host only: do not give this to a guest)

What it guarantees:
  * Only sealed saves are stored. `put` refuses anything that is not a well-formed QSAV1 blob
    (magic, version, suite, and a length field that matches the size). It cannot check the
    MAC, because it holds no key, and it never needs one. A well-formed header around
    plaintext would pass: the check stops accidents, not a guest that sets out to leak.
  * Content addressed. The id is the SHA-256 of the blob. A blob is never overwritten; the
    same blob twice is one file. `get` re-hashes before answering and refuses a file whose
    bytes no longer match its name.
  * Bounded. A blob is at most --max-bytes (default 8192) and the store holds at most
    --max-files (default 500); past either, `put` is refused.

Standard library only. Exit 0 on success; 2 on a refusal, with one line on stderr.
"""
import argparse
import hashlib
import os
import re
import sys
import tempfile
import time

MAGIC = b"QSAV"
HDR_LEN = 64
SUFFIX = ".qsav"
INDEX = "index.tsv"
NAME = re.compile(r"[A-Za-z0-9._-]{1,64}")
ID = re.compile(r"[0-9a-f]{64}")


class Refused(Exception):
    pass


def check_sealed(blob: bytes) -> None:
    """Raise Refused unless `blob` has the shape of a QSAV1 save (same rules as user/qsave.h)."""
    if len(blob) < HDR_LEN:
        raise Refused("not a sealed save: shorter than a QSAV1 header")
    if blob[:4] != MAGIC:
        raise Refused("not a sealed save: no QSAV magic (plaintext is never stored)")
    version = int.from_bytes(blob[4:6], "little")
    suite = int.from_bytes(blob[6:8], "little")
    if version != 1 or suite != 1:
        raise Refused(f"not a save this store knows: version {version}, suite {suite}")
    if int.from_bytes(blob[24:32], "little") != len(blob) - HDR_LEN:
        raise Refused("not a sealed save: the length field does not match the size")


def held(d: str) -> list[str]:
    return sorted(f[:-len(SUFFIX)] for f in os.listdir(d) if f.endswith(SUFFIX) and ID.fullmatch(f[:-len(SUFFIX)]))


def put(d: str, name: str, blob: bytes, max_bytes: int, max_files: int, clock=time.time) -> tuple[str, bool]:
    """Store a sealed blob. Returns (id, newly_stored)."""
    if not NAME.fullmatch(name) or name.startswith("."):
        raise Refused("the name may hold letters, digits, dot, dash and underscore, and not start with a dot")
    if len(blob) > max_bytes:
        raise Refused(f"too large: {len(blob)} bytes, this store takes {max_bytes}")
    check_sealed(blob)
    os.makedirs(d, mode=0o700, exist_ok=True)
    sid = hashlib.sha256(blob).hexdigest()
    path = os.path.join(d, sid + SUFFIX)
    if os.path.exists(path):
        return sid, False
    if len(held(d)) >= max_files:
        raise Refused(f"the store is full: {max_files} saves")
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".put-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    with open(os.path.join(d, INDEX), "a", encoding="ascii") as f:
        f.write(f"{int(clock())}\t{sid}\t{len(blob)}\t{name}\n")
    return sid, True


def get(d: str, sid: str) -> bytes:
    if not ID.fullmatch(sid):
        raise Refused("an id is 64 lowercase hex digits")
    try:
        with open(os.path.join(d, sid + SUFFIX), "rb") as f:
            blob = f.read()
    except OSError:
        raise Refused("no save with that id") from None
    if hashlib.sha256(blob).hexdigest() != sid:
        raise Refused("the stored bytes no longer match the id (the file was changed)")
    return blob


def remove(d: str, sid: str) -> None:
    if not ID.fullmatch(sid):
        raise Refused("an id is 64 lowercase hex digits")
    try:
        os.unlink(os.path.join(d, sid + SUFFIX))
    except OSError:
        raise Refused("no save with that id") from None


def listing(d: str) -> list[tuple[str, int, str]]:
    """(id, bytes, name) for every save held, oldest index line first; the name is the first one given."""
    names = {}
    try:
        with open(os.path.join(d, INDEX), encoding="ascii") as f:
            for line in f:
                parts = line.rstrip("\n").split("\t")
                if len(parts) == 4:
                    names.setdefault(parts[1], parts[3])
    except OSError:
        pass
    if not os.path.isdir(d):
        return []
    return [(s, os.path.getsize(os.path.join(d, s + SUFFIX)), names.get(s, "?")) for s in held(d)]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("put")
    p.add_argument("--name", required=True)
    p.add_argument("--hex", required=True)
    p.add_argument("--max-bytes", type=int, default=8192)
    p.add_argument("--max-files", type=int, default=500)
    g = sub.add_parser("get")
    g.add_argument("--id", required=True)
    r = sub.add_parser("rm")
    r.add_argument("--id", required=True)
    ls = sub.add_parser("list")
    for s in (p, g, r, ls):
        s.add_argument("--dir", required=True)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "put":
            try:
                blob = bytes.fromhex(a.hex)
            except ValueError:
                raise Refused("--hex is not hex") from None
            sid, new = put(a.dir, a.name, blob, a.max_bytes, a.max_files)
            print(f"{sid} {len(blob)} {'stored' if new else 'already-held'}")
        elif a.cmd == "get":
            print(get(a.dir, a.id).hex())
        elif a.cmd == "rm":
            remove(a.dir, a.id)
            print(f"removed {a.id}")
        else:
            for sid, size, name in listing(a.dir):
                print(f"{sid}\t{size}\t{name}")
    except Refused as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
