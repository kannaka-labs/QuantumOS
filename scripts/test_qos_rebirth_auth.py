#!/usr/bin/env python3
"""
Rebirth fail-closed gate (#374): a watchdog-reborn fieldsyncd must admit no peer
frame until the bridge (swarm_svc) answers it, with the key or with an explicit
statement that the node holds none.

Needs a FAULT build (make QOS_FAULT_REBIRTH=1): a host-admitted key whose first
byte is 0xF1..0xF3 makes fieldsyncd (and for 0xF2 the bridge) exit once, which
forces the rebirth a real hang would cause. A default build ignores those bytes,
and this gate then fails at its first "did the citizen die" check.

Every society here is two members, A and B. B never gets a key, so B's frames
carry a zero tag: exactly what a non-member on the shared L2 can put on the wire.

1. Keyed rebirth. A is keyed, its fieldsyncd dies and is reborn, the bridge
   still caches the key. From the death to the end of the case, A admits NO
   frame from B, and the key is installed again.
2. Both reborn. A is keyed, then its bridge dies (losing the cached key), then
   its fieldsyncd dies. Nothing on the node holds the key now. A must HOLD:
   no frame admitted, for as long as the host has not admitted a key again.
   Then the host re-admits, the hold ends, and B is rejected by MAC as before.
3. Unkeyed rebirth. Neither member is keyed and A's fieldsyncd is reborn. The
   bridge is on its first life, so "no key" is a fact about the node: it says
   so, and unauthenticated coupling RESUMES. The fix must not partition a
   society that never asked for authentication.

Revert-confirm: with the hold removed from user/fieldsyncd.c, case 1 fails (a
keyless peer's frame is admitted by a node its operator keyed).

Run: make ci-smoke-rebirth-auth
"""
import atexit
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qos_bridge import QosSociety  # noqa: E402

KEY_FS_DIES = bytes([0xF1]) + bytes([0x11]) * 31
KEY_BOTH_DIE = bytes([0xF2]) + bytes([0x22]) * 31
KEY_UNKEYED = bytes([0xF3]) + bytes([0x33]) * 31
KEY_PLAIN = bytes([0x44]) * 32

INSTALLED = "FSKEY: swarm-plane session key installed"
FS_DIED = "FSFAULT: test build — exiting on request"
BRIDGE_DIED = "SWFAULT: test build — bridge exiting on request"
BRIDGE_REBORN = "SWARM: bridge REBORN"
FS_REBORN = "FSKEY: reborn without a key — peer frames held until the bridge answers"
HELD = "FSAUTH: FSYN frame held (reborn, no key yet)"
RESUMED = "FSKEY: bridge holds no key — unauthenticated coupling resumed"
BADMAC = "FSAUTH: forged FSYN frame rejected (bad MAC)"
FRAME = "FIELDSYNC: frame from "

_SOC = None


def _fail(msg):
    print(f"FAIL: {msg}")
    if _SOC is not None and _SOC.a is not None:
        tail = _SOC.a._log_text().splitlines()[-60:]
        print("--- member A, last 60 lines ---")
        print("\n".join(tail))
    sys.exit(1)


def _wait(vm, marker, timeout, start=0, count=1):
    """Offset just past the count-th `marker` at or after `start`, or -1."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        text = vm._log_text()
        pos = start
        found = 0
        while True:
            i = text.find(marker, pos)
            if i < 0:
                break
            found += 1
            pos = i + len(marker)
            if found == count:
                return pos
        if not vm.is_running():
            return -1
        time.sleep(0.25)
    return -1


def _boot(seed_a, seed_b):
    global _SOC
    soc = QosSociety()
    atexit.register(soc.shutdown)
    _SOC = soc
    soc.boot(seed_a, seed_b, timeout=45)
    # The wire works both ways before anything is keyed, so "no frame admitted"
    # later cannot be explained by a dead wire.
    if _wait(soc.a, FRAME, 30) < 0 or _wait(soc.b, FRAME, 30) < 0:
        _fail("members did not exchange frames before the case started")
    return soc


def case_keyed_rebirth():
    soc = _boot("A1", "B2")
    a = soc.a
    a.admit_key(KEY_FS_DIES)
    keyed = _wait(a, INSTALLED, 20)
    if keyed < 0:
        _fail("case 1: A did not install the key")
    died = _wait(a, FS_DIED, 20, keyed)
    if died < 0:
        _fail("case 1: fieldsyncd did not exit (is this a QOS_FAULT_REBIRTH build?)")
    if _wait(a, FS_REBORN, 30, died) < 0:
        _fail("case 1: fieldsyncd was not reborn, or did not hold on rebirth")
    rekeyed = _wait(a, INSTALLED, 30, died)
    if rekeyed < 0:
        _fail("case 1: the reborn fieldsyncd never got the key back")
    time.sleep(6)  # six more of B's 1 Hz frames
    after = a._log_text()[died:]
    if FRAME in after:
        _fail("case 1: A admitted a keyless peer's frame after its fieldsyncd was reborn")
    if BADMAC not in a._log_text()[rekeyed:]:
        _fail("case 1: A, keyed again, did not reject B's zero-tag frames by MAC")
    print("OK: case 1 — keyed rebirth: no keyless frame admitted, key installed again")
    soc.shutdown()


def case_both_reborn():
    soc = _boot("C3", "D4")
    a = soc.a
    a.admit_key(KEY_BOTH_DIE)
    keyed = _wait(a, INSTALLED, 20)
    if keyed < 0:
        _fail("case 2: A did not install the key")
    if _wait(a, BRIDGE_DIED, 20, keyed) < 0:
        _fail("case 2: the bridge did not exit (is this a QOS_FAULT_REBIRTH build?)")
    if _wait(a, BRIDGE_REBORN, 30, keyed) < 0:
        _fail("case 2: the bridge was not reborn")
    died = _wait(a, FS_DIED, 30, keyed)
    if died < 0:
        _fail("case 2: fieldsyncd did not exit")
    if _wait(a, FS_REBORN, 30, died) < 0:
        _fail("case 2: fieldsyncd was not reborn, or did not hold on rebirth")
    # Nothing on the node holds the key. B keeps sending at 1 Hz; A must hold.
    if _wait(a, HELD, 20, died) < 0:
        _fail("case 2: the held fieldsyncd saw no frame to hold (wire dead?)")
    time.sleep(10)
    held = a._log_text()[died:]
    if FRAME in held:
        _fail("case 2: A admitted a keyless peer's frame while no citizen held the key "
              "(fail-open, #374)")
    if INSTALLED in held or RESUMED in held:
        _fail("case 2: the hold ended although the host admitted nothing")
    print("OK: case 2 — both reborn: A held for 10 s, no frame admitted")
    # The host re-admits: the hold ends and the MAC is what excludes B again.
    mark = len(a._log_text())
    try:
        a.admit_key(KEY_PLAIN)
    except Exception as e:  # noqa: BLE001
        _fail(f"case 2: the host could not re-admit a key after the bridge rebirth: {e}")
    if _wait(a, INSTALLED, 20, mark) < 0:
        _fail("case 2: the re-admitted key did not reach the held fieldsyncd")
    if _wait(a, BADMAC, 20, mark) < 0:
        _fail("case 2: A, keyed again, did not reject B's zero-tag frames by MAC")
    if FRAME in a._log_text()[mark:]:
        _fail("case 2: A admitted a keyless peer's frame after the re-admit")
    print("OK: case 2 — re-admit ends the hold; the MAC excludes the keyless peer")
    soc.shutdown()


def case_unkeyed_rebirth():
    soc = _boot("E5", "F6")
    a = soc.a
    a.admit_key(KEY_UNKEYED)
    died = _wait(a, FS_DIED, 20)
    if died < 0:
        _fail("case 3: fieldsyncd did not exit (is this a QOS_FAULT_REBIRTH build?)")
    if INSTALLED in a._log_text():
        _fail("case 3: A installed a key; this case must stay unkeyed")
    if _wait(a, FS_REBORN, 30, died) < 0:
        _fail("case 3: fieldsyncd was not reborn, or did not hold on rebirth")
    resumed = _wait(a, RESUMED, 20, died)
    if resumed < 0:
        _fail("case 3: the bridge never told the reborn fieldsyncd it holds no key "
              "(an unkeyed society would stay partitioned)")
    if FRAME in a._log_text()[died:resumed]:
        _fail("case 3: a frame was admitted before the bridge answered")
    if _wait(a, FRAME, 20, resumed) < 0:
        _fail("case 3: unauthenticated coupling did not resume after the answer")
    print("OK: case 3 — unkeyed rebirth: held until the bridge answered, then coupled again")
    soc.shutdown()


def main():
    case_keyed_rebirth()
    case_both_reborn()
    case_unkeyed_rebirth()
    print("=== rebirth fail-closed gate PASSED — a reborn fieldsyncd holds until answered ===")


if __name__ == "__main__":
    main()
