/**
 * QuantumOS - the hub door key (#297, ADR-0027 amendment 2)
 *
 * A host that boots the kernel with `hub_key=<64 hex>` shares a 32-byte secret with its hub's
 * guest door. Ring 3 cannot read the command line, so the key stays in the kernel: a citizen
 * that wants to talk to the door asks the kernel to MAC its request (and to check the MAC on
 * the reply), and the kernel puts the caller's own process name inside the MAC. The door
 * therefore learns which citizen is asking from the kernel, not from the citizen.
 *
 * SPDX-License-Identifier: GPL-2.0-only
 */
#ifndef KERNEL_HUBKEY_H
#define KERNEL_HUBKEY_H

#include <stdint.h>

#define HUBKEY_TAG_LEN 32
#define HUBKEY_NAME_MAX 32 /* the sanitized citizen name, NUL included */
#define HUBKEY_MSG_MAX 512 /* bytes of caller message a MAC covers */

/* Remember the key from `hub_key=`: exactly 64 hex digits, or no key. Never logged. */
void hubkey_set(const char *hex);
int hubkey_present(void);

/* The name the door will know `pid` by: its process name with every byte outside
 * [A-Za-z0-9_.-] replaced by '_', at most HUBKEY_NAME_MAX-1 bytes, never empty. */
void hubkey_citizen(uint32_t pid, char out[HUBKEY_NAME_MAX]);

/* tag = HMAC-SHA256(key, "qos-hub-req-v1\n" name "\n" msg). The request direction. */
void hubkey_sign_request(const char *name, const uint8_t *msg, uint32_t len,
                         uint8_t tag[HUBKEY_TAG_LEN]);

/* 1 if tag == HMAC-SHA256(key, "qos-hub-rep-v1\n" name "\n" msg), in constant time. The reply
 * direction has its own label, so a tag the kernel checks here can never be one it would have
 * issued for a request, and ring 3 is never handed a reply-direction tag. */
int hubkey_verify_reply(const char *name, const uint8_t *msg, uint32_t len,
                        const uint8_t tag[HUBKEY_TAG_LEN]);

#endif /* KERNEL_HUBKEY_H */
