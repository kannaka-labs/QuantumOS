"""Tests for the hub's guest door (#297 slice 6): real TCP on loopback, a fake downstream server."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import qos_hub as hub  # noqa: E402
import provider_broker as pb  # noqa: E402
from guest_door import GuestDoor, MAX_BODY  # noqa: E402
from nats_connector import ConfigError  # noqa: E402


class FakeSession:
    def __init__(self, tools):
        self.tools, self.calls = tools, []

    async def list_tools(self):
        return NS(tools=[NS(name=n, description=f"{n} tool", inputSchema={"type": "object"}) for n in self.tools])

    def validate(self, name, arguments):
        if "bad" in arguments:
            raise ValueError("bad argument")

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        if name == "big":
            return NS(content=[NS(type="text", text="x" * 5000)], isError=False)
        if name == "odd":
            return NS(content=[NS(type="text", text="caf\u00e9 \x07 bell\r\nline two")], isError=False)
        return NS(content=[NS(type="text", text=json.dumps({"did": name, **arguments}))], isError=False)


def make(tmp_path, **guest):
    led = hub.HubLedger(str(tmp_path / "pb.db"))
    led.broker.set_envelope(pb.Envelope(1, 1, ["storage"], 3600))
    k = FakeSession(["status", "recall", "send", "grant", "big", "odd"])
    h = hub.Hub({"k": k}, hub.Policy({"k.status": "allow", "k.recall": "allow", "k.big": "allow", "k.odd": "allow",
                                      "k.send": "ask", "k.grant": "deny"}), led)
    asyncio.run(h.refresh())
    cfg = {"name": "qos-dev", "port": 0, "allow": ["k.status", "k.send", "k.grant", "k.big", "k.odd"], **guest}
    return GuestDoor(h, cfg), h, k, led


def events(led, what="hub_guest_cmd"):
    return [e for e in led.broker.ledger(limit=500)["events"] if e["event"] == what]


async def http(door, raw: bytes) -> tuple[int, str]:
    r, w = await asyncio.open_connection("127.0.0.1", door.port)
    w.write(raw)
    await w.drain()
    data = await r.read()
    w.close()
    head, _, body = data.partition(b"\r\n\r\n")
    return int(head.split(b" ")[1]), body.decode("ascii")


def post(tool: str, body: bytes = b"") -> bytes:
    return f"POST /v1/call/{tool} HTTP/1.0\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body


def run(door, *raws):
    async def go():
        await door.start()
        try:
            return [await http(door, raw) for raw in raws]
        finally:
            await door.stop()
    return asyncio.run(go())


def test_an_allowed_tool_runs_and_the_guest_reads_its_output(tmp_path):
    door, _h, k, led = make(tmp_path)
    [(status, body)] = run(door, post("k.status", b'{"q": "tide"}'))
    assert status == 200
    assert body.startswith("HUB: ok\n")
    assert '"did": "status"' in body and '"q": "tide"' in body
    assert k.calls == [("status", {"q": "tide"})]
    outcomes = [e["outcome"] for e in events(led)]
    assert sorted(outcomes) == ["forwarded", "ok"]
    assert all(e["identity"] == "qos-dev" for e in events(led))


def test_an_empty_body_means_no_arguments(tmp_path):
    door, _h, k, _led = make(tmp_path)
    [(status, _body)] = run(door, post("k.status"))
    assert status == 200 and k.calls == [("status", {})]


def test_a_tool_outside_the_door_allow_list_never_runs_even_if_the_policy_allows_it(tmp_path):
    door, _h, k, led = make(tmp_path)
    [(status, body)] = run(door, post("k.recall", b"{}"))        # policy: allow; door: not listed
    assert status == 403 and body.startswith("HUB: not_allowed\n")
    assert k.calls == []
    assert [e["outcome"] for e in events(led)] == ["not_allowed"]


def test_the_allow_list_is_empty_by_default(tmp_path):
    door, _h, k, _led = make(tmp_path, allow=[])
    (s1, b1), (s2, b2) = run(door, post("k.status"), b"GET /v1/tools HTTP/1.0\r\n\r\n")
    assert s1 == 403 and b1.startswith("HUB: not_allowed\n") and k.calls == []
    assert s2 == 200 and "allows no tool" in b2


def test_ask_is_stored_for_the_person_with_the_guest_as_origin_and_no_result_comes_back(tmp_path):
    door, _h, k, led = make(tmp_path)
    [(status, body)] = run(door, post("k.send", b'{"text": "hi"}'))
    assert status == 202
    first = body.split("\n", 1)[0]
    assert first.startswith("HUB: approval_required ")
    aid = first.split(" ")[2]
    assert k.calls == []                                           # nothing ran
    [item] = led.pending()
    assert item["approval"] == aid and item["origin"] == "guest:qos-dev"
    assert item["tool"] == "k.send" and item["arguments"] == {"text": "hi"}


def test_deny_is_refused(tmp_path):
    door, _h, k, _led = make(tmp_path)
    [(status, body)] = run(door, post("k.grant"))
    assert status == 403 and body.startswith("HUB: denied\n") and k.calls == []


def test_the_hubs_own_tools_are_never_reachable(tmp_path):
    door, _h, _k, _led = make(tmp_path)
    for t in ("hub_call_approved", "hub_ledger", "hub_tools"):
        [(status, body)] = run(door, post(t))
        assert status == 403 and body.startswith("HUB: not_allowed\n")
    with pytest.raises(ConfigError):
        GuestDoor(_h, {"name": "qos-dev", "port": 0, "allow": ["hub_*"]})


def test_the_tool_list_shows_only_what_the_door_allows(tmp_path):
    door, _h, _k, _led = make(tmp_path)
    [(status, body)] = run(door, b"GET /v1/tools HTTP/1.0\r\n\r\n")
    assert status == 200
    rows = body.split("\n")[1:]
    assert "k.status\tallow" in rows and "k.send\task" in rows and "k.grant\tdeny" in rows
    assert not any(r.startswith("k.recall") for r in rows)


def test_output_is_cut_to_max_reply_and_made_printable(tmp_path):
    door, _h, _k, _led = make(tmp_path, max_reply=100)
    (s1, big), (s2, odd) = run(door, post("k.big"), post("k.odd"))
    assert s1 == 200 and "[cut by the hub door: 4900 more bytes]" in big and len(big) < 200
    assert s2 == 200 and "caf? ? bell\nline two" in odd
    assert all(c == "\n" or c == "\t" or " " <= c <= "~" for c in odd)


def test_the_rate_limit_refuses_and_runs_nothing_more(tmp_path):
    door, _h, k, _led = make(tmp_path, rate={"per_identity_per_min": 2, "global_per_min": 10})
    out = run(door, post("k.status"), post("k.status"), post("k.status"))
    assert [s for s, _ in out] == [200, 200, 429]
    assert out[2][1].startswith("HUB: rate_limited\n") and len(k.calls) == 2


def test_bad_requests_are_refused_without_running_anything(tmp_path):
    door, _h, k, _led = make(tmp_path)
    out = run(door,
              post("k.status", b"{not json"),
              post("k.status", b"[1, 2]"),
              post("k.send", b'{"bad": 1}'),
              b"DELETE /v1/call/k.status HTTP/1.0\r\n\r\n",
              f"POST /v1/call/k.status HTTP/1.0\r\nContent-Length: {MAX_BODY + 1}\r\n\r\n".encode(),
              b"garbage\r\n\r\n")
    assert [s for s, _ in out] == [400, 400, 400, 400, 413, 400]
    assert out[2][1].startswith("HUB: bad_arguments\n")
    assert k.calls == []


def test_dry_run_runs_nothing(tmp_path):
    door, _h, k, led = make(tmp_path, dry_run=True)
    [(status, body)] = run(door, post("k.status"))
    assert status == 200 and body.startswith("HUB: ok\ndry run: ") and '"would": "run"' in body
    assert k.calls == [] and led.pending() == []


def test_config_is_checked(tmp_path):
    led = hub.HubLedger(str(tmp_path / "pb.db"))
    h = hub.Hub({}, hub.Policy({}), led)
    for bad in ({"name": "Bad Name", "port": 1}, {"name": "ok"}, {"name": "ok", "port": "80"},
                {"name": "ok", "port": 70000}, {"name": "ok", "port": 1, "allow": "k.*"},
                {"name": "ok", "port": 1, "max_reply": 0}):
        with pytest.raises(ConfigError):
            GuestDoor(h, bad)


def test_listening_is_in_the_ledger(tmp_path):
    door, _h, _k, led = make(tmp_path)
    run(door)
    [e] = events(led, "hub_guest_listening")
    assert e["name"] == "qos-dev" and e["bind"] == "127.0.0.1" and e["allow"] == 5
