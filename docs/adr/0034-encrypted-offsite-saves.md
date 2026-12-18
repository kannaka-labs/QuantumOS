# 34. Encrypted off-site saves: threat model, key handling without secure storage, the QSAV1 format, and the first slice

Date: 2026-11-01

Status: Proposed (slice 1 implemented; its CI gate has not yet run under QEMU, see Verification)

## Context

Issue #281 is the storage thread named in ADR-0026 (the off-site backup, OCI Object Storage,
PR #282) and ADR-0033 (the "storage work" that November kernel capacity goes to). This ADR covers
only its first slice, **encrypted off-site saves**. When this was written the issue text itself
was not readable from the working environment (`gh` needed approval), so the scope below is taken
from the task statement and from what ADR-0026, ADR-0033 and the tree say about #281. Check it
against the issue before accepting.

What a "save" is today (read from the tree, not assumed):

- `sync` / `SYS_SYNC` (qsh `sync`, user/usys.h `sync_()`) flushes the RAM overlay as a ustar
  archive to the QDSK volume (ADR-0007), together with the field and audit sections. QDSK has
  per-section checksums (rotate-xor additive, seed 0x517E7A11). That is an **error detector, not
  an authenticator**: anyone who can write the disk can produce a valid checksum. ADR-0007
  already states the disk is "attacker-writable while the machine is off".
- Only qsh holds the filesystem-write grant (`citizens.c` `grant_fswrite`, `syscall.c`
  `has_fs_write_cap`). A program started with `run /bin/x` can read files and print, and cannot
  write one.
- `SYS_QRAND` is capability-gated (`sys_qrand`, `syscall.c`): it needs a quantum-pool read cap,
  which `citizens.c` mints only for services with `grant_quantum_pool`. A program started with
  `run` (`sys_spawn`) holds no caps, so `qrand_fill` returns EPERM there. `/bin/qsave` therefore
  tries it and, on refusal, derives the rng input from the tick count and prints
  `QSAVE: rng=fallback`. The permission is deliberately not widened for `run` programs.
- `SYS_QRAND` can be a timer-seeded generator, not a CSPRNG. The boot labels say so
  ("Entropy: unseeded at boot (timer default, not from a QPU)"; ADR-0025).
- There is no secure storage in the guest: no TPM, no keyring, no sealed memory, one flat ring-3
  address space per process, and the kernel does not zero a process's pages or its args page on exit.

## Threat model

Assets: the confidentiality and integrity of a save (a file or the synced archive) once it
leaves the guest.

Adversaries, in scope for slice 1:

1. **Off-site storage operator or network observer** (the future IPFS or OCI hop) who can read,
   copy, replay, truncate, extend or modify a stored blob. Needs: confidentiality, and
   tamper/truncation/extension detection before any plaintext is produced.
2. **Whoever holds the disk or the blob while the machine is off**: same needs.
3. **A forger without the key**: must not be able to make a blob that verifies.

Out of scope for slice 1, stated so nobody assumes otherwise:

- A **compromised guest** while it holds the key. Ring-3 code that can read the args page or
  process memory can read the key. There is no defence against that without secure storage.
- **Rollback / replay of an older valid blob.** A genuine old blob still verifies. Freshness needs
  a monotonic counter or a signed manifest, which is a later slice.
- **Traffic analysis**: the blob length equals plaintext length + 64, so size leaks.
- **Console exposure**: slice 1 prints the key on the command line the operator types, which
  the serial log shows (see Key handling).
- Deniability, forward secrecy, key rotation.

## Decision

### Key handling inside a guest with no secure storage

The honest position: the guest cannot protect a key at rest, so **the key is never at rest in
the guest**. Slice 1 therefore:

- takes a 32-byte master key as 64 hex characters in argv (`run /bin/qsave seal <path> <key>`)
  and holds it only in the tool's stack, wiping every derived key and the master copy with a
  volatile write before exit (`qsave_wipe`). The kernel-owned read-only args page cannot be
  wiped by the process and is not cleared on exit. That is a known residual, not a fix.
- never writes the key or any plaintext derivative to the RAM overlay or to QDSK. `/bin/qsave`
  holds no write grant, so it **cannot** create a file. A blob leaves only through the console
  (slice 1) and later through a transport (slices 2+).
- derives three independent subkeys with HMAC (below) so one master key never keys two
  primitives directly.
- tolerates a weak RNG. The nonce is synthetic (SIV-style), so a repeated or predictable
  `SYS_QRAND` output (or the tick-count fallback above, the normal path under `run`) cannot repeat a
  nonce for two different plaintexts. Only an identical plaintext sealed twice under the same key
  with the same rng input yields the same blob, which reveals only that equality.

Where the key comes from in later slices (not built here): a host-admitted session key delivered
over the authenticated COM2 plane (ADR-0019 pattern: host holds the secret, the guest gets a
per-boot value), or derived on the host and passed on the kernel command line like `qseed=`.
Both put the long-term secret on the host, not in the guest. Slice 1's typed-in key is a
**test-grade** channel: it is in the serial log. The smoke key is a public constant for that
reason; it protects nothing.

### Cipher and integrity: only primitives already in the tree

`user/sha256.h` already provides SHA-256 and `hmac_sha256` (RFC 2104) and a constant-time
`hmac_sha256_equal`. Nothing new is imported. Suite 1 is **HMAC-SHA256 in counter mode as the
stream cipher, with HMAC-SHA256 encrypt-then-MAC**. HMAC-SHA256 is a standard PRF, so counter-mode
keystream from it is a sound stream cipher. It is slow (two SHA-256 passes plus key padding per
32 bytes) but needs no table, no SIMD and no new code, which matches ADR-0004 and the
`-mno-sse` user flags.

```
enc_key   = HMAC(master, "QSAVE1-enc")
mac_key   = HMAC(master, "QSAVE1-mac")
nonce_key = HMAC(master, "QSAVE1-nonce")
keystream block i (32 B) = HMAC(enc_key, nonce[16] || i as u64 LE)
ciphertext = plaintext XOR keystream
mac        = HMAC(mac_key, header[0..32) || ciphertext)
nonce      = HMAC(nonce_key, rng[16] || plaintext)[0..16)
```

Rejected: a bare `SHA256(key || nonce || ctr)` keystream and a `SHA256(key || msg)` MAC
(length-extension-prone, no key separation); porting ChaCha20-Poly1305 or AES-GCM (new
audited-code surface for no slice-1 gain; revisit if throughput matters).

Limits to know: per key, the synthetic nonce is 128 bits, so collisions are negligible at any
realistic number of saves; identical plaintext under one key and identical `rng` gives an
identical blob (an equality leak, accepted).

### Save format QSAV1 (little-endian, self-describing)

```
off  size  field
  0     4  magic "QSAV"
  4     2  version = 1
  6     2  suite   = 1  (HMAC-SHA256-CTR + HMAC-SHA256 EtM)
  8    16  nonce
 24     8  plaintext length
 32    32  mac
 64     n  ciphertext
```

The integrity proof is the MAC over `header[0..32) || ciphertext`, so version, suite, nonce
and length are all authenticated. Verification order is fixed: structural checks (length ≥ 64,
magic, version, suite, `length == blob size - 64` so truncation and trailing bytes fail), then
the MAC in constant time, and only then decryption. An unknown version or suite is refused, never
guessed at. The same rules hold in `user/qsave.h` and in `scripts/qsave_check.py`, which exists
as an **independent implementation** (hashlib/hmac only), so a wrong C primitive cannot
agree with it by accident.

### Minimal first slice (this change)

| piece | file |
|---|---|
| freestanding seal/open + wipe, header-only | `user/qsave.h` |
| tool `/bin/qsave seal\|open <path> <key>` (initrd, not a service) | `user/qsave.c` |
| host parser, MAC verifier, decryptor, fixture sealer | `scripts/qsave_check.py` |
| host unit tests: all lengths, every single-bit flip (all 8 bits of every byte), wrong key, truncation, extension, log parsing | `scripts/test_qsave_check.py` |
| gate | `make ci-smoke-qsave` (also `make qsave-check-test`, host only), CI job `encrypted-save` |

`seal` reads a file of up to 3072 bytes (a hard slice-1 cap; larger saves need streaming),
prints the blob as `QSAVE: blob <64 hex>` lines (32 bytes per line, 76 characters; the kernel
truncates a console write at 127 characters, and host checker and test use the same width) plus `QSAVE: blob-end len=N`, then proves in
process: the blob opens to the input, and a flipped ciphertext bit, a flipped nonce bit and a
wrong key are each refused (an empty plaintext has no ciphertext byte to flip and prints
`tamper rejected (2/2, empty pt)`). `open` takes a raw or hex-text blob and prints the plaintext length and
SHA-256, not the plaintext. The gate then has the **host** extract the blob from the QEMU
log, verify the MAC with the known key, decrypt, and compare to `rootfs/docs/hello.txt`; the
same blob must fail under a wrong key (anti-vacuous, ADR-0016).

### Not in this slice (ordered)

1. Streaming / large saves and sealing the real QDSK archive (needs a write path for a non-qsh
   citizen or a kernel-side hook; the write grant is deliberately qsh-only).
2. Key delivery from the host (COM2 session key or command line), removing the typed key.
3. Transport: egress-granted upload (ADR-0030) to OCI/IPFS, content addressing of the blob.
4. Freshness: a signed manifest or counter against rollback.

### Slice 2 (2026-12-17): the key comes from the host, the blob leaves through the hub

Items 2 and 3 of the list above, in their smallest working form. Item 1 (large saves) and
item 4 (freshness) are still open.

**Key delivery.** The host boots the kernel with `save_key=<64 hex>`. The kernel keeps it in
ring 0 and never hands it out. A citizen that holds the network capability asks for *its own*
save key (`SYSINFO_HUBAUTH` mode 3) and gets

```
citizen_key = HMAC-SHA256(save_key, "qos-save-v1\n" || citizen name)
```

with the name taken from the kernel's process table (initrd basenames, fixed at build time).
So `/bin/qsave` seals under the key for `qsave`, another program gets another key, and no
program holds the host's. Nothing is typed, nothing is in argv, and the serial log holds no
key (the gate checks all three values). The host must pass the **same** `save_key=` on a later
boot to open an old save: unlike `hub_key=`, it is per machine, not per boot. A launcher
should derive it per machine from one master it keeps (for example
`HMAC(master, machine id)`), which is the "per-machine key" option of issue #281.

The residuals of slice 1 still hold in a smaller form: the derived key is in the tool's memory
while it runs, and it is wiped before exit. The key is also on QEMU's command line on the
host, as `egress_key=` and `hub_key=` are.

**Transport.** `qsave push <path>` seals, checks that the blob opens back to the input, and
sends it as hex through the hub's guest door (ADR-0027) to a host tool, `saves.put`.
`qsave pull <id>` fetches by id and opens. Both need `netrun`: the egress grant, the door's
per-citizen list (`"qsave": ["saves.put", "saves.get"]`) and the hub's policy all apply.

The host tool is `tools/qos-hub/qos_saves.py`, run by the hub's CLI connector. It:

- stores **only well-formed QSAV1 blobs**. It holds no key and cannot check the MAC; the
  shape check stops plaintext arriving by accident, not a guest that wants to leak;
- names a save by the **SHA-256 of the blob**, never overwrites, and re-hashes on read;
- is bounded (8192 bytes a save, 500 saves by default).

The guest does not trust the store: after `put` it compares the returned id with its own hash
of the blob, and after `get` it hashes what came back **before** any decryption. A store or
door that returns other bytes is refused by content address; a blob sealed under another key
is refused by the MAC.

**Where "off-site" is.** The store is a directory on the host. Getting it off the machine is
the host's job, with the host's credentials: sync that directory to private object storage
(OCI Object Storage, R2). That keeps issue #281's rule (the storage key never enters the VM)
and puts it one step further out: the key is not in the hub or the store either. What a
bucket holds is ciphertext named by its hash. **Not built here:** the sync itself, mirrored
deletion, and a restore drill from a real bucket. No bucket was used in testing. (Slice 3,
below, builds the sync.)

Rejected for this slice: uploading from the guest straight to a bucket (credentials in the
VM, and a TLS stack the guest does not have); returning the host's key to ring 3; sealing in
the kernel (crypto and file I/O in ring 0 for no gain while the tool is the only caller).

Gate: `make ci-smoke-qsave-push` (three boots; CI job `qsave-push`). Revert-confirmed twice:
a kernel that hands out `save_key` underived fails case a (the host's independent derivation
no longer opens the blob); a guest that skips the content-address check fails case g.

### Slice 3 (2026-12-18): the directory reaches a bucket

`tools/qos-hub/qos_saves_bucket.py` carries the host directory to a bucket (`push`) and a
bucket into a directory (`pull`). It is a host program, run by the person or a timer, and it
is not a hub tool: a guest can ask the hub to keep a save, and cannot ask anything to talk to
the bucket.

- **Protocol.** S3 with Signature Version 4 over https, which OCI Object Storage accepts on
  its Amazon S3 Compatibility API with a Customer Secret Key. Standard library only. OCI's
  native API was not used because its request signing needs RSA, which the standard library
  does not have. The listing uses the original ListObjects call with `marker`, because
  Oracle's support page lists that call and does not list ListObjectsV2. No user metadata
  and no conditional headers are sent, for the same reason: Oracle's page does not say they
  are supported.
- **Credentials.** A config file and a separate secret file, both refused unless private to
  the owner. The secret is never printed, never on a command line, and an error from the
  store is reduced to its status and error code before it is shown.
- **What crosses.** Each blob is re-checked on the way out and on the way in: QSAV1 shape,
  and SHA-256 equal to the id in its name. The request carries the blob's SHA-256 as the
  signed payload hash. `push` then downloads the object and compares the hash before it
  reports the save as off-site.
- **No deletion, no overwrite**, on either side. Mirrored deletion is left out on purpose: a
  sync that deletes would let a wiped directory empty the bucket.
- **Object name.** `<prefix><id>/<name>`, so one listing gives ids and names and a restore
  needs no second call per object.

**Amended the same day: a second transport.** `"api": "oci"` in the config uses OCI's own
API through the `oci` package and an API signing key. Slice 3 was first written without
noticing that `tools/qos-console/backup_saves.py` (#282) already reaches OCI that way, with
a user scoped to one bucket; a host set up for it would have needed a second kind of
credential for no reason. Both transports now sit behind the same three calls (list, put,
get) and the same checks. On this path an upload carries `If-None-Match: *`, so the store
refuses a replacement; on the S3 path Oracle's page does not promise that header, and the
tool relies on listing first. The two tools stay separate on purpose: `backup_saves.py`
mirrors deletions for machines that expire, and holds the key; this one never deletes and
holds none. They must not share a bucket. Tested with the real `oci` client against a
loopback server on OCI's paths, and with a stand-in client; removing `If-None-Match` fails
three tests.

Not built: freshness (item 4 above; a bucket can still serve an older valid save), large
saves (item 1), and a timer unit. **Not run against OCI.** The checks were: Amazon's three
published signature examples; a test server that verifies each request's signature from the
bytes received with its own code; and a manual push, repeat push and pull of seven saves
against `rclone serve s3` (rclone 1.76.1), which also rejected a wrong secret. Tests:
`tools/qos-hub/test_qos_saves_bucket.py`, run by the QOS Console workflow. Five guarantees
were removed one at a time and a test failed each time: the check on pulled objects, the
read-back, the re-check of local files, the https rule, and the truthful payload hash.

## Consequences

- Off-site holders see only ciphertext, and any change to a blob is detected before plaintext exists.
- The key problem is moved, not solved: the guest still sees the key while it runs.
- The format is versioned and suite-tagged, so a faster AEAD can be added as suite 2 without
  breaking readers.
- Cost: ~64 bytes overhead, and speed bounded by the user-space HMAC (fine for KB-sized saves).

## Verification (what was and was not run)

Run: `python3 scripts/test_qsave_check.py` (pass) and `make -n ci-smoke-qsave` (resolves).

Not run: the C tool was **not compiled**, `make` was **not run** and `make ci-smoke-qsave` was
**not run**. The authoring machine has no gcc, make, nasm or qemu on PATH (only Python and
clang). C/Python agreement is therefore unproven until CI runs the gate; that is the first thing
to check. An earlier, abandoned `qenc` draft (bare `SHA256(key||...)` keystream, the construction
rejected above) was removed rather than kept as a second path.

Before moving the Status beyond Proposed: record here that `make ci-smoke-qsave` actually ran green
in CI (the blockers found in review, the `run` quantum-pool EPERM and the 127-character console
write cap, are fixed in source but unproven under QEMU).

## References

ADR-0004 (integer-only), ADR-0007 (QDSK), ADR-0016 (anti-vacuous gates), ADR-0017 (honest
slices), ADR-0019 (authenticated plane), ADR-0025 (entropy labels), ADR-0026, ADR-0030
(egress grant), ADR-0033; issue #281.
