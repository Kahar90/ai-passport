#include "device.h"

#include <stdint.h>
#include <stdio.h>
#include <string.h>

static int g_failures;
static int g_checks;

#define CHECK(cond)                                                      \
    do {                                                                 \
        ++g_checks;                                                      \
        if (!(cond)) {                                                   \
            ++g_failures;                                                \
            printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);       \
        }                                                                \
    } while (0)

static void test_up_press_starts_once_when_ready(void)
{
    hs_ctx_t ctx;
    hs_ctx_init(&ctx, RADIO_READY);
    CHECK(ctx.capture == HS_CAP_IDLE);
    CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_START);
    CHECK(ctx.capture == HS_CAP_RECORDING);
    CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_NONE);
    CHECK(ctx.capture == HS_CAP_RECORDING);
}

static void test_up_press_requires_ready(void)
{
    hs_ctx_t ctx;
    hs_ctx_init(&ctx, RADIO_OFFLINE);
    CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_NONE);
    CHECK(ctx.capture == HS_CAP_IDLE);

    hs_ctx_init(&ctx, RADIO_PAIRING);
    CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_NONE);
    CHECK(ctx.capture == HS_CAP_IDLE);
}

static void test_holds_through_silence(void)
{
    hs_ctx_t ctx;
    int16_t silence[960];
    memset(silence, 0, sizeof(silence));
    hs_ctx_init(&ctx, RADIO_READY);
    CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_START);
    CHECK(hs_audio_level(silence, 960) == 0);
    for (int i = 0; i < 250; ++i) {
        CHECK(hs_handle(&ctx, HS_EV_AUDIO_TICK) == HS_ACT_NONE);
        CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_NONE);
        CHECK(ctx.capture == HS_CAP_RECORDING);
    }
    CHECK(ctx.capture == HS_CAP_RECORDING);
}

static void test_release_finishes_once(void)
{
    hs_ctx_t ctx;
    hs_ctx_init(&ctx, RADIO_READY);
    CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_START);
    CHECK(hs_handle(&ctx, HS_EV_UP_RELEASE) == HS_ACT_END);
    CHECK(ctx.capture == HS_CAP_FINISHING);
    CHECK(hs_handle(&ctx, HS_EV_UP_RELEASE) == HS_ACT_NONE);
    CHECK(ctx.capture == HS_CAP_FINISHING);
}

static void test_disconnect_aborts(void)
{
    hs_ctx_t ctx;
    hs_ctx_init(&ctx, RADIO_READY);
    CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_START);
    CHECK(hs_handle(&ctx, HS_EV_LINK_LOST) == HS_ACT_CANCEL);
    CHECK(ctx.capture == HS_CAP_IDLE);
    CHECK(hs_handle(&ctx, HS_EV_UP_RELEASE) == HS_ACT_NONE);
    CHECK(ctx.capture == HS_CAP_IDLE);
}

static void test_fault_aborts_recording_and_finishing(void)
{
    hs_ctx_t ctx;
    hs_ctx_init(&ctx, RADIO_READY);
    CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_START);
    CHECK(hs_handle(&ctx, HS_EV_RADIO_FAULT) == HS_ACT_CANCEL);
    CHECK(ctx.capture == HS_CAP_IDLE);

    hs_ctx_init(&ctx, RADIO_READY);
    CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_START);
    CHECK(hs_handle(&ctx, HS_EV_UP_RELEASE) == HS_ACT_END);
    CHECK(ctx.capture == HS_CAP_FINISHING);
    CHECK(hs_handle(&ctx, HS_EV_RADIO_FAULT) == HS_ACT_CANCEL);
    CHECK(ctx.capture == HS_CAP_IDLE);
}

static void test_down_cancels_pending(void)
{
    hs_ctx_t ctx;
    hs_ctx_init(&ctx, RADIO_READY);
    CHECK(hs_handle(&ctx, HS_EV_DOWN_PRESS) == HS_ACT_NONE);
    CHECK(ctx.capture == HS_CAP_IDLE);

    CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_START);
    CHECK(hs_handle(&ctx, HS_EV_DOWN_PRESS) == HS_ACT_CANCEL);
    CHECK(ctx.capture == HS_CAP_IDLE);

    hs_ctx_init(&ctx, RADIO_READY);
    CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_START);
    CHECK(hs_handle(&ctx, HS_EV_UP_RELEASE) == HS_ACT_END);
    CHECK(ctx.capture == HS_CAP_FINISHING);
    CHECK(hs_handle(&ctx, HS_EV_DOWN_PRESS) == HS_ACT_CANCEL);
    CHECK(ctx.capture == HS_CAP_IDLE);
}

static void test_tap_mode_starts_and_sends_on_press(void)
{
    hs_ctx_t ctx;
    hs_ctx_init(&ctx, RADIO_READY);
    CHECK(ctx.talk == HS_TALK_HOLD);
    ctx.talk = HS_TALK_TAP;
    CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_START);
    CHECK(hs_handle(&ctx, HS_EV_UP_RELEASE) == HS_ACT_NONE);
    CHECK(ctx.capture == HS_CAP_RECORDING);
    CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_END);
    CHECK(ctx.capture == HS_CAP_FINISHING);
    CHECK(hs_handle(&ctx, HS_EV_UP_RELEASE) == HS_ACT_NONE);
    CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_NONE);
    CHECK(hs_handle(&ctx, HS_EV_DONE) == HS_ACT_NONE);

    CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_START);
    CHECK(hs_handle(&ctx, HS_EV_DOWN_PRESS) == HS_ACT_CANCEL);
    CHECK(ctx.capture == HS_CAP_IDLE);

    CHECK(hs_talk_from_stored(1) == HS_TALK_TAP);
    CHECK(hs_talk_from_stored(0) == HS_TALK_HOLD);
    CHECK(hs_talk_from_stored(0xFF) == HS_TALK_HOLD);
    CHECK(hs_talk_other(HS_TALK_HOLD) == HS_TALK_TAP);
    CHECK(hs_talk_other(HS_TALK_TAP) == HS_TALK_HOLD);
}

static void test_record_limit_sends_in_both_modes(void)
{
    for (int mode = HS_TALK_HOLD; mode <= HS_TALK_TAP; ++mode) {
        hs_ctx_t ctx;
        hs_ctx_init(&ctx, RADIO_READY);
        ctx.talk = (hs_talk_mode_t)mode;
        CHECK(hs_handle(&ctx, HS_EV_RECORD_LIMIT) == HS_ACT_NONE);
        CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_START);
        CHECK(hs_handle(&ctx, HS_EV_RECORD_LIMIT) == HS_ACT_END);
        CHECK(hs_handle(&ctx, HS_EV_UP_RELEASE) == HS_ACT_NONE);
        CHECK(ctx.capture == HS_CAP_FINISHING);
    }
}

static void test_done_returns_to_ready(void)
{
    hs_ctx_t ctx;
    hs_ctx_init(&ctx, RADIO_READY);
    CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_START);
    CHECK(hs_handle(&ctx, HS_EV_UP_RELEASE) == HS_ACT_END);
    CHECK(hs_handle(&ctx, HS_EV_DONE) == HS_ACT_NONE);
    CHECK(ctx.capture == HS_CAP_IDLE);
    CHECK(ctx.radio == RADIO_READY);
    CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_START);
}

static void test_no_stuck_recording(void)
{
    hs_ctx_t ctx;
    hs_ctx_init(&ctx, RADIO_READY);
    CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_START);
    CHECK(hs_handle(&ctx, HS_EV_UP_RELEASE) == HS_ACT_END);
    CHECK(ctx.capture != HS_CAP_RECORDING);
    CHECK(hs_handle(&ctx, HS_EV_DONE) == HS_ACT_NONE);
    CHECK(ctx.capture != HS_CAP_RECORDING);

    hs_ctx_init(&ctx, RADIO_READY);
    CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_START);
    CHECK(hs_handle(&ctx, HS_EV_LINK_LOST) == HS_ACT_CANCEL);
    CHECK(ctx.capture != HS_CAP_RECORDING);
    CHECK(hs_handle(&ctx, HS_EV_UP_RELEASE) != HS_ACT_END);
}

static void test_ui_states(void)
{
    hs_ctx_t ctx;
    hs_ctx_init(&ctx, RADIO_OFFLINE);
    CHECK(hs_ui_state(&ctx) == HS_UI_OFFLINE);

    hs_ctx_init(&ctx, RADIO_PAIRING);
    CHECK(hs_ui_state(&ctx) == HS_UI_PAIRING);

    hs_ctx_init(&ctx, RADIO_READY);
    CHECK(hs_ui_state(&ctx) == HS_UI_READY);
    CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_START);
    CHECK(hs_ui_state(&ctx) == HS_UI_RECORDING);
    CHECK(hs_handle(&ctx, HS_EV_UP_RELEASE) == HS_ACT_END);
    CHECK(hs_ui_state(&ctx) == HS_UI_FINISHING);
    CHECK(hs_handle(&ctx, HS_EV_DONE) == HS_ACT_NONE);
    CHECK(hs_ui_state(&ctx) == HS_UI_READY);

    hs_ctx_init(&ctx, RADIO_READY);
    CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_START);
    hs_note_radio(&ctx, RADIO_ERROR);
    CHECK(hs_ui_state(&ctx) == HS_UI_ERROR);
}

static void test_audio_level(void)
{
    int16_t buf[960];
    memset(buf, 0, sizeof(buf));
    CHECK(hs_audio_level(buf, 960) == 0);
    CHECK(hs_audio_level(NULL, 960) == 0);
    CHECK(hs_audio_level(buf, 0) == 0);

    for (int i = 0; i < 960; ++i) {
        buf[i] = (i & 1) ? 32767 : -32768;
    }
    uint8_t full = hs_audio_level(buf, 960);
    CHECK(full == 100);

    for (int i = 0; i < 960; ++i) {
        buf[i] = (i & 1) ? 8192 : -8192;
    }
    uint8_t quarter = hs_audio_level(buf, 960);
    CHECK(quarter > 0);
    CHECK(quarter < full);

    int16_t small[4] = {1000, -1000, 1000, -1000};
    int16_t loud[4] = {2000, -2000, 2000, -2000};
    CHECK(hs_audio_level(small, 4) < hs_audio_level(loud, 4));

    int16_t peak[1] = {32767};
    CHECK(hs_audio_level(peak, 1) == 100);
    int16_t trough[1] = {-32768};
    CHECK(hs_audio_level(trough, 1) == 100);
}

static void test_idle_phases_and_backlight(void)
{
    CHECK(hs_idle_phase(0) == HS_IDLE_ACTIVE);
    CHECK(hs_idle_phase(HS_DIM_AFTER_MS - 1) == HS_IDLE_ACTIVE);
    CHECK(hs_idle_phase(HS_DIM_AFTER_MS) == HS_IDLE_DIM);
    CHECK(hs_idle_phase(HS_BACKLIGHT_OFF_AFTER_MS - 1) == HS_IDLE_DIM);
    CHECK(hs_idle_phase(HS_BACKLIGHT_OFF_AFTER_MS) == HS_IDLE_BACKLIGHT_OFF);
    CHECK(hs_idle_phase(HS_SLEEP_AFTER_MS) == HS_IDLE_BACKLIGHT_OFF);
    CHECK(hs_idle_backlight_percent(HS_IDLE_ACTIVE) == HS_BACKLIGHT_ON_PERCENT);
    CHECK(hs_idle_backlight_percent(HS_IDLE_DIM) == HS_BACKLIGHT_DIM_PERCENT);
    CHECK(hs_idle_backlight_percent(HS_IDLE_BACKLIGHT_OFF) == 0);
    CHECK(HS_BACKLIGHT_ON_PERCENT > HS_BACKLIGHT_DIM_PERCENT);
    CHECK(HS_BACKLIGHT_DIM_PERCENT > 0);
}

static void test_idle_timer_advance(void)
{
    CHECK(hs_idle_advance(0, 0) == 0);
    CHECK(hs_idle_advance(100, 50) == 150);
    CHECK(hs_idle_advance(0, HS_SLEEP_AFTER_MS - 1) == HS_SLEEP_AFTER_MS - 1);
    CHECK(hs_idle_advance(HS_SLEEP_AFTER_MS - 1, 1) == HS_SLEEP_AFTER_MS);
    CHECK(hs_idle_advance(HS_SLEEP_AFTER_MS, 5000) == HS_SLEEP_AFTER_MS);
    CHECK(hs_idle_advance(0, 0xFFFFFFFFu) == HS_SLEEP_AFTER_MS);
}

static void test_deep_sleep_eligibility(void)
{
    hs_ctx_t ctx;
    hs_ctx_init(&ctx, RADIO_READY);
    CHECK(!hs_idle_should_sleep(HS_SLEEP_AFTER_MS - 1, &ctx, false));
    CHECK(hs_idle_should_sleep(HS_SLEEP_AFTER_MS, &ctx, false));
    CHECK(hs_can_deep_sleep(&ctx, false));
    CHECK(!hs_can_deep_sleep(&ctx, true));
    CHECK(!hs_idle_should_sleep(HS_SLEEP_AFTER_MS, &ctx, true));

    hs_ctx_init(&ctx, RADIO_OFFLINE);
    CHECK(hs_can_deep_sleep(&ctx, false));
    CHECK(hs_idle_should_sleep(HS_SLEEP_AFTER_MS, &ctx, false));

    hs_ctx_init(&ctx, RADIO_ERROR);
    CHECK(hs_idle_should_sleep(HS_SLEEP_AFTER_MS, &ctx, false));

    hs_ctx_init(&ctx, RADIO_PAIRING);
    CHECK(!hs_can_deep_sleep(&ctx, false));
    CHECK(!hs_idle_should_sleep(HS_SLEEP_AFTER_MS, &ctx, false));

    hs_ctx_init(&ctx, RADIO_RECORDING);
    CHECK(!hs_can_deep_sleep(&ctx, false));

    hs_ctx_init(&ctx, RADIO_FINISHING);
    CHECK(!hs_can_deep_sleep(&ctx, false));

    hs_ctx_init(&ctx, RADIO_READY);
    CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_START);
    CHECK(!hs_can_deep_sleep(&ctx, false));
    CHECK(!hs_can_deep_sleep(&ctx, true));
    CHECK(!hs_idle_should_sleep(HS_SLEEP_AFTER_MS, &ctx, false));
    CHECK(hs_handle(&ctx, HS_EV_UP_RELEASE) == HS_ACT_END);
    CHECK(!hs_can_deep_sleep(&ctx, false));
    CHECK(!hs_idle_should_sleep(HS_SLEEP_AFTER_MS, &ctx, false));
}

static void test_wake_guard(void)
{
    hs_wake_guard_t guard;
    hs_wake_guard_init(&guard, true, false);
    CHECK(guard.suppressed);
    CHECK(!hs_wake_guard_allow(&guard, false, false));
    CHECK(guard.suppressed);
    CHECK(!hs_wake_guard_allow(&guard, false, true));
    CHECK(!guard.suppressed);
    CHECK(hs_wake_guard_allow(&guard, false, false));
    CHECK(hs_wake_guard_allow(&guard, false, true));

    hs_wake_guard_init(&guard, true, true);
    CHECK(!guard.suppressed);
    CHECK(hs_wake_guard_allow(&guard, false, false));

    hs_wake_guard_init(&guard, false, false);
    CHECK(!guard.suppressed);
    CHECK(hs_wake_guard_allow(&guard, false, false));

    hs_wake_guard_init(&guard, true, false);
    CHECK(guard.suppressed);
    CHECK(!hs_wake_guard_allow(&guard, true, false));
    CHECK(!guard.suppressed);
    CHECK(hs_wake_guard_allow(&guard, false, false));
}

static void test_capture_fault(void)
{
    hs_ctx_t ctx;
    hs_ctx_init(&ctx, RADIO_READY);
    CHECK(hs_capture_fault(&ctx) == HS_ACT_NONE);
    CHECK(ctx.capture == HS_CAP_IDLE);

    CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_START);
    CHECK(hs_capture_fault(&ctx) == HS_ACT_CANCEL);
    CHECK(ctx.capture == HS_CAP_IDLE);
    CHECK(hs_capture_fault(&ctx) == HS_ACT_NONE);

    hs_ctx_init(&ctx, RADIO_READY);
    CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_START);
    CHECK(hs_handle(&ctx, HS_EV_UP_RELEASE) == HS_ACT_END);
    CHECK(hs_capture_fault(&ctx) == HS_ACT_CANCEL);
    CHECK(ctx.capture == HS_CAP_IDLE);
}

static void test_edit_retry_after_capture_fault(void)
{
    hs_ctx_t ctx;
    hs_ctx_init(&ctx, RADIO_READY);
    hs_note_edit_enabled(&ctx, true);
    CHECK(hs_handle(&ctx, HS_EV_DOWN_PRESS) == HS_ACT_START_EDIT);
    CHECK(hs_capture_fault(&ctx) == HS_ACT_CANCEL);
    CHECK(ctx.capture == HS_CAP_IDLE);
    CHECK(!ctx.editing);
    CHECK(!ctx.last_edit);
    CHECK(ctx.edit_enabled);
    hs_note_radio(&ctx, RADIO_READY);
    CHECK(hs_handle(&ctx, HS_EV_DOWN_PRESS) == HS_ACT_START_EDIT);
    CHECK(ctx.capture == HS_CAP_RECORDING);
    CHECK(ctx.editing);

    hs_ctx_init(&ctx, RADIO_READY);
    hs_note_edit_enabled(&ctx, true);
    CHECK(hs_handle(&ctx, HS_EV_DOWN_PRESS) == HS_ACT_START_EDIT);
    CHECK(hs_handle(&ctx, HS_EV_DOWN_RELEASE) == HS_ACT_END);
    CHECK(ctx.capture == HS_CAP_FINISHING);
    CHECK(hs_capture_fault(&ctx) == HS_ACT_CANCEL);
    CHECK(ctx.capture == HS_CAP_IDLE);
    CHECK(!ctx.editing);
    CHECK(!ctx.last_edit);
    CHECK(ctx.edit_enabled);
    hs_note_radio(&ctx, RADIO_READY);
    CHECK(hs_handle(&ctx, HS_EV_DOWN_PRESS) == HS_ACT_START_EDIT);
    CHECK(ctx.capture == HS_CAP_RECORDING);
    CHECK(ctx.editing);
}

static void test_passkey_format(void)
{
    char buf[8];
    CHECK(!hs_passkey_visible(0u));
    CHECK(!hs_passkey_visible(42u));
    CHECK(!hs_passkey_visible(99999u));
    CHECK(hs_passkey_visible(100000u));
    CHECK(hs_passkey_visible(999999u));
    CHECK(hs_format_passkey(123456u, buf, sizeof(buf)));
    CHECK(strcmp(buf, "123456") == 0);
    CHECK(hs_format_passkey(42u, buf, sizeof(buf)));
    CHECK(strcmp(buf, "000042") == 0);
    CHECK(hs_format_passkey(999999u, buf, sizeof(buf)));
    CHECK(strcmp(buf, "999999") == 0);
    CHECK(!hs_format_passkey(1u, NULL, 8));
    char tiny[6];
    tiny[0] = 'x';
    CHECK(!hs_format_passkey(1u, tiny, sizeof(tiny)));
    CHECK(tiny[0] == 'x');
}

static hs_view_t make_view(radio_state_t radio, uint8_t hosts)
{
    hs_view_t v;
    memset(&v, 0, sizeof(v));
    v.capture = HS_CAP_IDLE;
    v.radio = radio;
    v.host_count = hosts;
    v.active_index = 0;
    v.now_ms = 10000u;
    return v;
}

static void test_screen_setup_and_pairing(void)
{
    hs_view_t v = make_view(RADIO_PAIR_WAIT, 0);
    CHECK(hs_screen(&v) == HS_SCREEN_SETUP);

    v = make_view(RADIO_OFFLINE, 0);
    CHECK(hs_screen(&v) == HS_SCREEN_SETUP);

    v = make_view(RADIO_PAIR_WAIT, 2);
    CHECK(hs_screen(&v) == HS_SCREEN_PAIR_WAIT);

    v = make_view(RADIO_PAIRING, 2);
    v.passkey = 482915u;
    CHECK(hs_screen(&v) == HS_SCREEN_PAIR_CODE);
    v.passkey = 99999u;
    CHECK(hs_screen(&v) == HS_SCREEN_CONNECTING);

    v = make_view(RADIO_ERROR, 2);
    CHECK(hs_screen(&v) == HS_SCREEN_ERROR);
    CHECK(hs_screen(NULL) == HS_SCREEN_ERROR);
}

static void test_screen_connection_and_capture(void)
{
    hs_view_t v = make_view(RADIO_OFFLINE, 2);
    CHECK(hs_screen(&v) == HS_SCREEN_CONNECTING);

    v = make_view(RADIO_READY, 2);
    CHECK(hs_screen(&v) == HS_SCREEN_READY);

    v.capture = HS_CAP_RECORDING;
    v.radio = RADIO_RECORDING;
    CHECK(hs_screen(&v) == HS_SCREEN_RECORDING);

    v.capture = HS_CAP_FINISHING;
    v.radio = RADIO_FINISHING;
    CHECK(hs_screen(&v) == HS_SCREEN_SENDING);

    v = make_view(RADIO_ERROR, 0);
    v.capture = HS_CAP_RECORDING;
    CHECK(hs_screen(&v) == HS_SCREEN_ERROR);
}

static void test_screen_transcribing_timer(void)
{
    hs_view_t v = make_view(RADIO_READY, 1);
    v.done_valid = true;
    v.last_done_ms = 1000u;
    v.result.kind = RADIO_RESULT_TRANSCRIBING;
    v.now_ms = 1000u;
    CHECK(hs_screen(&v) == HS_SCREEN_TRANSCRIBING);
    v.now_ms = 1000u + HS_RESULT_TRANSCRIBING_MS - 1u;
    CHECK(hs_screen(&v) == HS_SCREEN_TRANSCRIBING);
    v.now_ms = 1000u + HS_RESULT_TRANSCRIBING_MS;
    CHECK(hs_screen(&v) == HS_SCREEN_READY);

    v.result.kind = RADIO_RESULT_NONE;
    v.now_ms = 2000u;
    CHECK(hs_screen(&v) == HS_SCREEN_TRANSCRIBING);

    v.done_valid = false;
    v.result.kind = RADIO_RESULT_TRANSCRIBING;
    CHECK(hs_screen(&v) == HS_SCREEN_READY);

    v.done_valid = true;
    v.result.kind = RADIO_RESULT_TRANSCRIBING;
    v.now_ms = 5000u;
    v.press_valid = true;
    v.last_press_ms = 4000u;
    CHECK(hs_screen(&v) == HS_SCREEN_READY);
}

static void test_stale_result_after_done_keeps_transcribing(void)
{
    hs_view_t v = make_view(RADIO_READY, 1);
    v.done_valid = true;
    v.last_done_ms = 10000u;
    v.result.kind = RADIO_RESULT_TYPED;
    v.result.value = 42u;
    v.result_changed_ms = 5000u;
    v.now_ms = 10500u;
    CHECK(hs_screen(&v) == HS_SCREEN_TRANSCRIBING);
    v.now_ms = 10000u + HS_RESULT_TRANSCRIBING_MS - 1u;
    CHECK(hs_screen(&v) == HS_SCREEN_TRANSCRIBING);
    v.now_ms = 10000u + HS_RESULT_TRANSCRIBING_MS;
    CHECK(hs_screen(&v) == HS_SCREEN_READY);

    v.result.kind = RADIO_RESULT_SENT;
    v.result_changed_ms = 9000u;
    v.now_ms = 11000u;
    CHECK(hs_screen(&v) == HS_SCREEN_TRANSCRIBING);

    v.result.kind = RADIO_RESULT_FAILED;
    v.result.value = 3u;
    v.result_changed_ms = 8000u;
    v.now_ms = 12000u;
    CHECK(hs_screen(&v) == HS_SCREEN_TRANSCRIBING);

    v.result.kind = RADIO_RESULT_TYPED;
    v.result.value = 100u;
    v.result_changed_ms = 10000u;
    v.now_ms = 10200u;
    CHECK(hs_screen(&v) == HS_SCREEN_TYPED);
    v.result_changed_ms = 12000u;
    v.now_ms = 12100u;
    CHECK(hs_screen(&v) == HS_SCREEN_TYPED);

    v.result_changed_ms = 5000u;
    v.now_ms = 13000u;
    v.press_valid = true;
    v.last_press_ms = 12500u;
    CHECK(hs_screen(&v) == HS_SCREEN_READY);
}

static void test_screen_typed_and_sent_timers(void)
{
    hs_view_t v = make_view(RADIO_READY, 1);
    v.done_valid = true;
    v.last_done_ms = 1000u;
    v.result_changed_ms = 2000u;
    v.result.kind = RADIO_RESULT_TYPED;
    v.result.value = 1196u;
    v.now_ms = 2000u;
    CHECK(hs_screen(&v) == HS_SCREEN_TYPED);
    v.now_ms = 2000u + HS_RESULT_TYPED_MS - 1u;
    CHECK(hs_screen(&v) == HS_SCREEN_TYPED);
    v.now_ms = 2000u + HS_RESULT_TYPED_MS;
    CHECK(hs_screen(&v) == HS_SCREEN_READY);

    v.result.kind = RADIO_RESULT_SENT;
    v.result_changed_ms = 6000u;
    v.now_ms = 6000u;
    CHECK(hs_screen(&v) == HS_SCREEN_SENT);
    v.now_ms = 6000u + HS_RESULT_SENT_MS - 1u;
    CHECK(hs_screen(&v) == HS_SCREEN_SENT);
    v.now_ms = 6000u + HS_RESULT_SENT_MS;
    CHECK(hs_screen(&v) == HS_SCREEN_READY);

    v.result.kind = RADIO_RESULT_TYPED;
    v.result_changed_ms = 10000u;
    v.now_ms = 10500u;
    v.press_valid = true;
    v.last_press_ms = 10400u;
    CHECK(hs_screen(&v) == HS_SCREEN_READY);
}

static void test_screen_failed_timer_and_press(void)
{
    hs_view_t v = make_view(RADIO_READY, 1);
    v.done_valid = true;
    v.last_done_ms = 1000u;
    v.result.kind = RADIO_RESULT_FAILED;
    v.result.value = 3u;
    v.result_changed_ms = 5000u;
    v.now_ms = 5000u;
    CHECK(hs_screen(&v) == HS_SCREEN_FAILED);
    v.now_ms = 5000u + HS_RESULT_FAILED_MS - 1u;
    CHECK(hs_screen(&v) == HS_SCREEN_FAILED);
    v.now_ms = 5000u + HS_RESULT_FAILED_MS;
    CHECK(hs_screen(&v) == HS_SCREEN_READY);

    v.result_changed_ms = 20000u;
    v.now_ms = 21000u;
    CHECK(hs_screen(&v) == HS_SCREEN_FAILED);
    v.press_valid = true;
    v.last_press_ms = 20500u;
    CHECK(hs_screen(&v) == HS_SCREEN_READY);
    v.last_press_ms = 19000u;
    v.now_ms = 21000u;
    CHECK(hs_screen(&v) == HS_SCREEN_FAILED);
}

static void test_screen_refused_timer(void)
{
    hs_view_t v = make_view(RADIO_PAIR_WAIT, 0);
    v.refused_valid = true;
    v.refused_ms = 3000u;
    v.now_ms = 3000u;
    CHECK(hs_screen(&v) == HS_SCREEN_REFUSED);
    v.now_ms = 3000u + HS_REFUSED_SHOW_MS - 1u;
    CHECK(hs_screen(&v) == HS_SCREEN_REFUSED);
    v.now_ms = 3000u + HS_REFUSED_SHOW_MS;
    CHECK(hs_screen(&v) == HS_SCREEN_SETUP);

    v = make_view(RADIO_PAIR_WAIT, 2);
    v.refused_valid = true;
    v.refused_ms = 3000u;
    v.now_ms = 4000u;
    CHECK(hs_screen(&v) == HS_SCREEN_REFUSED);
    v.now_ms = 3000u + HS_REFUSED_SHOW_MS;
    CHECK(hs_screen(&v) == HS_SCREEN_PAIR_WAIT);
}

static void test_screen_menu(void)
{
    hs_view_t v = make_view(RADIO_READY, 2);
    v.menu.open = true;
    CHECK(hs_screen(&v) == HS_SCREEN_MENU);
    v.radio = RADIO_OFFLINE;
    CHECK(hs_screen(&v) == HS_SCREEN_MENU);
    v.radio = RADIO_PAIRING;
    CHECK(hs_screen(&v) == HS_SCREEN_MENU);

    // A refused computer must not cover the menu the user opened to fix it.
    v.refused_valid = true;
    v.refused_ms = 0u;
    v.now_ms = 1000u;
    CHECK(hs_screen(&v) == HS_SCREEN_MENU);
    v.menu.open = false;
    v.radio = RADIO_READY;
    CHECK(hs_screen(&v) == HS_SCREEN_REFUSED);
    v.press_valid = true;
    v.last_press_ms = 500u;
    CHECK(hs_screen(&v) == HS_SCREEN_READY);

    v.menu.open = true;
    v.radio = RADIO_ERROR;
    CHECK(hs_screen(&v) == HS_SCREEN_ERROR);
}

static void test_pairing_screen_stays_until_new_computer(void)
{
    hs_view_t v = make_view(RADIO_PAIR_WAIT, 1);
    v.pair_window = true;
    CHECK(hs_screen(&v) == HS_SCREEN_PAIR_WAIT);
    v.radio = RADIO_PAIRING;
    CHECK(hs_screen(&v) == HS_SCREEN_PAIR_WAIT);
    v.passkey = 123456u;
    CHECK(hs_screen(&v) == HS_SCREEN_PAIR_CODE);
    v.pair_window = false;
    CHECK(hs_screen(&v) == HS_SCREEN_PAIR_CODE);

    // An ordinary reconnect is not pairing.
    v.passkey = 0u;
    CHECK(hs_screen(&v) == HS_SCREEN_CONNECTING);
}

static void test_menu_moves_both_ways_and_wraps(void)
{
    hs_menu_state_t m;
    memset(&m, 0, sizeof(m));
    CHECK(hs_menu_press(&m, HS_BTN_OK, 0, 2, 0) == HS_MENU_ACT_NONE);
    CHECK(!m.open);

    hs_menu_open(&m, 0, 2, 1);
    CHECK(m.open);
    CHECK(m.highlight == 1);
    CHECK(hs_menu_row_count(2) == 5);
    CHECK(hs_menu_press(&m, HS_BTN_UP, 1, 2, 1) == HS_MENU_ACT_NONE);
    CHECK(m.highlight == 0);
    CHECK(hs_menu_press(&m, HS_BTN_UP, 2, 2, 1) == HS_MENU_ACT_NONE);
    CHECK(m.highlight == 4);
    CHECK(hs_menu_press(&m, HS_BTN_DOWN, 3, 2, 1) == HS_MENU_ACT_NONE);
    CHECK(m.highlight == 0);
    CHECK(m.open);

    hs_menu_open(&m, 0, 2, 9);
    CHECK(m.highlight == 0);
    m.highlight = 200;
    CHECK(hs_menu_press(&m, HS_BTN_DOWN, 4, 2, 0) == HS_MENU_ACT_NONE);
    CHECK(m.highlight == 1);
}

static void test_menu_ok_chooses_each_row(void)
{
    hs_menu_state_t m;
    memset(&m, 0, sizeof(m));
    hs_menu_open(&m, 0, 2, 0);
    CHECK(hs_menu_press(&m, HS_BTN_OK, 1, 2, 0) == HS_MENU_ACT_NONE);
    CHECK(!m.open);

    hs_menu_open(&m, 0, 2, 0);
    (void)hs_menu_press(&m, HS_BTN_DOWN, 1, 2, 0);
    CHECK(hs_menu_press(&m, HS_BTN_OK, 2, 2, 0) == HS_MENU_ACT_SELECT_HOST);
    CHECK(m.highlight == 1);
    CHECK(!m.open);

    hs_menu_open(&m, 0, 2, 0);
    m.highlight = 2;
    CHECK(hs_menu_row(2, 2) == HS_ROW_PAIR);
    CHECK(hs_menu_press(&m, HS_BTN_OK, 2, 2, 0) == HS_MENU_ACT_PAIR_OPEN);
    CHECK(!m.open);

    hs_menu_open(&m, 0, 2, 0);
    m.highlight = 3;
    CHECK(hs_menu_press(&m, HS_BTN_OK, 2, 2, 0) == HS_MENU_ACT_TOGGLE_TALK);
    CHECK(m.open);
    CHECK(hs_menu_press(&m, HS_BTN_OK, 3, 2, 0) == HS_MENU_ACT_TOGGLE_TALK);

    m.highlight = 4;
    CHECK(hs_menu_row(4, 2) == HS_ROW_CLOSE);
    CHECK(hs_menu_press(&m, HS_BTN_OK, 4, 2, 0) == HS_MENU_ACT_NONE);
    CHECK(!m.open);
}

static void test_menu_never_chooses_by_waiting(void)
{
    hs_menu_state_t m;
    memset(&m, 0, sizeof(m));
    hs_menu_open(&m, 1000u, 2, 0);
    (void)hs_menu_press(&m, HS_BTN_DOWN, 2000u, 2, 0);
    hs_menu_tick(&m, 2000u + HS_MENU_IDLE_MS - 1u);
    CHECK(m.open);
    hs_menu_tick(&m, 2000u + HS_MENU_IDLE_MS);
    CHECK(!m.open);
}

static void test_press_intent_follows_the_screen(void)
{
    CHECK(hs_press_intent(HS_SCREEN_READY, HS_BTN_UP) == HS_INTENT_TALK);
    CHECK(hs_press_intent(HS_SCREEN_READY, HS_BTN_OK) == HS_INTENT_MENU_OPEN);
    CHECK(hs_press_intent(HS_SCREEN_READY, HS_BTN_DOWN) == HS_INTENT_NONE);
    CHECK(hs_press_intent(HS_SCREEN_CONNECTING, HS_BTN_OK) == HS_INTENT_MENU_OPEN);
    CHECK(hs_press_intent(HS_SCREEN_REFUSED, HS_BTN_OK) == HS_INTENT_MENU_OPEN);
    CHECK(hs_press_intent(HS_SCREEN_MENU, HS_BTN_UP) == HS_INTENT_MENU_KEY);
    CHECK(hs_press_intent(HS_SCREEN_MENU, HS_BTN_OK) == HS_INTENT_MENU_KEY);
    CHECK(hs_press_intent(HS_SCREEN_PAIR_WAIT, HS_BTN_DOWN) == HS_INTENT_CANCEL_PAIRING);
    CHECK(hs_press_intent(HS_SCREEN_PAIR_CODE, HS_BTN_DOWN) == HS_INTENT_CANCEL_PAIRING);
    CHECK(hs_press_intent(HS_SCREEN_PAIR_WAIT, HS_BTN_OK) == HS_INTENT_NONE);
    CHECK(hs_press_intent(HS_SCREEN_PAIR_WAIT, HS_BTN_UP) == HS_INTENT_NONE);
    CHECK(hs_press_intent(HS_SCREEN_RECORDING, HS_BTN_UP) == HS_INTENT_TALK);
    CHECK(hs_press_intent(HS_SCREEN_RECORDING, HS_BTN_DOWN) == HS_INTENT_CANCEL_RECORDING);
    CHECK(hs_press_intent(HS_SCREEN_RECORDING, HS_BTN_OK) == HS_INTENT_NONE);
    CHECK(hs_press_intent(HS_SCREEN_SETUP, HS_BTN_OK) == HS_INTENT_NONE);
}

static void test_sleep_blocked_while_transcribing(void)
{
    hs_view_t v = make_view(RADIO_READY, 1);
    CHECK(hs_view_can_deep_sleep(&v, false));
    CHECK(!hs_view_can_deep_sleep(&v, true));

    v.done_valid = true;
    v.last_done_ms = 1000u;
    v.result.kind = RADIO_RESULT_TRANSCRIBING;
    v.now_ms = 2000u;
    CHECK(hs_screen(&v) == HS_SCREEN_TRANSCRIBING);
    CHECK(!hs_view_can_deep_sleep(&v, false));
    v.now_ms = 1000u + HS_RESULT_TRANSCRIBING_MS;
    CHECK(hs_screen(&v) == HS_SCREEN_READY);
    CHECK(hs_view_can_deep_sleep(&v, false));

    v.capture = HS_CAP_RECORDING;
    CHECK(!hs_view_can_deep_sleep(&v, false));
    v.capture = HS_CAP_FINISHING;
    CHECK(!hs_view_can_deep_sleep(&v, false));

    v = make_view(RADIO_PAIRING, 1);
    CHECK(!hs_view_can_deep_sleep(&v, false));
    CHECK(!hs_view_can_deep_sleep(NULL, false));
}

static void test_edit_hold_down_starts_and_sends(void)
{
    hs_ctx_t ctx;
    hs_ctx_init(&ctx, RADIO_READY);
    CHECK(hs_handle(&ctx, HS_EV_DOWN_PRESS) == HS_ACT_NONE);
    CHECK(ctx.capture == HS_CAP_IDLE);

    hs_note_edit_enabled(&ctx, true);
    CHECK(ctx.edit_enabled);
    CHECK(hs_handle(&ctx, HS_EV_DOWN_PRESS) == HS_ACT_START_EDIT);
    CHECK(ctx.capture == HS_CAP_RECORDING);
    CHECK(ctx.radio == RADIO_RECORDING);
    CHECK(ctx.editing);
    CHECK(ctx.last_edit);
    CHECK(hs_handle(&ctx, HS_EV_DOWN_PRESS) == HS_ACT_NONE);
    CHECK(ctx.capture == HS_CAP_RECORDING);
    CHECK(hs_handle(&ctx, HS_EV_UP_RELEASE) == HS_ACT_NONE);
    CHECK(ctx.capture == HS_CAP_RECORDING);
    CHECK(hs_handle(&ctx, HS_EV_DOWN_RELEASE) == HS_ACT_END);
    CHECK(ctx.capture == HS_CAP_FINISHING);
    CHECK(ctx.editing);
    CHECK(hs_handle(&ctx, HS_EV_DOWN_RELEASE) == HS_ACT_NONE);
    CHECK(hs_handle(&ctx, HS_EV_DONE) == HS_ACT_NONE);
    CHECK(ctx.capture == HS_CAP_IDLE);
    CHECK(!ctx.editing);
    CHECK(ctx.last_edit);
    CHECK(ctx.radio == RADIO_READY);
}

static void test_edit_follows_talk_mode_and_cancels(void)
{
    {
        hs_ctx_t ctx;
        hs_ctx_init(&ctx, RADIO_READY);
        ctx.edit_enabled = true;
        ctx.talk = HS_TALK_TAP;
        CHECK(hs_handle(&ctx, HS_EV_DOWN_PRESS) == HS_ACT_START_EDIT);
        CHECK(hs_handle(&ctx, HS_EV_DOWN_RELEASE) == HS_ACT_NONE);
        CHECK(ctx.capture == HS_CAP_RECORDING);
        CHECK(hs_handle(&ctx, HS_EV_DOWN_PRESS) == HS_ACT_END);
        CHECK(ctx.capture == HS_CAP_FINISHING);
        CHECK(ctx.editing);
        CHECK(hs_handle(&ctx, HS_EV_DOWN_RELEASE) == HS_ACT_NONE);
        CHECK(hs_handle(&ctx, HS_EV_DOWN_PRESS) == HS_ACT_NONE);
        CHECK(hs_handle(&ctx, HS_EV_DONE) == HS_ACT_NONE);
        CHECK(ctx.capture == HS_CAP_IDLE);
        CHECK(ctx.last_edit);

        CHECK(hs_handle(&ctx, HS_EV_DOWN_PRESS) == HS_ACT_START_EDIT);
        CHECK(hs_handle(&ctx, HS_EV_RECORD_LIMIT) == HS_ACT_END);
        CHECK(hs_handle(&ctx, HS_EV_DONE) == HS_ACT_NONE);

        CHECK(hs_handle(&ctx, HS_EV_DOWN_PRESS) == HS_ACT_START_EDIT);
        CHECK(hs_handle(&ctx, HS_EV_DOWN_RELEASE) == HS_ACT_NONE);
        CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_CANCEL);
        CHECK(ctx.capture == HS_CAP_IDLE);
        CHECK(!ctx.editing);
    }

    hs_ctx_t ctx;
    hs_ctx_init(&ctx, RADIO_READY);
    ctx.edit_enabled = true;
    CHECK(hs_handle(&ctx, HS_EV_DOWN_PRESS) == HS_ACT_START_EDIT);
    CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_CANCEL);
    CHECK(ctx.capture == HS_CAP_IDLE);
    CHECK(!ctx.editing);
    CHECK(!ctx.last_edit);

    CHECK(hs_handle(&ctx, HS_EV_DOWN_PRESS) == HS_ACT_START_EDIT);
    CHECK(hs_handle(&ctx, HS_EV_OK_PRESS) == HS_ACT_CANCEL);
    CHECK(ctx.capture == HS_CAP_IDLE);
    CHECK(!ctx.editing);

    CHECK(hs_handle(&ctx, HS_EV_DOWN_PRESS) == HS_ACT_START_EDIT);
    CHECK(hs_handle(&ctx, HS_EV_DOWN_RELEASE) == HS_ACT_END);
    CHECK(hs_handle(&ctx, HS_EV_OK_PRESS) == HS_ACT_CANCEL);
    CHECK(ctx.capture == HS_CAP_IDLE);

    CHECK(hs_handle(&ctx, HS_EV_DOWN_PRESS) == HS_ACT_START_EDIT);
    CHECK(hs_handle(&ctx, HS_EV_DOWN_RELEASE) == HS_ACT_END);
    CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_CANCEL);
    CHECK(ctx.capture == HS_CAP_IDLE);
}

static void test_edit_preserves_other_modes_and_resets_on_loss(void)
{
    hs_ctx_t ctx;
    hs_ctx_init(&ctx, RADIO_READY);
    ctx.edit_enabled = true;
    CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_START);
    CHECK(!ctx.editing);
    CHECK(hs_handle(&ctx, HS_EV_DOWN_PRESS) == HS_ACT_CANCEL);
    CHECK(ctx.capture == HS_CAP_IDLE);
    CHECK(!ctx.editing);

    ctx.talk = HS_TALK_TAP;
    CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_START);
    CHECK(!ctx.editing);
    CHECK(hs_handle(&ctx, HS_EV_UP_RELEASE) == HS_ACT_NONE);
    CHECK(hs_handle(&ctx, HS_EV_UP_PRESS) == HS_ACT_END);
    CHECK(hs_handle(&ctx, HS_EV_DONE) == HS_ACT_NONE);
    CHECK(!ctx.last_edit);

    CHECK(hs_handle(&ctx, HS_EV_DOWN_PRESS) == HS_ACT_START_EDIT);
    CHECK(hs_handle(&ctx, HS_EV_LINK_LOST) == HS_ACT_CANCEL);
    CHECK(!ctx.edit_enabled);
    CHECK(!ctx.editing);
    CHECK(!ctx.last_edit);
    CHECK(ctx.radio == RADIO_OFFLINE);
    CHECK(hs_handle(&ctx, HS_EV_DOWN_RELEASE) == HS_ACT_NONE);

    hs_ctx_init(&ctx, RADIO_READY);
    ctx.edit_enabled = true;
    CHECK(hs_handle(&ctx, HS_EV_DOWN_PRESS) == HS_ACT_START_EDIT);
    CHECK(hs_handle(&ctx, HS_EV_RADIO_FAULT) == HS_ACT_CANCEL);
    CHECK(!ctx.edit_enabled);
    CHECK(!ctx.editing);
    CHECK(ctx.radio == RADIO_ERROR);

    hs_ctx_init(&ctx, RADIO_READY);
    ctx.edit_enabled = true;
    CHECK(hs_handle(&ctx, HS_EV_DOWN_PRESS) == HS_ACT_START_EDIT);
    CHECK(hs_handle(&ctx, HS_EV_RECORD_LIMIT) == HS_ACT_END);
    CHECK(ctx.capture == HS_CAP_FINISHING);
    CHECK(ctx.editing);
    CHECK(hs_handle(&ctx, HS_EV_DONE) == HS_ACT_NONE);
    CHECK(!ctx.editing && ctx.last_edit);
}

static void test_edit_status_screens(void)
{
    hs_view_t v = make_view(RADIO_READY, 1);
    v.done_valid = true;
    v.last_done_ms = 1000u;
    v.now_ms = 2000u;
    v.last_edit = true;
    CHECK(hs_screen(&v) == HS_SCREEN_EDITING);

    v.result.kind = RADIO_RESULT_EDITING;
    v.result_changed_ms = 3000u;
    v.now_ms = 3000u;
    CHECK(hs_screen(&v) == HS_SCREEN_EDITING);
    v.now_ms = 3000u + HS_RESULT_TRANSCRIBING_MS;
    CHECK(hs_screen(&v) == HS_SCREEN_READY);

    v.result.kind = RADIO_RESULT_UPDATED;
    v.result.value = 12u;
    v.result_changed_ms = 20000u;
    v.now_ms = 20000u;
    CHECK(hs_screen(&v) == HS_SCREEN_UPDATED);
    v.now_ms = 20000u + HS_RESULT_TYPED_MS - 1u;
    CHECK(hs_screen(&v) == HS_SCREEN_UPDATED);
    v.now_ms = 20000u + HS_RESULT_TYPED_MS;
    CHECK(hs_screen(&v) == HS_SCREEN_READY);

    v.result.kind = RADIO_RESULT_SELECT_TEXT;
    v.result_changed_ms = 30000u;
    v.now_ms = 30000u;
    CHECK(hs_screen(&v) == HS_SCREEN_SELECT_TEXT);
    v.now_ms = 30000u + HS_RESULT_FAILED_MS;
    CHECK(hs_screen(&v) == HS_SCREEN_READY);

    v.result.kind = RADIO_RESULT_EDIT_FAILED;
    v.result.value = 7u;
    v.result_changed_ms = 40000u;
    v.now_ms = 40000u;
    CHECK(hs_screen(&v) == HS_SCREEN_EDIT_FAILED);
    v.now_ms = 40000u + HS_RESULT_FAILED_MS;
    CHECK(hs_screen(&v) == HS_SCREEN_READY);

    v.result.kind = RADIO_RESULT_READY_TO_COPY;
    v.result.value = 0u;
    v.result_changed_ms = 50000u;
    v.now_ms = 50000u;
    CHECK(hs_screen(&v) == HS_SCREEN_EDIT_READY_COPY);
    v.now_ms = 50000u + HS_RESULT_SENT_MS;
    CHECK(hs_screen(&v) == HS_SCREEN_READY);

    v.last_edit = false;
    v.result.kind = RADIO_RESULT_NONE;
    v.now_ms = 1000u;
    CHECK(hs_screen(&v) == HS_SCREEN_TRANSCRIBING);

    CHECK(hs_press_intent(HS_SCREEN_EDITING, HS_BTN_UP) == HS_INTENT_TALK);
    CHECK(hs_press_intent(HS_SCREEN_EDITING, HS_BTN_OK) == HS_INTENT_MENU_OPEN);
    CHECK(hs_press_intent(HS_SCREEN_EDITING, HS_BTN_DOWN) == HS_INTENT_NONE);
    CHECK(hs_press_intent(HS_SCREEN_UPDATED, HS_BTN_OK) == HS_INTENT_MENU_OPEN);
    CHECK(hs_press_intent(HS_SCREEN_SELECT_TEXT, HS_BTN_DOWN) == HS_INTENT_NONE);
    CHECK(hs_press_intent(HS_SCREEN_EDIT_FAILED, HS_BTN_UP) == HS_INTENT_TALK);
    CHECK(hs_press_intent(HS_SCREEN_EDIT_READY_COPY, HS_BTN_OK) == HS_INTENT_MENU_OPEN);

    hs_view_t awake = make_view(RADIO_READY, 1);
    awake.done_valid = true;
    awake.last_done_ms = 1000u;
    awake.result.kind = RADIO_RESULT_EDITING;
    awake.result_changed_ms = 2000u;
    awake.now_ms = 3000u;
    CHECK(hs_screen(&awake) == HS_SCREEN_EDITING);
    CHECK(!hs_view_can_deep_sleep(&awake, false));
}

static void test_answered_screen(void)
{
    hs_view_t v = make_view(RADIO_READY, 1);
    v.done_valid = true;
    v.last_done_ms = 1000u;
    v.result.kind = RADIO_RESULT_ANSWERED;
    v.result.value = 42u;
    v.result_changed_ms = 2000u;
    v.now_ms = 2000u;
    CHECK(hs_screen(&v) == HS_SCREEN_ANSWERED);
    v.now_ms = 2000u + HS_RESULT_SENT_MS - 1u;
    CHECK(hs_screen(&v) == HS_SCREEN_ANSWERED);
    v.now_ms = 2000u + HS_RESULT_SENT_MS;
    CHECK(hs_screen(&v) == HS_SCREEN_READY);

    v.now_ms = 2000u;
    v.done_valid = true;
    v.last_done_ms = 5000u;
    v.result_changed_ms = 2000u;
    v.now_ms = 5000u;
    CHECK(hs_screen(&v) == HS_SCREEN_TRANSCRIBING);
    v.now_ms = 5000u + HS_RESULT_TRANSCRIBING_MS;
    CHECK(hs_screen(&v) == HS_SCREEN_READY);

    CHECK(hs_press_intent(HS_SCREEN_ANSWERED, HS_BTN_OK) == HS_INTENT_MENU_OPEN);
    CHECK(hs_press_intent(HS_SCREEN_ANSWERED, HS_BTN_UP) == HS_INTENT_TALK);
    CHECK(hs_press_intent(HS_SCREEN_ANSWERED, HS_BTN_DOWN) == HS_INTENT_NONE);
}

static void test_task_screens(void)
{
    hs_view_t v = make_view(RADIO_READY, 1);
    v.done_valid = true;
    v.last_done_ms = 1000u;
    v.result.kind = RADIO_RESULT_TASK_WORKING;
    v.result_changed_ms = 2000u;
    v.now_ms = 2000u + HS_RESULT_TASK_MS - 1u;
    CHECK(hs_screen(&v) == HS_SCREEN_TASK_WORKING);
    CHECK(!hs_view_can_deep_sleep(&v, false));
    v.now_ms = 2000u + HS_RESULT_TASK_MS;
    CHECK(hs_screen(&v) == HS_SCREEN_READY);

    v.result.kind = RADIO_RESULT_TASK_WAITING;
    v.now_ms = 3000u;
    CHECK(hs_screen(&v) == HS_SCREEN_TASK_WAITING);
    CHECK(!hs_view_can_deep_sleep(&v, false));
    // A press leaves the task screen for the press's own screens.
    v.press_valid = true;
    v.last_press_ms = 2500u;
    CHECK(hs_screen(&v) == HS_SCREEN_READY);
    v.press_valid = false;

    v.result.kind = RADIO_RESULT_TASK_ENDED;
    v.result.value = RADIO_TASK_DONE;
    CHECK(hs_screen(&v) == HS_SCREEN_TASK_DONE);
    v.result.value = RADIO_TASK_PARTIAL;
    CHECK(hs_screen(&v) == HS_SCREEN_TASK_DONE);
    v.result.value = RADIO_TASK_STOPPED;
    CHECK(hs_screen(&v) == HS_SCREEN_TASK_STOPPED);
    v.result.value = RADIO_TASK_FAILED;
    CHECK(hs_screen(&v) == HS_SCREEN_TASK_FAILED);
    CHECK(hs_view_can_deep_sleep(&v, false));
    v.now_ms = 2000u + HS_RESULT_TASK_ENDED_MS;
    CHECK(hs_screen(&v) == HS_SCREEN_READY);

    // A stop answers a press whose recording the computer cancelled.
    v.capture = HS_CAP_IDLE;
    v.press_valid = true;
    v.last_press_ms = 1900u;
    v.result.value = RADIO_TASK_STOPPED;
    v.now_ms = 2100u;
    CHECK(hs_screen(&v) == HS_SCREEN_TASK_STOPPED);

    static const hs_screen_t task_screens[] = {
        HS_SCREEN_TASK_WORKING, HS_SCREEN_TASK_WAITING, HS_SCREEN_TASK_DONE,
        HS_SCREEN_TASK_STOPPED, HS_SCREEN_TASK_FAILED,
    };
    for (size_t i = 0; i < sizeof(task_screens) / sizeof(task_screens[0]); ++i) {
        CHECK(hs_press_intent(task_screens[i], HS_BTN_UP) == HS_INTENT_TALK);
        CHECK(hs_press_intent(task_screens[i], HS_BTN_OK) == HS_INTENT_MENU_OPEN);
        CHECK(hs_press_intent(task_screens[i], HS_BTN_DOWN) == HS_INTENT_NONE);
    }
}

static void test_normal_edit_failure_result(void)
{
    hs_ctx_t ctx;
    hs_ctx_init(&ctx, RADIO_READY);
    hs_note_edit_enabled(&ctx, true);
    CHECK(hs_handle(&ctx, HS_EV_DOWN_PRESS) == HS_ACT_START_EDIT);
    CHECK(hs_handle(&ctx, HS_EV_DOWN_RELEASE) == HS_ACT_END);
    CHECK(hs_handle(&ctx, HS_EV_DONE) == HS_ACT_NONE);
    CHECK(ctx.capture == HS_CAP_IDLE);
    CHECK(!ctx.editing);
    CHECK(ctx.last_edit);
    CHECK(ctx.edit_enabled);
    CHECK(ctx.radio == RADIO_READY);

    hs_view_t v = make_view(RADIO_READY, 1);
    v.done_valid = true;
    v.last_done_ms = 1000u;
    v.last_edit = true;
    v.result.kind = RADIO_RESULT_EDIT_FAILED;
    v.result.value = 7u;
    v.result_changed_ms = 2000u;
    v.now_ms = 2000u;
    CHECK(hs_screen(&v) == HS_SCREEN_EDIT_FAILED);
    CHECK(hs_handle(&ctx, HS_EV_DOWN_PRESS) == HS_ACT_START_EDIT);
    CHECK(ctx.capture == HS_CAP_RECORDING);
    CHECK(ctx.editing);
}

static void test_device_c_string_literals_ascii(void)
{
    FILE *f = fopen("firmware/main/device.c", "rb");
    CHECK(f != NULL);
    if (f == NULL) {
        return;
    }
    int in_string = 0;
    int in_char = 0;
    int line_comment = 0;
    int block_comment = 0;
    int escaped = 0;
    int bad = 0;
    int c;
    while ((c = fgetc(f)) != EOF) {
        if (line_comment) {
            if (c == '\n') {
                line_comment = 0;
            }
            continue;
        }
        if (block_comment) {
            if (c == '*') {
                int next = fgetc(f);
                if (next == '/') {
                    block_comment = 0;
                } else if (next != EOF) {
                    ungetc(next, f);
                }
            }
            continue;
        }
        if (in_string) {
            if (c >= 0x80) {
                ++bad;
            }
            if (escaped) {
                escaped = 0;
            } else if (c == '\\') {
                escaped = 1;
            } else if (c == '"') {
                in_string = 0;
            }
            continue;
        }
        if (in_char) {
            if (escaped) {
                escaped = 0;
            } else if (c == '\\') {
                escaped = 1;
            } else if (c == '\'') {
                in_char = 0;
            }
            continue;
        }
        if (c == '/') {
            int next = fgetc(f);
            if (next == '/') {
                line_comment = 1;
            } else if (next == '*') {
                block_comment = 1;
            } else if (next != EOF) {
                ungetc(next, f);
            }
        } else if (c == '"') {
            in_string = 1;
            escaped = 0;
        } else if (c == '\'') {
            in_char = 1;
            escaped = 0;
        }
    }
    fclose(f);
    CHECK(bad == 0);
}

int main(void)
{
    test_up_press_starts_once_when_ready();
    test_up_press_requires_ready();
    test_holds_through_silence();
    test_release_finishes_once();
    test_disconnect_aborts();
    test_fault_aborts_recording_and_finishing();
    test_down_cancels_pending();
    test_tap_mode_starts_and_sends_on_press();
    test_record_limit_sends_in_both_modes();
    test_done_returns_to_ready();
    test_no_stuck_recording();
    test_ui_states();
    test_audio_level();
    test_idle_phases_and_backlight();
    test_idle_timer_advance();
    test_deep_sleep_eligibility();
    test_wake_guard();
    test_capture_fault();
    test_edit_retry_after_capture_fault();
    test_normal_edit_failure_result();
    test_passkey_format();
    test_screen_setup_and_pairing();
    test_screen_connection_and_capture();
    test_screen_transcribing_timer();
    test_stale_result_after_done_keeps_transcribing();
    test_screen_typed_and_sent_timers();
    test_screen_failed_timer_and_press();
    test_screen_refused_timer();
    test_screen_menu();
    test_pairing_screen_stays_until_new_computer();
    test_menu_moves_both_ways_and_wraps();
    test_menu_ok_chooses_each_row();
    test_menu_never_chooses_by_waiting();
    test_press_intent_follows_the_screen();
    test_sleep_blocked_while_transcribing();
    test_edit_hold_down_starts_and_sends();
    test_edit_follows_talk_mode_and_cancels();
    test_edit_preserves_other_modes_and_resets_on_loss();
    test_edit_status_screens();
    test_answered_screen();
    test_task_screens();
    test_device_c_string_literals_ascii();

    if (g_failures != 0) {
        printf("handset_test: %d/%d checks FAILED\n", g_failures, g_checks);
        return 1;
    }
    printf("handset_test: %d checks passed\n", g_checks);
    return 0;
}
