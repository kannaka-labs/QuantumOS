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
from guest_door import GuestDoor, MAX_BODY, reply_tag, request_tag  # noqa: E402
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
        if name == "broken":
            return NS(content=[NS(type="text", text=json.dumps({"exit_code": 2, "stderr": "refused: no such save"}))],
                      isError=True)
        if name == "big":
            return NS(content=[NS(type="text", text="x" * 5000)], isError=False)
        if name == "odd":
            return NS(content=[NS(type="text", text="caf\u00e9 \x07 bell\r\nline two")], isError=False)
        return NS(content=[NS(type="text", text=json.dumps({"did": name, **arguments}))], isError=False)


def make(tmp_path, **guest):
    led = hub.HubLedger(str(tmp_path / "pb.db"))
    led.broker.set_envelope(pb.Envelope(1, 1, ["storage"], 3600))
    k = FakeSession(["status", "recall", "send", "grant", "big", "odd", "broken"])
    h = hub.Hub({"k": k}, hub.Policy({"k.status": "allow", "k.recall": "allow", "k.big": "allow", "k.odd": "allow", "k.broken": "allow",
                                      "k.send": "ask", "k.grant": "deny"}), led)
    asyncio.run(h.refresh())
    cfg = {"name": "qos-dev", "port": 0, "allow": ["k.status", "k.send", "k.grant", "k.big", "k.odd", "k.broken"], **guest}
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
    assert s2 == 200 and "allows you no tool" in b2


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
    assert e["name"] == "qos-dev" and e["bind"] == "127.0.0.1" and e["allow"] == 6


# ---- the keyed door ----
KEY = bytes(range(32))


def keyed(tmp_path, **guest):
    kf = tmp_path / "door.key"
    kf.write_text(KEY.hex() + "\n")
    return make(tmp_path, key_file=str(kf), **guest)


async def nonce_of(door) -> str:
    status, body = await http(door, b"GET /v1/nonce HTTP/1.0\r\n\r\n")
    assert status == 200 and body.startswith("HUB: ok\n")
    return body.split("\n")[1]


def signed(method, path, nonce, body=b"", citizen="qsh", key=KEY, tag=None) -> bytes:
    tag = tag or request_tag(key, citizen, nonce, method, path, body)
    return (f"{method} {path} HTTP/1.0\r\nContent-Length: {len(body)}\r\nX-Hub-Citizen: {citizen}\r\n"
            f"X-Hub-Nonce: {nonce}\r\nX-Hub-Tag: {tag}\r\n\r\n").encode() + body


async def raw(door, data: bytes) -> tuple[int, dict, bytes]:
    r, w = await asyncio.open_connection("127.0.0.1", door.port)
    w.write(data)
    await w.drain()
    got = await r.read()
    w.close()
    head, _, body = got.partition(b"\r\n\r\n")
    lines = head.decode().split("\r\n")
    return int(lines[0].split(" ")[1]), dict(l.split(": ", 1) for l in lines[1:]), body


def session(door, fn):
    async def go():
        await door.start()
        try:
            return await fn()
        finally:
            await door.stop()
    return asyncio.run(go())


def test_a_signed_request_runs_as_the_citizen_and_the_reply_is_signed(tmp_path):
    door, _h, k, led = keyed(tmp_path)

    async def go():
        n = await nonce_of(door)
        return n, await raw(door, signed("POST", "/v1/call/k.status", n, b'{"q": 1}'))
    n, (status, headers, body) = session(door, go)
    assert status == 200 and body.startswith(b"HUB: ok\n") and k.calls == [("status", {"q": 1})]
    assert headers["X-Hub-Tag"] == reply_tag(KEY, "qsh", n, body)
    assert {e["identity"] for e in events(led)} == {"qos-dev/qsh"}


def test_an_ask_from_a_citizen_names_the_citizen_in_the_origin(tmp_path):
    door, _h, _k, led = keyed(tmp_path)

    async def go():
        return await raw(door, signed("POST", "/v1/call/k.send", await nonce_of(door), b"{}", citizen="rkannaka"))
    status, _headers, _body = session(door, go)
    assert status == 202
    assert led.pending()[0]["origin"] == "guest:qos-dev/rkannaka"


def test_unsigned_wrong_key_and_tampered_requests_reach_no_gate(tmp_path):
    door, _h, k, led = keyed(tmp_path)

    async def go():
        out = []
        out.append(await raw(door, post("k.status")))                                        # no tag at all
        n = await nonce_of(door)
        out.append(await raw(door, signed("POST", "/v1/call/k.status", n, key=b"x" * 32)))  # wrong key
        n = await nonce_of(door)
        out.append(await raw(door, signed("POST", "/v1/call/k.status", n, b'{"a": 1}',
                                          tag=request_tag(KEY, "qsh", n, "POST", "/v1/call/k.status", b"{}"))))  # body changed
        n = await nonce_of(door)
        out.append(await raw(door, signed("POST", "/v1/call/k.send", n,
                                          tag=request_tag(KEY, "qsh", n, "POST", "/v1/call/k.status", b""))))   # tool changed
        n = await nonce_of(door)
        out.append(await raw(door, signed("POST", "/v1/call/k.status", n, citizen="agentd",
                                          tag=request_tag(KEY, "qsh", n, "POST", "/v1/call/k.status", b""))))   # citizen changed
        out.append(await raw(door, signed("POST", "/v1/call/k.status", "0" * 32)))           # a nonce never issued
        return out
    out = session(door, go)
    assert [s for s, _h2, _b in out] == [401] * 6
    assert all(b.startswith(b"HUB: unauthenticated\n") and "X-Hub-Tag" not in h2 for _s, h2, b in out)
    assert k.calls == [] and led.pending() == []
    assert events(led) and all(e["outcome"] == "unauthenticated" for e in events(led))


def test_a_nonce_works_once(tmp_path):
    door, _h, k, _led = keyed(tmp_path)

    async def go():
        n = await nonce_of(door)
        req = signed("POST", "/v1/call/k.status", n)
        return await raw(door, req), await raw(door, req)                # the same bytes, replayed
    (s1, _h1, _b1), (s2, _h2, b2) = session(door, go)
    assert s1 == 200 and s2 == 401 and b2.startswith(b"HUB: unauthenticated\n") and len(k.calls) == 1


def test_a_nonce_expires_and_a_spent_wrong_tag_burns_it(tmp_path):
    door, _h, k, _led = keyed(tmp_path)
    t = [1000.0]
    door.mono = lambda: t[0]

    async def go():
        n = await nonce_of(door)
        t[0] += 31
        late = await raw(door, signed("POST", "/v1/call/k.status", n))
        n = await nonce_of(door)
        await raw(door, signed("POST", "/v1/call/k.status", n, key=b"x" * 32))
        burned = await raw(door, signed("POST", "/v1/call/k.status", n))
        return late, burned
    late, burned = session(door, go)
    assert late[0] == 401 and burned[0] == 401 and k.calls == []


def test_outstanding_nonces_are_bounded(tmp_path):
    door, _h, _k, _led = keyed(tmp_path)

    async def go():
        first = await nonce_of(door)
        for _ in range(64):
            await nonce_of(door)
        return await raw(door, signed("POST", "/v1/call/k.status", first))
    status, _h2, _b = session(door, go)
    assert status == 401 and len(door.nonces) <= 64


def test_citizens_each_get_their_own_allow_list(tmp_path):
    door, _h, k, _led = keyed(tmp_path, citizens={"qsh": ["k.status"], "rkannaka": ["k.recall"]})

    async def go():
        out = []
        for citizen, tool in (("qsh", "k.status"), ("qsh", "k.recall"), ("rkannaka", "k.recall"),
                              ("rkannaka", "k.status"), ("stranger", "k.status")):
            out.append((await raw(door, signed("POST", f"/v1/call/{tool}", await nonce_of(door), citizen=citizen)))[0])
        listing = await raw(door, signed("GET", "/v1/tools", await nonce_of(door), citizen="rkannaka"))
        return out, listing
    out, (_s, _h2, listing) = session(door, go)
    assert out == [200, 403, 200, 403, 403]
    assert [c[0] for c in k.calls] == ["status", "recall"]
    assert b"k.recall\tallow" in listing and b"k.status" not in listing


def test_keyed_config_is_checked(tmp_path):
    led = hub.HubLedger(str(tmp_path / "pb.db"))
    h = hub.Hub({}, hub.Policy({}), led)
    short = tmp_path / "short.key"
    short.write_text("abcd")
    good = tmp_path / "good.key"
    good.write_text(KEY.hex())
    for bad in ({"key_file": str(tmp_path / "missing.key")}, {"key_file": str(short)},
                {"citizens": {"qsh": ["k.*"]}},                                   # citizens without a key
                {"key_file": str(good), "citizens": {"bad name": ["k.*"]}},
                {"key_file": str(good), "citizens": {"qsh": ["hub_*"]}},
                {"key_file": str(good), "name": "x" * 33},
                {"max_reply": 9000}):
        with pytest.raises(ConfigError):
            GuestDoor(h, {"name": "ok", "port": 1, **bad})


def test_the_key_is_in_no_ledger_row_and_no_error(tmp_path):
    door, _h, _k, led = keyed(tmp_path)

    async def go():
        await raw(door, post("k.status"))
        await raw(door, signed("POST", "/v1/call/k.status", await nonce_of(door)))
    session(door, go)
    blob = json.dumps(led.broker.ledger(limit=500))
    assert KEY.hex() not in blob


def test_a_tool_that_ran_and_failed_tells_the_guest_what_it_said(tmp_path):
    door, _h, k, _led = make(tmp_path)

    async def go():
        await door.start()
        try:
            return await http(door, post("k.broken"))
        finally:
            await door.stop()
    status, body = asyncio.run(go())
    assert body.startswith("HUB: failed\n") and "refused: no such save" in body and status != 200
    assert [c[0] for c in k.calls] == ["broken"]
