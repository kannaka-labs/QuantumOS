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
            "max_reply": 2048,                   (bytes of output sent to the guest, at most 8192; the rest is cut.
                                                  qsh and /bin/kannaka hold about 5600, /bin/qsave 8192)
            "key_file": "~/.qos/hub-door.key",   (optional: 64 hex digits; the door then REQUIRES signed requests)
            "citizens": {"qsh": ["kannaka.*"]},  (optional, keyed doors only: an allow-list per citizen; a citizen
                                                  not named here gets nothing, and "allow" is then unused)
            "dry_run": false}

Authentication (when "key_file" is set). The host boots the guest with the same key on the
kernel command line (`hub_key=<64 hex>`). Ring 3 cannot read the command line; a citizen asks
the kernel to MAC its request, and the kernel puts that citizen's own process name inside the
MAC. So the door learns WHICH citizen is asking from the kernel, and records it:
guest:<name>/<citizen>.
  GET /v1/nonce                       -> "HUB: ok" and 32 hex digits; single use, 30 s
  the request then carries            X-Hub-Citizen, X-Hub-Nonce, X-Hub-Tag
  tag   = HMAC-SHA256(key, "qos-hub-req-v1\n" citizen "\n" nonce "\n" METHOD " " path "\n" sha256hex(body))
  reply carries X-Hub-Tag
        = HMAC-SHA256(key, "qos-hub-rep-v1\n" citizen "\n" nonce "\n" sha256hex(reply body))
A request with no tag, a wrong tag, or a nonce that is unknown, used or expired is answered
`HUB: unauthenticated` and reaches no gate. The guest refuses a reply whose tag the kernel does
not confirm, so another process on the port cannot feed it results.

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

Trust boundary, stated plainly. WITHOUT a key the door does not authenticate anyone: whatever
can connect to the port is treated as the guest named in the config, which is why the default
bind is loopback and why the allow-list starts empty. WITH a key, a request is from a holder of
the key: the kernel of a guest booted with it, or anyone who can read the key file or the QEMU
command line on the host (the same exposure as egress_key=, ADR-0030). The key is per boot by
intent: generate a fresh one for each boot. The MAC gives authenticity, not secrecy: the
traffic is plain TCP, so keep it on loopback or a host-only network.
"""
from __future__ import annotations

import asyncio
import collections
import fnmatch
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time

try:
    from .nats_connector import (CommandChannel, ConfigError, NAME, NEVER_OVER_NATS, RateLimiter, RefusalLog,
                                 _positive_int)
except ImportError:
    from nats_connector import (CommandChannel, ConfigError, NAME, NEVER_OVER_NATS, RateLimiter, RefusalLog,
                                _positive_int)

MAX_HEAD = 2048                  # request line + headers
MAX_BODY = 8192                  # the arguments: a shell line is 120 characters, a sealed save is ~6.3 KB of hex
READ_TIMEOUT_S = 10
HTTP = {"ok": (200, "OK"), "approval_required": (202, "Accepted"), "bad_request": (400, "Bad Request"),
        "bad_arguments": (400, "Bad Request"), "not_allowed": (403, "Forbidden"), "denied": (403, "Forbidden"),
        "no_such_tool": (404, "Not Found"), "too_large": (413, "Payload Too Large"),
        "rate_limited": (429, "Too Many Requests"), "busy": (503, "Service Unavailable")}
HTTP["unauthenticated"] = (401, "Unauthorized")
NONCE_TTL_S = 30
MAX_NONCES = 64                  # outstanding at once; the oldest is forgotten first
CITIZEN = re.compile(r"^[A-Za-z0-9_.-]{1,31}$")   # what the kernel's sanitizer can produce
HEX32 = re.compile(r"^[0-9a-f]{32}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
log = logging.getLogger("qos-hub.guest")


def request_tag(key: bytes, citizen: str, nonce: str, method: str, path: str, body: bytes) -> str:
    msg = f"qos-hub-req-v1\n{citizen}\n{nonce}\n{method} {path}\n{hashlib.sha256(body).hexdigest()}"
    return hmac.new(key, msg.encode(), hashlib.sha256).hexdigest()


def reply_tag(key: bytes, citizen: str, nonce: str, payload: bytes) -> str:
    msg = f"qos-hub-rep-v1\n{citizen}\n{nonce}\n{hashlib.sha256(payload).hexdigest()}"
    return hmac.new(key, msg.encode(), hashlib.sha256).hexdigest()


def load_key(path: str) -> bytes:
    """32 bytes from a file holding 64 hex digits. The value is never logged or put in an error."""
    try:
        with open(os.path.expanduser(path), encoding="ascii") as f:
            text = f.read().strip()
    except (OSError, UnicodeDecodeError):
        raise ConfigError(f"guest key_file {path!r} cannot be read") from None
    if not re.fullmatch(r"[0-9a-fA-F]{64}", text):
        raise ConfigError(f"guest key_file {path!r} must hold exactly 64 hex digits")
    return bytes.fromhex(text)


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
        if self.max_reply > 8192:
            raise ConfigError("guest max_reply is at most 8192")
        self.key = load_key(cfg["key_file"]) if cfg.get("key_file") else None
        if self.key is not None and len(name) > 32:
            raise ConfigError("guest name is at most 32 characters on a keyed door (it is recorded as name/citizen)")
        citizens = cfg.get("citizens")
        if citizens is not None:
            if self.key is None:
                raise ConfigError("guest citizens needs key_file: without a key the door cannot tell citizens apart")
            if not isinstance(citizens, dict) or not all(
                    isinstance(c, str) and CITIZEN.match(c) and isinstance(ps, list)
                    and all(isinstance(p, str) and p for p in ps) for c, ps in citizens.items()):
                raise ConfigError("guest citizens must map a citizen name to a list of tool patterns")
            bad = [p for ps in citizens.values() for p in ps
                   if any(fnmatch.fnmatchcase(n, p) for n in NEVER_OVER_NATS)]
            if bad:
                raise ConfigError(f"{bad} would expose {NEVER_OVER_NATS}, which the guest never gets")
        self.citizens = citizens
        self.nonces: collections.OrderedDict[str, float] = collections.OrderedDict()
        self.mono = clock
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
                              allow=len(self.allow), dry_run=self.force_dry, keyed=self.key is not None)
        log.info("guest door for %s on %s:%s", self.name, self.bind, self.port)

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
        self.refusals.close()

    # ---- who may ask for what ----
    def identity(self, citizen: str | None) -> str:
        return f"{self.name}/{citizen}" if citizen else self.name

    def allowed(self, identity: str, cmd: str) -> bool:
        if self.citizens is None:
            return any(fnmatch.fnmatchcase(cmd, p) for p in self.allow)
        citizen = identity.partition("/")[2]
        return any(fnmatch.fnmatchcase(cmd, p) for p in self.citizens.get(citizen, ()))

    def listing(self, citizen: str | None = None) -> str:
        who = self.identity(citizen)
        rows = [f"{t}\t{self.hub.policy.of(t)}" for t in sorted(self.hub.tools)
                if t not in NEVER_OVER_NATS and self.allowed(who, t)]
        return "\n".join(rows) if rows else "(this door allows you no tool: see guest.allow / guest.citizens)"

    # ---- nonces (keyed doors) ----
    def new_nonce(self) -> str:
        now = self.mono()
        for n in [n for n, exp in self.nonces.items() if exp <= now]:
            del self.nonces[n]
        while len(self.nonces) >= MAX_NONCES:
            self.nonces.popitem(last=False)
        nonce = secrets.token_hex(16)
        self.nonces[nonce] = now + NONCE_TTL_S
        return nonce

    def authenticate(self, method: str, path: str, headers: dict, body: bytes) -> str | None:
        """The citizen name if the request carries a valid tag for an outstanding nonce, else
        None. The nonce is spent the moment it is presented, valid tag or not."""
        citizen, nonce, tag = headers.get("x-hub-citizen", ""), headers.get("x-hub-nonce", ""), headers.get("x-hub-tag", "")
        if not (CITIZEN.match(citizen) and HEX32.match(nonce) and HEX64.match(tag)):
            return None
        exp = self.nonces.pop(nonce, None)
        if exp is None or exp <= self.mono():
            return None
        if not hmac.compare_digest(tag, request_tag(self.key, citizen, nonce, method, path, body)):
            return None
        return citizen

    # ---- one request, transport-free (the tests call these) ----
    async def call(self, tool: str, body: bytes, citizen: str | None = None) -> tuple[str, str]:
        """(outcome line after "HUB: ", text). Runs the shared gates as guest:<name>, or as
        guest:<name>/<citizen> when the door is keyed."""
        who = self.identity(citizen)
        try:
            args = json.loads(body) if body.strip() else {}
        except (ValueError, UnicodeDecodeError):
            self.refusals.refuse("bad_request", who, tool)
            return "bad_request", "the arguments are not JSON"
        self.seq += 1
        env = {"v": 1, "id": f"g{self.seq}", "identity": who, "cmd": tool, "args": args}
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
        if code == "failed" and out.get("output") is not None:
            # The tool was allowed, ran, and reported an error: what it said is its result,
            # and the guest needs it to tell "refused by the store" from "the hub broke".
            return code, ascii_text(out["output"])
        return code, ascii_text(message)

    def render(self, outcome: str, text: str, auth: tuple[str, str] | None = None) -> bytes:
        body = text.encode("ascii", "replace")
        if len(body) > self.max_reply:
            cut = len(body) - self.max_reply
            body = body[:self.max_reply] + f"\n[cut by the hub door: {cut} more bytes]".encode()
        status, reason = HTTP.get(outcome.split(" ", 1)[0], (500, "Error"))
        payload = f"HUB: {outcome}\n".encode() + body + b"\n"
        signed = f"X-Hub-Tag: {reply_tag(self.key, auth[0], auth[1], payload)}\r\n" if auth else ""
        head = (f"HTTP/1.0 {status} {reason}\r\nContent-Type: text/plain; charset=us-ascii\r\n"
                f"Content-Length: {len(payload)}\r\n{signed}Connection: close\r\n\r\n")
        return head.encode() + payload

    # ---- HTTP, as little of it as the guest speaks ----
    async def _request(self, reader) -> tuple[str, str, tuple[str, str] | None]:
        """(outcome, text, (citizen, nonce) to sign the reply with, or None)."""
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), READ_TIMEOUT_S)
        lines = head.decode("latin-1").split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
            return "bad_request", "not an HTTP request", None
        method, path = parts[0], parts[1]
        headers = {}
        for line in lines[1:]:
            k, sep, v = line.partition(":")
            if sep:
                headers[k.strip().lower()] = v.strip()
        length = headers.get("content-length", "0")
        if not length.isdigit():
            return "bad_request", "Content-Length must be a number", None
        length = int(length)
        if length > MAX_BODY:
            self.refusals.refuse("too_large", self.name)
            return "too_large", f"the arguments are at most {MAX_BODY} bytes", None
        body = await asyncio.wait_for(reader.readexactly(length), READ_TIMEOUT_S) if length else b""
        citizen, auth = None, None
        if self.key is not None:
            if method == "GET" and path == "/v1/nonce":
                return "ok", self.new_nonce(), None
            citizen = self.authenticate(method, path, headers, body)
            if citizen is None:
                self.refusals.refuse("unauthenticated", self.name)
                return "unauthenticated", "this door is keyed: the request must carry the kernel's tag for a fresh nonce", None
            auth = (citizen, headers["x-hub-nonce"])
        if method == "GET" and path == "/v1/tools":
            return "ok", self.listing(citizen), auth
        if method == "POST" and path.startswith("/v1/call/") and len(path) > len("/v1/call/"):
            return (*await self.call(path[len("/v1/call/"):], body, citizen), auth)
        return "bad_request", "use GET /v1/tools or POST /v1/call/<tool>", auth

    async def _client(self, reader, writer) -> None:
        auth = None
        try:
            if self.conns >= self.max_conns:
                self.refusals.refuse("busy", self.name)
                outcome, text = "busy", f"{self.max_conns} requests are already being served"
            else:
                self.conns += 1
                try:
                    outcome, text, auth = await self._request(reader)
                except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
                    outcome, text = "bad_request", "the request did not arrive whole in time"
                except Exception as e:  # noqa: BLE001 - one bad connection must not stop the door
                    log.warning("guest door error: %s", type(e).__name__)
                    self.refusals.refuse("internal_error", self.name, error=type(e).__name__)
                    outcome, text = "internal_error", type(e).__name__
                finally:
                    self.conns -= 1
            writer.write(self.render(outcome, text, auth))
            await asyncio.wait_for(writer.drain(), READ_TIMEOUT_S)
        except Exception as e:  # noqa: BLE001
            log.warning("guest door reply failed: %s", type(e).__name__)
        finally:
            writer.close()
