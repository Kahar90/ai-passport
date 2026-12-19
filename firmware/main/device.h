#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "radio.h"

typedef enum {
    HS_CAP_IDLE = 0,
    HS_CAP_RECORDING,
    HS_CAP_FINISHING,
} hs_capture_state_t;

typedef enum {
    HS_EV_UP_PRESS = 0,
    HS_EV_UP_RELEASE,
    HS_EV_DOWN_PRESS,
    HS_EV_RECORD_LIMIT,
    HS_EV_AUDIO_TICK,
    HS_EV_LINK_LOST,
    HS_EV_RADIO_FAULT,
    HS_EV_DONE,
    HS_EV_DOWN_RELEASE,
    HS_EV_OK_PRESS,
} hs_event_t;

typedef enum {
    HS_ACT_NONE = 0,
    HS_ACT_START,
    HS_ACT_END,
    HS_ACT_CANCEL,
    HS_ACT_START_EDIT,
    HS_ACT_EDIT_START = HS_ACT_START_EDIT,
} hs_action_t;

// HOLD records while the key is down. TAP starts on one press and sends on the
// next. Both UP (dictation) and DOWN (edit) follow the same mode.
typedef enum {
    HS_TALK_HOLD = 0,
    HS_TALK_TAP = 1,
} hs_talk_mode_t;

static inline hs_talk_mode_t hs_talk_from_stored(uint8_t raw)
{
    return raw == (uint8_t)HS_TALK_TAP ? HS_TALK_TAP : HS_TALK_HOLD;
}

static inline hs_talk_mode_t hs_talk_other(hs_talk_mode_t mode)
{
    return mode == HS_TALK_TAP ? HS_TALK_HOLD : HS_TALK_TAP;
}

typedef enum {
    HS_UI_OFFLINE = 0,
    HS_UI_PAIRING,
    HS_UI_READY,
    HS_UI_RECORDING,
    HS_UI_FINISHING,
    HS_UI_ERROR,
} hs_ui_state_t;

typedef struct {
    hs_capture_state_t capture;
    radio_state_t radio;
    hs_talk_mode_t talk;
    bool edit_enabled;  // Windows sent EDIT_ENABLE after HELLO on this connection
    bool editing;       // current capture is an edit, started by holding DOWN
    bool last_edit;     // most recent finished capture was an edit
} hs_ctx_t;

static inline void hs_ctx_init(hs_ctx_t *ctx, radio_state_t radio)
{
    ctx->capture = HS_CAP_IDLE;
    ctx->radio = radio;
    ctx->talk = HS_TALK_HOLD;
    ctx->edit_enabled = false;
    ctx->editing = false;
    ctx->last_edit = false;
}

static inline void hs_note_radio(hs_ctx_t *ctx, radio_state_t radio)
{
    ctx->radio = radio;
}

static inline void hs_note_edit_enabled(hs_ctx_t *ctx, bool enabled)
{
    ctx->edit_enabled = enabled;
}

static inline hs_action_t hs_finish(hs_ctx_t *ctx)
{
    if (ctx->capture != HS_CAP_RECORDING) {
        return HS_ACT_NONE;
    }
    ctx->capture = HS_CAP_FINISHING;
    ctx->radio = RADIO_FINISHING;
    return HS_ACT_END;
}

static inline hs_action_t hs_handle(hs_ctx_t *ctx, hs_event_t ev)
{
    switch (ev) {
    case HS_EV_UP_PRESS:
        if (ctx->capture != HS_CAP_IDLE && ctx->editing) {
            ctx->capture = HS_CAP_IDLE;
            ctx->radio = RADIO_READY;
            ctx->editing = false;
            ctx->last_edit = false;
            return HS_ACT_CANCEL;
        }
        if (ctx->capture == HS_CAP_IDLE && ctx->radio == RADIO_READY) {
            ctx->capture = HS_CAP_RECORDING;
            ctx->radio = RADIO_RECORDING;
            ctx->editing = false;
            ctx->last_edit = false;
            return HS_ACT_START;
        }
        return ctx->talk == HS_TALK_TAP ? hs_finish(ctx) : HS_ACT_NONE;
    case HS_EV_UP_RELEASE:
        if (ctx->editing) {
            return HS_ACT_NONE;
        }
        return ctx->talk == HS_TALK_HOLD ? hs_finish(ctx) : HS_ACT_NONE;
    case HS_EV_RECORD_LIMIT:
        return hs_finish(ctx);
    case HS_EV_DOWN_PRESS:
        if (ctx->editing) {
            return ctx->talk == HS_TALK_TAP ? hs_finish(ctx) : HS_ACT_NONE;
        }
        if (ctx->capture != HS_CAP_IDLE) {
            ctx->capture = HS_CAP_IDLE;
            ctx->radio = RADIO_READY;
            ctx->last_edit = false;
            return HS_ACT_CANCEL;
        }
        if (ctx->edit_enabled && ctx->radio == RADIO_READY) {
            ctx->capture = HS_CAP_RECORDING;
            ctx->radio = RADIO_RECORDING;
            ctx->editing = true;
            ctx->last_edit = true;
            return HS_ACT_START_EDIT;
        }
        return HS_ACT_NONE;
    case HS_EV_DOWN_RELEASE:
        if (ctx->editing && ctx->talk == HS_TALK_HOLD) {
            return hs_finish(ctx);
        }
        return HS_ACT_NONE;
    case HS_EV_OK_PRESS:
        if (ctx->capture != HS_CAP_IDLE && ctx->editing) {
            ctx->capture = HS_CAP_IDLE;
            ctx->radio = RADIO_READY;
            ctx->editing = false;
            ctx->last_edit = false;
            return HS_ACT_CANCEL;
        }
        return HS_ACT_NONE;
    case HS_EV_AUDIO_TICK:
        return HS_ACT_NONE;
    case HS_EV_LINK_LOST:
        ctx->radio = RADIO_OFFLINE;
        ctx->edit_enabled = false;
        ctx->editing = false;
        ctx->last_edit = false;
        if (ctx->capture != HS_CAP_IDLE) {
            ctx->capture = HS_CAP_IDLE;
            return HS_ACT_CANCEL;
        }
        return HS_ACT_NONE;
    case HS_EV_RADIO_FAULT:
        ctx->radio = RADIO_ERROR;
        ctx->edit_enabled = false;
        ctx->editing = false;
        ctx->last_edit = false;
        if (ctx->capture != HS_CAP_IDLE) {
            ctx->capture = HS_CAP_IDLE;
            return HS_ACT_CANCEL;
        }
        return HS_ACT_NONE;
    case HS_EV_DONE:
        if (ctx->capture == HS_CAP_FINISHING) {
            ctx->capture = HS_CAP_IDLE;
        }
        ctx->radio = RADIO_READY;
        ctx->editing = false;
        return HS_ACT_NONE;
    }
    return HS_ACT_NONE;
}

static inline hs_ui_state_t hs_ui_state(const hs_ctx_t *ctx)
{
    if (ctx->radio == RADIO_ERROR) {
        return HS_UI_ERROR;
    }
    if (ctx->capture == HS_CAP_RECORDING) {
        return HS_UI_RECORDING;
    }
    if (ctx->capture == HS_CAP_FINISHING) {
        return HS_UI_FINISHING;
    }
    switch (ctx->radio) {
    case RADIO_OFFLINE:
        return HS_UI_OFFLINE;
    case RADIO_PAIR_WAIT:
    case RADIO_PAIRING:
        return HS_UI_PAIRING;
    case RADIO_READY:
        return HS_UI_READY;
    case RADIO_RECORDING:
        return HS_UI_RECORDING;
    case RADIO_FINISHING:
        return HS_UI_FINISHING;
    case RADIO_ERROR:
        return HS_UI_ERROR;
    }
    return HS_UI_OFFLINE;
}

static inline uint32_t hs_isqrt(uint32_t value)
{
    uint32_t result = 0;
    uint32_t bit = 1u << 30;
    while (bit > value) {
        bit >>= 2;
    }
    while (bit != 0) {
        if (value >= result + bit) {
            value -= result + bit;
            result = (result >> 1) + bit;
        } else {
            result >>= 1;
        }
        bit >>= 2;
    }
    return result;
}

static inline uint8_t hs_audio_level(const int16_t *samples, size_t count)
{
    if (samples == NULL || count == 0) {
        return 0;
    }
    uint64_t acc = 0;
    for (size_t i = 0; i < count; ++i) {
        int64_t v = samples[i];
        acc += (uint64_t)(v * v);
    }
    uint64_t mean = acc / count;
    if (mean > 0xFFFFFFFFu) {
        mean = 0xFFFFFFFFu;
    }
    uint32_t rms = hs_isqrt((uint32_t)mean);
    uint32_t level = (uint32_t)(((uint64_t)rms * 100u + 16384u) / 32768u);
    if (level > 100u) {
        level = 100u;
    }
    return (uint8_t)level;
}

#define HS_DIM_AFTER_MS            15000u
#define HS_BACKLIGHT_OFF_AFTER_MS  45000u
#define HS_SLEEP_AFTER_MS          300000u
#define HS_BACKLIGHT_ON_PERCENT    100u
#define HS_BACKLIGHT_DIM_PERCENT   20u

typedef enum {
    HS_IDLE_ACTIVE = 0,
    HS_IDLE_DIM,
    HS_IDLE_BACKLIGHT_OFF,
} hs_idle_phase_t;

static inline hs_idle_phase_t hs_idle_phase(uint32_t idle_ms)
{
    if (idle_ms >= HS_BACKLIGHT_OFF_AFTER_MS) {
        return HS_IDLE_BACKLIGHT_OFF;
    }
    if (idle_ms >= HS_DIM_AFTER_MS) {
        return HS_IDLE_DIM;
    }
    return HS_IDLE_ACTIVE;
}

static inline uint8_t hs_idle_backlight_percent(hs_idle_phase_t phase)
{
    switch (phase) {
    case HS_IDLE_ACTIVE:
        return HS_BACKLIGHT_ON_PERCENT;
    case HS_IDLE_DIM:
        return HS_BACKLIGHT_DIM_PERCENT;
    case HS_IDLE_BACKLIGHT_OFF:
        return 0;
    }
    return 0;
}

static inline uint32_t hs_idle_advance(uint32_t idle_ms, uint32_t delta_ms)
{
    if (idle_ms >= HS_SLEEP_AFTER_MS) {
        return HS_SLEEP_AFTER_MS;
    }
    if (delta_ms >= HS_SLEEP_AFTER_MS - idle_ms) {
        return HS_SLEEP_AFTER_MS;
    }
    return idle_ms + delta_ms;
}

static inline bool hs_can_deep_sleep(const hs_ctx_t *ctx, bool key_down)
{
    if (key_down) {
        return false;
    }
    if (ctx->capture != HS_CAP_IDLE) {
        return false;
    }
    switch (ctx->radio) {
    case RADIO_PAIRING:
    case RADIO_RECORDING:
    case RADIO_FINISHING:
        return false;
    case RADIO_OFFLINE:
    case RADIO_PAIR_WAIT:
    case RADIO_READY:
    case RADIO_ERROR:
        return true;
    }
    return false;
}

static inline bool hs_idle_should_sleep(uint32_t idle_ms, const hs_ctx_t *ctx, bool key_down)
{
    return idle_ms >= HS_SLEEP_AFTER_MS && hs_can_deep_sleep(ctx, key_down);
}

typedef struct {
    bool suppressed;
} hs_wake_guard_t;

static inline void hs_wake_guard_init(hs_wake_guard_t *guard, bool gpio_wake, bool released_at_wake)
{
    guard->suppressed = gpio_wake && !released_at_wake;
}

static inline bool hs_wake_guard_allow(hs_wake_guard_t *guard, bool released_now, bool release_event)
{
    if (!guard->suppressed) {
        return true;
    }
    if (released_now || release_event) {
        guard->suppressed = false;
    }
    return false;
}

static inline hs_action_t hs_capture_fault(hs_ctx_t *ctx)
{
    ctx->editing = false;
    ctx->last_edit = false;
    if (ctx->capture == HS_CAP_IDLE) {
        return HS_ACT_NONE;
    }
    ctx->capture = HS_CAP_IDLE;
    return HS_ACT_CANCEL;
}

static inline bool hs_passkey_visible(uint32_t passkey)
{
    return passkey >= 100000u;
}

static inline bool hs_format_passkey(uint32_t passkey, char *out, size_t out_len)
{
    if (out == NULL || out_len < 7) {
        return false;
    }
    uint32_t v = passkey % 1000000u;
    for (int i = 5; i >= 0; --i) {
        out[i] = (char)('0' + (v % 10u));
        v /= 10u;
    }
    out[6] = '\0';
    return true;
}

#define HS_RESULT_TRANSCRIBING_MS       (6u * 60u * 1000u)
#define HS_RESULT_TYPED_MS              3000u
#define HS_RESULT_SENT_MS               3000u
#define HS_RESULT_FAILED_MS             10000u
#define HS_REFUSED_SHOW_MS              6000u
#define HS_RESULT_TASK_MS               (6u * 60u * 1000u)
#define HS_RESULT_TASK_ENDED_MS         6000u
#define HS_MENU_IDLE_MS                 15000u
// The computer drops a dictation longer than 6 minutes, so send before that.
#define HS_RECORD_MAX_MS                (5u * 60u * 1000u)

typedef enum {
    HS_BTN_UP = 0,
    HS_BTN_DOWN,
    HS_BTN_OK,
} hs_button_t;

// Rows in display order: every computer, then these.
typedef enum {
    HS_ROW_HOST = 0,
    HS_ROW_PAIR,
    HS_ROW_TALK,
    HS_ROW_CLOSE,
} hs_menu_row_t;

#define HS_MENU_FIXED_ROWS 3u
#define HS_MENU_MAX_ROWS (RADIO_MAX_HOSTS + HS_MENU_FIXED_ROWS)

static inline uint8_t hs_menu_row_count(uint8_t host_count)
{
    return (uint8_t)(host_count + HS_MENU_FIXED_ROWS);
}

static inline hs_menu_row_t hs_menu_row(uint8_t index, uint8_t host_count)
{
    if (index < host_count) {
        return HS_ROW_HOST;
    }
    switch (index - host_count) {
    case 0:
        return HS_ROW_PAIR;
    case 1:
        return HS_ROW_TALK;
    default:
        return HS_ROW_CLOSE;
    }
}

typedef enum {
    HS_MENU_ACT_NONE = 0,
    HS_MENU_ACT_SELECT_HOST,
    HS_MENU_ACT_PAIR_OPEN,
    HS_MENU_ACT_TOGGLE_TALK,
} hs_menu_action_t;

typedef struct {
    bool open;
    uint8_t highlight;
    uint32_t press_ms;
} hs_menu_state_t;

static inline void hs_menu_open(hs_menu_state_t *m, uint32_t now_ms, uint8_t host_count,
                                uint8_t active_index)
{
    m->open = true;
    m->highlight = active_index < host_count ? active_index : 0u;
    m->press_ms = now_ms;
}

static inline void hs_menu_tick(hs_menu_state_t *m, uint32_t now_ms)
{
    if (m->open && (uint32_t)(now_ms - m->press_ms) >= HS_MENU_IDLE_MS) {
        m->open = false;
    }
}

// UP and DOWN move, OK chooses. For SELECT_HOST, highlight is the computer's index.
static inline hs_menu_action_t hs_menu_press(hs_menu_state_t *m, hs_button_t btn,
                                             uint32_t now_ms, uint8_t host_count,
                                             uint8_t active_index)
{
    if (!m->open) {
        return HS_MENU_ACT_NONE;
    }
    uint8_t rows = hs_menu_row_count(host_count);
    if (m->highlight >= rows) {
        m->highlight = 0;
    }
    m->press_ms = now_ms;
    switch (btn) {
    case HS_BTN_UP:
        m->highlight = (uint8_t)((m->highlight + rows - 1u) % rows);
        return HS_MENU_ACT_NONE;
    case HS_BTN_DOWN:
        m->highlight = (uint8_t)((m->highlight + 1u) % rows);
        return HS_MENU_ACT_NONE;
    case HS_BTN_OK:
        break;
    }
    switch (hs_menu_row(m->highlight, host_count)) {
    case HS_ROW_HOST:
        m->open = false;
        return m->highlight == active_index ? HS_MENU_ACT_NONE : HS_MENU_ACT_SELECT_HOST;
    case HS_ROW_PAIR:
        m->open = false;
        return HS_MENU_ACT_PAIR_OPEN;
    case HS_ROW_TALK:
        return HS_MENU_ACT_TOGGLE_TALK;
    case HS_ROW_CLOSE:
        m->open = false;
        return HS_MENU_ACT_NONE;
    }
    return HS_MENU_ACT_NONE;
}

typedef enum {
    HS_SCREEN_SETUP = 0,
    HS_SCREEN_PAIR_WAIT,
    HS_SCREEN_PAIR_CODE,
    HS_SCREEN_CONNECTING,
    HS_SCREEN_READY,
    HS_SCREEN_RECORDING,
    HS_SCREEN_SENDING,
    HS_SCREEN_TRANSCRIBING,
    HS_SCREEN_TYPED,
    HS_SCREEN_SENT,
    HS_SCREEN_FAILED,
    HS_SCREEN_REFUSED,
    HS_SCREEN_MENU,
    HS_SCREEN_ERROR,
    HS_SCREEN_EDITING,
    HS_SCREEN_UPDATED,
    HS_SCREEN_SELECT_TEXT,
    HS_SCREEN_EDIT_FAILED,
    HS_SCREEN_EDIT_READY_COPY,
    HS_SCREEN_ANSWERED,
    HS_SCREEN_TASK_WORKING,
    HS_SCREEN_TASK_WAITING,
    HS_SCREEN_TASK_DONE,
    HS_SCREEN_TASK_STOPPED,
    HS_SCREEN_TASK_FAILED,
    HS_SCREEN_SELECT_TEXT_FIRST = HS_SCREEN_SELECT_TEXT,
    HS_SCREEN_READY_TO_COPY = HS_SCREEN_EDIT_READY_COPY,
} hs_screen_t;

#define HS_SCREEN_COUNT (HS_SCREEN_TASK_FAILED + 1)

typedef struct {
    hs_capture_state_t capture;
    radio_state_t radio;
    uint32_t passkey;
    uint8_t host_count;
    uint8_t active_index;
    bool pair_window;  // the user opened the pairing window and it has not closed
    hs_menu_state_t menu;
    radio_result_t result;
    uint32_t result_changed_ms;
    bool done_valid;
    uint32_t last_done_ms;
    bool refused_valid;
    uint32_t refused_ms;
    bool press_valid;
    uint32_t last_press_ms;
    uint32_t now_ms;
    bool edit_enabled;
    bool editing;
    bool last_edit;
} hs_view_t;

static inline bool hs_elapsed_within(uint32_t now_ms, uint32_t start_ms, uint32_t span_ms)
{
    return (uint32_t)(now_ms - start_ms) < span_ms;
}

static inline bool hs_pressed_since(const hs_view_t *v, uint32_t event_ms)
{
    if (!v->press_valid) {
        return false;
    }
    return (uint32_t)(v->last_press_ms - event_ms) < 0x80000000u;
}

static inline bool hs_result_predates_done(const hs_view_t *v)
{
    if (v == NULL || !v->done_valid) {
        return false;
    }
    return (uint32_t)(v->result_changed_ms - v->last_done_ms) >= 0x80000000u;
}

static inline bool hs_transcribing_screen(const hs_view_t *v, hs_screen_t *out)
{
    if (v->done_valid &&
        hs_elapsed_within(v->now_ms, v->last_done_ms, HS_RESULT_TRANSCRIBING_MS) &&
        !hs_pressed_since(v, v->last_done_ms)) {
        *out = v->last_edit ? HS_SCREEN_EDITING : HS_SCREEN_TRANSCRIBING;
        return true;
    }
    return false;
}

static inline bool hs_result_screen(const hs_view_t *v, hs_screen_t *out)
{
    switch (v->result.kind) {
    case RADIO_RESULT_TYPED:
        if (hs_result_predates_done(v)) {
            return hs_transcribing_screen(v, out);
        }
        if (hs_elapsed_within(v->now_ms, v->result_changed_ms, HS_RESULT_TYPED_MS) &&
            !hs_pressed_since(v, v->result_changed_ms)) {
            *out = HS_SCREEN_TYPED;
            return true;
        }
        return false;
    case RADIO_RESULT_SENT:
        if (hs_result_predates_done(v)) {
            return hs_transcribing_screen(v, out);
        }
        if (hs_elapsed_within(v->now_ms, v->result_changed_ms, HS_RESULT_SENT_MS) &&
            !hs_pressed_since(v, v->result_changed_ms)) {
            *out = HS_SCREEN_SENT;
            return true;
        }
        return false;
    case RADIO_RESULT_FAILED:
        if (hs_result_predates_done(v)) {
            return hs_transcribing_screen(v, out);
        }
        if (hs_elapsed_within(v->now_ms, v->result_changed_ms, HS_RESULT_FAILED_MS) &&
            !hs_pressed_since(v, v->result_changed_ms)) {
            *out = HS_SCREEN_FAILED;
            return true;
        }
        return false;
    case RADIO_RESULT_EDITING:
        if (hs_result_predates_done(v)) {
            return hs_transcribing_screen(v, out);
        }
        if (hs_elapsed_within(v->now_ms, v->result_changed_ms, HS_RESULT_TRANSCRIBING_MS) &&
            !hs_pressed_since(v, v->result_changed_ms)) {
            *out = HS_SCREEN_EDITING;
            return true;
        }
        return false;
    case RADIO_RESULT_UPDATED:
        if (hs_result_predates_done(v)) {
            return hs_transcribing_screen(v, out);
        }
        if (hs_elapsed_within(v->now_ms, v->result_changed_ms, HS_RESULT_TYPED_MS) &&
            !hs_pressed_since(v, v->result_changed_ms)) {
            *out = HS_SCREEN_UPDATED;
            return true;
        }
        return false;
    case RADIO_RESULT_SELECT_TEXT:
        if (hs_result_predates_done(v)) {
            return hs_transcribing_screen(v, out);
        }
        if (hs_elapsed_within(v->now_ms, v->result_changed_ms, HS_RESULT_FAILED_MS) &&
            !hs_pressed_since(v, v->result_changed_ms)) {
            *out = HS_SCREEN_SELECT_TEXT;
            return true;
        }
        return false;
    case RADIO_RESULT_EDIT_FAILED:
        if (hs_result_predates_done(v)) {
            return hs_transcribing_screen(v, out);
        }
        if (hs_elapsed_within(v->now_ms, v->result_changed_ms, HS_RESULT_FAILED_MS) &&
            !hs_pressed_since(v, v->result_changed_ms)) {
            *out = HS_SCREEN_EDIT_FAILED;
            return true;
        }
        return false;
    case RADIO_RESULT_READY_TO_COPY:
        if (hs_result_predates_done(v)) {
            return hs_transcribing_screen(v, out);
        }
        if (hs_elapsed_within(v->now_ms, v->result_changed_ms, HS_RESULT_SENT_MS) &&
            !hs_pressed_since(v, v->result_changed_ms)) {
            *out = HS_SCREEN_EDIT_READY_COPY;
            return true;
        }
        return false;
    case RADIO_RESULT_ANSWERED:
        if (hs_result_predates_done(v)) {
            return hs_transcribing_screen(v, out);
        }
        if (hs_elapsed_within(v->now_ms, v->result_changed_ms, HS_RESULT_SENT_MS) &&
            !hs_pressed_since(v, v->result_changed_ms)) {
            *out = HS_SCREEN_ANSWERED;
            return true;
        }
        return false;
    case RADIO_RESULT_TASK_WORKING:
    case RADIO_RESULT_TASK_WAITING:
        if (hs_result_predates_done(v)) {
            return hs_transcribing_screen(v, out);
        }
        if (hs_elapsed_within(v->now_ms, v->result_changed_ms, HS_RESULT_TASK_MS) &&
            !hs_pressed_since(v, v->result_changed_ms)) {
            *out = v->result.kind == RADIO_RESULT_TASK_WORKING ? HS_SCREEN_TASK_WORKING
                                                               : HS_SCREEN_TASK_WAITING;
            return true;
        }
        return false;
    case RADIO_RESULT_TASK_ENDED:
        if (hs_result_predates_done(v)) {
            return hs_transcribing_screen(v, out);
        }
        if (hs_elapsed_within(v->now_ms, v->result_changed_ms, HS_RESULT_TASK_ENDED_MS) &&
            !hs_pressed_since(v, v->result_changed_ms)) {
            switch (v->result.value) {
            case RADIO_TASK_STOPPED:
                *out = HS_SCREEN_TASK_STOPPED;
                break;
            case RADIO_TASK_FAILED:
                *out = HS_SCREEN_TASK_FAILED;
                break;
            default:
                *out = HS_SCREEN_TASK_DONE;
                break;
            }
            return true;
        }
        return false;
    case RADIO_RESULT_TRANSCRIBING:
    case RADIO_RESULT_NONE:
        return hs_transcribing_screen(v, out);
    default:
        return false;
    }
}

static inline hs_screen_t hs_screen(const hs_view_t *v)
{
    if (v == NULL) {
        return HS_SCREEN_ERROR;
    }
    if (v->radio == RADIO_ERROR) {
        return HS_SCREEN_ERROR;
    }
    if (v->capture == HS_CAP_RECORDING) {
        return HS_SCREEN_RECORDING;
    }
    if (v->capture == HS_CAP_FINISHING) {
        return HS_SCREEN_SENDING;
    }
    if (v->radio == RADIO_PAIRING && hs_passkey_visible(v->passkey)) {
        return HS_SCREEN_PAIR_CODE;
    }
    if (v->menu.open) {
        return HS_SCREEN_MENU;
    }
    if (v->refused_valid &&
        hs_elapsed_within(v->now_ms, v->refused_ms, HS_REFUSED_SHOW_MS) &&
        !hs_pressed_since(v, v->refused_ms)) {
        return HS_SCREEN_REFUSED;
    }
    if (v->host_count == 0) {
        return HS_SCREEN_SETUP;
    }
    // A known computer may connect and be turned away while the window is open.
    // The screen keeps waiting for the new one.
    if (v->radio == RADIO_PAIR_WAIT || (v->radio == RADIO_PAIRING && v->pair_window)) {
        return HS_SCREEN_PAIR_WAIT;
    }
    hs_screen_t result_screen = HS_SCREEN_READY;
    if (hs_result_screen(v, &result_screen)) {
        return result_screen;
    }
    switch (v->radio) {
    case RADIO_OFFLINE:
        return HS_SCREEN_CONNECTING;
    case RADIO_READY:
        return HS_SCREEN_READY;
    case RADIO_RECORDING:
        return HS_SCREEN_RECORDING;
    case RADIO_FINISHING:
        return HS_SCREEN_SENDING;
    case RADIO_PAIR_WAIT:
    case RADIO_PAIRING:
    case RADIO_ERROR:
        return HS_SCREEN_CONNECTING;
    }
    return HS_SCREEN_CONNECTING;
}

static inline bool hs_screen_keeps_awake(hs_screen_t screen)
{
    switch (screen) {
    case HS_SCREEN_RECORDING:
    case HS_SCREEN_SENDING:
    case HS_SCREEN_TRANSCRIBING:
    case HS_SCREEN_EDITING:
    case HS_SCREEN_TASK_WORKING:
    case HS_SCREEN_TASK_WAITING:
    case HS_SCREEN_PAIR_WAIT:
    case HS_SCREEN_PAIR_CODE:
        return true;
    default:
        return false;
    }
}

typedef enum {
    HS_INTENT_NONE = 0,
    HS_INTENT_TALK,
    HS_INTENT_CANCEL_RECORDING,
    HS_INTENT_CANCEL_PAIRING,
    HS_INTENT_MENU_OPEN,
    HS_INTENT_MENU_KEY,
} hs_intent_t;

// What a press means depends only on the screen the user is looking at.
static inline hs_intent_t hs_press_intent(hs_screen_t screen, hs_button_t btn)
{
    switch (screen) {
    case HS_SCREEN_MENU:
        return HS_INTENT_MENU_KEY;
    case HS_SCREEN_PAIR_WAIT:
    case HS_SCREEN_PAIR_CODE:
        return btn == HS_BTN_DOWN ? HS_INTENT_CANCEL_PAIRING : HS_INTENT_NONE;
    case HS_SCREEN_RECORDING:
    case HS_SCREEN_SENDING:
        if (btn == HS_BTN_OK) {
            return HS_INTENT_NONE;
        }
        return btn == HS_BTN_UP ? HS_INTENT_TALK : HS_INTENT_CANCEL_RECORDING;
    case HS_SCREEN_SETUP:
    case HS_SCREEN_ERROR:
        return HS_INTENT_NONE;
    case HS_SCREEN_CONNECTING:
    case HS_SCREEN_READY:
    case HS_SCREEN_TRANSCRIBING:
    case HS_SCREEN_TYPED:
    case HS_SCREEN_SENT:
    case HS_SCREEN_FAILED:
    case HS_SCREEN_REFUSED:
    case HS_SCREEN_EDITING:
    case HS_SCREEN_UPDATED:
    case HS_SCREEN_SELECT_TEXT:
    case HS_SCREEN_EDIT_FAILED:
    case HS_SCREEN_EDIT_READY_COPY:
    case HS_SCREEN_ANSWERED:
    case HS_SCREEN_TASK_WORKING:
    case HS_SCREEN_TASK_WAITING:
    case HS_SCREEN_TASK_DONE:
    case HS_SCREEN_TASK_STOPPED:
    case HS_SCREEN_TASK_FAILED:
        if (btn == HS_BTN_DOWN) {
            return HS_INTENT_NONE;
        }
        return btn == HS_BTN_UP ? HS_INTENT_TALK : HS_INTENT_MENU_OPEN;
    }
    return HS_INTENT_NONE;
}

static inline bool hs_view_can_deep_sleep(const hs_view_t *v, bool key_down)
{
    if (v == NULL || key_down) {
        return false;
    }
    if (v->capture != HS_CAP_IDLE) {
        return false;
    }
    if (v->radio == RADIO_PAIRING || v->radio == RADIO_RECORDING ||
        v->radio == RADIO_FINISHING) {
        return false;
    }
    if (hs_screen_keeps_awake(hs_screen(v))) {
        return false;
    }
    return true;
}
