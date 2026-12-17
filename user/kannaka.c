/**
 * /bin/kannaka — Kannaka's memory, from inside QuantumOS (#297, ADR-0027).
 *
 * The guest's kannakad exercises the kernel's own holographic field. This program reaches the
 * REAL one: the Kannaka plugin's MCP server on the host, through the hub's guest door. It is
 * the first hub client that is not the shell, and it is small on purpose: build a JSON
 * argument, call hub_call(), print what came back.
 *
 *   kannaka [@ip[:port]] status
 *   kannaka [@ip[:port]] recall <words...>
 *   kannaka [@ip[:port]] remember <words...>
 *   kannaka [@ip[:port]] tools
 *
 * SYS_SPAWN carries at most eight arguments and drops the rest without a word, so a ninth
 * word would vanish from a memory. This program refuses when the list is full instead of
 * sending a sentence with its end missing: five words after the verb (four with an @address).
 * qsh's `kannaka` shorthand has no such limit: it sends the text as one argument.
 *
 * It needs the network capability, which a program started with `run` does not have: start it
 * with `netrun /bin/kannaka ...` (or qsh's `kannaka ...`, the same thing). Three things still
 * stand between it and the host: the kernel's egress grant, the door's allow-list for the
 * citizen "kannaka" (the kernel puts that name in the request's MAC), and the hub's policy.
 * `remember` writes to a real memory, so the shipped policy asks a person first.
 *
 * Exit code: 0 when the hub answered "ok", 2 when it answered anything else (ask, deny,
 * not_allowed, ...), 1 when the call never completed.
 *
 * SPDX-License-Identifier: GPL-2.0-only
 */
#include "hub.h"

#define TOOL_PREFIX "kannaka." /* the hub names a tool <server>.<tool>; the server is "kannaka" */
#define LINE_OUT 100           /* SYS_WRITE carries 127 bytes; keep each line under it */
#define WORD_GLUE 0x1f         /* qsh's `kannaka` sends its text as ONE argument, spaces as this */

static int str_eq(const char *a, const char *b) {
    while (*a && *a == *b) {
        a++;
        b++;
    }
    return *a == *b;
}

/* Append s as the inside of a JSON string. Returns the new offset, or -1 if it does not fit. */
static int json_str(char *b, int o, int cap, const char *s) {
    static const char hex[] = "0123456789abcdef";
    for (; *s; s++) {
        unsigned char c = (unsigned char)*s;
        if (o + 7 >= cap) {
            return -1;
        }
        if (c == WORD_GLUE) {
            c = ' ';
        }
        if (c == '"' || c == '\\') {
            b[o++] = '\\';
            b[o++] = (char)c;
        } else if (c < 0x20 || c > 0x7e) {
            b[o++] = '\\';
            b[o++] = 'u';
            b[o++] = '0';
            b[o++] = '0';
            b[o++] = hex[c >> 4];
            b[o++] = hex[c & 15];
        } else {
            b[o++] = (char)c;
        }
    }
    return o;
}

/* {"<key>": "<argv[from..] joined by spaces>"<tail> */
static int json_words(char *b, int cap, const char *key, char **argv, int from, int argc,
                      const char *tail) {
    int o = hub_put(b, 0, cap, "{\"");
    o = hub_put(b, o, cap, key);
    o = hub_put(b, o, cap, "\": \"");
    for (int i = from; i < argc && o >= 0; i++) {
        if (i > from) {
            o = json_str(b, o, cap, " ");
        }
        if (o >= 0) {
            o = json_str(b, o, cap, argv[i]);
        }
    }
    if (o < 0 || o + 24 >= cap) {
        return -1;
    }
    o = hub_put(b, o, cap, "\"");
    o = hub_put(b, o, cap, tail);
    return o;
}

/* Print the reply: one console line per line of text, long lines folded, and nothing
 * unprintable (what the host sends still reaches a terminal). */
static void print_text(const char *t, long n) {
    char line[LINE_OUT + 1];
    int o = 0;
    for (long i = 0; i < n; i++) {
        char c = t[i];
        if (c == '\r') {
            continue;
        }
        if (c == '\n' || o == LINE_OUT) {
            line[o] = '\0';
            write_str(line);
            o = 0;
            if (c == '\n') {
                continue;
            }
        }
        line[o++] = (c == '\t' || (c >= ' ' && c <= '~')) ? c : '?';
    }
    if (o > 0) {
        line[o] = '\0';
        write_str(line);
    }
}

static __attribute__((noreturn)) void usage(void) {
    write_str("KANNAKA: usage: kannaka [@ip[:port]] status | recall <words> | remember <words> | "
              "tools");
    exit_(1);
    for (;;) {
    }
}

void _start(void) {
    char *argv[USER_ARGS_MAX];
    int argc = get_args(argv, USER_ARGS_MAX);
    hub_addr_t addr = {{10, 0, 2, 2}, HUB_PORT}; /* QEMU user networking's name for the host */
    int at = 1;
    if (argc > 1 && argv[1][0] == '@') {
        const char *rest = hub_parse_at(argv[1], &addr);
        if (!rest || *rest) {
            write_str("KANNAKA: after @ comes a dotted quad and an optional :port");
            exit_(1);
        }
        at = 2;
    }
    if (argc <= at) {
        usage();
    }
    if (argc >= USER_ARGS_MAX) {
        write_str("KANNAKA: too many words: the argument list is full, so the end may be missing. "
                  "Nothing sent.");
        write_str("KANNAKA: use qsh's `kannaka ...` for a longer text.");
        exit_(1);
    }
    const char *verb = argv[at];
    static char body[HUB_BODY_MAX];
    static char resp[HUB_REPLY_MAX];
    const char *tool = 0;
    int blen = 0;

    if (str_eq(verb, "tools") && argc == at + 1) {
        tool = 0;
    } else if (str_eq(verb, "status") && argc == at + 1) {
        tool = TOOL_PREFIX "kannaka_status";
        blen = hub_put(body, 0, (int)sizeof(body), "{}");
    } else if (str_eq(verb, "recall") && argc > at + 1) {
        tool = TOOL_PREFIX "kannaka_recall";
        blen = json_words(body, (int)sizeof(body), "query", argv, at + 1, argc, ", \"limit\": 3}");
    } else if (str_eq(verb, "remember") && argc > at + 1) {
        tool = TOOL_PREFIX "kannaka_remember";
        blen = json_words(body, (int)sizeof(body), "text", argv, at + 1, argc, "}");
    } else {
        usage();
    }
    if (blen < 0) {
        write_str("KANNAKA: that is too long to send");
        exit_(1);
    }

    const char *text = 0;
    long n = hub_call(&addr, tool, body, blen, resp, &text);
    if (n < 0) {
        char line[120];
        int o = hub_put(line, 0, (int)sizeof(line), "KANNAKA: ");
        o = hub_put(line, o, (int)sizeof(line), hub_strerror(n));
        line[o] = '\0';
        write_str(line);
        exit_(1);
    }
    print_text(text, n);
    int ok = n >= 7 && text[0] == 'H' && text[1] == 'U' && text[2] == 'B' && text[3] == ':' &&
             text[4] == ' ' && text[5] == 'o' && text[6] == 'k' && (n == 7 || text[7] == '\n');
    exit_(ok ? 0 : 2);
    for (;;) {
    }
}
