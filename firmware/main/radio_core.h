#pragma once
#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>
#include "radio.h"

#define RADIO_HEADER_LEN 7u
#define RADIO_MAX_AUDIO 120u
#define RADIO_PKT_MAX (RADIO_HEADER_LEN + RADIO_MAX_AUDIO)
#define RADIO_WINDOW 32u
#define RADIO_END_RETRY_MS 250u
#define RADIO_END_DEADLINE_MS 5000u
#define RADIO_HELLO_SESSION 1u
#define RADIO_HELLO_SEQ 2u
#define RADIO_EDIT_ENABLE_SESSION 1u
#define RADIO_EDIT_ENABLE_SEQ 0u

typedef enum {
    RADIO_PKT_START = 1,
    RADIO_PKT_AUDIO = 2,
    RADIO_PKT_END = 3,
    RADIO_PKT_CANCEL = 4,
    RADIO_PKT_RESEND = 5,
    RADIO_PKT_DONE = 6,
    RADIO_PKT_HELLO = 7,
    RADIO_PKT_STATUS = 8,
    RADIO_PKT_EDIT_START = 9,
    RADIO_PKT_EDIT_ENABLE = 10,
} radio_pkt_type_t;

typedef struct {
    uint8_t type;
    uint16_t session;
    uint32_t seq;
    const uint8_t *payload;
    size_t payload_len;
} radio_pkt_t;

size_t radio_pkt_encode(uint8_t *out, size_t cap, uint8_t type, uint16_t session,
                        uint32_t seq, const uint8_t *payload, size_t payload_len);
bool radio_pkt_decode(const uint8_t *buf, size_t len, radio_pkt_t *out);
bool radio_hello_valid(const radio_pkt_t *pkt);
bool radio_edit_enable_valid(const radio_pkt_t *pkt);

// EDIT_ENABLE only takes effect after HELLO on the same connection. Call reset on disconnect.
typedef struct {
    bool hello_seen;
    bool enabled;
} radio_edit_gate_t;

void radio_edit_gate_init(radio_edit_gate_t *gate);
void radio_edit_gate_reset(radio_edit_gate_t *gate);
bool radio_edit_gate_on_packet(radio_edit_gate_t *gate, const radio_pkt_t *pkt);
bool radio_edit_gate_enabled(const radio_edit_gate_t *gate);

typedef enum {
    RADIO_CONNECT_REJECT = 0,
    RADIO_CONNECT_ACTIVE,
    RADIO_CONNECT_SELECT,
    RADIO_CONNECT_SECURITY,
    RADIO_CONNECT_IGNORE,
} radio_connect_action_t;

radio_connect_action_t radio_connect_choose(bool window_open, bool matches_active,
                                            bool bonded_ok, bool shutdown);

// A link became encrypted with a bond. While the user is pairing a new computer, a computer
// that already had keys reconnects without a passkey and must not take the link.
bool radio_bond_allowed(bool user_is_pairing, bool passkey_shown);

typedef enum {
    RADIO_SESSION_IDLE = 0,
    RADIO_SESSION_RECORDING,
    RADIO_SESSION_FINISHING,
} radio_session_state_t;

typedef void (*radio_tx_fn)(void *user, const uint8_t *data, size_t len);

typedef struct {
    uint32_t seq;
    uint8_t len;
    bool valid;
    uint8_t data[RADIO_MAX_AUDIO];
} radio_frame_t;

typedef struct {
    uint16_t session;
    radio_session_state_t state;
    uint32_t next_seq;
    uint32_t total_frames;
    uint32_t end_last_ms;
    uint32_t end_start_ms;
    size_t window_count;
    radio_frame_t window[RADIO_WINDOW];
    radio_tx_fn tx;
    void *tx_user;
    uint16_t started_session;
    radio_result_t result;
    bool edit_session;
} radio_session_t;

void radio_session_init(radio_session_t *s, uint16_t session, radio_tx_fn tx, void *user);
void radio_session_reinit(radio_session_t *s, uint16_t session, radio_tx_fn tx, void *user);
bool radio_session_start(radio_session_t *s, uint32_t now_ms);
bool radio_session_start_edit(radio_session_t *s, uint32_t now_ms);
bool radio_session_start_ex(radio_session_t *s, uint32_t now_ms, bool edit);
bool radio_session_audio(radio_session_t *s, const uint8_t *opus, size_t len, uint32_t now_ms);
bool radio_session_end(radio_session_t *s, uint32_t now_ms);
void radio_session_cancel(radio_session_t *s, uint32_t now_ms);
bool radio_session_on_packet(radio_session_t *s, const radio_pkt_t *pkt, uint32_t now_ms);
bool radio_session_tick(radio_session_t *s, uint32_t now_ms);
radio_session_state_t radio_session_state(const radio_session_t *s);
bool radio_session_is_edit(const radio_session_t *s);
uint32_t radio_session_next_seq(const radio_session_t *s);
radio_result_t radio_session_result(const radio_session_t *s);
