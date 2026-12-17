/**
 * QuantumOS hub client (#297, ADR-0027): ask the HOST's hub to run a tool, from any citizen
 * that holds the network capability. Header-only, like usys.h; qsh's `hub` and /bin programs
 * share it.
 *
 * One call is one or two short HTTP/1.0 exchanges with the hub's guest door:
 *   - the kernel has no hub_key=  -> one plain request (the door must be unkeyed too);
 *   - the kernel has a hub_key=   -> GET /v1/nonce, then the request carrying the nonce, this
 *     citizen's kernel-given name and the kernel's MAC over them (SYSINFO_HUBAUTH), and the
 *     reply is accepted only if the kernel confirms the door's MAC on it.
 * The key never enters ring 3. A keyed guest refuses an unkeyed door: it could not tell that
 * door's answers from anyone else's.
 *
 * The reply body is text whose first line is "HUB: <outcome>" (see tools/qos-hub/guest_door.py).
 *
 * SPDX-License-Identifier: GPL-2.0-only
 */
#ifndef QOS_HUB_H
#define QOS_HUB_H

#include "usys.h"
#include "sha256.h"

#define HUB_PORT 7297
/* Sizes. A program that moves more than a shell line (qsave) defines its own before including
 * this header; the door's own caps are 8192 bytes each way (guest_door.py). */
#ifndef HUB_BODY_MAX
#define HUB_BODY_MAX 1024 /* JSON arguments one call can carry */
#endif
#ifndef HUB_REPLY_MAX
#define HUB_REPLY_MAX 6144 /* head + body the client will hold; a door's default body cap is 2048 */
#endif

#define HUB_E_NOCAP (-1)   /* no network capability */
#define HUB_E_EGRESS (-2)  /* refused by the egress grant (ADR-0030) */
#define HUB_E_CONNECT (-3) /* nothing answered */
#define HUB_E_IO (-4)      /* send failed, or the door closed without a complete answer */
#define HUB_E_ARG (-5)     /* tool name or body does not fit */
#define HUB_E_UNKEYED (-6) /* this guest is keyed and the door is not */
#define HUB_E_FORGED (-7)  /* the reply did not carry the door's MAC */

typedef struct {
    unsigned char ip[4];
    unsigned port;
} hub_addr_t;

/* Parse an optional leading "@a.b.c.d[:port]" and the spaces after it. Returns the rest of
 * the string, or 0 if what follows the @ is not an address. No @ at all leaves `a` alone. */
static inline const char *hub_parse_at(const char *s, hub_addr_t *a) {
    if (*s != '@') {
        return s;
    }
    s++;
    for (int i = 0; i < 4; i++) {
        unsigned v = 0;
        int digits = 0;
        while (*s >= '0' && *s <= '9' && digits < 3) {
            v = v * 10 + (unsigned)(*s++ - '0');
            digits++;
        }
        if (digits == 0 || v > 255 || (i < 3 && *s++ != '.')) {
            return 0;
        }
        a->ip[i] = (unsigned char)v;
    }
    if (*s == ':') {
        unsigned port = 0;
        int digits = 0;
        s++;
        while (*s >= '0' && *s <= '9' && digits < 5) {
            port = port * 10 + (unsigned)(*s++ - '0');
            digits++;
        }
        if (digits == 0 || port == 0 || port > 65535) {
            return 0;
        }
        a->port = port;
    }
    if (*s && *s != ' ') {
        return 0;
    }
    while (*s == ' ') {
        s++;
    }
    return s;
}

static inline const char *hub_strerror(long e) {
    switch (e) {
    case HUB_E_NOCAP:
        return "denied (no network capability)";
    case HUB_E_EGRESS:
        return "refused by the egress grant";
    case HUB_E_CONNECT:
        return "no hub door answered";
    case HUB_E_IO:
        return "the door closed without a complete answer";
    case HUB_E_ARG:
        return "the tool name or the arguments do not fit";
    case HUB_E_UNKEYED:
        return "this guest is keyed (hub_key=) and the door is not: refusing an unauthenticated "
               "door";
    case HUB_E_FORGED:
        return "the reply failed authentication (not from the keyed door)";
    default:
        return "failed";
    }
}

static inline int hub_put(char *b, int o, int cap, const char *s) {
    while (*s && o < cap - 1) {
        b[o++] = *s++;
    }
    return o;
}

static inline int hub_put_u(char *b, int o, int cap, unsigned v) {
    char t[10];
    int n = 0;
    do {
        t[n++] = (char)('0' + v % 10);
        v /= 10;
    } while (v > 0);
    while (n > 0 && o < cap - 1) {
        b[o++] = t[--n];
    }
    return o;
}

static inline int hub_put_hex(char *b, int o, int cap, const uint8_t *d, int n) {
    static const char hx[] = "0123456789abcdef";
    for (int i = 0; i < n && o < cap - 2; i++) {
        b[o++] = hx[d[i] >> 4];
        b[o++] = hx[d[i] & 15];
    }
    return o;
}

static inline void hub_close(tcp_req_t *req) {
    long t0 = ticks();
    for (int guard = 0; guard < 20000 && ticks() - t0 < 300; guard++) {
        heartbeat();
        if (tcp_(TCP_CLOSE, req) != UDP_WOULDBLOCK) {
            break;
        }
        yield();
    }
}

/* One exchange: connect, send `req`, read to EOF into `resp` (NUL-terminated). Returns the
 * byte count, or a HUB_E_*. A reply longer than the buffer is an error, never a silent cut:
 * a cut reply could not be authenticated. */
static inline long hub_exchange(const hub_addr_t *a, const char *reqbuf, int reqlen, char *resp,
                                long cap) {
    tcp_req_t req;
    for (unsigned i = 0; i < sizeof(req); i++) {
        ((unsigned char *)&req)[i] = 0;
    }
    long cr = UDP_WOULDBLOCK;
    long t0 = ticks();
    for (int guard = 0; guard < 200000 && ticks() - t0 < 600; guard++) {
        heartbeat();
        req.sock = 0;
        for (int i = 0; i < 4; i++) {
            req.ip[i] = a->ip[i];
        }
        req.port = (unsigned short)a->port;
        cr = tcp_(TCP_CONNECT, &req);
        if (cr != UDP_WOULDBLOCK) {
            break;
        }
        yield();
    }
    if (cr != 0) {
        hub_close(&req);
        return cr == -4 ? HUB_E_NOCAP : cr == SYS_EEGRESS ? HUB_E_EGRESS : HUB_E_CONNECT;
    }
    int sent = 0;
    t0 = ticks();
    for (int guard = 0; guard < 200000 && ticks() - t0 < 500 && sent < reqlen; guard++) {
        heartbeat();
        req.buf = (void *)(reqbuf + sent);
        req.len = (unsigned short)(reqlen - sent);
        long s = tcp_(TCP_SEND, &req);
        if (s > 0) {
            sent += (int)s;
        } else if (s != UDP_WOULDBLOCK) {
            break;
        } else {
            yield();
        }
    }
    if (sent != reqlen) {
        hub_close(&req);
        return HUB_E_IO;
    }
    long got = 0;
    int eof = 0;
    long tr = ticks();
    for (int guard = 0; guard < 2000000; guard++) {
        heartbeat();
        if (ticks() - tr > 3500) { /* the hub's own call timeout is 30 s */
            break;
        }
        if (got >= cap - 1) {
            break; /* too long: not EOF, so it is an error below */
        }
        req.buf = resp + got;
        req.len = (unsigned short)((cap - 1 - got) > 1024 ? 1024 : (cap - 1 - got));
        long rr = tcp_(TCP_RECV, &req);
        if (rr == 0) {
            eof = 1;
            break;
        }
        if (rr == UDP_WOULDBLOCK) {
            yield();
            continue;
        }
        if (rr < 0) {
            break;
        }
        got += rr;
    }
    hub_close(&req);
    resp[got] = '\0';
    return eof && got > 0 ? got : HUB_E_IO;
}

/* Offset of the body (past the blank line), or -1. */
static inline long hub_body_at(const char *resp, long n) {
    for (long i = 0; i + 3 < n; i++) {
        if (resp[i] == '\r' && resp[i + 1] == '\n' && resp[i + 2] == '\r' && resp[i + 3] == '\n') {
            return i + 4;
        }
    }
    return -1;
}

static inline int hub_hexval(char c) {
    return (c >= '0' && c <= '9')   ? c - '0'
           : (c >= 'a' && c <= 'f') ? c - 'a' + 10
           : (c >= 'A' && c <= 'F') ? c - 'A' + 10
                                    : -1;
}

/* The 32-byte value of header `name` (given with its ": ") in the head, or 0 if absent. */
static inline int hub_header_tag(const char *resp, long head_end, const char *name,
                                 uint8_t out[32]) {
    int nl = 0;
    while (name[nl]) {
        nl++;
    }
    for (long i = 0; i + nl + 64 <= head_end; i++) {
        if (i != 0 && resp[i - 1] != '\n') {
            continue;
        }
        int m = 1;
        for (int k = 0; k < nl; k++) {
            if (resp[i + k] != name[k]) {
                m = 0;
                break;
            }
        }
        if (!m) {
            continue;
        }
        for (int k = 0; k < 32; k++) {
            int hi = hub_hexval(resp[i + nl + 2 * k]), lo = hub_hexval(resp[i + nl + 2 * k + 1]);
            if (hi < 0 || lo < 0) {
                return 0;
            }
            out[k] = (uint8_t)((hi << 4) | lo);
        }
        return 1;
    }
    return 0;
}

/* Ask the hub. `tool` NULL lists what the door allows; otherwise it is run with `body` (the
 * arguments as one JSON object, or empty). On success returns the body length and sets *body_out
 * to the reply body inside `resp` (text, first line "HUB: <outcome>"). `resp` must hold
 * HUB_REPLY_MAX bytes. A tool name is letters, digits, '.', '_' and '-' only. */
static inline long hub_call(const hub_addr_t *a, const char *tool, const char *body, int blen,
                            char *resp, const char **body_out) {
    char path[112];
    int pl = 0;
    if (tool == 0) {
        pl = hub_put(path, 0, sizeof(path), "/v1/tools");
        blen = 0;
    } else {
        pl = hub_put(path, 0, sizeof(path), "/v1/call/");
        int tl = 0;
        for (; tool[tl]; tl++) {
            char c = tool[tl];
            int okc = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') ||
                      c == '.' || c == '_' || c == '-';
            if (!okc || pl >= (int)sizeof(path) - 2) {
                return HUB_E_ARG;
            }
            path[pl++] = c;
        }
        if (tl == 0) {
            return HUB_E_ARG;
        }
    }
    path[pl] = '\0';
    const char *method = tool ? "POST" : "GET";
    if (blen < 0 || blen > HUB_BODY_MAX) {
        return HUB_E_ARG;
    }

    /* Does the kernel hold a door key? Ask it to sign; 0 means no key. */
    char nonce[40];
    uint8_t tag[32];
    char citizen[40];
    int keyed = 0;
    {
        char probe[80];
        for (unsigned i = 0; i < sizeof(probe); i++) {
            probe[i] = 0;
        }
        probe[0] = 1;
        probe[1] = '?';
        long r = sysinfo(SYSINFO_HUBAUTH, probe, sizeof(probe));
        if (r == -4) {
            return HUB_E_NOCAP;
        }
        keyed = r > 32;
    }

    static char reqbuf[HUB_BODY_MAX + 512];
    int g = 0;
    if (keyed) {
        g = hub_put(reqbuf, 0, sizeof(reqbuf), "GET /v1/nonce HTTP/1.0\r\n\r\n");
        long n = hub_exchange(a, reqbuf, g, resp, HUB_REPLY_MAX);
        if (n < 0) {
            return n;
        }
        long b = hub_body_at(resp, n);
        /* Body: "HUB: ok\n<32 hex>\n". Anything else is a door without a key. */
        if (b < 0 || n - b < 8 + 32 || resp[b + 5] != 'o' || resp[b + 6] != 'k' ||
            resp[b + 7] != '\n') {
            return HUB_E_UNKEYED;
        }
        for (int i = 0; i < 32; i++) {
            if (hub_hexval(resp[b + 8 + i]) < 0) {
                return HUB_E_UNKEYED;
            }
            nonce[i] = resp[b + 8 + i];
        }
        nonce[32] = '\0';

        /* msg = nonce "\n" METHOD " " path "\n" sha256hex(body) */
        uint8_t dg[32];
        sha256((const uint8_t *)body, (uint32_t)blen, dg);
        char sb[1 + 512];
        for (unsigned i = 0; i < sizeof(sb); i++) {
            sb[i] = 0;
        }
        int o = 1;
        sb[0] = 1;
        o = hub_put(sb, o, sizeof(sb), nonce);
        o = hub_put(sb, o, sizeof(sb), "\n");
        o = hub_put(sb, o, sizeof(sb), method);
        o = hub_put(sb, o, sizeof(sb), " ");
        o = hub_put(sb, o, sizeof(sb), path);
        o = hub_put(sb, o, sizeof(sb), "\n");
        o = hub_put_hex(sb, o, sizeof(sb), dg, 32);
        long r = sysinfo(SYSINFO_HUBAUTH, sb, sizeof(sb));
        if (r <= 32) {
            return HUB_E_NOCAP;
        }
        for (int i = 0; i < 32; i++) {
            tag[i] = (uint8_t)sb[i];
        }
        int ci = 0;
        for (; sb[32 + ci] && ci < (int)sizeof(citizen) - 1; ci++) {
            citizen[ci] = sb[32 + ci];
        }
        citizen[ci] = '\0';
    }

    g = hub_put(reqbuf, 0, sizeof(reqbuf), method);
    g = hub_put(reqbuf, g, sizeof(reqbuf), " ");
    g = hub_put(reqbuf, g, sizeof(reqbuf), path);
    g = hub_put(reqbuf, g, sizeof(reqbuf), " HTTP/1.0\r\nContent-Length: ");
    g = hub_put_u(reqbuf, g, sizeof(reqbuf), (unsigned)blen);
    if (keyed) {
        g = hub_put(reqbuf, g, sizeof(reqbuf), "\r\nX-Hub-Citizen: ");
        g = hub_put(reqbuf, g, sizeof(reqbuf), citizen);
        g = hub_put(reqbuf, g, sizeof(reqbuf), "\r\nX-Hub-Nonce: ");
        g = hub_put(reqbuf, g, sizeof(reqbuf), nonce);
        g = hub_put(reqbuf, g, sizeof(reqbuf), "\r\nX-Hub-Tag: ");
        g = hub_put_hex(reqbuf, g, sizeof(reqbuf), tag, 32);
    }
    g = hub_put(reqbuf, g, sizeof(reqbuf), "\r\n\r\n");
    if (g + blen >= (int)sizeof(reqbuf)) {
        return HUB_E_ARG;
    }
    for (int i = 0; i < blen; i++) {
        reqbuf[g++] = body[i];
    }

    long n = hub_exchange(a, reqbuf, g, resp, HUB_REPLY_MAX);
    if (n < 0) {
        return n;
    }
    long b = hub_body_at(resp, n);
    if (b < 0) {
        return HUB_E_IO;
    }
    if (keyed) {
        /* Reply MAC: over nonce "\n" sha256hex(body), checked by the kernel. */
        uint8_t rtag[32], dg[32];
        if (!hub_header_tag(resp, b, "X-Hub-Tag: ", rtag)) {
            return HUB_E_FORGED;
        }
        sha256((const uint8_t *)(resp + b), (uint32_t)(n - b), dg);
        char vb[1 + 32 + 128];
        for (unsigned i = 0; i < sizeof(vb); i++) {
            vb[i] = 0;
        }
        vb[0] = 2;
        for (int i = 0; i < 32; i++) {
            vb[1 + i] = (char)rtag[i];
        }
        int o = 33;
        o = hub_put(vb, o, sizeof(vb), nonce);
        o = hub_put(vb, o, sizeof(vb), "\n");
        o = hub_put_hex(vb, o, sizeof(vb), dg, 32);
        if (sysinfo(SYSINFO_HUBAUTH, vb, sizeof(vb)) != 1) {
            return HUB_E_FORGED;
        }
    }
    *body_out = resp + b;
    return n - b;
}

#endif /* QOS_HUB_H */
