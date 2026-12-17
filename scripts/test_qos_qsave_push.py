#!/usr/bin/env python3
"""ADR-0034 slice 2 gate: a guest seals a save with a key from its host and gets it off the
machine through the hub, and back.

No key is typed and none is on the serial line: the kernel is booted with `save_key=`, keeps
it in ring 0, and hands /bin/qsave a key derived for the citizen "qsave". The sealed blob goes
through the hub's keyed guest door to the real `saves` connector (tools/qos-hub/qos_saves.py,
run by the real cli_connector), which keeps ciphertext only, by content address.

VM 1 (hub_key, save_key K, egress to the door):
  a. `netrun /bin/qsave push /docs/hello.txt` reports an id. The host holds exactly that file;
     its SHA-256 is the id; and the INDEPENDENT Python implementation, deriving the citizen key
     itself from K, opens it to rootfs/docs/hello.txt byte for byte.
  b. neither K nor the derived key is in the console log, and the ledger names guest:<vm>/qsave.
  c. plain `run /bin/qsave push` (nothing lent): refused in the guest, nothing stored.
  d. `pull <id>` opens it in the guest: the plaintext hash is the file's.
  e. the stored file is changed on the host: pull is refused (the store notices on read).
  f. a save sealed under ANOTHER key is put by the host: pull says authentication.
  g. a lying store: a door that returns other bytes for an id. The guest checks the content
     address itself and refuses before any decryption.
VM 2 (a later boot, the same K): pull opens the save. This is the restore path: the key did
  not come from the first boot's memory.
VM 3 (no save_key): push and pull both stop with "no save key from the host"; nothing leaves.

Revert-confirm: make the kernel hand out the host's save_key itself (savekey_for ignores the
derivation) and case a fails (the host's independent derivation no longer opens the blob).
Remove the content-address check from cmd_pull and case g fails.

Run: make ci-smoke-qsave-push
"""
import asyncio
import hashlib
import hmac
import json
import os
import re
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "tools", "qos-hub"))
sys.path.insert(0, os.path.join(ROOT, "tools", "provider-broker"))

import provider_broker as pb          # noqa: E402
import qos_hub as hub                 # noqa: E402
import qsave_check                    # noqa: E402
import qos_saves                      # noqa: E402
from cli_connector import CliSession  # noqa: E402
from guest_door import GuestDoor  # noqa: E402
from qos_bridge import QosVM          # noqa: E402

NAME = "gate-vm"
PLAIN = os.path.join(ROOT, "rootfs", "docs", "hello.txt")


def citizen_key(save_key: bytes, citizen: str) -> bytes:
    """What the kernel hands a citizen (kernel/src/hubkey.c savekey_for), computed here from
    the specification, not from the kernel's code."""
    return hmac.new(save_key, b"qos-save-v1\n" + citizen.encode(), hashlib.sha256).digest()


class DoorThread:
    """The real hub, the real saves connector and a keyed door, on their own event loop."""

    def __init__(self, db, key_file, store, lie=False):
        self.db, self.key_file, self.store, self.lie = db, key_file, store, lie
        self.lies = 0
        self.loop = asyncio.new_event_loop()
        self.ready = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()
        if not self.ready.wait(15):
            raise RuntimeError("the hub door did not start")

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._start())
        self.ready.set()
        self.loop.run_forever()

    async def _start(self):
        with open(os.path.join(ROOT, "tools", "qos-hub", "hub.example.json")) as f:
            example = json.load(f)
        spec = example["servers"]["saves"]["cli"]          # the shipped connector config, verbatim
        spec["binary"] = [sys.executable, os.path.join(ROOT, "tools", "qos-hub", "qos_saves.py")]
        spec["cwd"] = self.store
        self.led = hub.HubLedger(self.db)
        self.led.broker.set_envelope(pb.Envelope(1, 1, ["storage"], 3600))
        policy = {k: v for k, v in example["policy"].items() if k.startswith("saves.")}
        self.hub = hub.Hub({"saves": CliSession(spec)}, hub.Policy(policy), self.led)
        await self.hub.refresh()
        self.door = GuestDoor(self.hub, {"name": NAME, "port": 0, "key_file": self.key_file, "max_reply": 8192,
                                         "citizens": {"qsave": ["saves.put", "saves.get"]}})
        if self.lie:
            honest = self.door.call

            async def lying(tool, body, citizen=None):
                outcome, text = await honest(tool, body, citizen)
                if tool == "saves.get" and outcome == "ok":
                    m = re.search(r"[0-9a-f]{128,}", text)       # the blob, inside the connector's JSON
                    blob = bytearray(bytes.fromhex(m.group(0)))
                    blob[-1] ^= 0x01                         # still a well-formed QSAV1 blob
                    text = text[:m.start()] + blob.hex() + text[m.end():]
                    self.lies += 1
                return outcome, text
            self.door.call = lying
        await self.door.start()

    def ask(self, fn):
        async def go():
            return fn()
        return asyncio.run_coroutine_threadsafe(go(), self.loop).result(10)

    def stop(self):
        asyncio.run_coroutine_threadsafe(self.door.stop(), self.loop).result(10)
        self.loop.call_soon_threadsafe(self.loop.stop)


def fail(msg, text=""):
    print(f"FAIL: {msg}")
    if text:
        print("--- guest output ---")
        print(text)
    sys.exit(1)


def shell(vm, line):
    return vm._collect([line], 90, repr(line)).replace("\r", "")


def said(text, pattern):
    """A line a program printed (the kernel prefixes those with [user pid=...])."""
    m = re.search(r"^\[user pid=[0-9A-F]+\] " + pattern + r"$", text, re.M)
    return m


def saves(store):
    return sorted(f for f in os.listdir(store) if f.endswith(".qsav")) if os.path.isdir(store) else []


def main():
    tmp = tempfile.mkdtemp(prefix="qos-qsave-push-")
    store = os.path.join(tmp, "offsite")
    os.makedirs(store, mode=0o700)
    hub_key, save_key = os.urandom(32), os.urandom(32)
    key_file = os.path.join(tmp, "door.key")
    with open(key_file, "w") as f:
        f.write(hub_key.hex() + "\n")
    os.chmod(key_file, 0o600)
    d = DoorThread(os.path.join(tmp, "pb.db"), key_file, store)
    liar = DoorThread(os.path.join(tmp, "pb-liar.db"), key_file, store, lie=True)
    port, lport = d.door.port, liar.door.port
    grant = f"egress=ttl=900;bytes=4194304;allow=10.0.2.2:{port}/tcp,10.0.2.2:{lport}/tcp;listen="
    keys = f"hub_key={hub_key.hex()} save_key={save_key.hex()}"
    with open(PLAIN, "rb") as f:
        plain = f.read()
    want_sha = hashlib.sha256(plain).hexdigest()
    mine = citizen_key(save_key, "qsave")
    print(f"hub door on 127.0.0.1:{port}, a lying one on {lport}; off-site directory {store}")

    vm = QosVM()
    try:
        vm.boot(timeout=45, egress=grant, append_extra=keys)
        vm.await_network(20)
        if "SAVE: host save key set" not in vm._log_text():
            fail("VM 1: the kernel did not take save_key= from the command line", vm._log_text()[-800:])

        t = shell(vm, f"netrun /bin/qsave push @10.0.2.2:{port} /docs/hello.txt")
        m = said(t, r"QSAVE: pushed ([0-9a-f]{64})")
        if not m or "exited (code 0)" not in t:
            fail("a: push did not report an id", t)
        sid = m.group(1)
        if saves(store) != [sid + ".qsav"]:
            fail(f"a: the off-site directory does not hold exactly that save: {saves(store)}", t)
        with open(os.path.join(store, sid + ".qsav"), "rb") as f:
            blob = f.read()
        if hashlib.sha256(blob).hexdigest() != sid:
            fail("a: the id is not the SHA-256 of what was stored")
        try:
            opened = qsave_check.open_blob(blob, mine)
        except Exception as e:                                   # noqa: BLE001
            fail(f"a: the independent implementation cannot open the save with the derived key: {e}")
        if opened != plain or plain in blob:
            fail("a: the save does not open to the file, or holds it in the clear")
        try:
            qsave_check.open_blob(blob, save_key)
            fail("a: the save opens with the HOST key itself: the kernel handed it out underived")
        except SystemExit:
            raise
        except Exception:                                        # noqa: BLE001
            pass
        print(f"OK: a — pushed {sid[:16]}…: stored by hash, ciphertext only, opens to the file "
              "with the key derived for qsave")

        log = vm._log_text()
        for secret, what in ((save_key.hex(), "the host save key"), (mine.hex(), "the citizen's save key"),
                             (hub_key.hex(), "the door key")):
            if secret in log:
                fail(f"b: {what} is in the console log")
        who = d.ask(lambda: {e["identity"] for e in d.led.broker.ledger(limit=500)["events"]
                             if e["event"] == "hub_guest_cmd"})
        if who != {f"{NAME}/qsave"}:
            fail(f"b: the ledger does not name the qsave citizen: {who}")
        print(f"OK: b — no key on the console; the ledger names {NAME}/qsave")

        t = shell(vm, f"run /bin/qsave push @10.0.2.2:{port} /docs/hello.txt")
        if not said(t, r"QSAVE: no network capability \(start it with netrun\)") or len(saves(store)) != 1:
            fail("c: a program that was lent nothing pushed a save", t)
        print("OK: c — plain run: refused in the guest, nothing stored")

        t = shell(vm, f"netrun /bin/qsave pull @10.0.2.2:{port} {sid}")
        if not (said(t, rf"QSAVE: pulled ok len={len(plain)}") and said(t, rf"QSAVE: pt-sha256 {want_sha}")):
            fail("d: pull did not open the save to the file", t)
        print("OK: d — pulled and opened in the guest: the plaintext hash is the file's")

        path = os.path.join(store, sid + ".qsav")
        os.chmod(path, 0o600)
        with open(path, "wb") as f:
            f.write(blob[:-1] + bytes([blob[-1] ^ 1]))
        t = shell(vm, f"netrun /bin/qsave pull @10.0.2.2:{port} {sid}")
        if said(t, r"QSAVE: pulled ok.*") or not said(t, r"QSAVE: pull FAILED \(store: refused: the stored bytes no longer match.*"):
            fail("e: a save changed on the host was not refused", t)
        with open(path, "wb") as f:
            f.write(blob)
        print("OK: e — the stored file was changed: the store refuses to serve it")

        other = qsave_check.seal(os.urandom(32), b"sealed for another machine", os.urandom(16))
        oid, _new = qos_saves.put(store, "other", other, 8192, 500)
        t = shell(vm, f"netrun /bin/qsave pull @10.0.2.2:{port} {oid}")
        if not said(t, r"QSAVE: pull FAILED \(authentication: not sealed with this machine's key\)"):
            fail("f: a save sealed under another key was not refused as unauthentic", t)
        print("OK: f — a save sealed under another key: authentication refused")

        t = shell(vm, f"netrun /bin/qsave pull @10.0.2.2:{lport} {sid}")
        if liar.lies != 1:
            fail("g: the lying door never lied (the case proved nothing)", t)
        if not said(t, r"QSAVE: pull FAILED \(the store returned other bytes than the id names\)"):
            fail("g: the guest accepted bytes that are not what the id names", t)
        print("OK: g — a store that returns other bytes is caught by the guest's own hash")
    finally:
        vm.shutdown()

    vm2 = QosVM()
    try:
        vm2.boot(timeout=45, egress=grant, append_extra=keys)
        vm2.await_network(20)
        t = shell(vm2, f"netrun /bin/qsave pull @10.0.2.2:{port} {sid}")
        if not (said(t, rf"QSAVE: pulled ok len={len(plain)}") and said(t, rf"QSAVE: pt-sha256 {want_sha}")):
            fail("VM 2: a later boot with the same save_key could not open the save", t)
        print("OK: VM 2 — a later boot with the same save_key restores the save")
    finally:
        vm2.shutdown()

    vm3 = QosVM()
    try:
        vm3.boot(timeout=45, egress=grant, append_extra=f"hub_key={hub_key.hex()}")
        vm3.await_network(20)
        before = saves(store)
        for line in (f"netrun /bin/qsave push @10.0.2.2:{port} /docs/hello.txt",
                     f"netrun /bin/qsave pull @10.0.2.2:{port} {sid}"):
            t = shell(vm3, line)
            if not said(t, r"QSAVE: no save key from the host \(boot with save_key=\)"):
                fail("VM 3: without save_key= the tool did not stop", t)
        if saves(store) != before:
            fail("VM 3: something was stored by a guest with no save key")
        print("OK: VM 3 — no save_key: nothing is sealed, nothing leaves")
    finally:
        vm3.shutdown()

    d.stop()
    liar.stop()
    print("=== qsave push gate PASSED — sealed in the guest, stored by hash, restored on a later boot ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
