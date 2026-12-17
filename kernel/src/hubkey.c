/**
 * QuantumOS - the hub door key (#297, ADR-0027 amendment 2). See <kernel/hubkey.h>.
 *
 * SHA-256 and HMAC are the tree's one implementation (user/sha256.h: freestanding, integer
 * only, header only), included here so ring 0 and ring 3 cannot disagree about a digest.
 *
 * SPDX-License-Identifier: GPL-2.0-only
 */
#include <stdbool.h>
#include <kernel/hubkey.h>
#include <kernel/boot.h>
#include <kernel/process.h>

#include "../../user/sha256.h"

#define REQ_LABEL "qos-hub-req-v1\n"
#define REP_LABEL "qos-hub-rep-v1\n"
#define SAVE_LABEL "qos-save-v1\n"

static uint8_t hub_key[32];
static int hub_have;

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

/* 64 hex digits into 32 bytes; 0 if `hex` is anything else. */
static int parse_key(const char *hex, uint8_t out[32]) {
    int n = 0;
    while (hex[n]) {
        n++;
    }
    if (n != 64) {
        return 0;
    }
    uint8_t k[32];
    for (int i = 0; i < 32; i++) {
        int hi = hexval(hex[2 * i]), lo = hexval(hex[2 * i + 1]);
        if (hi < 0 || lo < 0) {
            return 0;
        }
        k[i] = (uint8_t)((hi << 4) | lo);
    }
    for (int i = 0; i < 32; i++) {
        out[i] = k[i];
        k[i] = 0;
    }
    return 1;
}

void hubkey_set(const char *hex) {
    if (!parse_key(hex, hub_key)) {
        boot_log("HUB: hub_key refused: 64 hex digits expected (requests stay unsigned)");
        return;
    }
    hub_have = 1;
    boot_log("HUB: door key set: the kernel signs this boot's hub requests");
}

static uint8_t save_key[32];
static int save_have;

void savekey_set(const char *hex) {
    if (!parse_key(hex, save_key)) {
        boot_log("SAVE: save_key refused: 64 hex digits expected (no host save key this boot)");
        return;
    }
    save_have = 1;
    boot_log("SAVE: host save key set: citizens seal with a key derived per citizen");
}

int savekey_present(void) {
    return save_have;
}

int hubkey_present(void) {
    return hub_have;
}

void hubkey_citizen(uint32_t pid, char out[HUBKEY_NAME_MAX]) {
    process_t *p = process_get_by_pid(pid);
    const char *name = p ? p->name : 0;
    int n = 0;
    while (name && name[n] && n < HUBKEY_NAME_MAX - 1) {
        char c = name[n];
        int ok = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') ||
                 c == '_' || c == '.' || c == '-';
        out[n] = ok ? c : '_';
        n++;
    }
    if (n == 0) {
        out[n++] = '_';
    }
    out[n] = '\0';
}

/* label || name || "\n" || msg, assembled in one static buffer: syscalls run cli'd on one CPU,
 * so it cannot be re-entered while in use. */
static uint32_t assemble(uint8_t *buf, const char *label, const char *name, const uint8_t *msg,
                         uint32_t len) {
    uint32_t o = 0;
    for (int i = 0; label[i]; i++) {
        buf[o++] = (uint8_t)label[i];
    }
    for (int i = 0; i < HUBKEY_NAME_MAX - 1 && name[i]; i++) {
        buf[o++] = (uint8_t)name[i];
    }
    buf[o++] = '\n';
    if (len > HUBKEY_MSG_MAX) {
        len = HUBKEY_MSG_MAX;
    }
    for (uint32_t i = 0; i < len; i++) {
        buf[o++] = msg[i];
    }
    return o;
}

static uint8_t macbuf[24 + HUBKEY_NAME_MAX + HUBKEY_MSG_MAX];

void hubkey_sign_request(const char *name, const uint8_t *msg, uint32_t len,
                         uint8_t tag[HUBKEY_TAG_LEN]) {
    uint32_t n = assemble(macbuf, REQ_LABEL, name, msg, len);
    hmac_sha256(hub_key, 32, macbuf, n, tag);
}

int hubkey_verify_reply(const char *name, const uint8_t *msg, uint32_t len,
                        const uint8_t tag[HUBKEY_TAG_LEN]) {
    uint8_t want[HUBKEY_TAG_LEN];
    uint32_t n = assemble(macbuf, REP_LABEL, name, msg, len);
    hmac_sha256(hub_key, 32, macbuf, n, want);
    int ok = hmac_sha256_equal(want, tag);
    for (int i = 0; i < HUBKEY_TAG_LEN; i++) {
        want[i] = 0;
    }
    return ok;
}

void savekey_for(const char *name, uint8_t out[HUBKEY_TAG_LEN]) {
    uint32_t n = assemble(macbuf, SAVE_LABEL, name, 0, 0);
    hmac_sha256(save_key, 32, macbuf, n - 1, out); /* without assemble's trailing newline */
}
