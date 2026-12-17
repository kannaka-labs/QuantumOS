# 27. One Policy-Gated MCP Endpoint for the Ecosystem

Date: 2026-10-24
Status: Accepted (2026-10-25, Nick; shipped in v0.6.0)

## Context

Nick (2026-10-24): adapt or port the Kannaka CLI, the 0xSCADA CLI, and any other ecosystem
CLI, MCP server or communication channel that helps users, so that QuantumOS is where a
person points their AI.

An inventory of `~/Source` found the ecosystem already has several MCP servers and more CLIs:
- **MCP over stdio:** Kannaka (the plugin), kannaka-quantum and Kannaktopus.
- **MCP over HTTP:** Agent-kax (KAX City), the Command Center (the NATS connector, metered) and
  PFORK_MCP.
- **CLIs without MCP:** 0xscada, kannaka (30+ subcommands), kannaka-quantum lab-\*, steward.
- **Comms:** NATS (`KANNAKA.*`, `KAX.*`, `KAX.qos.*`, `scada.*`), several HTTP APIs, and the
  Nostr and hive relays.

Each has its own credentials, and some publish to a shared public bus or spend money. A
person who wires all of them into their AI today gives the AI every one of those powers,
unconditionally.

ADR-0026 gave paid resources a broker with budgets, approvals and a ledger. Tool calls need the
same discipline, but most are not leased resources: they are single calls.

## Decision

1. **A hub: one MCP server in front of the others** (`tools/qos-hub`). It starts the downstream
   servers named in its config, re-exports their tools under a namespace, and decides each call
   by a per-tool policy: `allow`, `ask` or `deny` (fnmatch patterns; the longest match wins). An
   unlisted tool falls to `default`, which is `ask`.
2. **`ask` stores the call, not just a yes/no.** The hub records the exact tool and arguments,
   with a digest, and returns an approval id. The person approves with the approver key, and the
   agent runs the stored call with `hub_call_approved`. An approval is used once, expires after
   an hour, and cannot be applied to other arguments.
3. **One ledger, one key.** Hub approvals and events live in the provider broker's database and
   use its approver key (ADR-0026), so the person has one place to see and approve everything.
4. **Adapt, don't port, for now.** Tools keep running where they run today and are reached
   through their existing MCP servers. Running Kannaka *inside* the guest remains #263's longer
   path (a Rust `no_std` toolchain first).
5. **Configuration, not code, is how it grows.** Adding an MCP server is a config entry. Next come
   HTTP transport (for Agent-kax and the Command Center) and a CLI connector, which exposes
   allowlisted command templates of a CLI with no MCP server (0xscada, kannaka, steward) as tools.

## Consequences

- Least privilege becomes the default for an AI: reads flow, while shared-bus writes, spending and
  store changes wait for the person.
- The hub is a single point of failure for the agent's tools. A downstream server that fails to
  start or list is logged and skipped, not fatal.
- Approval adds a round trip through the person. For tools they trust, they set `allow`.
- Downstream servers run with the hub's credentials. The policy only holds for an agent that has
  no other path to those credentials (the same trust boundary as ADR-0026).
- Results are passed through as text, at most 64 KiB, and tools' structured output schemas are
  not re-exported yet.

## Evidence

- `tools/qos-hub/qos_hub.py` and 8 tests (`test_qos_hub.py`), including a full run over MCP stdio
  with a fake downstream server (denied tools never reach it).
- A real run on the desktop, with the hub in front of the Kannaka plugin's MCP server (1.4.7,
  12 tools):
  - status and recall were allowed and returned live data;
  - `swarm_send` was held as `approval_required` and then **denied**, so nothing was published;
  - `compute_grant` was denied and not listed;
  - the ledger recorded each decision.

## Amendment 2026-11-01: the swarm over NATS (slice 5, #297)

`KAX.qos.<name>.cmd` lets a peer in the swarm ask this person's hub to run a tool. The peer's
request goes through the same policy as the agent's own call, behind a second allow-list that
is empty by default, a rate limit and a backlog cap. One flow in §Decision needed stating for
this path: when the policy says `ask`, the stored approval records its origin
(`nats:<identity>`) and the person sees it in `pending`; once approved, **the person's own
agent** runs the stored call with `hub_call_approved`, exactly as for its own asks. The peer
is told only the approval id and never receives the result; `hub_call_approved`, `hub_ledger`
and `hub_tools` are not reachable over NATS. `identity` on this path is a claim the NATS
server's subject permissions must back, not something the hub authenticates.

## Amendment 2026-12-17: from inside the guest (slice 6, #297)

Slices 1 to 5 put the hub in front of the person's AI and the swarm. The guest itself could
not ask for anything. Slice 6 adds that direction: `hub <tool> [json]` in qsh asks the host's
hub to run a tool, through a **guest door** (`tools/qos-hub/guest_door.py`).

- **Transport: the guest's own TCP stack**, so the first gate is the kernel's egress grant
  (ADR-0030). COM2 and the vsock shell were the alternatives; both are owned by other host
  processes (the attested bridge, the console), and neither is gated by the grant. With
  `egress=...allow=10.0.2.2:<port>/tcp` and nothing else, the hub is the guest's only way
  out, and that is the property worth having.
- **Same gates as the swarm.** The door runs the NATS channel's code path: rate limit, a
  door allow-list that is empty by default, then the hub policy and the ledger. An `ask` is
  stored with origin `guest:<name>`; the guest learns the approval id and never the result.
  Decision 4 stands: tools are still adapted, not ported. The guest asks; the host runs.
- **What it does not do.** The door does not authenticate the guest (it trusts the loopback
  port), speaks plain HTTP/1.0, and is reachable only from qsh, not from other citizens. The
  README says so. An authenticated door (a per-boot secret the host gives the kernel, as
  `egress_key` does) and a `SYS_`-level client for citizens are later slices, if wanted.

Gate: `make ci-smoke-hub-guest`, a real boot against the real door with a recording fake
downstream. Revert-confirmed: without the allow-list check, a tool the door does not list
runs, and case c fails.

## Amendment 2, 2026-12-17: the door authenticates the guest, and knows the citizen

The first guest door trusted its loopback port. This amendment gives it a key.

- **The host shares a per-boot key with the kernel**, on the command line (`hub_key=<64 hex>`),
  the way `egress_key=` already works. Ring 3 cannot read the command line.
- **The kernel signs; ring 3 never holds the key.** `SYSINFO_HUBAUTH` MACs a request for a
  caller that holds the network capability, and puts the caller's own process name inside the
  MAC. A broker citizen holding the key was the alternative. It was rejected: it would add a
  service, an IPC topology that qsh's single-IPC-cap routing does not tolerate, and a rebirth
  problem (#374's), and the name it reported would be a ring-3 claim. The kernel already knows
  who is calling.
- **Per-citizen identity.** The door records `guest:<name>/<citizen>` and can give each
  citizen its own allow-list. "Which program inside the VM asked" is now a kernel statement.
- **Freshness by challenge.** A single-use nonce from the door, not a counter: a counter
  would have to survive citizen rebirths and VM reboots under one key.
- **Both directions.** The door MACs its reply under a different label, and the kernel checks
  it for the guest without ever handing ring 3 a reply-direction tag. A keyed guest refuses an
  unkeyed door.

**On the ABI freeze (ADR-0020).** `SYSINFO_HUBAUTH` is a new sub-op of an existing syscall,
as `SYSINFO_SCHED` was after the freeze; no syscall number, struct or error code changes and
`contracts/abi/v1.golden` is untouched. It does stretch `SYS_SYSINFO`: this sub-op is
capability-checked and writes a credential, where the others report text. If a v2 ABI is cut,
it should become its own syscall. Recorded here so that is a decision, not an accident.

**Not covered.** The key is on QEMU's command line and in a file on the host. Traffic is
plain TCP. A program started with `run` holds no network capability, so it cannot call yet.

Gate: `make ci-smoke-hub-guest`, cases h to k and VM 4. Revert-confirmed twice: a door that
accepts any tag lets the wrong-key guest's call run (VM 4 fails); a kernel that confirms any
reply tag lets a forged reply through (case k fails).

