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
VM 2 boots with NO grant: `hub tools` is refused by the egress grant, and the door never
  sees a connection.

Revert-confirm: remove the allow-list check in nats_connector.py's _handle and case c fails
(the downstream is called).

Run: make ci-smoke-hub-guest
"""
import asyncio
import json
import os
import re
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

    def __init__(self):
        self.calls = []

    async def list_tools(self):
        return NS(tools=[NS(name=n, description=n, inputSchema={"type": "object"})
                         for n in ("echo", "secret", "send", "grant")])

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        return NS(content=[NS(type="text", text=json.dumps({"tool": name, "heard": arguments}))], isError=False)


class DoorThread:
    """The hub and its door on their own event loop (the ledger's sqlite handle stays on it)."""

    def __init__(self, db):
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
        self.hub = hub.Hub({"fake": self.down}, hub.Policy(
            {"fake.echo": "allow", "fake.secret": "allow", "fake.send": "ask", "fake.grant": "deny"}), self.led)
        await self.hub.refresh()
        self.door = GuestDoor(self.hub, {"name": NAME, "port": 0,
                                         "allow": ["fake.echo", "fake.send", "fake.grant"]})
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


def fail(msg, text=""):
    print(f"FAIL: {msg}")
    if text:
        print("--- guest output ---")
        print(text)
    sys.exit(1)


def hub_cmd(vm, port, rest):
    line = f"hub @10.0.2.2:{port} {rest}"
    return vm._collect([line], 45, repr(line)).replace("\r", "")


def has_line(text, pattern):
    return re.search(pattern, text, re.M) is not None


def main():
    tmp = tempfile.mkdtemp(prefix="qos-hub-guest-")
    d = DoorThread(os.path.join(tmp, "pb.db"))
    port = d.door.port
    other = port + 1 if port < 65535 else port - 1
    print(f"hub door on 127.0.0.1:{port} (the guest's 10.0.2.2:{port})")

    # ---- VM 1: the grant names only the door ----
    vm = QosVM()
    try:
        vm.boot(timeout=45, egress=f"egress=ttl=600;bytes=4194304;allow=10.0.2.2:{port}/tcp;listen=")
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
    d.stop()
    print("=== hub guest door gate PASSED — the guest's one way out is the hub's policy ===")


if __name__ == "__main__":
    main()
