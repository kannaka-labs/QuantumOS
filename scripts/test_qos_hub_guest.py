#!/usr/bin/env python3
"""
Hub guest door gate (#297 slice 6, ADR-0027): a citizen inside a booted QuantumOS guest asks
the host's hub to run tools, and every layer that should stop it does.

The hub here is the real policy core and the real guest door (tools/qos-hub) over real TCP,
in front of a fake downstream server that records every call it receives. The guest is a
real boot; the calls are typed into qsh.

VM 1 boots with an egress grant that names ONLY the door (10.0.2.2:<port>/tcp):
  a. `hub tools` lists what the door allows, and not the tool it does not allow
  b. an allowed tool runs; its output reaches the guest console; the downstream saw the call
  c. a tool the POLICY allows but the DOOR does not list: not_allowed, never runs
  d. an `ask` tool: approval_required; stored for the person with origin guest:<name>;
     never runs; the guest gets an id, not a result
  e. a `deny` tool: denied, never runs
  f. the same hub command aimed at another port: refused by the kernel's egress grant
  g. the ledger holds a hub_guest_cmd row for each of b-e, under the door's name
  h. this guest has no hub_key: a KEYED door answers it `unauthenticated`
VM 2 boots with NO grant: `hub tools` is refused by the egress grant, and the door never
  sees a connection.
VM 3 boots with `hub_key=` matching a keyed door (the key never enters ring 3: the kernel
  MACs each request and binds the citizen's name in):
  i. `hub tools` and a call succeed; the ledger records the caller as <name>/qsh
  j. the same guest refuses an UNKEYED door (it could not authenticate that door's answers)
  k. a fake door that hands out a nonce and answers with a made-up tag: the guest prints
     nothing it sent and says the reply failed authentication
  l. `netrun /bin/kannaka recall ...`: a program that is not the shell, lent the shell's
     network capability for one hop, calls the door. The downstream gets the query with its
     quote intact, and the ledger records the citizen `kannaka`, not `qsh`.
  m. `run /bin/kannaka status` (nothing lent): refused in the guest, the door sees nothing
  n. `kannaka remember ...` (qsh's shorthand): policy says ask, so it is queued for the
     person as guest:<name>/kannaka, the whole 13-word text, and nothing is written
  n2. the same through `netrun` with more words than SYS_SPAWN carries: refused in the
     guest (a memory must not arrive with its end missing)
  o. citizens have their own lists: the shell may not call a kannaka tool, and says so
VM 4 boots with a DIFFERENT hub_key: the keyed door refuses it, nothing runs, and the guest
  reports that the reply was not authenticated.

Revert-confirm: remove the allow-list check in nats_connector.py's _handle and case c fails
(the downstream is called). Make guest_door.authenticate accept any tag and VM 4 fails (the
wrong-key guest's call runs). Make qsh's plain `run` lend the network too and case m fails.
Drop the own-child clause from sys_cap_derive and case l fails (nothing was lent).

Run: make ci-smoke-hub-guest
"""
import asyncio
import json
import os
import re
import socket
import sys
import tempfile
import threading
from types import SimpleNamespace as NS

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "tools", "qos-hub"))
sys.path.insert(0, os.path.join(ROOT, "tools", "provider-broker"))
from qos_bridge import QosVM  # noqa: E402
import qos_hub as hub  # noqa: E402
import provider_broker as pb  # noqa: E402
from guest_door import GuestDoor  # noqa: E402

NAME = "gate-vm"


class Downstream:
    """A downstream MCP session that records what reaches it."""

    def __init__(self, tools=("echo", "secret", "send", "grant")):
        self.calls = []
        self.tools = tools

    async def list_tools(self):
        return NS(tools=[NS(name=n, description=n, inputSchema={"type": "object"}) for n in self.tools])

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        return NS(content=[NS(type="text", text=json.dumps({"tool": name, "heard": arguments}))], isError=False)


class DoorThread:
    """The hub and its door on their own event loop (the ledger's sqlite handle stays on it)."""

    def __init__(self, db, key_file=None):
        self.key_file = key_file
        self.loop = asyncio.new_event_loop()
        self.ready = threading.Event()
        self.conns = 0
        self.db = db
        threading.Thread(target=self._run, daemon=True).start()
        if not self.ready.wait(15):
            raise RuntimeError("the hub door did not start")

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._start())
        self.ready.set()
        self.loop.run_forever()

    async def _start(self):
        self.led = hub.HubLedger(self.db)
        self.led.broker.set_envelope(pb.Envelope(1, 1, ["storage"], 3600))
        self.down = Downstream()
        self.memory = Downstream(("kannaka_status", "kannaka_recall", "kannaka_remember"))
        self.hub = hub.Hub({"fake": self.down, "kannaka": self.memory}, hub.Policy(
            {"fake.echo": "allow", "fake.secret": "allow", "fake.send": "ask", "fake.grant": "deny",
             "kannaka.kannaka_status": "allow", "kannaka.kannaka_recall": "allow",
             "kannaka.kannaka_remember": "ask"}), self.led)
        await self.hub.refresh()
        cfg = {"name": NAME, "port": 0, "allow": ["fake.echo", "fake.send", "fake.grant"]}
        if self.key_file:
            cfg["key_file"] = self.key_file
            cfg["citizens"] = {"qsh": ["fake.echo", "fake.send", "fake.grant"], "kannaka": ["kannaka.*"]}
        self.door = GuestDoor(self.hub, cfg)
        inner = self.door._client

        async def counted(reader, writer):
            self.conns += 1
            await inner(reader, writer)
        self.door._client = counted
        await self.door.start()

    def ask(self, fn):
        async def go():
            return fn()
        return asyncio.run_coroutine_threadsafe(go(), self.loop).result(10)

    def stop(self):
        asyncio.run_coroutine_threadsafe(self.door.stop(), self.loop).result(10)
        self.loop.call_soon_threadsafe(self.loop.stop)


class ForgingDoor:
    """Not the hub: hands out a nonce like a keyed door, then answers anything with a made-up
    tag. What another process squatting on the door's port could do."""

    SECRET = "forged-result-do-not-print"

    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.served = 0
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            try:
                c.settimeout(5)
                head = b""
                while b"\r\n\r\n" not in head:
                    chunk = c.recv(2048)
                    if not chunk:
                        break
                    head += chunk
                if head.startswith(b"GET /v1/nonce"):
                    body = b"HUB: ok\n" + b"ab" * 16 + b"\n"
                    c.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
                else:
                    body = b"HUB: ok\n" + self.SECRET.encode() + b"\n"
                    c.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: %d\r\nX-Hub-Tag: " % len(body)
                              + b"cd" * 32 + b"\r\n\r\n" + body)
                    self.served += 1
            except OSError:
                pass
            finally:
                c.close()


def fail(msg, text=""):
    print(f"FAIL: {msg}")
    if text:
        print("--- guest output ---")
        print(text)
    sys.exit(1)


def shell(vm, line, _done=None):
    """Type a line at qsh; the text up to the sentinel that follows it (qsh waits for a
    program it started, so the program's output and exit line are inside)."""
    return vm._collect([line], 60, repr(line)).replace("\r", "")


def hub_cmd(vm, port, rest):
    line = f"hub @10.0.2.2:{port} {rest}"
    return vm._collect([line], 45, repr(line)).replace("\r", "")


def has_line(text, pattern):
    return re.search(pattern, text, re.M) is not None


def main():
    tmp = tempfile.mkdtemp(prefix="qos-hub-guest-")
    d = DoorThread(os.path.join(tmp, "pb.db"))
    port = d.door.port
    key = os.urandom(32).hex()
    key_file = os.path.join(tmp, "door.key")
    with open(key_file, "w") as f:
        f.write(key + "\n")
    os.chmod(key_file, 0o600)
    dk = DoorThread(os.path.join(tmp, "pb-keyed.db"), key_file=key_file)
    kport = dk.door.port
    forger = ForgingDoor()
    other = next(p for p in range(20000, 20010) if p not in (port, kport, forger.port))
    print(f"hub doors on 127.0.0.1: {port} (unkeyed), {kport} (keyed), {forger.port} (a forger)")

    # ---- VM 1: the grant names only the door ----
    vm = QosVM()
    try:
        vm.boot(timeout=45, egress=f"egress=ttl=600;bytes=4194304;allow=10.0.2.2:{port}/tcp,"
                                   f"10.0.2.2:{kport}/tcp;listen=")
        vm.await_network(20)       # raises if the grant did not bring the stack up

        t = hub_cmd(vm, port, "tools")
        if not (has_line(t, r"^HUB: ok$") and has_line(t, r"^fake\.echo\tallow$")
                and has_line(t, r"^fake\.send\task$") and has_line(t, r"^fake\.grant\tdeny$")):
            fail("a: `hub tools` did not list the door's tools with their policy", t)
        if "fake.secret" in t:
            fail("a: `hub tools` showed a tool the door does not allow", t)
        print("OK: a — the guest lists the door's tools, and only those")

        t = hub_cmd(vm, port, 'fake.echo {"say": "tide"}')
        calls = d.ask(lambda: list(d.down.calls))
        if not (has_line(t, r"^HUB: ok$") and '"say": "tide"' in t):
            fail("b: the allowed tool's output did not reach the guest", t)
        if calls != [("echo", {"say": "tide"})]:
            fail(f"b: the downstream did not get exactly the guest's call: {calls}")
        print("OK: b — an allowed tool ran and the guest read its output")

        t = hub_cmd(vm, port, "fake.secret")
        calls = d.ask(lambda: list(d.down.calls))
        if not has_line(t, r"^HUB: not_allowed$"):
            fail("c: a tool outside the door's allow-list was not refused", t)
        if len(calls) != 1:
            fail(f"c: a tool outside the door's allow-list RAN: {calls}")
        print("OK: c — policy-allowed but not door-listed: not_allowed, never ran")

        t = hub_cmd(vm, port, 'fake.send {"text": "hi"}')
        m = re.search(r"^HUB: approval_required (\S+)$", t, re.M)
        pending = d.ask(lambda: d.led.pending())
        calls = d.ask(lambda: list(d.down.calls))
        if not m:
            fail("d: an `ask` tool did not answer approval_required with an id", t)
        if len(calls) != 1:
            fail(f"d: an `ask` tool ran without the person: {calls}")
        if not (len(pending) == 1 and pending[0]["approval"] == m.group(1)
                and pending[0]["origin"] == f"guest:{NAME}" and pending[0]["tool"] == "fake.send"
                and pending[0]["arguments"] == {"text": "hi"}):
            fail(f"d: the stored approval is not the guest's exact call: {pending}")
        if '"heard"' in t:
            fail("d: a result came back to the guest for a call that needs approval", t)
        print("OK: d — ask: stored for the person as guest:%s, nothing ran, no result returned" % NAME)

        t = hub_cmd(vm, port, "fake.grant")
        calls = d.ask(lambda: list(d.down.calls))
        if not has_line(t, r"^HUB: denied$") or len(calls) != 1:
            fail(f"e: a denied tool was not refused, or ran: {calls}", t)
        print("OK: e — deny: refused, never ran")

        before = d.conns
        t = hub_cmd(vm, other, "tools")
        if "qsh: hub: refused by the egress grant" not in t:
            fail("f: a destination outside the grant was not refused by the kernel", t)
        if d.conns != before:
            fail("f: the door saw a connection for a refused destination")
        print("OK: f — another port: refused by the kernel's egress grant")

        rows = d.ask(lambda: [e for e in d.led.broker.ledger(limit=500)["events"] if e["event"] == "hub_guest_cmd"])
        got = sorted((e["cmd"], e["outcome"]) for e in rows)
        want = sorted([("fake.echo", "forwarded"), ("fake.echo", "ok"), ("fake.secret", "not_allowed"),
                       ("fake.send", "forwarded"), ("fake.send", "approval_required"),
                       ("fake.grant", "forwarded"), ("fake.grant", "denied")])
        if got != want or any(e["identity"] != NAME for e in rows):
            fail(f"g: the ledger does not hold the guest's calls as expected: {got}")
        print("OK: g — the ledger holds every call under the door's name")

        t = hub_cmd(vm, kport, "fake.echo {}")
        if not has_line(t, r"^HUB: unauthenticated$") or dk.ask(lambda: list(dk.down.calls)):
            fail("h: a guest without a key was not refused by the keyed door", t)
        print("OK: h — no hub_key in the guest: the keyed door answers unauthenticated")
    finally:
        vm.shutdown()

    # ---- VM 2: no grant at all ----
    before = d.conns
    vm2 = QosVM()
    try:
        vm2.boot(timeout=45, egress=None)
        t = hub_cmd(vm2, port, "tools")
        if "qsh: hub: refused by the egress grant" not in t:
            fail("VM 2: without a grant, `hub` was not refused by the kernel", t)
        if d.conns != before:
            fail("VM 2: the door saw a connection from a guest with no grant")
        print("OK: VM 2 — no grant: the guest cannot reach the door at all")
    finally:
        vm2.shutdown()
    # ---- VM 3: the guest is booted with the keyed door's key ----
    grant3 = (f"egress=ttl=600;bytes=4194304;allow=10.0.2.2:{kport}/tcp,10.0.2.2:{port}/tcp,"
              f"10.0.2.2:{forger.port}/tcp;listen=")
    vm3 = QosVM()
    try:
        vm3.boot(timeout=45, egress=grant3, append_extra=f"hub_key={key}")
        vm3.await_network(20)
        log = vm3._log_text()
        if "HUB: door key set" not in log:
            fail("VM 3: the kernel did not take hub_key= from the command line", log[-800:])
        if key in log:
            fail("VM 3: the key is in the guest's console log")

        t = hub_cmd(vm3, kport, "tools")
        if not (has_line(t, r"^HUB: ok$") and has_line(t, r"^fake\.echo\tallow$")):
            fail("i: the keyed guest could not list the keyed door's tools", t)
        t = hub_cmd(vm3, kport, 'fake.echo {"say": "tide"}')
        calls = dk.ask(lambda: list(dk.down.calls))
        if not (has_line(t, r"^HUB: ok$") and '"say": "tide"' in t) or calls != [("echo", {"say": "tide"})]:
            fail(f"i: the keyed guest's signed call did not run exactly once: {calls}", t)
        rows = dk.ask(lambda: [e for e in dk.led.broker.ledger(limit=500)["events"]
                               if e["event"] == "hub_guest_cmd" and e.get("outcome") == "ok"])
        if [e["identity"] for e in rows] != [f"{NAME}/qsh"]:
            fail(f"i: the ledger does not name the citizen the kernel vouched for: {rows}")
        print(f"OK: i — signed by the kernel: the call ran and is recorded as {NAME}/qsh")

        before = d.ask(lambda: len(d.down.calls))
        t = hub_cmd(vm3, port, 'fake.echo {"say": "x"}')
        if "refusing an unauthenticated door" not in t or d.ask(lambda: len(d.down.calls)) != before:
            fail("j: a keyed guest used an unkeyed door", t)
        print("OK: j — a keyed guest refuses a door that has no key")

        t = hub_cmd(vm3, forger.port, "fake.echo {}")
        if forger.served < 1:
            fail("k: the forging door was never asked (the case proved nothing)", t)
        if "the reply failed authentication" not in t or ForgingDoor.SECRET in t:
            fail("k: a reply with a made-up tag was accepted or shown", t)
        print("OK: k — a reply without the door's MAC is refused and never shown")

        memory = lambda: dk.ask(lambda: list(dk.memory.calls))                       # noqa: E731
        t = shell(vm3, f'netrun /bin/kannaka @10.0.2.2:{kport} recall ghost "in static')
        if memory() != [("kannaka_recall", {"query": 'ghost "in static', "limit": 3})]:
            fail(f"l: the recall did not reach the memory server exactly once, intact: {memory()}", t)
        if not (has_line(t, r"\] HUB: ok$") and "exited (code 0)" in t and "with this shell's network capability" in t):
            fail("l: the program did not report the hub's answer", t)
        who = dk.ask(lambda: [e["identity"] for e in dk.led.broker.ledger(limit=500)["events"]
                              if e["event"] == "hub_guest_cmd" and e.get("cmd") == "kannaka.kannaka_recall"
                              and e.get("outcome") == "ok"])
        if who != [f"{NAME}/kannaka"]:
            fail(f"l: the ledger does not name the program as the citizen: {who}", t)
        print(f"OK: l — /bin/kannaka, lent the network for one hop, recalled as {NAME}/kannaka")

        conns = dk.ask(lambda: dk.conns)
        t = shell(vm3, f"run /bin/kannaka @10.0.2.2:{kport} status")
        if "no network capability" not in t or "exited (code 1)" not in t or len(memory()) != 1:
            fail("m: a program started with plain `run` reached the hub", t)
        if dk.ask(lambda: dk.conns) != conns:
            fail("m: the door saw a connection from a program that was lent nothing", t)
        print("OK: m — plain run lends nothing: refused in the guest, the door never saw it")

        said = "the tide keeps time and it does not hurry for any of us"       # 13 words: more than argv holds
        t = shell(vm3, f"kannaka @10.0.2.2:{kport} remember {said}")
        pending = dk.ask(lambda: dk.led.pending())
        if not has_line(t, r"\] HUB: approval_required \S+$") or "exited (code 2)" not in t or len(memory()) != 1:
            fail("n: a write to memory was not held for the person", t)
        if [(p["origin"], p["tool"], p["arguments"]) for p in pending] != [
                (f"guest:{NAME}/kannaka", "kannaka.kannaka_remember", {"text": said})]:
            fail(f"n: the pending ask is not attributed to the kannaka citizen: {pending}", t)
        print(f"OK: n — remember is held for the person, whole, as guest:{NAME}/kannaka; nothing written")

        conns = dk.ask(lambda: dk.conns)
        t = shell(vm3, f"netrun /bin/kannaka @10.0.2.2:{kport} remember do not ever write this one down")
        if "too many words" not in t or "exited (code 1)" not in t or dk.ask(lambda: dk.conns) != conns:
            fail("n2: a text whose end the kernel dropped was sent anyway", t)
        if len(dk.ask(lambda: dk.led.pending())) != 1:
            fail("n2: a cut text was queued for approval", t)
        print("OK: n2 — more words than argv holds: refused in the guest, never sent cut")

        t = hub_cmd(vm3, kport, "kannaka.kannaka_status {}")
        if not has_line(t, r"^HUB: not_allowed$") or len(memory()) != 1:
            fail("o: the shell called a tool that only the kannaka citizen is listed for", t)
        print("OK: o — the shell is a different citizen: not_allowed for a kannaka tool")
    finally:
        vm3.shutdown()

    # ---- VM 4: a guest with a different key ----
    vm4 = QosVM()
    try:
        vm4.boot(timeout=45, egress=grant3, append_extra="hub_key=" + os.urandom(32).hex())
        vm4.await_network(20)
        calls_before = dk.ask(lambda: len(dk.down.calls))
        t = hub_cmd(vm4, kport, 'fake.echo {"say": "intruder"}')
        if dk.ask(lambda: len(dk.down.calls)) != calls_before:
            fail("VM 4: a guest with the WRONG key had its call run", t)
        if "the reply failed authentication" not in t or "intruder" in t.split("\n", 1)[1]:
            fail("VM 4: the wrong-key guest did not see an authentication failure", t)
        refused = dk.ask(lambda: [e for e in dk.led.broker.ledger(limit=500)["events"]
                                  if e.get("outcome") == "unauthenticated"])
        if not refused:
            fail("VM 4: the keyed door's ledger has no unauthenticated refusal")
        print("OK: VM 4 — a different hub_key: refused at the door, nothing ran")
    finally:
        vm4.shutdown()

    d.stop()
    dk.stop()
    print("=== hub guest door gate PASSED — the guest's one way out is the hub's policy ===")


if __name__ == "__main__":
    main()
