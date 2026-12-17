#include <assert.h>
#include <stdio.h>
#include "radio_core.h"

static void emit_hex(void *user, const uint8_t *data, size_t size) {
    (void)user;
    for (size_t i = 0; i < size; ++i) printf("%02x", data[i]);
    puts("");
}

int main(void) {
    radio_session_t radio;
    radio_session_init(&radio, 0x1234, emit_hex, NULL);
    assert(radio_session_start(&radio, 0));
    for (uint8_t i = 0; i < 10; ++i)
        assert(radio_session_audio(&radio, &i, 1, i * 60));
    assert(radio_session_end(&radio, 600));
    fflush(stdout);
    while (radio_session_state(&radio) != RADIO_SESSION_IDLE) {
        uint8_t request[RADIO_HEADER_LEN];
        for (size_t i = 0; i < sizeof request; ++i)
            assert(scanf("%2hhx", &request[i]) == 1);
        radio_pkt_t packet;
        assert(radio_pkt_decode(request, sizeof request, &packet));
        assert(radio_session_on_packet(&radio, &packet, 650));
        fflush(stdout);
    }
    return 0;
}
