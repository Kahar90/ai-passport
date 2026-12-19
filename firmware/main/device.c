#include "device.h"

#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "driver/gpio.h"
#include "driver/usb_serial_jtag.h"
#include "driver/usb_serial_jtag_vfs.h"
#include "esp_err.h"
#include "esp_log.h"
#include "esp_sleep.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "lvgl.h"
#include "nvs.h"
#include "nvs_flash.h"
#include "opus.h"

#include "bsp_audio.h"
#include "bsp_battery.h"
#include "bsp_button.h"
#include "bsp_display.h"
#include "bsp_i2c.h"
#include "bsp_pins.h"

extern void radio_shutdown(void);

static const char *TAG = "handset";

enum {
    HS_FRAME_SAMPLES = 960,
    HS_OPUS_MAX_BYTES = 120,
    HS_CAP_STACK_BYTES = 24576,
    HS_BTN_QUEUE_LEN = 16,
};

typedef enum {
    APP_EV_NONE = 0,
    APP_EV_UP_PRESS,
    APP_EV_UP_RELEASE,
    APP_EV_DOWN_PRESS,
    APP_EV_DOWN_RELEASE,
    APP_EV_OK_PRESS,
    APP_EV_OK_RELEASE,
} app_event_t;

static hs_ctx_t s_ctx;
static hs_wake_guard_t s_wake_guard;
static bool s_key_down;
static uint32_t s_idle_ms;
static hs_idle_phase_t s_backlight_phase = HS_IDLE_ACTIVE;

static bool s_radio_ok;
static bool s_storage_error;
static bool s_display_ok;
static bool s_lvgl_ok;
static bool s_audio_inited;
static bool s_audio_suspended;
#define AUDIO_SUSPEND_RETRY_MS 1000
static int64_t s_audio_suspend_retry_ms;

static OpusEncoder *s_encoder;
static TaskHandle_t s_cap_task;
static SemaphoreHandle_t s_cap_done;
static StaticSemaphore_t s_cap_done_buf;
static StaticTask_t s_cap_task_buf;
static StackType_t s_cap_stack[HS_CAP_STACK_BYTES];
static volatile bool s_cap_stop;
static volatile bool s_cap_failed;
static volatile bool s_session_active;
static volatile bool s_cap_running;
static bool s_cap_orphan;
static volatile uint8_t s_live_level;
static int16_t s_pcm[HS_FRAME_SAMPLES];
static uint8_t s_opus[HS_OPUS_MAX_BYTES];
static int64_t s_record_start_ms;
static uint32_t s_record_elapsed_ms;

static QueueHandle_t s_btn_queue;
static StaticQueue_t s_btn_queue_buf;
static uint8_t s_btn_queue_storage[HS_BTN_QUEUE_LEN];

#define HS_SCREEN_UI_COUNT ((int)HS_SCREEN_COUNT)
#define HS_LEVEL_BARS 10
#define HS_LEVEL_TICK_MS 100
#define HS_LABEL_TEXT_MAX 96
#define HS_NVS_NAMESPACE "handset"
#define HS_NVS_KEY_TALK "talk"

typedef struct {
    lv_obj_t *label;
    char text[HS_LABEL_TEXT_MAX];
    bool valid;
} ui_label_t;

static lv_obj_t *s_screen_roots[HS_SCREEN_UI_COUNT];
static ui_label_t s_word[HS_SCREEN_UI_COUNT];
static ui_label_t s_main[HS_SCREEN_UI_COUNT];
static ui_label_t s_sub[HS_SCREEN_UI_COUNT];
static ui_label_t s_top_ctx;
static ui_label_t s_hint;
static ui_label_t s_battery_text;
static lv_obj_t *s_battery_outline;
static lv_obj_t *s_battery_fill;
static lv_obj_t *s_battery_nub;
static lv_obj_t *s_level_bars[HS_LEVEL_BARS];
static uint8_t s_level_heights[HS_LEVEL_BARS];
static uint8_t s_level_history[HS_LEVEL_BARS];
static uint8_t s_level_head;
static int64_t s_last_level_ms;
static bool s_recording_ui_active;
static lv_obj_t *s_menu_rows[HS_MENU_MAX_ROWS];
static ui_label_t s_menu_labels[HS_MENU_MAX_ROWS];
static bool s_menu_cache_valid;
static uint8_t s_menu_cached_rows;
static uint8_t s_menu_cached_hosts;
static uint8_t s_menu_cached_active;
static uint8_t s_menu_cached_highlight;
static hs_talk_mode_t s_menu_cached_talk;
static int8_t s_battery_soc = -1;
static int8_t s_battery_drawn_soc = -2;
static int64_t s_last_battery_ms;
// The board has no charge-status pin, so a computer on the USB port stands in for "charging".
// A charger without data lines is not seen. The driver's flag drops for about 1 ms when it
// misses USB frames, so the cable counts as out only after USB_GONE_MS.
#define USB_GONE_MS 1500
static int64_t s_usb_seen_ms = -USB_GONE_MS;
static bool s_usb_drawn;

static hs_menu_state_t s_menu;
static radio_host_t s_hosts[RADIO_MAX_HOSTS];
static uint8_t s_host_count;
static uint8_t s_active_index;
static radio_result_t s_result;
static uint32_t s_result_changed_ms;
static bool s_done_valid;
static uint32_t s_last_done_ms;
static bool s_refused_valid;
static uint32_t s_refused_ms;
static bool s_press_valid;
static uint32_t s_last_press_ms;
static uint32_t s_pair_remaining_ms;
static int s_ui_screen_prev = -1;

static lv_obj_t *ui_label_create(lv_obj_t *parent, const lv_font_t *font, lv_color_t color,
                                 int32_t x, int32_t y, int32_t width, bool wrap, bool center)
{
    lv_obj_t *label = lv_label_create(parent);
    if (label == NULL) {
        return NULL;
    }
    lv_obj_set_style_text_font(label, font, 0);
    lv_obj_set_style_text_color(label, color, 0);
    lv_obj_set_pos(label, x, y);
    if (width > 0) {
        lv_obj_set_width(label, width);
        lv_label_set_long_mode(label, wrap ? LV_LABEL_LONG_WRAP : LV_LABEL_LONG_DOT);
    }
    lv_obj_set_style_text_align(label, center ? LV_TEXT_ALIGN_CENTER : LV_TEXT_ALIGN_LEFT, 0);
    lv_label_set_text(label, "");
    return label;
}

static void ui_label_init(ui_label_t *u, lv_obj_t *parent, const lv_font_t *font,
                          lv_color_t color, int32_t x, int32_t y, int32_t width,
                          bool wrap, bool center)
{
    if (u == NULL) {
        return;
    }
    u->label = NULL;
    u->text[0] = '\0';
    u->valid = false;
    if (parent == NULL) {
        return;
    }
    u->label = ui_label_create(parent, font, color, x, y, width, wrap, center);
}

static void ui_label_set(ui_label_t *u, const char *text)
{
    if (u == NULL || u->label == NULL) {
        return;
    }
    if (text == NULL) {
        text = "";
    }
    if (u->valid && strcmp(u->text, text) == 0) {
        return;
    }
    lv_label_set_text(u->label, text);
    snprintf(u->text, sizeof(u->text), "%s", text);
    u->valid = true;
}

static lv_obj_t *ui_screen_root_create(lv_obj_t *parent)
{
    lv_obj_t *root = lv_obj_create(parent);
    if (root == NULL) {
        return NULL;
    }
    lv_obj_set_size(root, 240, 320);
    lv_obj_set_pos(root, 0, 0);
    lv_obj_set_style_bg_opa(root, LV_OPA_TRANSP, 0);
    lv_obj_set_style_border_width(root, 0, 0);
    lv_obj_set_style_pad_all(root, 0, 0);
    lv_obj_set_style_radius(root, 0, 0);
    lv_obj_set_scrollable(root, false);
    lv_obj_set_hidden(root, true);
    return root;
}

static void format_elapsed(uint32_t ms, char *out, size_t out_len)
{
    uint32_t total_s = ms / 1000u;
    uint32_t minutes = total_s / 60u;
    uint32_t seconds = total_s % 60u;
    snprintf(out, out_len, "%lu:%02lu", (unsigned long)minutes, (unsigned long)seconds);
}

#define UI_GREEN  lv_color_make(61, 220, 132)
#define UI_RED    lv_color_make(255, 77, 79)
#define UI_AMBER  lv_color_make(255, 176, 32)
#define UI_GREY   lv_color_make(154, 154, 154)
#define UI_ROW    lv_color_make(27, 27, 27)
#define UI_SELECT lv_color_make(19, 58, 36)

static lv_obj_t *ui_screen_begin(lv_obj_t *scr, hs_screen_t screen)
{
    lv_obj_t *root = ui_screen_root_create(scr);
    s_screen_roots[(int)screen] = root;
    return root;
}

static void build_screen_setup(lv_obj_t *scr)
{
    lv_obj_t *r = ui_screen_begin(scr, HS_SCREEN_SETUP);
    ui_label_init(&s_word[HS_SCREEN_SETUP], r, &lv_font_montserrat_16, UI_GREY,
                  26, 84, 188, false, true);
    ui_label_init(&s_main[HS_SCREEN_SETUP], r, &lv_font_montserrat_28, lv_color_white(),
                  26, 112, 188, true, true);
    ui_label_init(&s_sub[HS_SCREEN_SETUP], r, &lv_font_montserrat_14, UI_GREY,
                  26, 216, 188, true, true);
}

static void build_screen_pair_wait(lv_obj_t *scr)
{
    lv_obj_t *r = ui_screen_begin(scr, HS_SCREEN_PAIR_WAIT);
    ui_label_init(&s_word[HS_SCREEN_PAIR_WAIT], r, &lv_font_montserrat_16, UI_AMBER,
                  26, 66, 188, false, true);
    ui_label_init(&s_main[HS_SCREEN_PAIR_WAIT], r, &lv_font_montserrat_48, lv_color_white(),
                  26, 92, 188, false, true);
    ui_label_init(&s_sub[HS_SCREEN_PAIR_WAIT], r, &lv_font_montserrat_16, UI_GREY,
                  20, 164, 200, true, true);
}

static void build_screen_pair_code(lv_obj_t *scr)
{
    lv_obj_t *r = ui_screen_begin(scr, HS_SCREEN_PAIR_CODE);
    ui_label_init(&s_word[HS_SCREEN_PAIR_CODE], r, &lv_font_montserrat_16, lv_color_white(),
                  26, 84, 188, false, true);
    ui_label_init(&s_main[HS_SCREEN_PAIR_CODE], r, &lv_font_montserrat_40, UI_AMBER,
                  26, 118, 188, false, true);
    ui_label_init(&s_sub[HS_SCREEN_PAIR_CODE], r, &lv_font_montserrat_14, UI_GREY,
                  26, 190, 188, true, true);
}

static void build_screen_connecting(lv_obj_t *scr)
{
    lv_obj_t *r = ui_screen_begin(scr, HS_SCREEN_CONNECTING);
    ui_label_init(&s_main[HS_SCREEN_CONNECTING], r, &lv_font_montserrat_28, lv_color_white(),
                  26, 116, 188, true, true);
    ui_label_init(&s_sub[HS_SCREEN_CONNECTING], r, &lv_font_montserrat_14, UI_GREY,
                  26, 190, 188, true, true);
}

static void build_screen_ready(lv_obj_t *scr)
{
    lv_obj_t *r = ui_screen_begin(scr, HS_SCREEN_READY);
    ui_label_init(&s_word[HS_SCREEN_READY], r, &lv_font_montserrat_16, UI_GREEN,
                  26, 96, 188, false, true);
    ui_label_init(&s_main[HS_SCREEN_READY], r, &lv_font_montserrat_28, lv_color_white(),
                  26, 124, 188, true, true);
}

static void build_screen_recording(lv_obj_t *scr)
{
    lv_obj_t *r = ui_screen_begin(scr, HS_SCREEN_RECORDING);
    ui_label_init(&s_word[HS_SCREEN_RECORDING], r, &lv_font_montserrat_16, UI_RED,
                  26, 74, 188, false, true);
    ui_label_init(&s_main[HS_SCREEN_RECORDING], r, &lv_font_montserrat_48, lv_color_white(),
                  26, 96, 188, false, true);
}

static void build_screen_sending(lv_obj_t *scr)
{
    lv_obj_t *r = ui_screen_begin(scr, HS_SCREEN_SENDING);
    ui_label_init(&s_main[HS_SCREEN_SENDING], r, &lv_font_montserrat_28, lv_color_white(),
                  26, 130, 188, false, true);
}

static void build_screen_transcribing(lv_obj_t *scr)
{
    lv_obj_t *r = ui_screen_begin(scr, HS_SCREEN_TRANSCRIBING);
    ui_label_init(&s_word[HS_SCREEN_TRANSCRIBING], r, &lv_font_montserrat_16, UI_AMBER,
                  26, 84, 188, false, true);
    ui_label_init(&s_main[HS_SCREEN_TRANSCRIBING], r, &lv_font_montserrat_48, lv_color_white(),
                  26, 110, 188, false, true);
}

static void build_screen_typed(lv_obj_t *scr)
{
    lv_obj_t *r = ui_screen_begin(scr, HS_SCREEN_TYPED);
    ui_label_init(&s_main[HS_SCREEN_TYPED], r, &lv_font_montserrat_28, UI_GREEN,
                  26, 116, 188, false, true);
    ui_label_init(&s_sub[HS_SCREEN_TYPED], r, &lv_font_montserrat_16, UI_GREY,
                  26, 164, 188, false, true);
}

static void build_screen_sent(lv_obj_t *scr)
{
    lv_obj_t *r = ui_screen_begin(scr, HS_SCREEN_SENT);
    ui_label_init(&s_main[HS_SCREEN_SENT], r, &lv_font_montserrat_28, UI_GREEN,
                  26, 118, 188, true, true);
}

static void build_screen_failed(lv_obj_t *scr)
{
    lv_obj_t *r = ui_screen_begin(scr, HS_SCREEN_FAILED);
    ui_label_init(&s_main[HS_SCREEN_FAILED], r, &lv_font_montserrat_28, UI_RED,
                  26, 106, 188, true, true);
    ui_label_init(&s_sub[HS_SCREEN_FAILED], r, &lv_font_montserrat_16, UI_GREY,
                  26, 180, 188, true, true);
}

static void build_screen_refused(lv_obj_t *scr)
{
    lv_obj_t *r = ui_screen_begin(scr, HS_SCREEN_REFUSED);
    ui_label_init(&s_main[HS_SCREEN_REFUSED], r, &lv_font_montserrat_28, lv_color_white(),
                  26, 104, 188, true, true);
    ui_label_init(&s_sub[HS_SCREEN_REFUSED], r, &lv_font_montserrat_14, UI_GREY,
                  26, 210, 188, true, true);
}

static void build_screen_menu(lv_obj_t *scr)
{
    lv_obj_t *r = ui_screen_begin(scr, HS_SCREEN_MENU);
    for (int i = 0; i < HS_MENU_MAX_ROWS; ++i) {
        lv_obj_t *row = lv_obj_create(r);
        s_menu_rows[i] = row;
        s_menu_labels[i].label = NULL;
        s_menu_labels[i].text[0] = '\0';
        s_menu_labels[i].valid = false;
        if (row == NULL) {
            continue;
        }
        lv_obj_set_size(row, 208, 34);
        lv_obj_set_pos(row, 16, 46 + i * 38);
        lv_obj_set_style_bg_color(row, UI_ROW, 0);
        lv_obj_set_style_bg_opa(row, LV_OPA_COVER, 0);
        lv_obj_set_style_border_color(row, UI_GREEN, 0);
        lv_obj_set_style_border_width(row, 0, 0);
        lv_obj_set_style_radius(row, 8, 0);
        lv_obj_set_style_pad_all(row, 0, 0);
        lv_obj_set_scrollable(row, false);
        lv_obj_t *label = lv_label_create(row);
        if (label != NULL) {
            lv_obj_set_style_text_font(label, &lv_font_montserrat_16, 0);
            lv_obj_set_style_text_color(label, lv_color_white(), 0);
            lv_obj_set_width(label, 186);
            lv_label_set_long_mode(label, LV_LABEL_LONG_DOT);
            lv_obj_align(label, LV_ALIGN_LEFT_MID, 12, 0);
            lv_label_set_text(label, "");
        }
        s_menu_labels[i].label = label;
    }
}

static void build_screen_error(lv_obj_t *scr)
{
    lv_obj_t *r = ui_screen_begin(scr, HS_SCREEN_ERROR);
    ui_label_init(&s_word[HS_SCREEN_ERROR], r, &lv_font_montserrat_16, UI_GREY,
                  26, 96, 188, false, true);
    ui_label_init(&s_main[HS_SCREEN_ERROR], r, &lv_font_montserrat_28, lv_color_white(),
                  26, 124, 188, true, true);
}

static void build_screen_editing(lv_obj_t *scr)
{
    lv_obj_t *r = ui_screen_begin(scr, HS_SCREEN_EDITING);
    ui_label_init(&s_word[HS_SCREEN_EDITING], r, &lv_font_montserrat_16, UI_AMBER,
                  26, 84, 188, false, true);
    ui_label_init(&s_main[HS_SCREEN_EDITING], r, &lv_font_montserrat_48, lv_color_white(),
                  26, 110, 188, false, true);
}

static void build_screen_updated(lv_obj_t *scr)
{
    lv_obj_t *r = ui_screen_begin(scr, HS_SCREEN_UPDATED);
    ui_label_init(&s_main[HS_SCREEN_UPDATED], r, &lv_font_montserrat_28, UI_GREEN,
                  26, 116, 188, false, true);
    ui_label_init(&s_sub[HS_SCREEN_UPDATED], r, &lv_font_montserrat_16, UI_GREY,
                  26, 164, 188, false, true);
}

static void build_screen_select_text(lv_obj_t *scr)
{
    lv_obj_t *r = ui_screen_begin(scr, HS_SCREEN_SELECT_TEXT);
    ui_label_init(&s_main[HS_SCREEN_SELECT_TEXT], r, &lv_font_montserrat_28, UI_AMBER,
                  26, 106, 188, true, true);
    ui_label_init(&s_sub[HS_SCREEN_SELECT_TEXT], r, &lv_font_montserrat_14, UI_GREY,
                  26, 180, 188, true, true);
}

static void build_screen_edit_failed(lv_obj_t *scr)
{
    lv_obj_t *r = ui_screen_begin(scr, HS_SCREEN_EDIT_FAILED);
    ui_label_init(&s_main[HS_SCREEN_EDIT_FAILED], r, &lv_font_montserrat_28, UI_RED,
                  26, 106, 188, true, true);
    ui_label_init(&s_sub[HS_SCREEN_EDIT_FAILED], r, &lv_font_montserrat_16, UI_GREY,
                  26, 180, 188, true, true);
}

static void build_screen_edit_ready_copy(lv_obj_t *scr)
{
    lv_obj_t *r = ui_screen_begin(scr, HS_SCREEN_EDIT_READY_COPY);
    ui_label_init(&s_main[HS_SCREEN_EDIT_READY_COPY], r, &lv_font_montserrat_28, UI_GREEN,
                  26, 116, 188, true, true);
}

static void build_screen_answered(lv_obj_t *scr)
{
    lv_obj_t *r = ui_screen_begin(scr, HS_SCREEN_ANSWERED);
    ui_label_init(&s_main[HS_SCREEN_ANSWERED], r, &lv_font_montserrat_28, UI_GREEN,
                  26, 116, 188, true, true);
}

static void build_screen_task_working(lv_obj_t *scr)
{
    lv_obj_t *r = ui_screen_begin(scr, HS_SCREEN_TASK_WORKING);
    ui_label_init(&s_word[HS_SCREEN_TASK_WORKING], r, &lv_font_montserrat_16, UI_AMBER,
                  26, 84, 188, false, true);
    ui_label_init(&s_main[HS_SCREEN_TASK_WORKING], r, &lv_font_montserrat_48, lv_color_white(),
                  26, 110, 188, false, true);
}

static void build_screen_task_ended(lv_obj_t *scr, hs_screen_t screen, lv_color_t color)
{
    lv_obj_t *r = ui_screen_begin(scr, screen);
    ui_label_init(&s_main[screen], r, &lv_font_montserrat_28, color, 26, 106, 188, true, true);
    ui_label_init(&s_sub[screen], r, &lv_font_montserrat_16, UI_GREY, 26, 164, 188, true, true);
}

static void build_shared_ui(lv_obj_t *scr)
{
    ui_label_init(&s_top_ctx, scr, &lv_font_montserrat_14, UI_GREY, 26, 18, 112, false, false);
    ui_label_init(&s_battery_text, scr, &lv_font_montserrat_14, UI_GREY, 140, 18, 54, false, false);
    if (s_battery_text.label != NULL) {
        lv_obj_set_style_text_align(s_battery_text.label, LV_TEXT_ALIGN_RIGHT, 0);
    }
    s_battery_outline = lv_obj_create(scr);
    if (s_battery_outline != NULL) {
        lv_obj_set_size(s_battery_outline, 14, 8);
        lv_obj_set_pos(s_battery_outline, 198, 24);
        lv_obj_set_style_bg_opa(s_battery_outline, LV_OPA_TRANSP, 0);
        lv_obj_set_style_border_color(s_battery_outline, UI_GREY, 0);
        lv_obj_set_style_border_width(s_battery_outline, 1, 0);
        lv_obj_set_style_radius(s_battery_outline, 2, 0);
        lv_obj_set_style_pad_all(s_battery_outline, 0, 0);
        lv_obj_set_scrollable(s_battery_outline, false);
        lv_obj_set_hidden(s_battery_outline, true);
    }
    s_battery_fill = lv_obj_create(scr);
    if (s_battery_fill != NULL) {
        lv_obj_set_pos(s_battery_fill, 199, 25);
        lv_obj_set_size(s_battery_fill, 0, 6);
        lv_obj_set_style_bg_color(s_battery_fill, UI_GREY, 0);
        lv_obj_set_style_bg_opa(s_battery_fill, LV_OPA_COVER, 0);
        lv_obj_set_style_border_width(s_battery_fill, 0, 0);
        lv_obj_set_style_radius(s_battery_fill, 1, 0);
        lv_obj_set_style_pad_all(s_battery_fill, 0, 0);
        lv_obj_set_scrollable(s_battery_fill, false);
        lv_obj_set_hidden(s_battery_fill, true);
    }
    s_battery_nub = lv_obj_create(scr);
    if (s_battery_nub != NULL) {
        lv_obj_set_pos(s_battery_nub, 212, 26);
        lv_obj_set_size(s_battery_nub, 2, 4);
        lv_obj_set_style_bg_color(s_battery_nub, UI_GREY, 0);
        lv_obj_set_style_bg_opa(s_battery_nub, LV_OPA_COVER, 0);
        lv_obj_set_style_border_width(s_battery_nub, 0, 0);
        lv_obj_set_style_radius(s_battery_nub, 0, 0);
        lv_obj_set_style_pad_all(s_battery_nub, 0, 0);
        lv_obj_set_scrollable(s_battery_nub, false);
        lv_obj_set_hidden(s_battery_nub, true);
    }
    ui_label_init(&s_hint, scr, &lv_font_montserrat_14, UI_GREY, 10, 284, 220, false, true);
    for (int i = 0; i < HS_LEVEL_BARS; ++i) {
        lv_obj_t *bar = lv_obj_create(scr);
        s_level_bars[i] = bar;
        if (bar == NULL) {
            continue;
        }
        lv_obj_set_size(bar, 8, 4);
        lv_obj_set_pos(bar, 44 + i * 16, 240);
        lv_obj_set_style_bg_color(bar, lv_color_white(), 0);
        lv_obj_set_style_bg_opa(bar, LV_OPA_COVER, 0);
        lv_obj_set_style_border_width(bar, 0, 0);
        lv_obj_set_style_radius(bar, 2, 0);
        lv_obj_set_style_pad_all(bar, 0, 0);
        lv_obj_set_scrollable(bar, false);
        lv_obj_set_hidden(bar, true);
    }
}

static void build_ui(void)
{
    if (!s_lvgl_ok) {
        return;
    }
    if (!bsp_lvgl_lock(200)) {
        return;
    }
    lv_obj_t *scr = lv_obj_create(NULL);
    if (scr != NULL) {
        lv_obj_set_style_bg_color(scr, lv_color_black(), 0);
        lv_obj_set_style_bg_opa(scr, LV_OPA_COVER, 0);
        lv_obj_set_scrollable(scr, false);
        build_screen_setup(scr);
        build_screen_pair_wait(scr);
        build_screen_pair_code(scr);
        build_screen_connecting(scr);
        build_screen_ready(scr);
        build_screen_recording(scr);
        build_screen_sending(scr);
        build_screen_transcribing(scr);
        build_screen_typed(scr);
        build_screen_sent(scr);
        build_screen_failed(scr);
        build_screen_refused(scr);
        build_screen_menu(scr);
        build_screen_error(scr);
        build_screen_editing(scr);
        build_screen_updated(scr);
        build_screen_select_text(scr);
        build_screen_edit_failed(scr);
        build_screen_edit_ready_copy(scr);
        build_screen_answered(scr);
        build_screen_task_working(scr);
        build_screen_task_ended(scr, HS_SCREEN_TASK_WAITING, UI_AMBER);
        build_screen_task_ended(scr, HS_SCREEN_TASK_DONE, UI_GREEN);
        build_screen_task_ended(scr, HS_SCREEN_TASK_STOPPED, lv_color_white());
        build_screen_task_ended(scr, HS_SCREEN_TASK_FAILED, UI_RED);
        build_shared_ui(scr);
        lv_screen_load(scr);
    }
    bsp_lvgl_unlock();
    s_ui_screen_prev = -1;
    s_menu_cache_valid = false;
    s_recording_ui_active = false;
}

static const char *failed_reason_text(uint32_t reason)
{
    switch (reason) {
    case 1:
        return "Minutes took too long";
    case 2:
        return "Minutes isn't installed";
    case 3:
        return "You switched windows";
    case 4:
        return "No speech heard";
    case 5:
        return "Audio problem";
    case 6:
        return "Couldn't paste";
    default:
        return "Something went wrong";
    }
}

static void format_char_count(uint32_t count, char *out, size_t out_len)
{
    char digits[16];
    int n = snprintf(digits, sizeof(digits), "%lu", (unsigned long)count);
    if (n < 0) {
        n = 0;
    }
    char grouped[24];
    int pos = 0;
    for (int i = 0; i < n && pos < (int)sizeof(grouped) - 1; ++i) {
        if (i > 0 && ((n - i) % 3) == 0 && pos < (int)sizeof(grouped) - 2) {
            grouped[pos++] = ',';
        }
        grouped[pos++] = digits[i];
    }
    grouped[pos] = '\0';
    snprintf(out, out_len, "%s %s", grouped, count == 1u ? "character" : "characters");
}

static void format_passkey_spaced(uint32_t passkey, char *out, size_t out_len)
{
    char digits[8];
    if (!hs_format_passkey(passkey, digits, sizeof(digits))) {
        if (out_len > 0) {
            out[0] = '\0';
        }
        return;
    }
    snprintf(out, out_len, "%.3s %.3s", digits, digits + 3);
}

static void host_display_name(uint8_t idx, char *out, size_t out_len)
{
    if (out == NULL || out_len == 0) {
        return;
    }
    if (idx >= s_host_count) {
        out[0] = '\0';
        return;
    }
    if (s_hosts[idx].name[0] == '\0') {
        snprintf(out, out_len, "Computer %u", (unsigned)(idx + 1u));
        return;
    }
    size_t pos = 0;
    for (size_t i = 0; i < RADIO_HOST_NAME_MAX && s_hosts[idx].name[i] != '\0'; ++i) {
        if (pos + 1u >= out_len) {
            break;
        }
        unsigned char c = (unsigned char)s_hosts[idx].name[i];
        bool printable = c >= 0x20u && c <= 0x7eu;
        out[pos++] = printable ? (char)c : '?';
    }
    out[pos] = '\0';
}

static void menu_row_text(uint8_t index, char *out, size_t out_len)
{
    switch (hs_menu_row(index, s_host_count)) {
    case HS_ROW_HOST: {
        char name[RADIO_HOST_NAME_MAX + 1];
        host_display_name(index, name, sizeof(name));
        snprintf(out, out_len, "%s%s", index == s_active_index ? LV_SYMBOL_OK " " : "", name);
        break;
    }
    case HS_ROW_PAIR:
        snprintf(out, out_len, "%s", LV_SYMBOL_PLUS " Pair a computer");
        break;
    case HS_ROW_TALK:
        snprintf(out, out_len, "%s", s_ctx.talk == HS_TALK_TAP ? "Talk: press on / off"
                                                               : "Talk: hold button");
        break;
    case HS_ROW_CLOSE:
        snprintf(out, out_len, "%s", "Close");
        break;
    }
}

static void refresh_radio_inputs(uint32_t now_ms)
{
    if (!s_radio_ok) {
        s_host_count = 0;
        s_active_index = 0;
        return;
    }
    if (radio_take_pairing_refused()) {
        s_refused_valid = true;
        s_refused_ms = now_ms;
    }
    s_pair_remaining_ms = radio_pair_remaining_ms();
    size_t count = radio_hosts(s_hosts, RADIO_MAX_HOSTS);
    if (count > RADIO_MAX_HOSTS) {
        count = RADIO_MAX_HOSTS;
    }
    s_host_count = (uint8_t)count;
    uint8_t active = 0;
    for (size_t i = 0; i < count; ++i) {
        if (s_hosts[i].active) {
            active = (uint8_t)i;
            break;
        }
    }
    s_active_index = active;
    radio_result_t res = radio_result();
    if (res.serial != s_result.serial || res.kind != s_result.kind || res.value != s_result.value) {
        s_result = res;
        s_result_changed_ms = now_ms;
    }
}

static void build_view(uint32_t now_ms, hs_view_t *v)
{
    memset(v, 0, sizeof(*v));
    v->capture = s_ctx.capture;
    v->radio = s_ctx.radio;
    v->passkey = (s_radio_ok && s_ctx.radio == RADIO_PAIRING) ? radio_passkey() : 0u;
    v->host_count = s_host_count;
    v->active_index = s_active_index;
    v->pair_window = s_pair_remaining_ms > 0;
    v->menu = s_menu;
    v->result = s_result;
    v->result_changed_ms = s_result_changed_ms;
    v->done_valid = s_done_valid;
    v->last_done_ms = s_last_done_ms;
    v->refused_valid = s_refused_valid;
    v->refused_ms = s_refused_ms;
    v->press_valid = s_press_valid;
    v->last_press_ms = s_last_press_ms;
    v->now_ms = now_ms;
    v->edit_enabled = s_ctx.edit_enabled;
    v->editing = s_ctx.editing;
    v->last_edit = s_ctx.last_edit;
}

static void update_ui(int64_t now_ms)
{
    if (!s_lvgl_ok) {
        return;
    }
    uint32_t now32 = (uint32_t)now_ms;
    refresh_radio_inputs(now32);
    hs_view_t view;
    build_view(now32, &view);
    hs_screen_t screen = hs_screen(&view);

    if (s_battery_drawn_soc == -2 || now_ms - s_last_battery_ms >= 1000) {
        s_last_battery_ms = now_ms;
        int soc = bsp_battery_soc();
        if (soc < 0) {
            soc = -1;
        } else if (soc > 100) {
            soc = 100;
        }
        s_battery_soc = (int8_t)soc;
    }
    if (usb_serial_jtag_is_connected()) {
        s_usb_seen_ms = now_ms;
    }
    bool usb_power = now_ms - s_usb_seen_ms < USB_GONE_MS;

    char ctx[HS_LABEL_TEXT_MAX];
    char word[HS_LABEL_TEXT_MAX];
    char main_text[HS_LABEL_TEXT_MAX];
    char sub[HS_LABEL_TEXT_MAX];
    char hint[HS_LABEL_TEXT_MAX];
    ctx[0] = '\0';
    word[0] = '\0';
    main_text[0] = '\0';
    sub[0] = '\0';
    hint[0] = '\0';

    char active_name[RADIO_HOST_NAME_MAX + 1];
    host_display_name(s_active_index, active_name, sizeof(active_name));

    switch (screen) {
    case HS_SCREEN_SETUP:
        snprintf(word, sizeof(word), "%s", "Welcome");
        snprintf(main_text, sizeof(main_text), "%s", "Pair your first computer");
        snprintf(sub, sizeof(sub), "%s",
                 "Open the Passport app on your computer and follow the steps");
        break;
    case HS_SCREEN_PAIR_WAIT:
        snprintf(word, sizeof(word), "%s", "Ready to pair");
        format_elapsed(s_pair_remaining_ms, main_text, sizeof(main_text));
        snprintf(sub, sizeof(sub), "%s",
                 "On the new computer, open the Passport app and choose Set up Passport");
        snprintf(hint, sizeof(hint), "%s", LV_SYMBOL_DOWN " cancel");
        break;
    case HS_SCREEN_PAIR_CODE:
        snprintf(word, sizeof(word), "%s", "Enter this code");
        format_passkey_spaced(view.passkey, main_text, sizeof(main_text));
        snprintf(sub, sizeof(sub), "%s", "Type it on your computer");
        snprintf(hint, sizeof(hint), "%s", LV_SYMBOL_DOWN " cancel");
        break;
    case HS_SCREEN_CONNECTING:
        snprintf(main_text, sizeof(main_text), "%s", active_name);
        snprintf(sub, sizeof(sub), "%s",
                 "Connecting... Is the Passport app running there?");
        snprintf(hint, sizeof(hint), "%s", "OK  menu");
        break;
    case HS_SCREEN_READY: {
        unsigned cur = (s_active_index < s_host_count) ? (unsigned)s_active_index + 1u : 1u;
        snprintf(ctx, sizeof(ctx), "%u of %u", cur, (unsigned)s_host_count);
        snprintf(word, sizeof(word), "%s", LV_SYMBOL_BULLET " Ready");
        snprintf(main_text, sizeof(main_text), "%s", active_name);
        if (s_ctx.edit_enabled) {
            snprintf(hint, sizeof(hint), "%s",
                     s_ctx.talk == HS_TALK_TAP
                         ? "Press " LV_SYMBOL_UP " talk  " LV_SYMBOL_DOWN " ask  OK menu"
                         : "Hold " LV_SYMBOL_UP " talk  " LV_SYMBOL_DOWN " ask  OK menu");
        } else {
            snprintf(hint, sizeof(hint), "%s",
                     s_ctx.talk == HS_TALK_TAP ? "Press " LV_SYMBOL_UP " to talk     OK  menu"
                                               : "Hold " LV_SYMBOL_UP " to talk     OK  menu");
        }
        break;
    }
    case HS_SCREEN_RECORDING: {
        snprintf(ctx, sizeof(ctx), "%s", active_name);
        snprintf(word, sizeof(word), "%s",
                 s_ctx.editing ? LV_SYMBOL_BULLET " Listening" : LV_SYMBOL_BULLET " Recording");
        int64_t diff = now_ms - s_record_start_ms;
        uint32_t elapsed_ms = diff > 0 ? (uint32_t)diff : 0u;
        format_elapsed(elapsed_ms, main_text, sizeof(main_text));
        if (s_ctx.editing) {
            snprintf(hint, sizeof(hint), "%s",
                     s_ctx.talk == HS_TALK_TAP
                         ? LV_SYMBOL_DOWN " send  " LV_SYMBOL_UP "/OK cancel"
                         : "Release " LV_SYMBOL_DOWN " send  " LV_SYMBOL_UP "/OK cancel");
        } else {
            snprintf(hint, sizeof(hint), "%s",
                     s_ctx.talk == HS_TALK_TAP ? LV_SYMBOL_UP " send     " LV_SYMBOL_DOWN " cancel"
                                               : "Release to send     " LV_SYMBOL_DOWN " cancel");
        }
        break;
    }
    case HS_SCREEN_SENDING:
        snprintf(main_text, sizeof(main_text), "%s",
                 s_ctx.editing ? "Sending edit..." : "Sending...");
        if (s_ctx.editing) {
            snprintf(hint, sizeof(hint), "%s", LV_SYMBOL_UP "/OK cancel");
        }
        break;
    case HS_SCREEN_TRANSCRIBING: {
        snprintf(word, sizeof(word), "%s", LV_SYMBOL_BULLET " Transcribing");
        uint32_t elapsed_ms = (uint32_t)(now32 - s_last_done_ms);
        format_elapsed(elapsed_ms, main_text, sizeof(main_text));
        snprintf(hint, sizeof(hint), "%s", "Text appears at your cursor");
        break;
    }
    case HS_SCREEN_TYPED:
        snprintf(main_text, sizeof(main_text), "%s", LV_SYMBOL_OK " Typed");
        if (s_result.kind == RADIO_RESULT_TYPED) {
            format_char_count(s_result.value, sub, sizeof(sub));
        }
        break;
    case HS_SCREEN_SENT:
        snprintf(main_text, sizeof(main_text), "%s", LV_SYMBOL_OK " Sent to Minutes");
        break;
    case HS_SCREEN_FAILED:
        snprintf(main_text, sizeof(main_text), "%s", "Couldn't type it");
        snprintf(sub, sizeof(sub), "%s", failed_reason_text(s_result.value));
        snprintf(hint, sizeof(hint), "%s", "Your audio is kept on the PC");
        break;
    case HS_SCREEN_REFUSED:
        snprintf(main_text, sizeof(main_text), "%s", "That computer isn't paired");
        snprintf(sub, sizeof(sub), "%s", "Press OK and choose Pair a computer");
        break;
    case HS_SCREEN_EDITING: {
        snprintf(word, sizeof(word), "%s", LV_SYMBOL_BULLET " Thinking");
        uint32_t elapsed_ms = (uint32_t)(now32 - s_last_done_ms);
        format_elapsed(elapsed_ms, main_text, sizeof(main_text));
        snprintf(hint, sizeof(hint), "%s", "Working out your request");
        break;
    }
    case HS_SCREEN_UPDATED:
        snprintf(main_text, sizeof(main_text), "%s", LV_SYMBOL_OK " Updated");
        if (s_result.kind == RADIO_RESULT_UPDATED && s_result.value > 0u) {
            format_char_count(s_result.value, sub, sizeof(sub));
        }
        break;
    case HS_SCREEN_SELECT_TEXT:
        snprintf(main_text, sizeof(main_text), "%s", "Select text first");
        snprintf(sub, sizeof(sub), "%s",
                 s_ctx.talk == HS_TALK_TAP
                     ? "Highlight text, then press " LV_SYMBOL_DOWN " to edit"
                     : "Highlight text, then hold " LV_SYMBOL_DOWN " to edit");
        break;
    case HS_SCREEN_EDIT_FAILED:
        snprintf(main_text, sizeof(main_text), "%s", "Edit failed");
        snprintf(sub, sizeof(sub), "%s", "Original kept");
        snprintf(hint, sizeof(hint), "%s", "Nothing was changed");
        break;
    case HS_SCREEN_EDIT_READY_COPY:
        snprintf(main_text, sizeof(main_text), "%s", "Ready to copy");
        snprintf(hint, sizeof(hint), "%s", "Copy last edit in tray");
        break;
    case HS_SCREEN_ANSWERED:
        snprintf(main_text, sizeof(main_text), "%s", "Answer on screen");
        break;
    case HS_SCREEN_TASK_WORKING: {
        snprintf(word, sizeof(word), "%s", LV_SYMBOL_BULLET " Doing your task");
        uint32_t elapsed_ms = (uint32_t)(now32 - s_result_changed_ms);
        format_elapsed(elapsed_ms, main_text, sizeof(main_text));
        snprintf(hint, sizeof(hint), "%s", LV_SYMBOL_UP " stop     " LV_SYMBOL_DOWN " add a note");
        break;
    }
    case HS_SCREEN_TASK_WAITING:
        snprintf(main_text, sizeof(main_text), "%s", "Needs you");
        snprintf(sub, sizeof(sub), "%s", "Check your computer screen");
        snprintf(hint, sizeof(hint), "%s", LV_SYMBOL_UP " stop the task");
        break;
    case HS_SCREEN_TASK_DONE:
        snprintf(main_text, sizeof(main_text), "%s",
                 s_result.value == RADIO_TASK_PARTIAL ? "Partly done" : LV_SYMBOL_OK " Task done");
        snprintf(sub, sizeof(sub), "%s", "Result on your screen");
        break;
    case HS_SCREEN_TASK_STOPPED:
        snprintf(main_text, sizeof(main_text), "%s", "Stopped");
        snprintf(sub, sizeof(sub), "%s", "Nothing else will run");
        break;
    case HS_SCREEN_TASK_FAILED:
        snprintf(main_text, sizeof(main_text), "%s", "Task failed");
        snprintf(sub, sizeof(sub), "%s", "Details on your screen");
        break;
    case HS_SCREEN_MENU:
        snprintf(ctx, sizeof(ctx), "%s", "Menu");
        snprintf(hint, sizeof(hint), "%s",
                 LV_SYMBOL_UP LV_SYMBOL_DOWN " move     OK  choose");
        break;
    case HS_SCREEN_ERROR:
        snprintf(word, sizeof(word), "%s", "Error");
        snprintf(main_text, sizeof(main_text), "%s", "Something went wrong");
        break;
    }

    if (!bsp_lvgl_lock(20)) {
        return;
    }
    if (s_ui_screen_prev != (int)screen) {
        for (int i = 0; i < HS_SCREEN_UI_COUNT; ++i) {
            lv_obj_t *root = s_screen_roots[i];
            if (root != NULL) {
                lv_obj_set_hidden(root, i != (int)screen);
            }
        }
        s_ui_screen_prev = (int)screen;
    }
    ui_label_set(&s_top_ctx, ctx);
    ui_label_set(&s_hint, hint);
    ui_label_set(&s_word[(int)screen], word);
    ui_label_set(&s_main[(int)screen], main_text);
    ui_label_set(&s_sub[(int)screen], sub);

    bool batt_ok = s_battery_soc >= 0;
    char batt_text[12];
    if (batt_ok) {
        snprintf(batt_text, sizeof(batt_text), "%s%d%%", usb_power ? LV_SYMBOL_CHARGE " " : "",
                 (int)s_battery_soc);
    } else {
        batt_text[0] = '\0';
    }
    ui_label_set(&s_battery_text, batt_text);
    if (s_battery_drawn_soc != s_battery_soc || s_usb_drawn != usb_power) {
        lv_color_t batt_color = usb_power ? UI_GREEN
                                : (batt_ok && s_battery_soc < 15) ? UI_RED : UI_GREY;
        if (s_battery_text.label != NULL) {
            lv_obj_set_style_text_color(s_battery_text.label, batt_color, 0);
        }
        if (batt_ok) {
            if (s_battery_outline != NULL) {
                lv_obj_set_style_border_color(s_battery_outline, batt_color, 0);
                lv_obj_set_hidden(s_battery_outline, false);
            }
            if (s_battery_fill != NULL) {
                int w = ((int)s_battery_soc * 12) / 100;
                if (w < 1 && s_battery_soc > 0) {
                    w = 1;
                }
                lv_obj_set_width(s_battery_fill, w);
                lv_obj_set_style_bg_color(s_battery_fill, batt_color, 0);
                lv_obj_set_hidden(s_battery_fill, false);
            }
            if (s_battery_nub != NULL) {
                lv_obj_set_style_bg_color(s_battery_nub, batt_color, 0);
                lv_obj_set_hidden(s_battery_nub, false);
            }
        } else {
            if (s_battery_outline != NULL) {
                lv_obj_set_hidden(s_battery_outline, true);
            }
            if (s_battery_fill != NULL) {
                lv_obj_set_hidden(s_battery_fill, true);
            }
            if (s_battery_nub != NULL) {
                lv_obj_set_hidden(s_battery_nub, true);
            }
        }
        s_battery_drawn_soc = s_battery_soc;
        s_usb_drawn = usb_power;
    }

    if (screen == HS_SCREEN_RECORDING) {
        if (!s_recording_ui_active) {
            s_recording_ui_active = true;
            s_last_level_ms = now_ms - HS_LEVEL_TICK_MS;
            memset(s_level_history, 0, sizeof(s_level_history));
            s_level_head = 0;
            for (int i = 0; i < HS_LEVEL_BARS; ++i) {
                s_level_heights[i] = 4;
                if (s_level_bars[i] != NULL) {
                    lv_obj_set_height(s_level_bars[i], 4);
                    lv_obj_set_y(s_level_bars[i], 240);
                    lv_obj_set_hidden(s_level_bars[i], false);
                }
            }
        }
        if (now_ms - s_last_level_ms >= HS_LEVEL_TICK_MS) {
            s_last_level_ms = now_ms;
            uint8_t lvl = s_live_level;
            if (lvl > 100u) {
                lvl = 100u;
            }
            s_level_history[s_level_head] = lvl;
            s_level_head = (uint8_t)((s_level_head + 1u) % HS_LEVEL_BARS);
            for (int i = 0; i < HS_LEVEL_BARS; ++i) {
                uint8_t h = s_level_history[(s_level_head + (uint8_t)i) % HS_LEVEL_BARS];
                uint8_t px = (uint8_t)(4u + ((unsigned)h * 56u) / 100u);
                if (px != s_level_heights[i]) {
                    s_level_heights[i] = px;
                    if (s_level_bars[i] != NULL) {
                        lv_obj_set_height(s_level_bars[i], px);
                        lv_obj_set_y(s_level_bars[i], (int32_t)(244 - px));
                    }
                }
            }
        }
    } else if (s_recording_ui_active) {
        s_recording_ui_active = false;
        s_level_head = 0;
        memset(s_level_history, 0, sizeof(s_level_history));
        for (int i = 0; i < HS_LEVEL_BARS; ++i) {
            s_level_heights[i] = 0;
            if (s_level_bars[i] != NULL) {
                lv_obj_set_hidden(s_level_bars[i], true);
            }
        }
    }

    if (screen == HS_SCREEN_MENU) {
        uint8_t rows = hs_menu_row_count(s_host_count);
        uint8_t highlight = s_menu.highlight < rows ? s_menu.highlight : 0u;
        bool changed = !s_menu_cache_valid || s_menu_cached_rows != rows ||
                       s_menu_cached_hosts != s_host_count ||
                       s_menu_cached_active != s_active_index ||
                       s_menu_cached_highlight != highlight ||
                       s_menu_cached_talk != s_ctx.talk;
        if (changed) {
            for (int i = 0; i < HS_MENU_MAX_ROWS; ++i) {
                lv_obj_t *row = s_menu_rows[i];
                if (row == NULL) {
                    continue;
                }
                if (i >= (int)rows) {
                    lv_obj_set_hidden(row, true);
                    continue;
                }
                lv_obj_set_hidden(row, false);
                bool sel = ((uint8_t)i == highlight);
                lv_obj_set_style_bg_color(row, sel ? UI_SELECT : UI_ROW, 0);
                lv_obj_set_style_border_width(row, sel ? 2 : 0, 0);
                lv_obj_set_style_border_color(row, UI_GREEN, 0);
                char text[HS_LABEL_TEXT_MAX];
                menu_row_text((uint8_t)i, text, sizeof(text));
                ui_label_set(&s_menu_labels[i], text);
            }
            s_menu_cache_valid = true;
            s_menu_cached_rows = rows;
            s_menu_cached_hosts = s_host_count;
            s_menu_cached_active = s_active_index;
            s_menu_cached_highlight = highlight;
            s_menu_cached_talk = s_ctx.talk;
        }
    } else if (s_menu_cache_valid) {
        s_menu_cache_valid = false;
    }
    bsp_lvgl_unlock();
}

static void update_backlight(void)
{
    hs_idle_phase_t phase = hs_idle_phase(s_idle_ms);
    if (phase == s_backlight_phase) {
        return;
    }
    s_backlight_phase = phase;
    if (s_display_ok) {
        bsp_display_backlight(hs_idle_backlight_percent(phase));
    }
}

static bool encoder_ensure(void)
{
    if (s_encoder != NULL) {
        return true;
    }
    int err = OPUS_OK;
    OpusEncoder *enc = opus_encoder_create(16000, 1, OPUS_APPLICATION_VOIP, &err);
    if (enc == NULL || err != OPUS_OK) {
        if (enc != NULL) {
            opus_encoder_destroy(enc);
        }
        ESP_LOGE(TAG, "opus encoder create failed: %d", err);
        return false;
    }
    (void)opus_encoder_ctl(enc, OPUS_SET_BITRATE(16000));
    (void)opus_encoder_ctl(enc, OPUS_SET_VBR(0));
    (void)opus_encoder_ctl(enc, OPUS_SET_COMPLEXITY(0));
    (void)opus_encoder_ctl(enc, OPUS_SET_DTX(0));
    s_encoder = enc;
    return true;
}

static bool audio_prepare_recording(void)
{
    if (s_cap_task == NULL || s_cap_done == NULL) {
        return false;
    }
    if (!s_audio_inited) {
        esp_err_t e = bsp_audio_init();
        if (e != ESP_OK) {
            ESP_LOGE(TAG, "audio init failed: %s", esp_err_to_name(e));
            return false;
        }
        e = bsp_audio_set_format(16000, 16, 1);
        if (e != ESP_OK) {
            ESP_LOGE(TAG, "audio format failed: %s", esp_err_to_name(e));
            return false;
        }
        s_audio_inited = true;
        s_audio_suspended = false;
    }
    if (s_audio_suspended) {
        esp_err_t e = bsp_audio_wake();
        if (e != ESP_OK) {
            ESP_LOGE(TAG, "audio wake failed: %s", esp_err_to_name(e));
            return false;
        }
        s_audio_suspended = false;
    }
    esp_err_t e = bsp_audio_set_format(16000, 16, 1);
    if (e != ESP_OK) {
        ESP_LOGE(TAG, "audio set format failed: %s", esp_err_to_name(e));
        return false;
    }
    return encoder_ensure();
}

static void audio_suspend_if_idle(int64_t now_ms)
{
    if (!s_audio_inited || s_audio_suspended || now_ms < s_audio_suspend_retry_ms) {
        return;
    }
    esp_err_t e = bsp_audio_sleep();
    if (e != ESP_OK) {
        ESP_LOGW(TAG, "audio suspend failed: %s", esp_err_to_name(e));
        s_audio_suspend_retry_ms = now_ms + AUDIO_SUSPEND_RETRY_MS;
        return;
    }
    s_audio_suspended = true;
}

static void init_audio(void)
{
    if (bsp_audio_init() != ESP_OK) {
        ESP_LOGW(TAG, "audio init failed at boot");
        return;
    }
    if (bsp_audio_set_format(16000, 16, 1) != ESP_OK) {
        ESP_LOGW(TAG, "audio format failed at boot");
        return;
    }
    s_audio_inited = true;
    audio_suspend_if_idle(0);
}

static void capture_task(void *arg)
{
    (void)arg;
    for (;;) {
        ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
        bool ok = true;
        while (!s_cap_stop) {
            esp_err_t r = bsp_audio_read(s_pcm, sizeof(s_pcm));
            if (r != ESP_OK) {
                ok = false;
                break;
            }
            if (s_cap_stop) {
                break;
            }
            s_live_level = hs_audio_level(s_pcm, HS_FRAME_SAMPLES);
            if (s_encoder == NULL) {
                ok = false;
                break;
            }
            int n = opus_encode(s_encoder, (const opus_int16 *)s_pcm, HS_FRAME_SAMPLES,
                                s_opus, HS_OPUS_MAX_BYTES);
            if (n <= 0 || n > HS_OPUS_MAX_BYTES) {
                ok = false;
                break;
            }
            if (!s_session_active) {
                break;
            }
            if (!radio_audio(s_opus, (size_t)n)) {
                ok = false;
                break;
            }
        }
        s_live_level = 0;
        s_cap_failed = !ok;
        xSemaphoreGive(s_cap_done);
    }
}

static bool capture_stop_wait(uint32_t timeout_ms)
{
    if (!s_cap_running) {
        return true;
    }
    s_cap_stop = true;
    s_session_active = false;
    if (xSemaphoreTake(s_cap_done, pdMS_TO_TICKS(timeout_ms)) == pdTRUE) {
        s_cap_running = false;
        return true;
    }
    s_cap_orphan = true;
    return false;
}

static bool capture_start(void)
{
    if (s_cap_task == NULL || s_cap_running || s_cap_orphan) {
        return false;
    }
    s_cap_failed = false;
    s_cap_stop = false;
    s_session_active = true;
    s_live_level = 0;
    s_cap_running = true;
    xTaskNotifyGive(s_cap_task);
    return true;
}

static void init_capture(void)
{
    s_cap_done = xSemaphoreCreateBinaryStatic(&s_cap_done_buf);
    if (s_cap_done == NULL) {
        ESP_LOGE(TAG, "capture semaphore create failed");
        return;
    }
    (void)encoder_ensure();
    s_cap_task = xTaskCreateStatic(capture_task, "capture", HS_CAP_STACK_BYTES, NULL, 5,
                                   s_cap_stack, &s_cap_task_buf);
    if (s_cap_task == NULL) {
        ESP_LOGE(TAG, "capture task create failed");
    }
}

static void apply_action(hs_action_t action, int64_t now_ms)
{
    switch (action) {
    case HS_ACT_START: {
        bool started = false;
        if (s_radio_ok && s_encoder != NULL && radio_start()) {
            int64_t diff = now_ms - s_record_start_ms;
            (void)diff;
            s_record_start_ms = now_ms;
            s_record_elapsed_ms = 0;
            if (capture_start()) {
                started = true;
            } else if (s_radio_ok) {
                radio_cancel();
            }
        }
        if (!started) {
            hs_action_t undo = hs_handle(&s_ctx, HS_EV_RADIO_FAULT);
            if (undo == HS_ACT_CANCEL && s_radio_ok) {
                radio_cancel();
            }
        }
        break;
    }
    case HS_ACT_START_EDIT: {
        bool started = false;
        if (s_radio_ok && s_encoder != NULL && radio_start_edit()) {
            s_record_start_ms = now_ms;
            s_record_elapsed_ms = 0;
            if (capture_start()) {
                started = true;
            } else if (s_radio_ok) {
                radio_cancel();
            }
        }
        if (!started) {
            hs_action_t undo = hs_handle(&s_ctx, HS_EV_RADIO_FAULT);
            if (undo == HS_ACT_CANCEL && s_radio_ok) {
                radio_cancel();
            }
        }
        break;
    }
    case HS_ACT_END: {
        int64_t diff = now_ms - s_record_start_ms;
        s_record_elapsed_ms = diff > 0 ? (uint32_t)diff : 0u;
        bool stopped = capture_stop_wait(500);
        bool failed = s_cap_failed;
        s_cap_failed = false;
        if (!stopped || failed) {
            (void)hs_capture_fault(&s_ctx);
            if (s_radio_ok) {
                radio_cancel();
            }
            s_record_elapsed_ms = 0;
            s_live_level = 0;
        } else if (s_radio_ok) {
            radio_end();
        }
        break;
    }
    case HS_ACT_CANCEL:
        (void)capture_stop_wait(500);
        s_cap_failed = false;
        if (s_radio_ok) {
            radio_cancel();
        }
        s_record_elapsed_ms = 0;
        s_live_level = 0;
        break;
    case HS_ACT_NONE:
        break;
    }
}

static void handle_hs_event(hs_event_t ev, int64_t now_ms)
{
    hs_action_t act = hs_handle(&s_ctx, ev);
    apply_action(act, now_ms);
}

static hs_talk_mode_t load_talk_mode(void)
{
    uint8_t raw = (uint8_t)HS_TALK_HOLD;
    nvs_handle_t h;
    if (nvs_open(HS_NVS_NAMESPACE, NVS_READONLY, &h) == ESP_OK) {
        (void)nvs_get_u8(h, HS_NVS_KEY_TALK, &raw);
        nvs_close(h);
    }
    return hs_talk_from_stored(raw);
}

static void save_talk_mode(hs_talk_mode_t mode)
{
    nvs_handle_t h;
    esp_err_t e = nvs_open(HS_NVS_NAMESPACE, NVS_READWRITE, &h);
    if (e == ESP_OK) {
        e = nvs_set_u8(h, HS_NVS_KEY_TALK, (uint8_t)mode);
        if (e == ESP_OK) {
            e = nvs_commit(h);
        }
        nvs_close(h);
    }
    if (e != ESP_OK) {
        ESP_LOGW(TAG, "talk mode save failed: %s", esp_err_to_name(e));
    }
}

static void talk_press(int64_t now_ms)
{
    if (s_ctx.capture == HS_CAP_IDLE) {
        if (s_cap_running || s_cap_orphan) {
            return;
        }
        if (s_ctx.radio == RADIO_READY && !audio_prepare_recording()) {
            ESP_LOGW(TAG, "audio unavailable");
            return;
        }
    }
    handle_hs_event(HS_EV_UP_PRESS, now_ms);
}

static void edit_press(int64_t now_ms)
{
    if (s_ctx.capture == HS_CAP_IDLE) {
        if (s_cap_running || s_cap_orphan) {
            return;
        }
        if (s_ctx.radio == RADIO_READY && !audio_prepare_recording()) {
            ESP_LOGW(TAG, "audio unavailable");
            return;
        }
    }
    handle_hs_event(HS_EV_DOWN_PRESS, now_ms);
}

static void menu_press(hs_button_t btn, uint32_t now32)
{
    hs_menu_action_t act = hs_menu_press(&s_menu, btn, now32, s_host_count, s_active_index);
    switch (act) {
    case HS_MENU_ACT_SELECT_HOST:
        if (s_radio_ok) {
            (void)radio_select_host(s_menu.highlight);
        }
        break;
    case HS_MENU_ACT_PAIR_OPEN:
        if (s_radio_ok) {
            radio_pair_open();
        }
        break;
    case HS_MENU_ACT_TOGGLE_TALK:
        s_ctx.talk = hs_talk_other(s_ctx.talk);
        save_talk_mode(s_ctx.talk);
        break;
    case HS_MENU_ACT_NONE:
        break;
    }
}

static void handle_press(hs_button_t btn, int64_t now_ms)
{
    uint32_t now32 = (uint32_t)now_ms;
    hs_view_t view;
    build_view(now32, &view);
    hs_screen_t screen = hs_screen(&view);
    hs_intent_t intent = hs_press_intent(screen, btn);

    s_key_down = true;
    s_idle_ms = 0;
    s_press_valid = true;
    s_last_press_ms = now32;
    if (!hs_wake_guard_allow(&s_wake_guard, false, false)) {
        return;
    }
    if (btn == HS_BTN_DOWN && intent == HS_INTENT_NONE &&
        s_ctx.edit_enabled && s_ctx.capture == HS_CAP_IDLE &&
        s_ctx.radio == RADIO_READY && !s_menu.open &&
        screen != HS_SCREEN_SETUP && screen != HS_SCREEN_CONNECTING &&
        screen != HS_SCREEN_PAIR_WAIT && screen != HS_SCREEN_PAIR_CODE &&
        screen != HS_SCREEN_ERROR && screen != HS_SCREEN_MENU) {
        edit_press(now_ms);
        return;
    }
    switch (intent) {
    case HS_INTENT_TALK:
        talk_press(now_ms);
        break;
    case HS_INTENT_CANCEL_RECORDING:
        handle_hs_event(HS_EV_DOWN_PRESS, now_ms);
        break;
    case HS_INTENT_CANCEL_PAIRING:
        if (s_radio_ok) {
            radio_pair_close();
        }
        break;
    case HS_INTENT_MENU_OPEN:
        hs_menu_open(&s_menu, now32, s_host_count, s_active_index);
        break;
    case HS_INTENT_MENU_KEY:
        menu_press(btn, now32);
        break;
    case HS_INTENT_NONE:
        if (btn == HS_BTN_OK && s_ctx.editing) {
            handle_hs_event(HS_EV_OK_PRESS, now_ms);
        }
        break;
    }
}

static void handle_release(hs_button_t btn, int64_t now_ms)
{
    s_key_down = false;
    s_idle_ms = 0;
    if (hs_wake_guard_allow(&s_wake_guard, false, true)) {
        if (btn == HS_BTN_UP) {
            handle_hs_event(HS_EV_UP_RELEASE, now_ms);
        } else if (btn == HS_BTN_DOWN) {
            handle_hs_event(HS_EV_DOWN_RELEASE, now_ms);
        }
    }
}

static void handle_button_event(uint8_t item, int64_t now_ms)
{
    switch (item) {
    case APP_EV_UP_PRESS:
        handle_press(HS_BTN_UP, now_ms);
        break;
    case APP_EV_UP_RELEASE:
        handle_release(HS_BTN_UP, now_ms);
        break;
    case APP_EV_DOWN_PRESS:
        handle_press(HS_BTN_DOWN, now_ms);
        break;
    case APP_EV_DOWN_RELEASE:
        handle_release(HS_BTN_DOWN, now_ms);
        break;
    case APP_EV_OK_PRESS:
        handle_press(HS_BTN_OK, now_ms);
        break;
    case APP_EV_OK_RELEASE:
        handle_release(HS_BTN_OK, now_ms);
        break;
    default:
        break;
    }
}

static void observe_radio(int64_t now_ms)
{
    radio_state_t st = radio_state();
    bool edit_enabled = s_radio_ok && radio_edit_enabled();
    if (st == RADIO_ERROR || st == RADIO_OFFLINE || st == RADIO_PAIR_WAIT ||
        st == RADIO_PAIRING) {
        edit_enabled = false;
    }
    hs_note_edit_enabled(&s_ctx, edit_enabled);
    if (st == RADIO_ERROR) {
        if (s_ctx.radio != RADIO_ERROR) {
            handle_hs_event(HS_EV_RADIO_FAULT, now_ms);
        }
        return;
    }
    if (st == RADIO_OFFLINE) {
        if (s_ctx.capture != HS_CAP_IDLE) {
            handle_hs_event(HS_EV_LINK_LOST, now_ms);
        } else if (s_ctx.radio != RADIO_OFFLINE) {
            hs_note_radio(&s_ctx, RADIO_OFFLINE);
        }
        return;
    }
    if (s_ctx.capture == HS_CAP_FINISHING) {
        if (st == RADIO_READY) {
            s_done_valid = true;
            s_last_done_ms = (uint32_t)now_ms;
            handle_hs_event(HS_EV_DONE, now_ms);
        } else if (s_ctx.radio != st) {
            hs_note_radio(&s_ctx, st);
        }
        return;
    }
    if (s_ctx.capture == HS_CAP_RECORDING) {
        if (st == RADIO_READY) {
            (void)capture_stop_wait(100);
            if (s_radio_ok) {
                radio_cancel();
            }
            (void)hs_capture_fault(&s_ctx);
            s_record_elapsed_ms = 0;
            s_live_level = 0;
            hs_note_radio(&s_ctx, st);
        } else if (s_ctx.radio != st) {
            hs_note_radio(&s_ctx, st);
        }
        return;
    }
    if (s_ctx.radio != st) {
        hs_note_radio(&s_ctx, st);
    }
}

static void enter_deep_sleep(void)
{
    if (s_menu.open || !hs_can_deep_sleep(&s_ctx, s_key_down) || s_cap_running ||
        s_cap_orphan) {
        return;
    }
    int mv = bsp_button_read_mv();
    if (mv < BSP_BTN_MV_RELEASED_MIN) {
        return;
    }
    if (s_ctx.capture != HS_CAP_IDLE) {
        return;
    }
    if (s_radio_ok) {
        radio_shutdown();
    }
    int level = 0;
    if (bsp_button_prepare_deep_sleep(&level) != ESP_OK || level != 1) {
        ESP_LOGE(TAG, "button deep sleep prepare failed");
        esp_restart();
    }
    if (esp_deep_sleep_enable_gpio_wakeup(1ULL << BSP_BTN_GPIO, ESP_GPIO_WAKEUP_GPIO_LOW) != ESP_OK) {
        ESP_LOGE(TAG, "deep sleep wake arm failed");
        esp_restart();
    }
    esp_err_t be = bsp_battery_sleep();
    if (be != ESP_OK) {
        ESP_LOGW(TAG, "battery sleep failed: %s", esp_err_to_name(be));
    }
    esp_err_t a1 = bsp_audio_sleep();
    esp_err_t a2 = bsp_audio_prepare_deep_sleep();
    if (a1 != ESP_OK || a2 != ESP_OK) {
        ESP_LOGE(TAG, "audio deep sleep prepare failed");
        esp_restart();
    }
    if (bsp_i2c_prepare_deep_sleep() != ESP_OK) {
        ESP_LOGE(TAG, "i2c deep sleep prepare failed");
        esp_restart();
    }
    if (s_display_ok) {
        if (s_lvgl_ok && !bsp_lvgl_lock(1000)) {
            ESP_LOGE(TAG, "lvgl lock failed before deep sleep");
            esp_restart();
        }
        if (bsp_display_prepare_deep_sleep() != ESP_OK) {
            ESP_LOGE(TAG, "display deep sleep prepare failed");
            esp_restart();
        }
    }
    ESP_LOGI(TAG, "entering deep sleep");
    esp_deep_sleep_start();
    esp_restart();
}

static void button_cb(bsp_btn_t btn, bsp_btn_ev_t ev, void *user)
{
    (void)user;
    uint8_t item = (uint8_t)APP_EV_NONE;
    switch (ev) {
    case BSP_BTN_PRESS:
        switch (btn) {
        case BSP_BTN_UP:
            item = (uint8_t)APP_EV_UP_PRESS;
            break;
        case BSP_BTN_DOWN:
            item = (uint8_t)APP_EV_DOWN_PRESS;
            break;
        case BSP_BTN_OK:
            item = (uint8_t)APP_EV_OK_PRESS;
            break;
        }
        break;
    case BSP_BTN_RELEASE:
        switch (btn) {
        case BSP_BTN_UP:
            item = (uint8_t)APP_EV_UP_RELEASE;
            break;
        case BSP_BTN_DOWN:
            item = (uint8_t)APP_EV_DOWN_RELEASE;
            break;
        case BSP_BTN_OK:
            item = (uint8_t)APP_EV_OK_RELEASE;
            break;
        }
        break;
    case BSP_BTN_LONG:
    case BSP_BTN_CLICK:
    case BSP_BTN_DOUBLE:
        break;
    }
    if (item != (uint8_t)APP_EV_NONE && s_btn_queue != NULL) {
        (void)xQueueSend(s_btn_queue, &item, 0);
    }
}

// USB test console: lets a computer on the USB cable press the buttons and read which screen
// shows. One character per button edge, the same events the button ladder sends:
// u/U = UP press/release, d/D = DOWN, o/O = OK, s = print the state now.
static const char *const k_screen_names[] = {
    "SETUP", "PAIR_WAIT", "PAIR_CODE", "CONNECTING", "READY", "RECORDING", "SENDING",
    "TRANSCRIBING", "TYPED", "SENT", "FAILED", "REFUSED", "MENU", "ERROR",
    "EDITING", "UPDATED", "SELECT_TEXT", "EDIT_FAILED", "EDIT_READY_COPY", "ANSWERED",
    "TASK_WORKING", "TASK_WAITING", "TASK_DONE", "TASK_STOPPED", "TASK_FAILED",
};
static volatile bool s_console_report;

static void console_task(void *arg)
{
    (void)arg;
    static const char keys[] = "uUdDoO";
    for (;;) {
        char c = 0;
        if (usb_serial_jtag_read_bytes(&c, 1, portMAX_DELAY) != 1) {
            continue;
        }
        const char *hit = strchr(keys, c);
        if (c == 's') {
            s_console_report = true;
        } else if (c != 0 && hit != NULL && s_btn_queue != NULL) {
            uint8_t item = (uint8_t)(APP_EV_UP_PRESS + (hit - keys));
            (void)xQueueSend(s_btn_queue, &item, 0);
        }
    }
}

static void init_test_console(void)
{
    usb_serial_jtag_driver_config_t cfg = USB_SERIAL_JTAG_DRIVER_CONFIG_DEFAULT();
    if (usb_serial_jtag_driver_install(&cfg) != ESP_OK) {
        return;
    }
    usb_serial_jtag_vfs_use_driver();
    (void)xTaskCreate(console_task, "console", 2048, NULL, 2, NULL);
}

static void console_report(uint32_t now_ms)
{
    static int last_screen = -1;
    static int last_row = -1;
    static int last_talk = -1;
    static int last_radio = -1;
    static uint32_t last_code = 0;
    hs_view_t view;
    build_view(now_ms, &view);
    hs_screen_t screen = hs_screen(&view);
    int row = s_menu.open ? (int)s_menu.highlight : -1;
    if (!s_console_report && (int)screen == last_screen && row == last_row &&
        (int)s_ctx.talk == last_talk && (int)s_ctx.radio == last_radio &&
        view.passkey == last_code) {
        return;
    }
    s_console_report = false;
    last_screen = (int)screen;
    last_row = row;
    last_talk = (int)s_ctx.talk;
    last_radio = (int)s_ctx.radio;
    last_code = view.passkey;
    printf("state screen=%s row=%d talk=%s radio=%d hosts=%u active=%u window=%u code=%06u\n",
           (size_t)screen < sizeof(k_screen_names) / sizeof(k_screen_names[0])
               ? k_screen_names[screen] : "?",
           row, s_ctx.talk == HS_TALK_TAP ? "tap" : "hold", (int)s_ctx.radio,
           (unsigned)view.host_count, (unsigned)view.active_index,
           (unsigned)(s_pair_remaining_ms / 1000u), (unsigned)view.passkey);
}

static void init_display(void)
{
    esp_err_t e = bsp_display_init();
    if (e != ESP_OK) {
        ESP_LOGE(TAG, "display init failed: %s", esp_err_to_name(e));
        return;
    }
    s_display_ok = true;
    bsp_display_backlight(HS_BACKLIGHT_ON_PERCENT);
    struct _lv_display_t *disp = bsp_lvgl_init();
    if (disp == NULL) {
        ESP_LOGE(TAG, "lvgl init failed");
        return;
    }
    s_lvgl_ok = true;
    build_ui();
}

static bool init_storage_and_radio(void)
{
    esp_err_t e = nvs_flash_init();
    if (e != ESP_OK) {
        ESP_LOGE(TAG, "nvs_flash_init failed: %s", esp_err_to_name(e));
        return false;
    }
    radio_init();
    return true;
}

static void init_buttons(void)
{
    s_btn_queue = xQueueCreateStatic(HS_BTN_QUEUE_LEN, sizeof(uint8_t), s_btn_queue_storage,
                                     &s_btn_queue_buf);
    if (s_btn_queue == NULL) {
        ESP_LOGE(TAG, "button queue create failed");
        return;
    }
    esp_err_t e = bsp_button_init(button_cb, NULL);
    if (e != ESP_OK) {
        ESP_LOGE(TAG, "button init failed: %s", esp_err_to_name(e));
    }
}

void app_main(void)
{
    esp_sleep_wakeup_cause_t cause = esp_sleep_get_wakeup_cause();
    bool gpio_wake = (cause == ESP_SLEEP_WAKEUP_GPIO);
    bool pin_high = true;
    if (gpio_wake) {
        pin_high = gpio_get_level((gpio_num_t)BSP_BTN_GPIO) != 0;
    }
    hs_wake_guard_init(&s_wake_guard, gpio_wake, pin_high);

    hs_ctx_init(&s_ctx, RADIO_OFFLINE);
    if (init_storage_and_radio()) {
        s_radio_ok = true;
        s_ctx.talk = load_talk_mode();
    } else {
        s_storage_error = true;
        hs_note_radio(&s_ctx, RADIO_ERROR);
    }

    init_display();
    init_audio();
    if (bsp_battery_init() != ESP_OK) {
        ESP_LOGW(TAG, "battery unavailable");
    }
    init_buttons();
    init_capture();
    init_test_console();

    int64_t last_ms = esp_timer_get_time() / 1000;
    for (;;) {
        int64_t now_ms = esp_timer_get_time() / 1000;
        int64_t delta64 = now_ms - last_ms;
        last_ms = now_ms;
        if (delta64 < 0) {
            delta64 = 0;
        }
        if (delta64 > (int64_t)HS_SLEEP_AFTER_MS) {
            delta64 = (int64_t)HS_SLEEP_AFTER_MS;
        }
        uint32_t delta = (uint32_t)delta64;

        if (s_btn_queue != NULL) {
            uint8_t item = 0;
            while (xQueueReceive(s_btn_queue, &item, 0) == pdTRUE) {
                handle_button_event(item, now_ms);
            }
        }

        if (s_cap_orphan && xSemaphoreTake(s_cap_done, 0) == pdTRUE) {
            s_cap_running = false;
            s_cap_orphan = false;
        }

        if (s_ctx.capture == HS_CAP_RECORDING && s_cap_failed) {
            (void)capture_stop_wait(200);
            s_cap_failed = false;
            hs_action_t act = hs_capture_fault(&s_ctx);
            if (act == HS_ACT_CANCEL && s_radio_ok) {
                radio_cancel();
            }
            s_record_elapsed_ms = 0;
            s_live_level = 0;
        }

        if (s_ctx.capture == HS_CAP_RECORDING &&
            now_ms - s_record_start_ms >= (int64_t)HS_RECORD_MAX_MS) {
            handle_hs_event(HS_EV_RECORD_LIMIT, now_ms);
        }

        int mv = bsp_button_read_mv();
        bool released = (mv >= BSP_BTN_MV_RELEASED_MIN);
        if (s_wake_guard.suppressed) {
            (void)hs_wake_guard_allow(&s_wake_guard, released, false);
        }

        if (s_radio_ok) {
            observe_radio(now_ms);
        }

        if (s_ctx.capture != HS_CAP_RECORDING && !s_cap_running) {
            audio_suspend_if_idle(now_ms);
        }

        hs_view_t idle_view;
        build_view((uint32_t)now_ms, &idle_view);
        hs_screen_t idle_screen = hs_screen(&idle_view);
        bool busy = s_key_down || s_menu.open || s_ctx.capture != HS_CAP_IDLE ||
                    s_ctx.radio == RADIO_PAIRING || s_ctx.radio == RADIO_RECORDING ||
                    s_ctx.radio == RADIO_FINISHING || hs_screen_keeps_awake(idle_screen);
        if (busy) {
            s_idle_ms = 0;
        } else {
            s_idle_ms = hs_idle_advance(s_idle_ms, delta);
        }

        update_backlight();
        update_ui(now_ms);
        hs_menu_tick(&s_menu, (uint32_t)now_ms);
        console_report((uint32_t)now_ms);

        hs_view_t sleep_view;
        build_view((uint32_t)now_ms, &sleep_view);
        if (hs_idle_should_sleep(s_idle_ms, &s_ctx, s_key_down) &&
            hs_view_can_deep_sleep(&sleep_view, s_key_down) && !s_cap_running &&
            !s_cap_orphan && released) {
            enter_deep_sleep();
        }

        vTaskDelay(pdMS_TO_TICKS(20));
    }
}
