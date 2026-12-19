// Drives the real device.c with button presses and a fake radio, and saves what the screen shows.
#include "stubs.h"
#include "../../firmware/main/device.c"

#define EXPECT(cond) do { if (!(cond)) { printf("FAIL render.c:%d: %s\n", __LINE__, #cond); exit(1); } } while (0)

static radio_state_t g_state = RADIO_READY;
static uint32_t g_passkey, g_window_ms;
static size_t g_hosts = 2, g_active;
static bool g_refused;
static radio_result_t g_result;
static bool g_edit_enabled;
static const char *g_names[RADIO_MAX_HOSTS] = {"Office laptop", "Home PC", "Living room mini-PC!"};

void radio_init(void) {}
void radio_shutdown(void) {}
radio_state_t radio_state(void) { return g_state; }
uint32_t radio_passkey(void) { return g_passkey; }
size_t radio_hosts(radio_host_t *out, size_t max)
{
    size_t n = g_hosts < max ? g_hosts : max;
    for (size_t i = 0; i < n; ++i) {
        snprintf(out[i].name, sizeof(out[i].name), "%s", g_names[i]);
        out[i].active = i == g_active;
    }
    return n;
}
bool radio_select_host(size_t i) { g_active = i; g_state = RADIO_OFFLINE; return true; }
void radio_pair_open(void) { g_window_ms = RADIO_PAIR_WINDOW_MS; g_state = RADIO_PAIR_WAIT; }
void radio_pair_close(void) { g_window_ms = 0; g_passkey = 0; g_state = RADIO_OFFLINE; }
uint32_t radio_pair_remaining_ms(void) { return g_window_ms; }
bool radio_take_pairing_refused(void) { bool r = g_refused; g_refused = false; return r; }
radio_result_t radio_result(void) { return g_result; }
bool radio_edit_enabled(void) { return g_edit_enabled; }
bool radio_start(void) { g_state = RADIO_RECORDING; return true; }
bool radio_start_edit(void)
{
    if (!g_edit_enabled || g_state != RADIO_READY) {
        return false;
    }
    g_state = RADIO_RECORDING;
    return true;
}
bool radio_audio(const uint8_t *o, size_t n) { (void)o; (void)n; return true; }
void radio_end(void) { g_state = RADIO_FINISHING; }
void radio_cancel(void) { g_state = RADIO_READY; }

static uint16_t g_frame[320][240];
static int64_t g_now = 1000;
static const char *g_out;

static uint32_t tick_cb(void) { return (uint32_t)g_now; }
static void flush_cb(lv_display_t *d, const lv_area_t *a, uint8_t *px) { (void)a; (void)px; lv_display_flush_ready(d); }

static void step(int64_t ms)
{
    g_now += ms;
    observe_radio(g_now);
    hs_menu_tick(&s_menu, (uint32_t)g_now);
    update_ui(g_now);
}

static hs_screen_t shown(void) { return (hs_screen_t)s_ui_screen_prev; }

static void press(uint8_t down, uint8_t up)
{
    step(200);
    handle_button_event(down, g_now);
    step(100);
    if (up != APP_EV_NONE) {
        handle_button_event(up, g_now);
        step(20);
    }
}
#define UP() press(APP_EV_UP_PRESS, APP_EV_UP_RELEASE)
#define DOWN() press(APP_EV_DOWN_PRESS, APP_EV_DOWN_RELEASE)
#define OK() press(APP_EV_OK_PRESS, APP_EV_OK_RELEASE)

static bool battery_shows(const char *text, lv_color_t color)
{
    return strcmp(lv_label_get_text(s_battery_text.label), text) == 0 &&
           lv_color_eq(lv_obj_get_style_text_color(s_battery_text.label, 0), color) &&
           lv_color_eq(lv_obj_get_style_border_color(s_battery_outline, 0), color) &&
           lv_color_eq(lv_obj_get_style_bg_color(s_battery_fill, 0), color) &&
           lv_color_eq(lv_obj_get_style_bg_color(s_battery_nub, 0), color);
}

static void shot(const char *name)
{
    step(20);
    lv_obj_invalidate(lv_screen_active());
    lv_refr_now(NULL);
    char path[512];
    snprintf(path, sizeof(path), "%s/%s.ppm", g_out, name);
    FILE *f = fopen(path, "wb");
    EXPECT(f != NULL);
    fprintf(f, "P6\n240 320\n255\n");
    for (int y = 0; y < 320; ++y) {
        for (int x = 0; x < 240; ++x) {
            uint16_t p = g_frame[y][x];
            uint8_t rgb[3] = {(uint8_t)((p >> 11) * 255 / 31), (uint8_t)(((p >> 5) & 63) * 255 / 63),
                              (uint8_t)((p & 31) * 255 / 31)};
            fwrite(rgb, 1, 3, f);
        }
    }
    fclose(f);
}

int main(int argc, char **argv)
{
    EXPECT(argc == 2);
    g_out = argv[1];
    lv_init();
    lv_tick_set_cb(tick_cb);
    lv_display_t *disp = lv_display_create(240, 320);
    lv_display_set_color_format(disp, LV_COLOR_FORMAT_RGB565);
    lv_display_set_flush_cb(disp, flush_cb);
    lv_display_set_buffers(disp, g_frame, NULL, sizeof(g_frame), LV_DISPLAY_RENDER_MODE_DIRECT);
    hs_ctx_init(&s_ctx, RADIO_OFFLINE);
    s_radio_ok = s_lvgl_ok = true;
    build_ui();
    init_capture();

    step(20);
    EXPECT(shown() == HS_SCREEN_READY);
    shot("01-ready-hold");

    // Hold to talk: press records, release sends.
    press(APP_EV_UP_PRESS, APP_EV_NONE);
    EXPECT(shown() == HS_SCREEN_RECORDING);
    s_live_level = 60;
    step(65000);
    shot("02-recording-hold");
    press(APP_EV_UP_RELEASE, APP_EV_NONE);
    EXPECT(g_state == RADIO_FINISHING);
    g_state = RADIO_READY;
    step(20);
    EXPECT(shown() == HS_SCREEN_TRANSCRIBING);
    g_result = (radio_result_t){RADIO_RESULT_TYPED, 1196, 1};
    step(1000);
    shot("03-typed");
    step(5000);

    // OK opens the menu on the current computer, and waiting never chooses anything.
    OK();
    EXPECT(shown() == HS_SCREEN_MENU);
    shot("04-menu");
    step(HS_MENU_IDLE_MS);
    step(20);
    EXPECT(shown() == HS_SCREEN_READY && g_active == 0);

    // Switch to tap to talk: the row changes in place and survives in NVS.
    OK(); DOWN(); DOWN(); DOWN(); OK();
    EXPECT(shown() == HS_SCREEN_MENU);
    EXPECT(s_ctx.talk == HS_TALK_TAP && load_talk_mode() == HS_TALK_TAP);
    shot("05-menu-tap");
    DOWN(); OK();
    EXPECT(shown() == HS_SCREEN_READY);
    shot("06-ready-tap");
    UP();
    EXPECT(shown() == HS_SCREEN_RECORDING);
    step(8000);
    shot("07-recording-tap");
    UP();
    EXPECT(g_state == RADIO_FINISHING);
    g_state = RADIO_READY;
    step(20);
    g_result = (radio_result_t){RADIO_RESULT_FAILED, 4, 2};
    step(1000);
    shot("08-failed");

    // Pair a computer while connected. The old one knocking does not change the screen.
    OK(); DOWN(); DOWN();
    shot("09-menu-pair");
    OK();
    EXPECT(shown() == HS_SCREEN_PAIR_WAIT);
    g_window_ms = 52000;
    shot("10-pair-wait");
    g_state = RADIO_PAIRING;
    step(500);
    EXPECT(shown() == HS_SCREEN_PAIR_WAIT);
    g_passkey = 482915;
    step(20);
    EXPECT(shown() == HS_SCREEN_PAIR_CODE);
    shot("11-pair-code");
    DOWN();
    EXPECT(shown() == HS_SCREEN_CONNECTING);
    shot("12-connecting");

    // Switch computers, then a full list.
    g_state = RADIO_READY;
    g_hosts = 3;
    OK(); DOWN(); OK();
    EXPECT(g_active == 1 && shown() == HS_SCREEN_CONNECTING);
    g_state = RADIO_READY;
    OK(); DOWN();
    shot("13-menu-full");
    UP(); OK();

    g_refused = true;
    step(20);
    EXPECT(shown() == HS_SCREEN_REFUSED);
    shot("14-refused");
    OK();
    EXPECT(shown() == HS_SCREEN_MENU);
    OK();

    g_hosts = 0;
    g_state = RADIO_PAIR_WAIT;
    step(10000);
    EXPECT(shown() == HS_SCREEN_SETUP);
    shot("15-setup");

    // The battery turns green with a bolt on USB power, and goes back when unplugged.
    g_hosts = 2;
    g_active = 0;
    g_state = RADIO_READY;
    step(1000);
    EXPECT(shown() == HS_SCREEN_READY);
    EXPECT(battery_shows("82%", UI_GREY));
    g_usb_host = true;
    step(1000);
    EXPECT(battery_shows(LV_SYMBOL_CHARGE " 82%", UI_GREEN));
    shot("16-usb-power");
    g_soc = 9;
    step(1000);
    EXPECT(battery_shows(LV_SYMBOL_CHARGE " 9%", UI_GREEN));
    g_usb_host = false;
    step(1000);
    EXPECT(battery_shows(LV_SYMBOL_CHARGE " 9%", UI_GREEN));
    step(1000);
    EXPECT(battery_shows("9%", UI_RED));
    shot("17-battery-low");
    g_usb_host = true;
    g_soc = 100;
    g_names[0] = "Living room mini-PC!";
    step(1000);
    EXPECT(battery_shows(LV_SYMBOL_CHARGE " 100%", UI_GREEN));
    shot("18-usb-power-full");
    g_soc = -1;
    step(1000);
    EXPECT(lv_label_get_text(s_battery_text.label)[0] == '\0');
    EXPECT(lv_obj_is_hidden(s_battery_outline));

    // Voice edit: only when enabled, hold DOWN records edit, release sends, UP/OK cancels.
    g_hosts = 2;
    g_active = 0;
    g_state = RADIO_READY;
    g_edit_enabled = false;
    step(1000);
    EXPECT(shown() == HS_SCREEN_READY);
    EXPECT(strstr(lv_label_get_text(s_hint.label), "ask") == NULL);
    press(APP_EV_DOWN_PRESS, APP_EV_DOWN_RELEASE);
    EXPECT(g_state == RADIO_READY && shown() == HS_SCREEN_READY);
    g_edit_enabled = true;
    step(1000);
    EXPECT(strstr(lv_label_get_text(s_hint.label), "ask") != NULL);
    shot("19-ready-edit");
    EXPECT(s_ctx.talk == HS_TALK_TAP);
    press(APP_EV_DOWN_PRESS, APP_EV_NONE);
    EXPECT(shown() == HS_SCREEN_RECORDING);
    EXPECT(s_ctx.editing);
    EXPECT(strstr(lv_label_get_text(s_word[HS_SCREEN_RECORDING].label), "Listening") != NULL);
    EXPECT(strstr(lv_label_get_text(s_hint.label), "cancel") != NULL);
    shot("20-edit-recording");
    press(APP_EV_DOWN_RELEASE, APP_EV_NONE);
    EXPECT(shown() == HS_SCREEN_RECORDING);
    press(APP_EV_DOWN_PRESS, APP_EV_DOWN_RELEASE);
    EXPECT(g_state == RADIO_FINISHING);
    EXPECT(shown() == HS_SCREEN_SENDING);
    EXPECT(strstr(lv_label_get_text(s_hint.label), "cancel") != NULL);
    g_state = RADIO_READY;
    step(20);
    EXPECT(shown() == HS_SCREEN_EDITING);
    shot("21-edit-pending");
    g_result = (radio_result_t){RADIO_RESULT_EDITING, 0, 10};
    step(1000);
    EXPECT(shown() == HS_SCREEN_EDITING);
    shot("22-edit-editing");
    g_result = (radio_result_t){RADIO_RESULT_UPDATED, 12, 11};
    step(1000);
    EXPECT(shown() == HS_SCREEN_UPDATED);
    EXPECT(strstr(lv_label_get_text(s_main[HS_SCREEN_UPDATED].label), "Updated") != NULL);
    shot("23-edit-updated");
    g_result = (radio_result_t){RADIO_RESULT_SELECT_TEXT, 0, 12};
    step(1000);
    EXPECT(shown() == HS_SCREEN_SELECT_TEXT);
    EXPECT(strstr(lv_label_get_text(s_main[HS_SCREEN_SELECT_TEXT].label), "Select text first") != NULL);
    shot("24-edit-select");
    g_result = (radio_result_t){RADIO_RESULT_EDIT_FAILED, 7, 13};
    step(1000);
    EXPECT(shown() == HS_SCREEN_EDIT_FAILED);
    EXPECT(strstr(lv_label_get_text(s_main[HS_SCREEN_EDIT_FAILED].label), "Edit failed") != NULL);
    EXPECT(strstr(lv_label_get_text(s_sub[HS_SCREEN_EDIT_FAILED].label), "Original kept") != NULL);
    shot("25-edit-failed");
    g_result = (radio_result_t){RADIO_RESULT_READY_TO_COPY, 0, 14};
    step(1000);
    EXPECT(shown() == HS_SCREEN_EDIT_READY_COPY);
    EXPECT(strstr(lv_label_get_text(s_main[HS_SCREEN_EDIT_READY_COPY].label), "Ready to copy") != NULL);
    EXPECT(strstr(lv_label_get_text(s_hint.label), "Copy last edit in tray") != NULL);
    shot("26-edit-copy");
    step(HS_RESULT_SENT_MS + 20);
    EXPECT(shown() == HS_SCREEN_READY);
    press(APP_EV_DOWN_PRESS, APP_EV_NONE);
    EXPECT(shown() == HS_SCREEN_RECORDING && s_ctx.editing);
    press(APP_EV_OK_PRESS, APP_EV_OK_RELEASE);
    EXPECT(shown() == HS_SCREEN_READY && !s_ctx.editing && g_state == RADIO_READY);
    press(APP_EV_DOWN_PRESS, APP_EV_NONE);
    press(APP_EV_UP_PRESS, APP_EV_UP_RELEASE);
    EXPECT(shown() == HS_SCREEN_READY && !s_ctx.editing && g_state == RADIO_READY);
    printf("render: every step reached the expected screen\n");
    return 0;
}
