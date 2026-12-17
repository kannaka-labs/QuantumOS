"""The guest door of the QuantumOS hub (#297 slice 6, ADR-0027): a citizen INSIDE the guest
asks this person's hub to run a tool, through the SAME gates the swarm passes on NATS
(nats_connector.CommandChannel.handle): rate limit, a door allow-list that is EMPTY by
default, then the hub policy (allow / ask / deny) and the ledger.

The guest reaches the door over its own TCP stack, so the kernel's egress grant (ADR-0030) is
the first gate: a guest booted without `egress=...allow=<host>:<port>/tcp` cannot connect at
all. A guest whose grant names ONLY the door has exactly one way out, and it is this policy.

Config, under "guest" in the hub config:
  "guest": {"name": "qos-dev",                   (who the calls are recorded as: guest:qos-dev)
            "port": 7297,                        (required)
            "bind": "127.0.0.1",                 (QEMU user-mode networking reaches it as 10.0.2.2)
            "allow": ["kannaka.kannaka_status"], (fnmatch patterns; empty allows nothing)
            "rate": {"per_identity_per_min": 20, "global_per_min": 120},
            "max_conns": 4,                      (connections served at once; more are refused "busy")
            "max_reply": 2048,                   (bytes of output sent to the guest; the rest is cut)
            "dry_run": false}

The wire is the smallest HTTP a freestanding C client can speak (`hub` in qsh):
  GET  /v1/tools            the tools this door allows, one "name<TAB>policy" per line
  POST /v1/call/<tool>      body: the arguments as one JSON object (empty body = {})
The reply body is plain printable ASCII. Its first line is the outcome, for a person and for a
gate to read:
  HUB: ok                         then the tool's output
  HUB: approval_required <id>     the call is stored for the person; the guest never gets its
                                  result (the person's own agent runs it with hub_call_approved)
  HUB: <code>                     then one line saying why (not_allowed, denied, rate_limited,
                                  no_such_tool, bad_request, bad_arguments, busy, ...)

Ledger: `hub_guest_listening`, a `hub_guest_cmd` row when a call is forwarded and one with how
it ended; refusals are bounded exactly as on NATS (`hub_guest_refusals`).

Trust boundary, stated plainly: the door does not authenticate the guest. Whatever can connect
to the port is treated as the guest named in the config, which is why the default bind is
loopback and why the allow-list starts empty. Other local processes on the host can connect
too; they are inside the hub's trust boundary already (ADR-0027: they share its credentials).
The traffic is plain TCP: keep it on loopback or a host-only network.
"""
from __future__ import annotations

import asyncio
import fnmatch
import json
import logging
import time

try:
    from .nats_connector import (CommandChannel, ConfigError, NAME, NEVER_OVER_NATS, RateLimiter, RefusalLog,
                                 _positive_int)
except ImportError:
    from nats_connector import (CommandChannel, ConfigError, NAME, NEVER_OVER_NATS, RateLimiter, RefusalLog,
                                _positive_int)

MAX_HEAD = 2048                  # request line + headers
MAX_BODY = 4096                  # the arguments; qsh's line is 120 characters, so this is generous
READ_TIMEOUT_S = 10
HTTP = {"ok": (200, "OK"), "approval_required": (202, "Accepted"), "bad_request": (400, "Bad Request"),
        "bad_arguments": (400, "Bad Request"), "not_allowed": (403, "Forbidden"), "denied": (403, "Forbidden"),
        "no_such_tool": (404, "Not Found"), "too_large": (413, "Payload Too Large"),
        "rate_limited": (429, "Too Many Requests"), "busy": (503, "Service Unavailable")}
log = logging.getLogger("qos-hub.guest")


def ascii_text(value) -> str:
    """What the guest console can show: printable ASCII, tabs and newlines; anything else is '?'."""
    text = value if isinstance(value, str) else json.dumps(value, indent=1, ensure_ascii=True)
    return "".join(c if c in "\n\t" or " " <= c <= "~" else "?" for c in text.replace("\r\n", "\n"))


class GuestDoor(CommandChannel):
    """Serves the guest over TCP. `hub` is a qos_hub.Hub. The gates are CommandChannel.handle."""

    KIND = "guest"

    def __init__(self, hub, cfg: dict, clock=time.monotonic, wall=time.time):   # noqa: D107 - not the NATS init
        self.hub, self.cfg = hub, cfg
        name = cfg.get("name")
        if not isinstance(name, str) or not NAME.match(name):
            raise ConfigError("guest name must be 1-40 characters of a-z, 0-9, '-' or '_'")
        self.name = name
        port = cfg.get("port")
        if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
            raise ConfigError("guest port must be a TCP port number")
        self.port = port
        self.bind = cfg.get("bind", "127.0.0.1")
        if not isinstance(self.bind, str) or not self.bind:
            raise ConfigError("guest bind must be an address")
        allow = cfg.get("allow", [])
        if not isinstance(allow, list) or not all(isinstance(p, str) and p for p in allow):
            raise ConfigError("guest allow must be a list of tool patterns")
        bad = [p for p in allow if any(fnmatch.fnmatchcase(n, p) for n in NEVER_OVER_NATS)]
        if bad:
            raise ConfigError(f"{bad} would expose {NEVER_OVER_NATS}, which the guest never gets")
        self.allow = allow
        rate = cfg.get("rate") or {}
        if not isinstance(rate, dict):
            raise ConfigError("guest rate must be an object")
        self.limiter = RateLimiter(_positive_int(rate.get("per_identity_per_min"), "rate.per_identity_per_min", 20),
                                   _positive_int(rate.get("global_per_min"), "rate.global_per_min", 120), clock)
        self.max_conns = _positive_int(cfg.get("max_conns"), "max_conns", 4)
        self.max_reply = _positive_int(cfg.get("max_reply"), "max_reply", 2048)
        self.max_age_s = 30                        # unused: the door stamps no "ts"
        self.force_dry = bool(cfg.get("dry_run", False))
        self.wall = wall
        self.refusals = RefusalLog(self.hub.ledger.event, clock, kind=self.KIND)
        self.server = None
        self.conns = 0
        self.seq = 0

    # ---- lifecycle ----
    async def start(self) -> None:
        self.server = await asyncio.start_server(self._client, self.bind, self.port, limit=MAX_HEAD)
        self.port = self.server.sockets[0].getsockname()[1]       # port 0 in tests: the one the OS gave
        self.hub.ledger.event("hub_guest_listening", name=self.name, bind=self.bind, port=self.port,
                              allow=len(self.allow), dry_run=self.force_dry)
        log.info("guest door for %s on %s:%s", self.name, self.bind, self.port)

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
        self.refusals.close()

    # ---- the tool list the guest may see ----
    def listing(self) -> str:
        rows = [f"{t}\t{self.hub.policy.of(t)}" for t in sorted(self.hub.tools)
                if t not in NEVER_OVER_NATS and any(fnmatch.fnmatchcase(t, p) for p in self.allow)]
        return "\n".join(rows) if rows else "(this door allows no tool: the hub config's guest.allow is empty)"

    # ---- one request, transport-free (the tests call these) ----
    async def call(self, tool: str, body: bytes) -> tuple[str, str]:
        """(outcome line after "HUB: ", text). Runs the shared gates as guest:<name>."""
        try:
            args = json.loads(body) if body.strip() else {}
        except (ValueError, UnicodeDecodeError):
            self.refusals.refuse("bad_request", self.name, tool)
            return "bad_request", "the arguments are not JSON"
        self.seq += 1
        env = {"v": 1, "id": f"g{self.seq}", "identity": self.name, "cmd": tool, "args": args}
        out = await self.handle(json.dumps(env).encode())
        if out["ok"]:
            if out.get("dry_run"):
                return "ok", "dry run: " + ascii_text(out["output"])
            return "ok", ascii_text(out["output"])
        code, message = out["error"]["code"], out["error"]["message"]
        if code == "approval_required":
            aid = (out.get("output") or {}).get("approval", "")
            return f"approval_required {aid}", ("stored for your person to approve (qos-hub pending / approve). "
                                                "The result does not come back to the guest.")
        return code, ascii_text(message)

    def render(self, outcome: str, text: str) -> bytes:
        body = text.encode("ascii", "replace")
        if len(body) > self.max_reply:
            cut = len(body) - self.max_reply
            body = body[:self.max_reply] + f"\n[cut by the hub door: {cut} more bytes]".encode()
        status, reason = HTTP.get(outcome.split(" ", 1)[0], (500, "Error"))
        payload = f"HUB: {outcome}\n".encode() + body + b"\n"
        head = (f"HTTP/1.0 {status} {reason}\r\nContent-Type: text/plain; charset=us-ascii\r\n"
                f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n")
        return head.encode() + payload

    # ---- HTTP, as little of it as the guest speaks ----
    async def _request(self, reader) -> tuple[str, str]:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), READ_TIMEOUT_S)
        lines = head.decode("latin-1").split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
            return "bad_request", "not an HTTP request"
        method, path = parts[0], parts[1]
        length = 0
        for line in lines[1:]:
            k, _, v = line.partition(":")
            if k.strip().lower() == "content-length":
                if not v.strip().isdigit():
                    return "bad_request", "Content-Length must be a number"
                length = int(v.strip())
        if length > MAX_BODY:
            self.refusals.refuse("too_large", self.name)
            return "too_large", f"the arguments are at most {MAX_BODY} bytes"
        body = await asyncio.wait_for(reader.readexactly(length), READ_TIMEOUT_S) if length else b""
        if method == "GET" and path == "/v1/tools":
            return "ok", self.listing()
        if method == "POST" and path.startswith("/v1/call/") and len(path) > len("/v1/call/"):
            return await self.call(path[len("/v1/call/"):], body)
        return "bad_request", "use GET /v1/tools or POST /v1/call/<tool>"

    async def _client(self, reader, writer) -> None:
        try:
            if self.conns >= self.max_conns:
                self.refusals.refuse("busy", self.name)
                outcome, text = "busy", f"{self.max_conns} requests are already being served"
            else:
                self.conns += 1
                try:
                    outcome, text = await self._request(reader)
                except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
                    outcome, text = "bad_request", "the request did not arrive whole in time"
                except Exception as e:  # noqa: BLE001 - one bad connection must not stop the door
                    log.warning("guest door error: %s", type(e).__name__)
                    self.refusals.refuse("internal_error", self.name, error=type(e).__name__)
                    outcome, text = "internal_error", type(e).__name__
                finally:
                    self.conns -= 1
            writer.write(self.render(outcome, text))
            await asyncio.wait_for(writer.drain(), READ_TIMEOUT_S)
        except Exception as e:  # noqa: BLE001
            log.warning("guest door reply failed: %s", type(e).__name__)
        finally:
            writer.close()
