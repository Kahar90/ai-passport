#pragma once
#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>

#define RADIO_MAX_HOSTS 3
#define RADIO_HOST_NAME_MAX 20
#define RADIO_PAIR_WINDOW_MS 60000u

typedef enum {
    RADIO_OFFLINE,     // computers known, active one not connected
    RADIO_PAIR_WAIT,   // pairing window open, no link yet
    RADIO_PAIRING,     // link up, passkey or encryption pending
    RADIO_READY,
    RADIO_RECORDING,
    RADIO_FINISHING,
    RADIO_ERROR,
} radio_state_t;

typedef struct {
    char name[RADIO_HOST_NAME_MAX + 1];  // NUL terminated, never empty
    bool active;
} radio_host_t;

typedef enum {
    RADIO_RESULT_NONE = 0,
    RADIO_RESULT_TRANSCRIBING = 1,
    RADIO_RESULT_TYPED = 2,
    RADIO_RESULT_SENT = 3,
    RADIO_RESULT_FAILED = 4,
    RADIO_RESULT_EDITING = 6,
    RADIO_RESULT_UPDATED = 7,
    RADIO_RESULT_SELECT_TEXT = 8,
    RADIO_RESULT_SELECT_TEXT_FIRST = RADIO_RESULT_SELECT_TEXT,
    RADIO_RESULT_EDIT_FAILED = 9,
    RADIO_RESULT_READY_TO_COPY = 10,
    RADIO_RESULT_EDIT_READY_TO_COPY = RADIO_RESULT_READY_TO_COPY,
    RADIO_RESULT_ANSWERED = 11,
    RADIO_RESULT_TASK_WORKING = 12,
    RADIO_RESULT_TASK_WAITING = 13,
    RADIO_RESULT_TASK_ENDED = 14,
} radio_result_kind_t;

// The value of RADIO_RESULT_TASK_ENDED.
typedef enum {
    RADIO_TASK_DONE = 0,
    RADIO_TASK_PARTIAL = 1,
    RADIO_TASK_STOPPED = 2,
    RADIO_TASK_FAILED = 3,
} radio_task_ending_t;

typedef struct {
    radio_result_kind_t kind;
    uint32_t value;    // TYPED: characters, FAILED: reason (PROTOCOL.md)
    uint32_t serial;   // increments on every accepted STATUS, so the UI can see a new result
} radio_result_t;

void radio_init(void);  // caller initializes NVS first
void radio_shutdown(void);
radio_state_t radio_state(void);
uint32_t radio_passkey(void);  // nonzero only while RADIO_PAIRING shows a passkey

size_t radio_hosts(radio_host_t *out, size_t max);  // slot order, returns count
bool radio_select_host(size_t index);  // index into radio_hosts(); false if out of range
void radio_pair_open(void);   // drops the current link and opens the 60 s pairing window
void radio_pair_close(void);  // closes the window and drops a half-paired link
uint32_t radio_pair_remaining_ms(void);  // 0 when closed or while no computer is bonded
bool radio_take_pairing_refused(void);  // true once after a refused pairing attempt

radio_result_t radio_result(void);  // latest STATUS for the most recent session

bool radio_edit_enabled(void);  // true only after HELLO + EDIT_ENABLE on this link
bool radio_start(void);
bool radio_start_edit(void);
bool radio_audio(const uint8_t *opus, size_t bytes);
void radio_end(void);
void radio_cancel(void);
