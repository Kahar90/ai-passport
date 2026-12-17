// Host stand-ins for the ESP-IDF and BSP calls in device.c. Only the screen and button paths run.
#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef int esp_err_t;
#define ESP_OK 0
#define ESP_FAIL (-1)
#define ESP_LOGI(tag, ...) ((void)(tag))
#define ESP_LOGW(tag, ...) ((void)(tag))
#define ESP_LOGE(tag, ...) ((void)(tag))
static inline const char *esp_err_to_name(esp_err_t e) { (void)e; return "err"; }

typedef int gpio_num_t;
static inline int gpio_get_level(gpio_num_t pin) { (void)pin; return 1; }

typedef enum { ESP_SLEEP_WAKEUP_UNDEFINED, ESP_SLEEP_WAKEUP_GPIO } esp_sleep_wakeup_cause_t;
#define ESP_GPIO_WAKEUP_GPIO_LOW 0
static inline esp_sleep_wakeup_cause_t esp_sleep_get_wakeup_cause(void) { return ESP_SLEEP_WAKEUP_UNDEFINED; }
static inline esp_err_t esp_deep_sleep_enable_gpio_wakeup(uint64_t m, int l) { (void)m; (void)l; return ESP_OK; }
static inline void esp_deep_sleep_start(void) {}
static inline void esp_restart(void) { exit(3); }
static inline int64_t esp_timer_get_time(void) { return 0; }

typedef void *TaskHandle_t;
typedef void *SemaphoreHandle_t;
typedef void *QueueHandle_t;
typedef int StaticSemaphore_t, StaticTask_t, StaticQueue_t, StackType_t, BaseType_t;
#define pdTRUE 1
#define portMAX_DELAY 0xFFFFFFFFu
#define pdMS_TO_TICKS(ms) (ms)
static int g_stub;
static inline int xSemaphoreTake(SemaphoreHandle_t s, uint32_t t) { (void)s; (void)t; return pdTRUE; }
static inline int xSemaphoreGive(SemaphoreHandle_t s) { (void)s; return pdTRUE; }
static inline SemaphoreHandle_t xSemaphoreCreateBinaryStatic(StaticSemaphore_t *b) { (void)b; return &g_stub; }
static inline uint32_t ulTaskNotifyTake(int c, uint32_t t) { (void)c; (void)t; return 0; }
static inline void xTaskNotifyGive(TaskHandle_t t) { (void)t; }
static inline TaskHandle_t xTaskCreateStatic(void (*fn)(void *), const char *n, uint32_t s, void *a,
                                             int p, StackType_t *st, StaticTask_t *b)
{ (void)fn; (void)n; (void)s; (void)a; (void)p; (void)st; (void)b; return &g_stub; }
static inline void vTaskDelay(uint32_t t) { (void)t; }
static inline QueueHandle_t xQueueCreateStatic(int n, size_t s, uint8_t *st, StaticQueue_t *b)
{ (void)n; (void)s; (void)st; (void)b; return &g_stub; }
static inline int xQueueSend(QueueHandle_t q, const void *i, uint32_t t) { (void)q; (void)i; (void)t; return pdTRUE; }
static inline int xQueueReceive(QueueHandle_t q, void *i, uint32_t t) { (void)q; (void)i; (void)t; return 0; }

typedef int nvs_handle_t;
#define NVS_READONLY 0
#define NVS_READWRITE 1
static uint8_t g_nvs_talk;
static inline esp_err_t nvs_flash_init(void) { return ESP_OK; }
static inline esp_err_t nvs_open(const char *ns, int mode, nvs_handle_t *h) { (void)ns; (void)mode; *h = 1; return ESP_OK; }
static inline esp_err_t nvs_get_u8(nvs_handle_t h, const char *k, uint8_t *v) { (void)h; (void)k; *v = g_nvs_talk; return ESP_OK; }
static inline esp_err_t nvs_set_u8(nvs_handle_t h, const char *k, uint8_t v) { (void)h; (void)k; g_nvs_talk = v; return ESP_OK; }
static inline esp_err_t nvs_commit(nvs_handle_t h) { (void)h; return ESP_OK; }
static inline void nvs_close(nvs_handle_t h) { (void)h; }

typedef int OpusEncoder;
typedef int16_t opus_int16;
#define OPUS_OK 0
#define OPUS_APPLICATION_VOIP 0
#define OPUS_SET_BITRATE(x) (x)
#define OPUS_SET_VBR(x) (x)
#define OPUS_SET_COMPLEXITY(x) (x)
#define OPUS_SET_DTX(x) (x)
static inline OpusEncoder *opus_encoder_create(int r, int c, int a, int *e) { (void)r; (void)c; (void)a; *e = OPUS_OK; return &g_stub; }
static inline void opus_encoder_destroy(OpusEncoder *e) { (void)e; }
static inline int opus_encoder_ctl(OpusEncoder *e, int v) { (void)e; (void)v; return 0; }
static inline int opus_encode(OpusEncoder *e, const opus_int16 *p, int n, uint8_t *o, int m)
{ (void)e; (void)p; (void)n; (void)o; (void)m; return 1; }

#define BSP_BTN_GPIO 0
#define BSP_BTN_MV_RELEASED_MIN 1900
typedef enum { BSP_BTN_UP = 0, BSP_BTN_DOWN, BSP_BTN_OK } bsp_btn_t;
typedef enum { BSP_BTN_PRESS = 0, BSP_BTN_CLICK, BSP_BTN_DOUBLE, BSP_BTN_LONG, BSP_BTN_RELEASE } bsp_btn_ev_t;
typedef void (*bsp_btn_cb_t)(bsp_btn_t, bsp_btn_ev_t, void *);
static inline esp_err_t bsp_button_init(bsp_btn_cb_t cb, void *u) { (void)cb; (void)u; return ESP_OK; }
static inline int bsp_button_read_mv(void) { return 3300; }
static inline esp_err_t bsp_button_prepare_deep_sleep(int *l) { *l = 1; return ESP_OK; }
static inline esp_err_t bsp_audio_init(void) { return ESP_OK; }
static inline esp_err_t bsp_audio_set_format(int r, int b, int c) { (void)r; (void)b; (void)c; return ESP_OK; }
static inline esp_err_t bsp_audio_wake(void) { return ESP_OK; }
static inline esp_err_t bsp_audio_sleep(void) { return ESP_OK; }
static inline esp_err_t bsp_audio_read(void *b, size_t n) { (void)b; (void)n; return ESP_OK; }
static inline esp_err_t bsp_audio_prepare_deep_sleep(void) { return ESP_OK; }
static inline esp_err_t bsp_battery_init(void) { return ESP_OK; }
static inline esp_err_t bsp_battery_sleep(void) { return ESP_OK; }
static int g_soc = 82;
static inline int bsp_battery_soc(void) { return g_soc; }
static inline esp_err_t bsp_i2c_prepare_deep_sleep(void) { return ESP_OK; }
struct _lv_display_t;
static inline esp_err_t bsp_display_init(void) { return ESP_OK; }
static inline void bsp_display_backlight(uint8_t p) { (void)p; }
static inline struct _lv_display_t *bsp_lvgl_init(void) { return NULL; }
static inline bool bsp_lvgl_lock(int ms) { (void)ms; return true; }
static inline void bsp_lvgl_unlock(void) {}
static inline esp_err_t bsp_display_prepare_deep_sleep(void) { return ESP_OK; }

typedef struct { uint32_t tx_buffer_size, rx_buffer_size; } usb_serial_jtag_driver_config_t;
#define USB_SERIAL_JTAG_DRIVER_CONFIG_DEFAULT() (usb_serial_jtag_driver_config_t){256, 256}
static inline esp_err_t usb_serial_jtag_driver_install(usb_serial_jtag_driver_config_t *c) { (void)c; return ESP_OK; }
static inline int usb_serial_jtag_read_bytes(void *b, uint32_t n, uint32_t t) { (void)b; (void)n; (void)t; return 0; }
static bool g_usb_host;
static inline bool usb_serial_jtag_is_connected(void) { return g_usb_host; }
static inline void usb_serial_jtag_vfs_use_driver(void) {}
static inline BaseType_t xTaskCreate(void (*f)(void *), const char *n, uint32_t d, void *a, int p, TaskHandle_t *h) { (void)f; (void)n; (void)d; (void)a; (void)p; (void)h; return 1; }
