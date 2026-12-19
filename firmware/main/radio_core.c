#include "radio_core.h"
#include <string.h>

size_t radio_pkt_encode(uint8_t *out, size_t cap, uint8_t type, uint16_t session,
                        uint32_t seq, const uint8_t *payload, size_t payload_len)
{
    if (out == NULL || cap < RADIO_HEADER_LEN) {
        return 0;
    }
    if (session == 0) {
        return 0;
    }
    if (type < RADIO_PKT_START || type > RADIO_PKT_EDIT_ENABLE) {
        return 0;
    }
    if (payload_len > 0 && payload == NULL) {
        return 0;
    }
    if (type == RADIO_PKT_AUDIO) {
        if (payload_len < 1u || payload_len > RADIO_MAX_AUDIO) {
            return 0;
        }
    } else if (type == RADIO_PKT_HELLO) {
        if (payload_len < 1u || payload_len > (size_t)RADIO_HOST_NAME_MAX) {
            return 0;
        }
    } else {
        if (payload_len != 0u) {
            return 0;
        }
    }
    if (cap < RADIO_HEADER_LEN + payload_len) {
        return 0;
    }

    out[0] = type;
    out[1] = (uint8_t)(session & 0xFFu);
    out[2] = (uint8_t)((session >> 8) & 0xFFu);
    out[3] = (uint8_t)(seq & 0xFFu);
    out[4] = (uint8_t)((seq >> 8) & 0xFFu);
    out[5] = (uint8_t)((seq >> 16) & 0xFFu);
    out[6] = (uint8_t)((seq >> 24) & 0xFFu);

    if (payload_len > 0) {
        memcpy(out + RADIO_HEADER_LEN, payload, payload_len);
    }
    return RADIO_HEADER_LEN + payload_len;
}

bool radio_pkt_decode(const uint8_t *buf, size_t len, radio_pkt_t *out)
{
    if (buf == NULL || out == NULL || len < RADIO_HEADER_LEN) {
        return false;
    }

    uint8_t type = buf[0];
    if (type < RADIO_PKT_START || type > RADIO_PKT_EDIT_ENABLE) {
        return false;
    }

    uint16_t session = (uint16_t)((uint16_t)buf[1] | ((uint16_t)buf[2] << 8));
    if (session == 0) {
        return false;
    }

    uint32_t seq = (uint32_t)buf[3] |
                   ((uint32_t)buf[4] << 8) |
                   ((uint32_t)buf[5] << 16) |
                   ((uint32_t)buf[6] << 24);

    if (type == RADIO_PKT_AUDIO || type == RADIO_PKT_HELLO) {
        size_t payload_len = len - RADIO_HEADER_LEN;
        size_t max_len = (type == RADIO_PKT_AUDIO) ? (size_t)RADIO_MAX_AUDIO
                                                   : (size_t)RADIO_HOST_NAME_MAX;
        if (payload_len < 1u || payload_len > max_len) {
            return false;
        }
        out->payload = buf + RADIO_HEADER_LEN;
        out->payload_len = payload_len;
    } else {
        if (len != RADIO_HEADER_LEN) {
            return false;
        }
        out->payload = NULL;
        out->payload_len = 0;
    }

    out->type = type;
    out->session = session;
    out->seq = seq;
    return true;
}

radio_connect_action_t radio_connect_choose(bool window_open, bool matches_active,
                                            bool bonded_ok, bool shutdown)
{
    if (!window_open && !matches_active) {
        return RADIO_CONNECT_REJECT;
    }
    if (bonded_ok) {
        if (matches_active) {
            return RADIO_CONNECT_ACTIVE;
        }
        if (window_open) {
            return RADIO_CONNECT_SELECT;
        }
        return RADIO_CONNECT_REJECT;
    }
    if (!shutdown) {
        return RADIO_CONNECT_SECURITY;
    }
    return RADIO_CONNECT_IGNORE;
}

bool radio_bond_allowed(bool user_is_pairing, bool passkey_shown)
{
    return passkey_shown || !user_is_pairing;
}

bool radio_hello_valid(const radio_pkt_t *pkt)
{
    if (pkt == NULL || pkt->type != RADIO_PKT_HELLO) {
        return false;
    }
    if (pkt->session != RADIO_HELLO_SESSION || pkt->seq != RADIO_HELLO_SEQ) {
        return false;
    }
    if (pkt->payload == NULL || pkt->payload_len < 1u ||
        pkt->payload_len > (size_t)RADIO_HOST_NAME_MAX) {
        return false;
    }
    return true;
}

bool radio_edit_enable_valid(const radio_pkt_t *pkt)
{
    if (pkt == NULL || pkt->type != RADIO_PKT_EDIT_ENABLE) {
        return false;
    }
    if (pkt->session != RADIO_EDIT_ENABLE_SESSION || pkt->seq != RADIO_EDIT_ENABLE_SEQ) {
        return false;
    }
    return pkt->payload_len == 0u;
}

void radio_edit_gate_init(radio_edit_gate_t *gate)
{
    if (gate == NULL) {
        return;
    }
    gate->hello_seen = false;
    gate->enabled = false;
}

void radio_edit_gate_reset(radio_edit_gate_t *gate)
{
    radio_edit_gate_init(gate);
}

bool radio_edit_gate_on_packet(radio_edit_gate_t *gate, const radio_pkt_t *pkt)
{
    if (gate == NULL || pkt == NULL) {
        return false;
    }
    if (pkt->type == RADIO_PKT_HELLO) {
        if (!radio_hello_valid(pkt)) {
            return false;
        }
        gate->hello_seen = true;
        return true;
    }
    if (pkt->type == RADIO_PKT_EDIT_ENABLE) {
        if (!gate->hello_seen || !radio_edit_enable_valid(pkt)) {
            return false;
        }
        gate->enabled = true;
        return true;
    }
    return false;
}

bool radio_edit_gate_enabled(const radio_edit_gate_t *gate)
{
    return gate != NULL && gate->enabled;
}

static void emit(radio_session_t *s, uint8_t type, uint32_t seq,
                 const uint8_t *payload, size_t payload_len)
{
    uint8_t buf[RADIO_PKT_MAX];
    size_t n = radio_pkt_encode(buf, sizeof buf, type, s->session, seq, payload, payload_len);
    if (n > 0u && s->tx != NULL) {
        s->tx(s->tx_user, buf, n);
    }
}

void radio_session_init(radio_session_t *s, uint16_t session, radio_tx_fn tx, void *user)
{
    if (s == NULL) {
        return;
    }
    memset(s, 0, sizeof *s);
    s->session = session;
    s->state = RADIO_SESSION_IDLE;
    s->tx = tx;
    s->tx_user = user;
    s->result.kind = RADIO_RESULT_NONE;
}

void radio_session_reinit(radio_session_t *s, uint16_t session, radio_tx_fn tx, void *user)
{
    if (s == NULL) {
        return;
    }
    radio_result_t result = s->result;
    uint16_t started = s->started_session;
    memset(s, 0, sizeof *s);
    s->session = session;
    s->state = RADIO_SESSION_IDLE;
    s->tx = tx;
    s->tx_user = user;
    s->started_session = started;
    s->result = result;
}

bool radio_session_start_ex(radio_session_t *s, uint32_t now_ms, bool edit)
{
    if (s == NULL || s->session == 0) {
        return false;
    }
    if (s->state != RADIO_SESSION_IDLE) {
        return false;
    }
    (void)now_ms;

    s->started_session = s->session;
    s->edit_session = edit;
    s->result.kind = RADIO_RESULT_NONE;
    s->result.value = 0;
    s->next_seq = 0;
    s->total_frames = 0;
    s->end_last_ms = 0;
    s->end_start_ms = 0;
    s->window_count = 0;
    for (size_t i = 0; i < RADIO_WINDOW; i++) {
        s->window[i].valid = false;
    }
    s->state = RADIO_SESSION_RECORDING;

    uint8_t start_type = edit ? RADIO_PKT_EDIT_START : RADIO_PKT_START;
    emit(s, start_type, 0, NULL, 0);
    emit(s, start_type, 0, NULL, 0);
    return true;
}

bool radio_session_start(radio_session_t *s, uint32_t now_ms)
{
    return radio_session_start_ex(s, now_ms, false);
}

bool radio_session_start_edit(radio_session_t *s, uint32_t now_ms)
{
    return radio_session_start_ex(s, now_ms, true);
}

bool radio_session_audio(radio_session_t *s, const uint8_t *opus, size_t len, uint32_t now_ms)
{
    if (s == NULL || s->state != RADIO_SESSION_RECORDING) {
        return false;
    }
    if (opus == NULL || len < 1u || len > RADIO_MAX_AUDIO) {
        return false;
    }
    (void)now_ms;

    uint32_t seq = s->next_seq;
    radio_frame_t *slot = &s->window[seq % RADIO_WINDOW];
    slot->seq = seq;
    slot->len = (uint8_t)len;
    slot->valid = true;
    memcpy(slot->data, opus, len);

    s->next_seq = seq + 1u;
    if (s->window_count < RADIO_WINDOW) {
        s->window_count++;
    }

    emit(s, RADIO_PKT_AUDIO, seq, opus, len);
    return true;
}

bool radio_session_end(radio_session_t *s, uint32_t now_ms)
{
    if (s == NULL || s->state != RADIO_SESSION_RECORDING) {
        return false;
    }

    s->state = RADIO_SESSION_FINISHING;
    s->total_frames = s->next_seq;
    s->end_start_ms = now_ms;
    s->end_last_ms = now_ms;

    emit(s, RADIO_PKT_END, s->total_frames, NULL, 0);
    return true;
}

void radio_session_cancel(radio_session_t *s, uint32_t now_ms)
{
    if (s == NULL) {
        return;
    }
    (void)now_ms;

    if (s->state == RADIO_SESSION_RECORDING || s->state == RADIO_SESSION_FINISHING) {
        emit(s, RADIO_PKT_CANCEL, 0, NULL, 0);
    }
    s->state = RADIO_SESSION_IDLE;
}

static bool radio_status_valid(uint8_t code, uint32_t value)
{
    switch (code) {
    case RADIO_RESULT_TRANSCRIBING:
    case RADIO_RESULT_TYPED:
    case RADIO_RESULT_SENT:
        return true;
    case RADIO_RESULT_EDITING:
    case RADIO_RESULT_SELECT_TEXT:
    case RADIO_RESULT_READY_TO_COPY:
    case RADIO_RESULT_TASK_WORKING:
    case RADIO_RESULT_TASK_WAITING:
        return value == 0u;
    case RADIO_RESULT_TASK_ENDED:
        return value <= (uint32_t)RADIO_TASK_FAILED;
    case RADIO_RESULT_UPDATED:
    case RADIO_RESULT_ANSWERED:
        return true;
    case RADIO_RESULT_EDIT_FAILED:
        return value == 0u || (value >= 1u && value <= 7u);
    case RADIO_RESULT_FAILED:
        return value >= 1u && value <= 7u;
    default:
        return false;
    }
}

bool radio_session_on_packet(radio_session_t *s, const radio_pkt_t *pkt, uint32_t now_ms)
{
    if (s == NULL || pkt == NULL) {
        return false;
    }
    (void)now_ms;

    if (pkt->type == RADIO_PKT_HELLO) {
        return radio_hello_valid(pkt);
    }
    if (pkt->type == RADIO_PKT_STATUS) {
        if (pkt->payload_len != 0u) {
            return false;
        }
        if (s->started_session == 0u || pkt->session != s->started_session) {
            return false;
        }
        uint8_t code = (uint8_t)(pkt->seq >> 24);
        uint32_t value = pkt->seq & 0x00FFFFFFu;
        if (!radio_status_valid(code, value)) {
            return false;
        }
        s->result.kind = (radio_result_kind_t)code;
        s->result.value = value;
        s->result.serial++;
        return true;
    }

    if (pkt->session != s->session) {
        return false;
    }

    switch (pkt->type) {
    case RADIO_PKT_RESEND: {
        if (s->state != RADIO_SESSION_RECORDING && s->state != RADIO_SESSION_FINISHING) {
            return false;
        }
        uint32_t seq = pkt->seq;
        radio_frame_t *slot = &s->window[seq % RADIO_WINDOW];
        if (slot->valid && slot->seq == seq) {
            emit(s, RADIO_PKT_AUDIO, seq, slot->data, slot->len);
            return true;
        }
        emit(s, RADIO_PKT_CANCEL, 0, NULL, 0);
        s->state = RADIO_SESSION_IDLE;
        return true;
    }
    case RADIO_PKT_DONE: {
        if (s->state != RADIO_SESSION_FINISHING) {
            return false;
        }
        if (pkt->seq != s->total_frames) {
            return false;
        }
        s->state = RADIO_SESSION_IDLE;
        return true;
    }
    case RADIO_PKT_CANCEL: {
        if (s->state == RADIO_SESSION_IDLE) {
            return false;
        }
        s->state = RADIO_SESSION_IDLE;
        return true;
    }
    default:
        return false;
    }
}

bool radio_session_tick(radio_session_t *s, uint32_t now_ms)
{
    if (s == NULL || s->state != RADIO_SESSION_FINISHING) {
        return false;
    }

    if ((uint32_t)(now_ms - s->end_start_ms) >= RADIO_END_DEADLINE_MS) {
        emit(s, RADIO_PKT_CANCEL, 0, NULL, 0);
        s->state = RADIO_SESSION_IDLE;
        return true;
    }

    if ((uint32_t)(now_ms - s->end_last_ms) >= RADIO_END_RETRY_MS) {
        s->end_last_ms = now_ms;
        emit(s, RADIO_PKT_END, s->total_frames, NULL, 0);
        return true;
    }
    return false;
}

radio_session_state_t radio_session_state(const radio_session_t *s)
{
    return (s != NULL) ? s->state : RADIO_SESSION_IDLE;
}

bool radio_session_is_edit(const radio_session_t *s)
{
    return s != NULL && s->edit_session;
}

uint32_t radio_session_next_seq(const radio_session_t *s)
{
    return (s != NULL) ? s->next_seq : 0;
}

radio_result_t radio_session_result(const radio_session_t *s)
{
    radio_result_t r = { RADIO_RESULT_NONE, 0u, 0u };
    if (s != NULL) {
        r = s->result;
    }
    return r;
}
