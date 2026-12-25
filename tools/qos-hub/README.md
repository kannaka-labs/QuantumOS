# QuantumOS hub (#297, ADR-0027)

Installed: `pip install quantumos-host-tools` (add `[oci]` for the OCI plugin) gives the `qos-broker`, `qos-broker-mcp` and `qos-hub` commands; from a checkout, run the scripts in this directory directly.

One MCP endpoint for the whole ecosystem. Instead of configuring your AI with Kannaka's
MCP server, kannaka-quantum's, Kannaktopus's and the provider broker's one by one, you point
it at the hub. The hub starts them, re-exports their tools under a namespace
(`kannaka.kannaka_recall`, `quantum.run_circuit`, `broker.broker_quote`), and puts a
**policy** on every tool:

| policy | what happens |
|---|---|
| `allow` | the call runs at once |
| `ask` | the call does **not** run. The hub stores it exactly (tool + arguments) and returns an approval id. You approve it with your approver key; the agent then runs it with `hub_call_approved`. An approval is used once, expires after an hour, and cannot be applied to different arguments. |
| `deny` | refused, and not even listed to the agent |

A tool your config doesn't mention gets the `default` policy, which is `ask` unless you
change it, so a new tool appearing downstream is never silently callable. Every call, its
decision and its outcome are written to the ledger.

The ledger and the approver key are the provider broker's (`tools/provider-broker`):
one database and one key for approving both tool calls and paid resources.

## Use it

```
cp hub.example.json hub.json          # fix the paths; adjust the policies
python3 ../provider-broker/provider_broker.py envelope --db broker.db --per-day 2 --per-action 1 \
        --classes storage,compute,qpu --max-lease 24h     # once: shows your approver key
claude mcp add quantumos -- python3 $PWD/qos_hub.py serve --config $PWD/hub.json --db $PWD/broker.db
```

Or install it as a Claude Code plugin from the constellation marketplace, which registers the
same server from the manifests at the repository root (`.claude-plugin/plugin.json`, `.mcp.json`):

```
pip install quantumos-host-tools                       # qos-hub on PATH
mkdir -p ~/.qos-hub && cp hub.example.json ~/.qos-hub/hub.json   # fix the paths; adjust the policies
qos-broker envelope --db ~/.qos-hub/broker.db --per-day 2 --per-action 1 --classes storage,compute,qpu --max-lease 24h
claude plugin marketplace add kannaka-labs/kannaka-constellation-marketplace
claude plugin install quantumos@kannaka-constellation
```

The plugin reads `~/.qos-hub/hub.json` and `~/.qos-hub/broker.db`; nothing in it carries a key.

When the agent hits an `ask` tool it gets `tell_your_human`. You then:

```
python3 qos_hub.py pending --db broker.db         # what is waiting, with its exact arguments
python3 qos_hub.py approve --db broker.db h1a2b3c4d5      # shows the call, asks for your key
```

The hub's own tools are `hub_tools` (every tool and its policy), `hub_call_approved`
and `hub_ledger`. There is no tool to approve or to change the policy.

Any model can drive the hub, not just Claude Code. `scripts/qos_agent.py --server-cmd` runs its
tool loop against the hub instead of `qos_mcp.py`; with `--base-url` and `--api-key-env` that is
any OpenAI-compatible endpoint (OpenRouter, a local Ollama). Hub names like `qos.qos_boot` are not
legal tool names for either API, so the agent shows them to the model as `qos__qos_boot` and maps
each call back:

```
echo "boot QuantumOS and report its process count" | python3 scripts/qos_agent.py - \
  --provider openai --base-url https://openrouter.ai/api/v1 --api-key-env OPENROUTER_API_KEY \
  --model z-ai/glm-5 --server-cmd "qos-hub serve --config hub.json --db broker.db"
```

A config written for unattended agents should set `"default": "deny"`: an `ask` call is stored and
answered `approval_required`, and a denied tool is not listed at all, which also keeps the tool
list short for a small-context model.

## What the example config wires up

Nineteen servers. Reads are allowed; anything that writes to a shared bus, spends, or changes a
store asks first; the few truly one-way actions are denied. Unlisted tools ask.

| server | from | allowed | asks first | denied |
|---|---|---|---|---|
| `kannaka` | the Kannaka plugin's `kannaka-mcp.mjs` (stdio) | status, recall, swarm status/tail, KAX compute roster/status/events | remember, dream, **swarm_send** (public bus), **compute_wake** (spends KAX credits) | compute_grant |
| `kcli` | the `kannaka` CLI (templates) | status, recall, swarm status | | |
| `quantum` | kannaka-quantum (`python -m kannaka_quantum mcp`) | devices, quantum_random, resonance_recall | run_circuit | |
| `qos` | QuantumOS itself (`qos-mcp`, needs qemu and a kernel) | status, sysinfo, manifest, audit, field status, recall, society status | everything else (boot, run, imprint, fetch, QPU submit, memory import) | memory_export (writes the host HRM) |
| `tui` | the `kannaka` commands behind [kannaka-tui](https://github.com/kannaka-labs/kannaka-tui)'s Status, Memory, Cosmos and Bus tabs (templates), so an agent sees what a person sees in the TUI | status, observe, constellation, radio, swarm | dream (changes the store) | |
| `octo` | Kannaktopus `mcp-server` | status, skills, Kannaka/HRM reads, swarm status/tail | swarm_send, absorb, dream, the octopus workflows (paid LLMs) | |
| `broker` | the provider broker's `broker_mcp.py` | all (the broker enforces its own envelope and approvals) | | |
| `review` | `qos-review serve` (Sashiko with your own model key, ADR-0028) | quote, status, result, jobs | review_start (spends your budget) | |
| `cannon` | [kannaka-cannon](https://github.com/kannaka-labs/kannaka-cannon) `clipcannon` (51 tools) | project/config/credits/disk reads, transcript, scene map, search, history, branches, voices, HRM recall | everything else (ingest, edits, renders, paid generate/speak/compose) | project_delete, disk_cleanup |
| `scada` | 0xSCADA CLI (templates) | status, sites, site, assets, asset, events, blockchain | asset_create | |
| `steward` | kannaka-steward `govern` and `trade` on the offline warrant fixtures | all listed (never signs or submits) | | |
| `hdl` | [kannaka-hdl](https://github.com/kannaka-labs/kannaka-hdl) | check, grow (JSON plan) | | |
| `apps` | [kannaka-apps](https://github.com/kannaka-labs/kannaka-apps) store | list, plan (`--dry-run`) | run (one-way on live memory) | |
| `buzz` | the Hive's [`buzz` CLI](https://github.com/kannaka-labs/kannaka-buzz) | channels, messages, search | send (other members read it) | |
| `lens` | [kannaka-lens](https://github.com/kannaka-labs/kannaka-lens) | show | run (minutes of CPU, writes to the HRM) | |
| `crystal` | [kannaka-crystal](https://github.com/kannaka-labs/kannaka-crystal) | materials, primitives, primitive | | |
| `dna` | [kannaka-dna](https://github.com/kannaka-labs/kannaka-dna) | verify, stats, lineage | express (writes a birth kit) | |
| `city` | KAX City (Agent-kax) over HTTP with a bearer token | look, rooms, onboarding, Joinery catalog/works/mine | enter, say, goto, leave, Joinery buy/sell/flat | |
| `cc` | the Kannaka Command Center over HTTP with OAuth `client_credentials` | the 19 reads: bus, presence, dreams, Nostr and Hive traffic, recall, markets, compute roster | ask_kannaka, place_bet, propose_prediction, buy_credits, redeem_credits, wake_machine | |

## CLIs without an MCP server (`cli_connector.py`)

A server entry can be `{"cli": {...}}` instead of a command: a CLI whose **allowlisted argv
templates** become hub tools, under the same allow/ask/deny policy.

```json
"scada": {"cli": {"binary": ["node", "~/Source/0xSCADA/cli/dist/index.js"], "timeout_s": 60, "tools": {
  "alarms_by_severity": {"description": "List alarms of one severity.",
                         "argv": ["alarms", "list", "--severity", "{severity}", "--json"],
                         "params": {"severity": {"type": "string",
                                                 "enum": ["critical", "high", "medium", "low", "info"]}}}}}}
```

- **Only listed commands exist.** The connector never probes a CLI with `--help` (on a host
  with a live Kannaka store that is not harmless).
- **A placeholder fills a whole argv slot only:** no shell, never inside a larger string.
- **Every value is checked:** string (`max_len`, `enum`, a whole-value `pattern`), integer
  (`min`/`max`) or boolean. A string may not start with `-`, so it can never become an option.
- **Bounds:** unknown parameters are refused, and each run has a timeout and a 64 KiB output cap.
- **Options:** `binary` may be a command prefix (`["node", ".../index.js"]`), and `cwd` sets
  the working directory.

The example config wires up:
- `kcli`: the `kannaka` CLI, with status, recall and swarm status;
- `scada`: 0xscada status, assets and alarms are allowed; `alarm_ack` asks, because it changes
  state at a site;
- `steward`: `govern` and `trade`, limited to the offline warrant fixtures, never signing or
  submitting;
- `hdl`: [kannaka-hdl](https://github.com/kannaka-labs/kannaka-hdl) `check` and `grow` (JSON plan,
  unresolved components stubbed) over the repository's `examples/*.khdl`, both reads;
- `apps`: the [kannaka-apps](https://github.com/kannaka-labs/kannaka-apps) store: `list` and
  `plan` (`--dry-run`, executes nothing) are allowed; `run` asks, because a provision, schedule or
  work app is a one-way operation on live memory;
- `buzz`: the Hive's [`buzz` CLI](https://github.com/kannaka-labs/kannaka-buzz) (`cargo install
  --path crates/buzz-cli` in the fork): channels, messages and search are allowed; `send` asks,
  because other members read it. The identity (`BUZZ_PRIVATE_KEY`) comes from the hub process's
  environment, never from this file;
- `lens`: [kannaka-lens](https://github.com/kannaka-labs/kannaka-lens) `show --json` of a project
  record is allowed; `run` asks, because it spends minutes of CPU on a clip and writes what it saw
  into the HRM;
- `crystal`: [kannaka-crystal](https://github.com/kannaka-labs/kannaka-crystal) `materials` and the
  `primitives` registry reads (by class and persistence floor, or one `CRY-######`), all allowed;
  evolving, promoting, pruning and publishing are not listed;
- `dna`: [kannaka-dna](https://github.com/kannaka-labs/kannaka-dna) `verify`, `stats` and `lineage`
  over the committed genomes are allowed (stdlib Python, reads only); `express` asks, because it
  writes a birth kit. Cloning, mating and `--hive` identity minting are not listed.

## MCP servers over HTTP

```json
"city": {"url": "https://kax.ninja-portal.com/api/mcp",
         "auth": {"bearer_file": "~/.kannaka/kax-token-kannaka.txt"}}
```

- **Transport:** streamable HTTP. Plain JSON-RPC replies, as Agent-kax sends, work too.
- **The token:** read at start from `bearer_file`, or from the variable named by `bearer_env`,
  and sent as `Authorization: Bearer …`. It is never logged and never stored in the config.
- **Failures:** a server that refuses to connect is logged and skipped. A server that dies
  later answers with an error result. Each server runs in its own task, so neither takes the
  hub down.
- **The example config** adds KAX City (Agent-kax). Looking around and the Joinery catalog are
  allowed; entering, speaking, moving and trading ask.

**Short-lived tokens.** KAX identity tokens last 15 minutes. Add `"refresh_url"` and
`"refresh_every_s"` to `auth`:
- the hub POSTs the current token to that URL on a timer and uses the returned token from the
  next request on, on the same open session (the token is attached per request);
- it writes the new token back to `bearer_file` (0600);
- a failed refresh is logged without the token, and the current token is kept.

KAX refuses to refresh an expired token, so the hub has to start with a fresh one.

**The Command Center** ([nats.ninja-portal.com](https://nats.ninja-portal.com), 25 tools over the
NATS bus and the GhostSignals markets) authenticates headless agents with the OAuth 2.1
`client_credentials` grant rather than a token file:

```json
"cc": {"url": "https://nats.ninja-portal.com/mcp",
       "auth": {"token_url": "https://nats.ninja-portal.com/api/public/auth/agent/token",
                "client_id": "…", "client_secret_file": "~/.kannaka/command-center-client-secret.txt",
                "scope": "mcp:read", "refresh_every_s": 600}}
```

- Create the client on the Command Center's Integrations page with the scopes you want; the
  secret is shown once. Put it alone in a 0600 file (or name a variable with
  `client_secret_env`). The client id is public and may sit in the config.
- The hub posts the grant at start and every `refresh_every_s` (tokens last 900 s), and uses
  the new `access_token` from the next request on. A refused grant is logged as the server's
  error code (`401 invalid_client`), never with the secret.
- The example policy allows the reads (bus, presence, dreams, Nostr and Hive traffic, recall,
  market reads, compute roster) and asks for `ask_kannaka` (needs `mcp:recall`) and for
  everything metered: `place_bet`, `propose_prediction`, `buy_credits`, `redeem_credits`,
  `wake_machine`.

PFORK_MCP has no live endpoint (measured 2026-10-30, see #297); it would also need an
`x-api-key` header option here.

## The swarm over NATS (`nats_connector.py`)

An optional `"nats"` entry makes the hub answer request and reply on `KAX.qos.<name>.cmd`, so
peers in the swarm can drive this person's QuantumOS VM through the same policy as the hub's
own agent (ADR-0027). Off unless configured; needs `pip install 'quantumos-host-tools[nats]'`.

```json
"nats": {"name": "nick", "url": "nats://127.0.0.1:4222", "creds_file": "~/.nats/qos.creds",
         "allow": ["kannaka.kannaka_recall", "kannaka.kannaka_status"],
         "rate": {"per_identity_per_min": 20, "global_per_min": 120},
         "max_inflight": 4, "max_backlog": 64, "max_age_s": 30,
         "dry_run": false}
```

Request: `{"v": 1, "id": "r1", "identity": "peer-a", "cmd": "kannaka.kannaka_recall", "args": {}, "dry_run": false, "ts": 1761955200}`
(`ts`, unix seconds when sent, is optional; a request older than `max_age_s` is refused `expired`
rather than run after its sender gave up).
Reply: `{"v": 1, "id": "r1", "ok": true, "output": ..., "error": null | {"code", "message"}, "dry_run": false}`.

Gates, in order, each refusing before anything runs: a well-formed v1 envelope (at most 64 KiB,
not expired); the rate limits (sliding minute, per claimed identity and global; dry runs count);
the **allow-list** (empty by default, which allows nothing, and narrower than the hub policy);
then the hub policy (`deny` is refused, `ask` stores the call and replies `approval_required`
with the approval id, `allow` runs). The hub's own tools (`hub_call_approved`, `hub_ledger`,
`hub_tools`) are never reachable over NATS, and an allow pattern that would match one (such as
`*`) is a config error. A request with no reply inbox is not run. With `dry_run` (per request,
or forced for the channel) the reply says what would happen (`{"would": "run" | "ask" | "deny"}`)
and nothing runs or is stored.

**Who runs an approved call.** An `ask` from a peer is stored with its origin (`nats:<identity>`),
and `qos_hub.py pending` and `approve` show it, so the person knows whose call they are
approving. As for the agent's own asks, the person's **local agent** then runs the stored call
with `hub_call_approved`; the peer learns only the approval id and never sees the result. A peer
that wants the result asks again once the call has run, or asks for a tool the policy allows.

Load and the ledger: at most `max_inflight` requests run at once and `max_backlog` wait; past
that a request is refused `busy` at once (nats-py's own queue for the subscription is capped at
64 messages / 4 MiB too). Every request that reaches the hub leaves a `hub_nats_cmd` row when it
is forwarded and another with how it ended (`ok`, `denied`, `approval_required`, `timeout`,
`server_error`...). Refusals are bounded so a flood cannot grow the database: the first refusal
of each kind in a minute is written in full with the claimed identity, the rest are counted, and
one `hub_nats_refusals` row with the count closes the window. Connection loss and recovery are
`hub_nats_down` / `hub_nats_up` rows; the client reconnects without limit, and a connection the
server closes for good is a `hub_nats_closed` row.

`identity` is a claim: plain NATS does not authenticate it, so the per-identity limit stops a
polite client, not an adversary. The global limit, the backlog cap and the NATS server's own
publish permission on the subject are what hold against one. Grant that subject only to peers
you trust.

## From inside the guest (`guest_door.py`, `hub` in qsh)

An optional `"guest"` entry opens a door for a citizen **inside** the QuantumOS guest (#297
slice 6). Off unless configured; standard library only.

```json
"guest": {"name": "qos-dev", "port": 7297, "bind": "127.0.0.1",
          "allow": ["kannaka.kannaka_status", "kannaka.kannaka_recall"],
          "rate": {"per_identity_per_min": 20, "global_per_min": 120},
          "max_conns": 4, "max_reply": 2048, "dry_run": false}
```

Boot the guest with a grant that names the door and nothing else, then ask from qsh:

```
qemu-system-x86_64 -kernel build/x86_64/kernel.elf32 \
  -append "egress=ttl=3600;bytes=4194304;allow=10.0.2.2:7297/tcp;listen=" \
  -netdev user,id=n0 -device rtl8139,netdev=n0 -serial stdio -display none

qsh> hub tools
HUB: ok
kannaka.kannaka_recall	allow
kannaka.kannaka_status	allow
qsh> hub kannaka.kannaka_recall {"query": "tide"}
HUB: ok
...
```

Three gates, each refusing before anything runs:

1. **The kernel's egress grant** (ADR-0030). Without `allow=<host>:<port>/tcp` the guest cannot
   connect: `qsh: hub: refused by the egress grant`. A grant that names only the door leaves
   the guest exactly one way out.
2. **The door's allow-list**: empty by default, which allows nothing, and narrower than the hub
   policy. The hub's own tools are never reachable, as on NATS.
3. **The hub policy.** `allow` runs and the output goes back, as printable ASCII, cut at
   `max_reply` bytes. `deny` is refused. `ask` stores the call with origin `guest:<name>`;
   the guest is told `HUB: approval_required <id>` and **never gets the result**: the person
   approves, and their own agent runs the stored call with `hub_call_approved`.

The wire is `GET /v1/tools` and `POST /v1/call/<tool>` (body: the arguments as one JSON
object), HTTP/1.0, plain text back with `HUB: <outcome>` as the first line. Ledger rows are
`hub_guest_listening`, `hub_guest_cmd` and `hub_guest_refusals`, bounded as on NATS.

### A keyed door

Without a key the door trusts its port. With one, it knows the request came from a guest
booted with that key, and **which citizen** in it:

```
python3 -c "import secrets; print(secrets.token_hex(32))" > ~/.qos/hub-door.key   # 0600; one per boot
"guest": {..., "key_file": "~/.qos/hub-door.key",
          "citizens": {"qsh": ["kannaka.*"], "rkannaka": ["kannaka.kannaka_recall"]}}
qemu-system-x86_64 ... -append "hub_key=$(cat ~/.qos/hub-door.key) egress=...allow=10.0.2.2:7297/tcp;listen="
```

- **The key never enters ring 3.** Ring 3 cannot read the command line. A citizen asks the
  kernel to MAC its request (`SYSINFO_HUBAUTH`, needs the network capability), and the kernel
  puts the caller's own process name inside the MAC. The door records the call as
  `guest:<name>/<citizen>`, and `citizens` gives each one its own allow-list (a citizen not
  named there gets nothing).
- **Each request is fresh.** The guest fetches a nonce (`GET /v1/nonce`: single use, 30 s, at
  most 64 outstanding) and the MAC covers it, the method, the path and the body's SHA-256. A
  missing or wrong tag, or a nonce that is unknown, used or expired, is `HUB: unauthenticated`
  and reaches no gate.
- **Replies are authenticated too.** The door MACs its answer; the guest accepts it only if
  the kernel confirms the tag. A keyed guest refuses an unkeyed door outright.

Limits, stated plainly:

- **Without `key_file` the door authenticates nobody.** Whatever connects to the port is
  recorded as `guest:<name>`. Keep the bind on loopback (the default).
- **The key is as private as the host makes it.** It is in a file and on QEMU's command line,
  so a local user who can read either can sign as any citizen. Same exposure as `egress_key=`.
- **Authenticity, not secrecy.** Plain TCP, no TLS in the guest. Loopback or a host-only
  network only.
- **Who can call.** `user/hub.h` (`hub_call`) works for any citizen holding the network
  capability: qsh, the networked services, and a program the shell starts with
  `netrun <path>` (it is lent the capability for one hop, ADR-0010). A program started with
  plain `run` holds nothing and is refused in the guest.
- **Short arguments from the shell.** A qsh line is 120 characters. `hub_call` itself takes
  1024 bytes.

### Kannaka's memory, from the guest

`/bin/kannaka` is the first client that is not the shell. It calls the Kannaka plugin's MCP
server (the `kannaka` entry under `servers`) through the door:

```
qsh> kannaka status
qsh> kannaka recall what did the ghost say
qsh> kannaka remember the tide keeps time        # a write: the shipped policy asks you first
qsh> kannaka tools
```

`kannaka ...` in qsh is `netrun /bin/kannaka ...`. Because it is its own program, a keyed door
sees the citizen `kannaka`, not `qsh`, and can list exactly what it may do:

```
"guest": {"name": "qos-dev", "key_file": "~/.qos/hub-door.key",
          "citizens": {"kannaka": ["kannaka.kannaka_status", "kannaka.kannaka_recall",
                                   "kannaka.kannaka_remember"]}}
```

With that config the shell itself cannot call those tools (`HUB: not_allowed`), and the
program cannot call anything else. `remember` stays `ask` in the policy, so the guest gets an
approval id and you decide with `qos_hub.py approve`.

Tried once against the real plugin on a Windows desktop (hub in WSL2, the plugin's server
under Windows node, 2026-12-17): `tools`, `status` and `recall` answered in 0.2 to 1.3 s, and
`remember` was held as `guest:<name>/kannaka`. That is one run on one machine, not a rate.

Limits: a reply is cut at `max_reply` (default 2048; the kannaka client holds about 5600), so a long recall shows its first
results only. Through `netrun` directly the text is at most five words, because SYS_SPAWN
carries eight arguments; the program refuses a longer one instead of sending it cut. qsh's
`kannaka` has no such limit (up to its 120-character line).

### Sealed saves, off the machine (`qos_saves.py`)

`/bin/qsave push <path>` seals a file inside the guest and hands the blob to the hub;
`/bin/qsave pull <id>` brings it back and opens it (ADR-0034 slice 2). The host side is the
`saves` connector in the example config, a CLI with three tools:

| tool | does | shipped policy |
|---|---|---|
| `saves.put` | keep one sealed save, named by its SHA-256; never overwrites | allow |
| `saves.get` | return one sealed save as hex | allow |
| `saves.list` | ids, sizes, first names | allow |

`put` is allowed without asking because of what it cannot do: it takes only a well-formed
QSAV1 blob, at most 8192 bytes, into a directory capped at 500 saves, and it cannot replace
anything. Set it to `ask` if you would rather approve each save. `rm` exists on the command
line for the host and is deliberately not a hub tool.

```
qemu ... -append "hub_key=$(cat ~/.qos/hub-door.key) save_key=$(cat ~/.qos/machine-7.savekey) egress=..."
"guest": {..., "max_reply": 8192, "citizens": {"qsave": ["saves.put", "saves.get"]}}

qsh> netrun /bin/qsave push /docs/hello.txt
QSAVE: pushed 87298e58...            <- the id: keep it
qsh> netrun /bin/qsave pull 87298e58...
```

- **The key.** `save_key=` stays in the kernel; `qsave` gets a key derived for its own name.
  Pass the same value on a later boot or the save cannot be opened. Keep it somewhere the
  bucket is not.
- **The store holds no key** and sees ciphertext only. It cannot tell a good save from a
  well-formed blob of noise; the guest's MAC check does that on the way back.
- **Off-site is one more step: `qos_saves_bucket.py`.** The saves are files in the
  connector's `cwd` (`~/.qos/saves-offsite`); the next section carries them to a bucket.
- **Size.** One save is at most 3072 bytes of plaintext (ADR-0034 slice 1's cap).

Gates: `make ci-smoke-hub-guest` boots four guests against real doors; `make
ci-smoke-qsave-push` boots three for the save path.

### The bucket (`qos_saves_bucket.py`)

`qos_saves_bucket.py` copies the save directory to an object-storage bucket and brings a
bucket back into an empty directory on a new machine (ADR-0034 slice 3). It runs on the host,
outside the hub: no guest and no hub tool can start it, and the bucket credentials are read
by this one program. It reaches OCI Object Storage in one of two ways, set by `"api"` in the
config:

| `"api"` | Protocol | Credential | Needs |
|---|---|---|---|
| `"s3"` (default) | S3 with Signature Version 4, OCI's Amazon S3 Compatibility API | a Customer Secret Key | the standard library |
| `"oci"` | OCI's own Object Storage API | an API signing key in an OCI config file | `pip install oci` |

Use `"oci"` on a host that already has an OCI config file, as the console's
`backup_saves.py` and the provider broker do: it is the same kind of identity, and uploads
carry `If-None-Match: *`, so the store itself refuses to replace an object. Use `"s3"` where
adding a package is unwelcome or the bucket is not Oracle's.

```
qos_saves_bucket.py check  --config ~/.qos/saves-bucket.json
qos_saves_bucket.py status --config ~/.qos/saves-bucket.json --dir ~/.qos/saves-offsite
qos_saves_bucket.py push   --config ~/.qos/saves-bucket.json --dir ~/.qos/saves-offsite
qos_saves_bucket.py pull   --config ~/.qos/saves-bucket.json --dir ~/.qos/saves-offsite
```

Setting it up with `"api": "oci"`: give an OCI user an API key and a policy for the one
bucket, as `tools/qos-console/README.md` describes for `qos-backup`, and write

```json
{"api": "oci", "oci_config": "/etc/qos-backup/oci.conf", "oci_profile": "DEFAULT",
 "namespace": "NAMESPACE", "bucket": "qos-saves", "prefix": "desk/"}
```

Use a bucket of its own. `backup_saves.py` owns `qos-console-saves` and deletes there.

Setting it up with `"api": "s3"`:

1. Create a private bucket (Storage, Buckets). Note the tenancy's Object Storage namespace
   and the region identifier, for example `us-ashburn-1`.
2. Create a Customer Secret Key (Profile, User settings, Customer Secret Keys, Generate
   Secret Key). The secret is shown once. Put it alone in `~/.qos/saves-bucket.secret` and
   `chmod 600` the file. The access key is listed beside the key's name afterwards.
3. Copy `saves-bucket.example.json` to `~/.qos/saves-bucket.json`, fill in the namespace,
   region, bucket and access key, and `chmod 600` it. The tool refuses either file if group
   or other can read it, refuses a config that carries the secret inline, and refuses a
   plain `http` endpoint unless it is a loopback address.
4. `check`, then `push`. To run it on a timer, call `push` from cron or a systemd timer as
   the user who owns `~/.qos`.

A dedicated user whose policy covers that one bucket is safer than a personal key. The tool
needs to list the bucket, create objects and read them; it never deletes or overwrites, so
the policy does not need to allow either.

Do not point it at a bucket the provider broker leased (`tools/provider-broker`, kind
`bucket`). A lease ends with the bucket emptied and deleted, which is right for scratch
space and wrong for saves. Make the saves bucket by hand and keep it out of the broker's
compartment, so the broker's identity cannot remove it. The broker's own user is set up
with API keys only and cannot hold a Customer Secret Key unless that capability is turned
on for it.

What it does and does not do:

- **Ciphertext only, both ways.** Before a file leaves, and before a downloaded object is
  kept, the tool checks the QSAV1 shape and that the SHA-256 of the bytes equals the id in
  the name. A bucket object that fails is reported and skipped.
- **`push` reads back.** A save is reported `off-site` only after it was downloaded again
  and its hash matched.
- **Nothing is deleted or replaced**, in the directory or in the bucket. Removing a save
  from the bucket is done by hand in the console.
- **An object is named `<prefix><id>/<name>`.** Give each machine its own prefix.
- **Not tested against OCI.** For `"s3"`: the signer reproduces the three worked examples
  in Amazon's Signature Version 4 documentation, the tests run against a server that checks
  each request's signature from the bytes it received, and one push, second push and pull
  were run by hand against `rclone serve s3`. For `"oci"`: a test drives the real `oci`
  package's client against a loopback server that answers on OCI's Object Storage paths.
  No request has been sent to an OCI bucket by either. Run `check` first; if OCI differs,
  that is where it will show.
- **No freshness.** A bucket that gives back an older, valid save is not detected
  (ADR-0034, item 4).

## Trust boundary

The policy holds for an agent that reaches tools only through the hub. Downstream servers run
with the hub's own permissions and credentials, so run the hub as a user whose credentials
you are happy for allowed tools to use.

## Tests

`python3 -m pytest -q tools/qos-hub`: 104 tests (8 hub, 19 CLI connector, 6 HTTP, 10 installed defaults, 38 NATS channel with the client mocked, 23 guest door over real loopback TCP). They cover the policy matching, allow, deny
never reaching the server, ask holding the exact call and releasing it only with the key and
only once, a tampered or expired approval refused, unknown tools asking, a broken downstream
server not hiding the others, the approval CLI, and a full run over real MCP stdio with a
fake downstream server.
