/**
 * QuantumOS /bin/qsave - seal and open encrypted off-site saves (#281 slice 1, ADR-0034).
 *
 *   run /bin/qsave seal <path> <key64hex>   read <path> (initrd or overlay), seal it into a
 *                                           QSAV1 blob, print the blob as hex lines, then
 *                                           prove in-process that it opens and that tampered
 *                                           copies and a wrong key are refused
 *   run /bin/qsave open <path> <key64hex>   read a blob file (raw, or hex text), verify the
 *                                           MAC, decrypt, print length + sha256 of the plaintext
 *
 * Output lines (the host checker and `make ci-smoke-qsave` grep these):
 *   QSAVE: blob <hex>            the blob, QS_LINE_BYTES (32) bytes = 64 hex chars per line
 *                                (76 chars with prefix; the kernel truncates a console write at 127)
 *   QSAVE: blob-end len=<n>
 *   QSAVE: pt-sha256 <hex>
 *   QSAVE: rng=fallback          SYS_QRAND was refused (a `run` program holds no quantum-pool cap);
 *                                the nonce then rests on the tick count + plaintext (synthetic nonce)
 *   QSAVE: roundtrip ok | tamper rejected | open ok len=<n> | open FAILED (...)
 * Needs no capability beyond reading files (SYS_QRAND is tried, with a fallback); it never writes a file
 * (the key must not land in the overlay or on the QDSK disk), and has no network yet.
 *
 * SPDX-License-Identifier: GPL-2.0-only
 */

#include "libq/libq.h"
#include "qsave.h"

/* push/pull move a whole sealed blob as hex through the hub's guest door (ADR-0034 slice 2),
 * so this program asks hub.h for more room than a shell line needs. */
#define HUB_BODY_MAX 7168
#define HUB_REPLY_MAX 8704
#include "hub.h"

#define QS_MAX_PT 3072
#define QS_MAX_BLOB (QS_MAX_PT + QSAVE_HDR_LEN)
#define QS_LINE_BYTES 32 /* keep in sync with BYTES_PER_LINE in scripts/qsave_check.py */

static uint8_t g_in[2 * QS_MAX_BLOB + 64]; /* file bytes (raw or hex text) */
static uint8_t g_blob[QS_MAX_BLOB];
static uint8_t g_copy[QS_MAX_BLOB];
static uint8_t g_pt[QS_MAX_PT];

static __attribute__((noreturn)) void die(const char *msg, long code) {
    write_str(msg);
    exit_(code);
    for (;;) {
    }
}

static int hexval(char c) {
    if (c >= '0' && c <= '9') {
        return c - '0';
    }
    if (c >= 'a' && c <= 'f') {
        return c - 'a' + 10;
    }
    if (c >= 'A' && c <= 'F') {
        return c - 'A' + 10;
    }
    return -1;
}

static int str_eq(const char *a, const char *b) {
    while (*a && *a == *b) {
        a++;
        b++;
    }
    return *a == *b;
}

static int parse_key(const char *s, uint8_t key[QSAVE_KEY_LEN]) {
    for (int i = 0; i < QSAVE_KEY_LEN; i++) {
        int hi = hexval(s[2 * i]);
        int lo = hi < 0 ? -1 : hexval(s[2 * i + 1]);
        if (hi < 0 || lo < 0) {
            return -1;
        }
        key[i] = (uint8_t)(hi * 16 + lo);
    }
    return s[2 * QSAVE_KEY_LEN] == 0 ? 0 : -1; /* exactly 64 hex chars */
}

/* Read a whole file into buf; returns length, or -1 (missing) / -2 (too big). */
static long slurp(const char *path, uint8_t *buf, long cap) {
    long fd = open_(path);
    if (fd < 0) {
        return -1;
    }
    long n = 0;
    for (;;) {
        long r = read_(fd, buf + n, cap - n);
        if (r < 0) {
            n = -1;
            break;
        }
        if (r == 0) {
            break;
        }
        n += r;
        if (n >= cap) {
            long extra = read_(fd, g_copy, 1); /* anything left over? */
            n = extra > 0 ? -2 : n;
            break;
        }
    }
    close_(fd);
    return n;
}

static void put_hex_line(const char *prefix, const uint8_t *p, int n) {
    static const char hx[] = "0123456789abcdef";
    char line[160];
    int o = 0;
    while (*prefix) {
        line[o++] = *prefix++;
    }
    for (int i = 0; i < n; i++) {
        line[o++] = hx[p[i] >> 4];
        line[o++] = hx[p[i] & 15];
    }
    line[o] = 0;
    write_str(line);
}

static void print_sha(const uint8_t *p, uint32_t n) {
    uint8_t d[32];
    sha256(p, n, d);
    put_hex_line("QSAVE: pt-sha256 ", d, 32);
}

static void say_int(const char *fmt, long v) {
    char b[96];
    snprintf(b, sizeof(b), fmt, (int)v);
    write_str(b);
}

static int cmd_seal(const char *path, const uint8_t key[QSAVE_KEY_LEN]) {
    long n = slurp(path, g_in, QS_MAX_PT);
    if (n == -1) {
        die("QSAVE: seal FAILED (cannot read input)", 2);
    }
    if (n == -2) {
        die("QSAVE: seal FAILED (input over the 3072-byte slice-1 cap)", 2);
    }
    uint8_t rng[16];
    if (qrand_fill(rng, sizeof(rng)) < 0) {
        /* A program started with `run` holds no quantum-pool cap (only citizens.c
         * services do), so this is the normal path. The nonce is synthetic
         * (HMAC over rng||plaintext), so a weak rng cannot repeat it for two
         * different plaintexts. Do NOT widen the permission for this. */
        uint64_t t = (uint64_t)ticks();
        for (int i = 0; i < (int)sizeof(rng); i++) {
            rng[i] = (uint8_t)(t >> (8 * (i & 7)));
        }
        write_str("QSAVE: rng=fallback");
    }
    long bl = qsave_seal(key, rng, g_in, (uint32_t)n, g_blob, sizeof(g_blob));
    if (bl < 0) {
        die("QSAVE: seal FAILED (buffer)", 2);
    }
    say_int("QSAVE: sealed %d plaintext bytes", n);
    for (long off = 0; off < bl; off += QS_LINE_BYTES) {
        put_hex_line("QSAVE: blob ", g_blob + off,
                     (int)(bl - off < QS_LINE_BYTES ? bl - off : QS_LINE_BYTES));
    }
    say_int("QSAVE: blob-end len=%d", bl);
    print_sha(g_in, (uint32_t)n);

    /* In-process proof 1: the blob opens to exactly the input. */
    long pl = qsave_open(key, g_blob, (uint32_t)bl, g_pt, sizeof(g_pt));
    if (pl != n || memcmp(g_pt, g_in, (size_t)n) != 0) {
        die("QSAVE: roundtrip FAILED", 3);
    }
    write_str("QSAVE: roundtrip ok");

    /* In-process proof 2 (anti-vacuous): one flipped ciphertext bit, one flipped
     * header (nonce) bit, and a wrong key must each be refused with EAUTH. */
    int refused = 0;
    int expect = 3;
    memcpy(g_copy, g_blob, (size_t)bl);
    if (n > 0) {
        g_copy[QSAVE_HDR_LEN + n / 2] ^= 0x01;
        refused += qsave_open(key, g_copy, (uint32_t)bl, g_pt, sizeof(g_pt)) == QSAVE_EAUTH;
        g_copy[QSAVE_HDR_LEN + n / 2] ^= 0x01;
    } else {
        expect = 2; /* empty plaintext: no ciphertext byte to flip, say so honestly */
    }
    g_copy[9] ^= 0x80;
    refused += qsave_open(key, g_copy, (uint32_t)bl, g_pt, sizeof(g_pt)) == QSAVE_EAUTH;
    g_copy[9] ^= 0x80;
    uint8_t wrong[QSAVE_KEY_LEN];
    memcpy(wrong, key, sizeof(wrong));
    wrong[0] ^= 0x01;
    refused += qsave_open(wrong, g_copy, (uint32_t)bl, g_pt, sizeof(g_pt)) == QSAVE_EAUTH;
    qsave_wipe(wrong, sizeof(wrong));
    if (refused != expect) {
        die("QSAVE: tamper NOT rejected", 4);
    }
    write_str(expect == 3 ? "QSAVE: tamper rejected (3/3)"
                          : "QSAVE: tamper rejected (2/2, empty pt)");
    qsave_wipe(g_pt, sizeof(g_pt));
    qsave_wipe(g_in, sizeof(g_in));
    return 0;
}

static int cmd_open(const char *path, const uint8_t key[QSAVE_KEY_LEN]) {
    long n = slurp(path, g_in, (long)sizeof(g_in));
    if (n < 0) {
        die("QSAVE: open FAILED (cannot read input)", 2);
    }
    const uint8_t *blob = g_in;
    long bl = n;
    if (n < 4 || g_in[0] != 'Q' || g_in[1] != 'S' || g_in[2] != 'A' || g_in[3] != 'V') {
        /* Not a raw blob: treat as hex text (whitespace ignored, hex digits only). */
        long o = 0;
        int hi = -1;
        for (long i = 0; i < n; i++) {
            int v = hexval((char)g_in[i]);
            if (v < 0) {
                if (g_in[i] == ' ' || g_in[i] == '\n' || g_in[i] == '\r' || g_in[i] == '\t') {
                    continue;
                }
                die("QSAVE: open FAILED (not a blob: bad hex)", 2);
            }
            if (hi < 0) {
                hi = v;
            } else {
                if (o >= (long)sizeof(g_blob)) {
                    die("QSAVE: open FAILED (blob too large)", 2);
                }
                g_blob[o++] = (uint8_t)(hi * 16 + v);
                hi = -1;
            }
        }
        if (hi >= 0) {
            die("QSAVE: open FAILED (odd hex length)", 2);
        }
        blob = g_blob;
        bl = o;
    } else if (n > (long)sizeof(g_blob)) {
        die("QSAVE: open FAILED (blob too large)", 2);
    }
    long pl = qsave_open(key, blob, (uint32_t)bl, g_pt, sizeof(g_pt));
    if (pl == QSAVE_EAUTH) {
        die("QSAVE: open FAILED (authentication: wrong key or tampered blob)", 5);
    }
    if (pl < 0) {
        die("QSAVE: open FAILED (malformed blob)", 6);
    }
    say_int("QSAVE: open ok len=%d", pl);
    print_sha(g_pt, (uint32_t)pl);
    qsave_wipe(g_pt, sizeof(g_pt));
    qsave_wipe(g_in, sizeof(g_in));
    qsave_wipe(g_blob, sizeof(g_blob));
    return 0;
}

/* ---- slice 2: the key comes from the host, and the blob leaves through the hub ---- */

#define SAVES_PUT "saves.put"
#define SAVES_GET "saves.get"
static const char hexdigits[] = "0123456789abcdef";
static char g_body[HUB_BODY_MAX];
static char g_resp[HUB_REPLY_MAX];

/* This citizen's save key, from the kernel (SYSINFO_HUBAUTH mode 3). The host's save_key=
 * never leaves ring 0; what arrives is HMAC(save_key, "qos-save-v1\n" "qsave"). */
static void host_key(uint8_t key[QSAVE_KEY_LEN]) {
    char buf[64];
    memset(buf, 0, sizeof(buf));
    buf[0] = 3;
    long r = sysinfo(SYSINFO_HUBAUTH, buf, sizeof(buf));
    if (r == -4) {
        die("QSAVE: no network capability (start it with netrun)", 1);
    }
    if (r != QSAVE_KEY_LEN) {
        die("QSAVE: no save key from the host (boot with save_key=)", 1);
    }
    memcpy(key, buf, QSAVE_KEY_LEN);
    qsave_wipe(buf, sizeof(buf));
}

static __attribute__((noreturn)) void die_hub(const char *what, long e) {
    char b[120];
    snprintf(b, sizeof(b), "QSAVE: %s FAILED (hub: %s)", what, hub_strerror(e));
    die(b, 7);
}

/* The hub answered, but not "ok": print its first line and stop. */
static const char *hub_ok_text(const char *what, const char *text, long n) {
    if (n >= 8 && memcmp(text, "HUB: ok\n", 8) == 0) {
        return text + 8;
    }
    char b[120];
    int o = snprintf(b, sizeof(b), "QSAVE: %s FAILED (", what);
    for (long i = 0; i < n && text[i] != '\n' && o < (int)sizeof(b) - 2; i++) {
        b[o++] = (text[i] >= ' ' && text[i] <= '~') ? text[i] : '?';
    }
    b[o++] = ')';
    b[o] = 0;
    die(b, 7);
}

/* The saves connector is a CLI behind the hub, so its answer is a small JSON object:
 * {"exit_code": 0, "stdout": "...", "stderr": "..."}. Find one string field's value. This
 * is not a JSON parser: the values wanted here (an id, hex) never hold a quote or backslash. */
static const char *json_field(const char *t, long n, const char *name) {
    long nl = 0;
    while (name[nl]) {
        nl++;
    }
    for (long i = 0; i + nl + 4 < n; i++) {
        if (t[i] != '"' || memcmp(t + i + 1, name, (size_t)nl) != 0 || t[i + 1 + nl] != '"') {
            continue;
        }
        long j = i + nl + 2;
        while (j < n && (t[j] == ' ' || t[j] == ':')) {
            j++;
        }
        return (j < n && t[j] == '"') ? t + j + 1 : 0;
    }
    return 0;
}

/* The store's stdout, or stop with what it said on stderr. A tool that exits non-zero comes
 * back as "HUB: failed" with the same JSON object. */
static const char *store_out(const char *what, const char *text, long n) {
    int failed = n >= 12 && memcmp(text, "HUB: failed\n", 12) == 0;
    const char *body = failed ? text + 12 : hub_ok_text(what, text, n);
    long bn = n - (body - text);
    const char *out = failed ? 0 : json_field(body, bn, "stdout");
    if (out && *out != '"') {
        return out;
    }
    char b[124];
    int o = snprintf(b, sizeof(b), "QSAVE: %s FAILED (store: ", what);
    const char *err = json_field(body, bn, "stderr");
    for (; err && *err && *err != '"' && *err != '\\' && o < (int)sizeof(b) - 2; err++) {
        b[o++] = (*err >= ' ' && *err <= '~') ? *err : '?';
    }
    b[o++] = ')';
    b[o] = 0;
    die(b, 7);
}

static int cmd_push(const hub_addr_t *addr, const char *path) {
    uint8_t key[QSAVE_KEY_LEN];
    host_key(key);
    long n = slurp(path, g_in, QS_MAX_PT);
    if (n == -1) {
        die("QSAVE: push FAILED (cannot read input)", 2);
    }
    if (n == -2) {
        die("QSAVE: push FAILED (input over the 3072-byte cap)", 2);
    }
    uint8_t rng[16];
    if (qrand_fill(rng, sizeof(rng)) < 0) {
        uint64_t t = (uint64_t)ticks(); /* see cmd_seal: the nonce is synthetic, this is safe */
        for (int i = 0; i < (int)sizeof(rng); i++) {
            rng[i] = (uint8_t)(t >> (8 * (i & 7)));
        }
    }
    long bl = qsave_seal(key, rng, g_in, (uint32_t)n, g_blob, sizeof(g_blob));
    /* Nothing leaves unless this exact blob opens back to the input. */
    long pl = bl < 0 ? -1 : qsave_open(key, g_blob, (uint32_t)bl, g_pt, sizeof(g_pt));
    qsave_wipe(key, sizeof(key));
    if (bl < 0 || pl != n || memcmp(g_pt, g_in, (size_t)n) != 0) {
        die("QSAVE: push FAILED (the sealed blob does not open to the input)", 3);
    }
    print_sha(g_in, (uint32_t)n);
    qsave_wipe(g_pt, sizeof(g_pt));
    qsave_wipe(g_in, sizeof(g_in));

    /* {"name": "<basename, safe characters only>", "hex": "<blob>"} */
    const char *base = path;
    for (const char *q = path; *q; q++) {
        if (*q == '/' && q[1]) {
            base = q + 1;
        }
    }
    int o = hub_put(g_body, 0, (int)sizeof(g_body), "{\"name\": \"");
    int named = 0;
    for (const char *q = base; *q && named < 64; q++, named++) {
        char c = *q;
        int ok = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') ||
                 c == '_' || c == '-' || (c == '.' && named > 0);
        g_body[o++] = ok ? c : '_';
    }
    o = hub_put(g_body, o, (int)sizeof(g_body), "\", \"hex\": \"");
    if (o + 2 * bl + 4 > (long)sizeof(g_body)) {
        die("QSAVE: push FAILED (blob too large for one call)", 2);
    }
    for (long i = 0; i < bl; i++) {
        g_body[o++] = hexdigits[g_blob[i] >> 4];
        g_body[o++] = hexdigits[g_blob[i] & 15];
    }
    o = hub_put(g_body, o, (int)sizeof(g_body), "\"}");

    const char *text = 0;
    long rn = hub_call(addr, SAVES_PUT, g_body, o, g_resp, &text);
    if (rn < 0) {
        die_hub("push", rn);
    }
    const char *id = store_out("push", text, rn);
    /* The store names a save by the SHA-256 of its bytes. Check its answer against our own
     * hash: a store that kept something else, or nothing, cannot say the right id. */
    uint8_t d[32];
    char want[65];
    sha256(g_blob, (uint32_t)bl, d);
    for (int i = 0; i < 32; i++) {
        want[2 * i] = hexdigits[d[i] >> 4];
        want[2 * i + 1] = hexdigits[d[i] & 15];
    }
    want[64] = 0;
    if (id + 64 > text + rn || memcmp(id, want, 64) != 0) {
        die("QSAVE: push FAILED (the store answered with a different id)", 8);
    }
    char line[120];
    snprintf(line, sizeof(line), "QSAVE: pushed %s", want);
    write_str(line);
    say_int("QSAVE: pushed len=%d", bl);
    return 0;
}

static int cmd_pull(const hub_addr_t *addr, const char *id) {
    int idlen = 0;
    while (id[idlen] && hexval(id[idlen]) >= 0 && !(id[idlen] >= 'A' && id[idlen] <= 'F')) {
        idlen++;
    }
    if (idlen != 64 || id[64]) {
        die("QSAVE: pull: an id is 64 lowercase hex digits", 1);
    }
    uint8_t key[QSAVE_KEY_LEN];
    host_key(key);
    int o = hub_put(g_body, 0, (int)sizeof(g_body), "{\"id\": \"");
    o = hub_put(g_body, o, (int)sizeof(g_body), id);
    o = hub_put(g_body, o, (int)sizeof(g_body), "\"}");
    const char *text = 0;
    long rn = hub_call(addr, SAVES_GET, g_body, o, g_resp, &text);
    if (rn < 0) {
        qsave_wipe(key, sizeof(key));
        die_hub("pull", rn);
    }
    const char *hex = store_out("pull", text, rn);
    long bl = 0;
    for (const char *q = hex; q + 1 < text + rn; q += 2) {
        int hi = hexval(q[0]), lo = hexval(q[1]);
        if (hi < 0 || lo < 0) {
            break; /* the line ends here */
        }
        if (bl >= (long)sizeof(g_blob)) {
            die("QSAVE: pull FAILED (blob too large)", 2);
        }
        g_blob[bl++] = (uint8_t)(hi * 16 + lo);
    }
    /* Content address first: these must be the bytes the id names, whatever the store says. */
    uint8_t d[32];
    sha256(g_blob, (uint32_t)bl, d);
    for (int i = 0; i < 32; i++) {
        if (hexdigits[d[i] >> 4] != id[2 * i] || hexdigits[d[i] & 15] != id[2 * i + 1]) {
            qsave_wipe(key, sizeof(key));
            die("QSAVE: pull FAILED (the store returned other bytes than the id names)", 8);
        }
    }
    long pl = qsave_open(key, g_blob, (uint32_t)bl, g_pt, sizeof(g_pt));
    qsave_wipe(key, sizeof(key));
    if (pl == QSAVE_EAUTH) {
        die("QSAVE: pull FAILED (authentication: not sealed with this machine's key)", 5);
    }
    if (pl < 0) {
        die("QSAVE: pull FAILED (malformed blob)", 6);
    }
    say_int("QSAVE: pulled ok len=%d", pl);
    print_sha(g_pt, (uint32_t)pl);
    qsave_wipe(g_pt, sizeof(g_pt));
    return 0;
}

#define USAGE                                                                                      \
    "QSAVE: usage: qsave push|pull [@ip[:port]] <path|id>  |  qsave seal|open <path> <64-hex key>"

void _start(void) {
    char *argv[USER_ARGS_MAX];
    int argc = get_args(argv, USER_ARGS_MAX);
    if (argc >= 3 && (str_eq(argv[1], "push") || str_eq(argv[1], "pull"))) {
        hub_addr_t addr = {{10, 0, 2, 2}, HUB_PORT};
        int at = 2;
        if (argv[2][0] == '@') {
            const char *rest = hub_parse_at(argv[2], &addr);
            if (!rest || *rest) {
                die("QSAVE: after @ comes a dotted quad and an optional :port", 1);
            }
            at = 3;
        }
        if (argc != at + 1) {
            die(USAGE, 1);
        }
        int rc = str_eq(argv[1], "push") ? cmd_push(&addr, argv[at]) : cmd_pull(&addr, argv[at]);
        exit_(rc);
        for (;;) {
        }
    }
    if (argc != 4) {
        die(USAGE, 1);
    }
    uint8_t key[QSAVE_KEY_LEN];
    if (parse_key(argv[3], key) != 0) {
        die("QSAVE: key must be exactly 64 hex characters", 1);
    }
    int rc;
    if (str_eq(argv[1], "seal")) {
        rc = cmd_seal(argv[2], key);
    } else if (str_eq(argv[1], "open")) {
        rc = cmd_open(argv[2], key);
    } else {
        die(USAGE, 1);
    }
    qsave_wipe(key, sizeof(key));
    exit_(rc);
    for (;;) {
    }
}
