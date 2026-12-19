#include "hosts.c"
#include "radio_core.c"
#include <assert.h>
#include <string.h>
#include <stdio.h>

#define CAP_MAX 128u

typedef struct {
    uint8_t data[CAP_MAX];
    size_t len;
} cap_pkt_t;

typedef struct {
    cap_pkt_t pkts[80];
    size_t count;
} capture_t;

static void cap_tx(void *user, const uint8_t *data, size_t len)
{
    capture_t *c = (capture_t *)user;
    if (c->count < 80u && len <= CAP_MAX) {
        memcpy(c->pkts[c->count].data, data, len);
        c->pkts[c->count].len = len;
        c->count++;
    }
}

static void test_wire_bytes(void)
{
    uint8_t buf[16];
    static const uint8_t exp_start[] = {0x01, 0x34, 0x12, 0x00, 0x00, 0x00, 0x00};
    static const uint8_t audio[] = {0xAA, 0xBB};
    static const uint8_t exp_audio[] = {0x02, 0x34, 0x12, 0x01, 0x00, 0x00, 0x00, 0xAA, 0xBB};
    static const uint8_t exp_end[] = {0x03, 0x34, 0x12, 0x02, 0x00, 0x00, 0x00};

    size_t n = radio_pkt_encode(buf, sizeof buf, RADIO_PKT_START, 0x1234, 0, NULL, 0);
    assert(n == sizeof exp_start);
    assert(memcmp(buf, exp_start, n) == 0);

    n = radio_pkt_encode(buf, sizeof buf, RADIO_PKT_AUDIO, 0x1234, 1, audio, sizeof audio);
    assert(n == sizeof exp_audio);
    assert(memcmp(buf, exp_audio, n) == 0);

    n = radio_pkt_encode(buf, sizeof buf, RADIO_PKT_END, 0x1234, 2, NULL, 0);
    assert(n == sizeof exp_end);
    assert(memcmp(buf, exp_end, n) == 0);

    static const uint8_t exp_edit_start[] = {0x09, 0x34, 0x12, 0x00, 0x00, 0x00, 0x00};
    n = radio_pkt_encode(buf, sizeof buf, RADIO_PKT_EDIT_START, 0x1234, 0, NULL, 0);
    assert(n == sizeof exp_edit_start);
    assert(memcmp(buf, exp_edit_start, n) == 0);

    static const uint8_t exp_edit_enable[] = {0x0A, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00};
    n = radio_pkt_encode(buf, sizeof buf, RADIO_PKT_EDIT_ENABLE, 1, 0, NULL, 0);
    assert(n == sizeof exp_edit_enable);
    assert(memcmp(buf, exp_edit_enable, n) == 0);
}

static void test_encode_rejects(void)
{
    uint8_t buf[16];
    static const uint8_t audio[] = {0xAA};

    assert(radio_pkt_encode(NULL, sizeof buf, RADIO_PKT_START, 0x1234, 0, NULL, 0) == 0u);
    assert(radio_pkt_encode(buf, 3, RADIO_PKT_START, 0x1234, 0, NULL, 0) == 0u);
    assert(radio_pkt_encode(buf, sizeof buf, RADIO_PKT_START, 0, 0, NULL, 0) == 0u);
    assert(radio_pkt_encode(buf, sizeof buf, 0, 0x1234, 0, NULL, 0) == 0u);
    assert(radio_pkt_encode(buf, sizeof buf, 11, 0x1234, 0, NULL, 0) == 0u);
    assert(radio_pkt_encode(buf, sizeof buf, RADIO_PKT_EDIT_START, 0x1234, 0, audio, 1) == 0u);
    assert(radio_pkt_encode(buf, sizeof buf, RADIO_PKT_EDIT_ENABLE, 1, 0, audio, 1) == 0u);
    assert(radio_pkt_encode(buf, sizeof buf, RADIO_PKT_START, 0x1234, 0, audio, 1) == 0u);
    assert(radio_pkt_encode(buf, sizeof buf, RADIO_PKT_AUDIO, 0x1234, 0, audio, 0) == 0u);
    assert(radio_pkt_encode(buf, sizeof buf, RADIO_PKT_AUDIO, 0x1234, 0, NULL, 1) == 0u);
    assert(radio_pkt_encode(buf, 7, RADIO_PKT_AUDIO, 0x1234, 0, audio, 1) == 0u);
    assert(radio_pkt_encode(buf, 8, RADIO_PKT_AUDIO, 0x1234, 0, audio, 1) == 8u);
}

static void test_decode(void)
{
    static const uint8_t raw[] = {0x02, 0x34, 0x12, 0x01, 0x00, 0x00, 0x00, 0xAA, 0xBB};
    static const uint8_t shortpkt[] = {0x02, 0x34, 0x12, 0x01, 0x00, 0x00};
    static const uint8_t badtype[] = {0x0B, 0x34, 0x12, 0x00, 0x00, 0x00, 0x00};
    static const uint8_t zero_session[] = {0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00};
    static const uint8_t start_payload[] = {0x01, 0x34, 0x12, 0x00, 0x00, 0x00, 0x00, 0x11};
    static const uint8_t empty_audio[] = {0x02, 0x34, 0x12, 0x00, 0x00, 0x00, 0x00};
    radio_pkt_t p;

    assert(radio_pkt_decode(raw, sizeof raw, &p));
    assert(p.type == RADIO_PKT_AUDIO);
    assert(p.session == 0x1234);
    assert(p.seq == 1u);
    assert(p.payload_len == 2u);
    assert(p.payload[0] == 0xAA && p.payload[1] == 0xBB);

    assert(!radio_pkt_decode(shortpkt, sizeof shortpkt, &p));
    assert(!radio_pkt_decode(badtype, sizeof badtype, &p));
    assert(!radio_pkt_decode(zero_session, sizeof zero_session, &p));
    assert(!radio_pkt_decode(start_payload, sizeof start_payload, &p));
    assert(!radio_pkt_decode(empty_audio, sizeof empty_audio, &p));
    assert(!radio_pkt_decode(NULL, 7, &p));

    static const uint8_t cancel[] = {0x04, 0x34, 0x12, 0x00, 0x00, 0x00, 0x00};
    assert(radio_pkt_decode(cancel, sizeof cancel, &p));
    assert(p.type == RADIO_PKT_CANCEL);
    assert(p.payload_len == 0u);

    static const uint8_t edit_start[] = {0x09, 0x34, 0x12, 0x00, 0x00, 0x00, 0x00};
    assert(radio_pkt_decode(edit_start, sizeof edit_start, &p));
    assert(p.type == RADIO_PKT_EDIT_START);
    assert(p.payload_len == 0u);
    static const uint8_t edit_enable[] = {0x0A, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00};
    assert(radio_pkt_decode(edit_enable, sizeof edit_enable, &p));
    assert(p.type == RADIO_PKT_EDIT_ENABLE);
    assert(p.session == 1u && p.seq == 0u && p.payload_len == 0u);
    static const uint8_t edit_enable_payload[] = {0x0A, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00};
    assert(!radio_pkt_decode(edit_enable_payload, sizeof edit_enable_payload, &p));
    static const uint8_t edit_start_payload[] = {0x09, 0x34, 0x12, 0x00, 0x00, 0x00, 0x00, 0x11};
    assert(!radio_pkt_decode(edit_start_payload, sizeof edit_start_payload, &p));
}

static void test_start_and_duplicate(void)
{
    radio_session_t s;
    capture_t c;
    memset(&c, 0, sizeof c);
    radio_session_init(&s, 0x1234, cap_tx, &c);

    assert(radio_session_state(&s) == RADIO_SESSION_IDLE);
    assert(radio_session_start(&s, 0));
    assert(c.count == 2u);
    static const uint8_t exp_start[] = {0x01, 0x34, 0x12, 0x00, 0x00, 0x00, 0x00};
    assert(c.pkts[0].len == 7u && memcmp(c.pkts[0].data, exp_start, 7) == 0);
    assert(c.pkts[1].len == 7u && memcmp(c.pkts[1].data, exp_start, 7) == 0);

    assert(!radio_session_start(&s, 0));
    assert(c.count == 2u);
}

static void test_audio_validation(void)
{
    radio_session_t s;
    capture_t c;
    memset(&c, 0, sizeof c);
    radio_session_init(&s, 0x1234, cap_tx, &c);

    uint8_t one = 0x10;
    uint8_t big[RADIO_MAX_AUDIO + 1u];
    memset(big, 0x55, sizeof big);

    assert(!radio_session_audio(&s, &one, 1, 0));

    assert(radio_session_start(&s, 0));
    c.count = 0;

    assert(!radio_session_audio(&s, big, RADIO_MAX_AUDIO + 1u, 0));
    assert(!radio_session_audio(&s, NULL, 1, 0));
    assert(!radio_session_audio(&s, &one, 0, 0));
    assert(c.count == 0u);

    assert(radio_session_audio(&s, big, RADIO_MAX_AUDIO, 0));
    assert(c.count == 1u);
    assert(c.pkts[0].len == RADIO_HEADER_LEN + RADIO_MAX_AUDIO);
    assert(radio_session_next_seq(&s) == 1u);

    assert(!radio_session_tick(&s, 100000u));
    assert(radio_session_state(&s) == RADIO_SESSION_RECORDING);
}

static void test_loss_recovery(void)
{
    radio_session_t s;
    capture_t c;
    memset(&c, 0, sizeof c);
    radio_session_init(&s, 0x1234, cap_tx, &c);

    assert(radio_session_start(&s, 0));
    c.count = 0;

    uint8_t f0 = 0x10;
    uint8_t f1 = 0x11;
    uint8_t f2 = 0x12;
    assert(radio_session_audio(&s, &f0, 1, 0));
    assert(radio_session_audio(&s, &f1, 1, 0));
    assert(radio_session_audio(&s, &f2, 1, 0));
    assert(c.count == 3u);

    radio_pkt_t rp;
    memset(&rp, 0, sizeof rp);
    rp.type = RADIO_PKT_RESEND;
    rp.session = 0x1234;
    rp.seq = 1;

    c.count = 0;
    assert(radio_session_on_packet(&s, &rp, 0));
    assert(c.count == 1u);
    static const uint8_t exp[] = {0x02, 0x34, 0x12, 0x01, 0x00, 0x00, 0x00, 0x11};
    assert(c.pkts[0].len == sizeof exp && memcmp(c.pkts[0].data, exp, sizeof exp) == 0);

    assert(radio_session_on_packet(&s, &rp, 0));
    assert(c.count == 2u);
    assert(radio_session_state(&s) == RADIO_SESSION_RECORDING);
}

static void test_expired_gap(void)
{
    radio_session_t s;
    capture_t c;
    memset(&c, 0, sizeof c);
    radio_session_init(&s, 0x1234, cap_tx, &c);

    assert(radio_session_start(&s, 0));
    c.count = 0;

    uint8_t frame = 0x22;
    for (uint32_t i = 0; i < 40u; i++) {
        assert(radio_session_audio(&s, &frame, 1, 0));
    }
    assert(c.count == 40u);

    radio_pkt_t rp;
    memset(&rp, 0, sizeof rp);
    rp.type = RADIO_PKT_RESEND;
    rp.session = 0x1234;

    c.count = 0;
    rp.seq = 39;
    assert(radio_session_on_packet(&s, &rp, 0));
    assert(c.count == 1u);
    assert(c.pkts[0].len == 8u);
    assert(c.pkts[0].data[0] == 0x02 && c.pkts[0].data[3] == 0x27 && c.pkts[0].data[7] == 0x22);
    assert(radio_session_state(&s) == RADIO_SESSION_RECORDING);

    c.count = 0;
    rp.seq = 0;
    assert(radio_session_on_packet(&s, &rp, 0));
    assert(c.count == 1u);
    static const uint8_t exp_cancel[] = {0x04, 0x34, 0x12, 0x00, 0x00, 0x00, 0x00};
    assert(c.pkts[0].len == 7u && memcmp(c.pkts[0].data, exp_cancel, 7) == 0);
    assert(radio_session_state(&s) == RADIO_SESSION_IDLE);
}

static void test_end_retry_and_timeout(void)
{
    radio_session_t s;
    capture_t c;
    memset(&c, 0, sizeof c);
    radio_session_init(&s, 0x1234, cap_tx, &c);

    assert(radio_session_start(&s, 0));
    c.count = 0;

    uint8_t frame = 0x33;
    assert(radio_session_audio(&s, &frame, 1, 0));
    assert(radio_session_audio(&s, &frame, 1, 0));
    assert(c.count == 2u);

    c.count = 0;
    assert(radio_session_end(&s, 1000));
    assert(c.count == 1u);
    static const uint8_t exp_end[] = {0x03, 0x34, 0x12, 0x02, 0x00, 0x00, 0x00};
    assert(c.pkts[0].len == 7u && memcmp(c.pkts[0].data, exp_end, 7) == 0);
    assert(radio_session_state(&s) == RADIO_SESSION_FINISHING);

    assert(!radio_session_tick(&s, 1249u));

    c.count = 0;
    assert(radio_session_tick(&s, 1250u));
    assert(c.count == 1u);
    assert(c.pkts[0].len == 7u && memcmp(c.pkts[0].data, exp_end, 7) == 0);
    assert(radio_session_state(&s) == RADIO_SESSION_FINISHING);

    assert(radio_session_tick(&s, 5999u));
    assert(radio_session_state(&s) == RADIO_SESSION_FINISHING);

    c.count = 0;
    assert(radio_session_tick(&s, 6000u));
    assert(c.count == 1u);
    static const uint8_t exp_cancel[] = {0x04, 0x34, 0x12, 0x00, 0x00, 0x00, 0x00};
    assert(c.pkts[0].len == 7u && memcmp(c.pkts[0].data, exp_cancel, 7) == 0);
    assert(radio_session_state(&s) == RADIO_SESSION_IDLE);
}

static void test_done_and_stale(void)
{
    radio_session_t s;
    capture_t c;
    memset(&c, 0, sizeof c);
    radio_session_init(&s, 0x1234, cap_tx, &c);

    assert(radio_session_start(&s, 0));
    uint8_t frame = 0x44;
    assert(radio_session_audio(&s, &frame, 1, 0));
    assert(radio_session_end(&s, 0));
    assert(radio_session_state(&s) == RADIO_SESSION_FINISHING);

    radio_pkt_t pkt;
    memset(&pkt, 0, sizeof pkt);
    pkt.type = RADIO_PKT_RESEND;
    pkt.session = 0x9999;
    pkt.seq = 0;
    c.count = 0;
    assert(!radio_session_on_packet(&s, &pkt, 0));
    assert(c.count == 0u);

    memset(&pkt, 0, sizeof pkt);
    pkt.type = RADIO_PKT_DONE;
    pkt.session = 0x1234;
    pkt.seq = 5;
    assert(!radio_session_on_packet(&s, &pkt, 0));
    assert(radio_session_state(&s) == RADIO_SESSION_FINISHING);

    pkt.seq = 1;
    assert(radio_session_on_packet(&s, &pkt, 0));
    assert(radio_session_state(&s) == RADIO_SESSION_IDLE);

    assert(!radio_session_on_packet(&s, &pkt, 0));
    assert(radio_session_state(&s) == RADIO_SESSION_IDLE);
}

static void test_cancel(void)
{
    radio_session_t s;
    capture_t c;
    memset(&c, 0, sizeof c);
    radio_session_init(&s, 0x1234, cap_tx, &c);

    assert(radio_session_start(&s, 0));
    c.count = 0;
    radio_session_cancel(&s, 0);
    assert(c.count == 1u);
    static const uint8_t exp_cancel[] = {0x04, 0x34, 0x12, 0x00, 0x00, 0x00, 0x00};
    assert(c.pkts[0].len == 7u && memcmp(c.pkts[0].data, exp_cancel, 7) == 0);
    assert(radio_session_state(&s) == RADIO_SESSION_IDLE);

    c.count = 0;
    radio_session_cancel(&s, 0);
    assert(c.count == 0u);

    assert(radio_session_start(&s, 0));
    c.count = 0;
    radio_pkt_t pkt;
    memset(&pkt, 0, sizeof pkt);
    pkt.type = RADIO_PKT_CANCEL;
    pkt.session = 0x1234;
    assert(radio_session_on_packet(&s, &pkt, 0));
    assert(radio_session_state(&s) == RADIO_SESSION_IDLE);
    assert(c.count == 0u);
}

static void test_ignored_control_and_finishing_resend(void)
{
    radio_session_t s;
    capture_t c;
    memset(&c, 0, sizeof c);
    radio_session_init(&s, 0x1234, cap_tx, &c);

    assert(radio_session_start(&s, 0));
    uint8_t frame = 0x55;
    assert(radio_session_audio(&s, &frame, 1, 0));
    assert(radio_session_end(&s, 100));
    c.count = 0;

    radio_pkt_t pkt;
    memset(&pkt, 0, sizeof pkt);
    pkt.session = 0x1234;
    pkt.type = RADIO_PKT_START;
    assert(!radio_session_on_packet(&s, &pkt, 100));

    pkt.type = RADIO_PKT_AUDIO;
    pkt.seq = 0;
    pkt.payload = &frame;
    pkt.payload_len = 1;
    assert(!radio_session_on_packet(&s, &pkt, 100));

    pkt.type = RADIO_PKT_END;
    pkt.seq = 1;
    pkt.payload = NULL;
    pkt.payload_len = 0;
    assert(!radio_session_on_packet(&s, &pkt, 100));
    assert(c.count == 0u);
    assert(radio_session_state(&s) == RADIO_SESSION_FINISHING);

    memset(&pkt, 0, sizeof pkt);
    pkt.session = 0x1234;
    pkt.type = RADIO_PKT_RESEND;
    pkt.seq = 0;
    assert(radio_session_on_packet(&s, &pkt, 100));
    assert(c.count == 1u);
    static const uint8_t exp_audio[] = {0x02, 0x34, 0x12, 0x00, 0x00, 0x00, 0x00, 0x55};
    assert(c.pkts[0].len == sizeof exp_audio && memcmp(c.pkts[0].data, exp_audio, sizeof exp_audio) == 0);
    assert(radio_session_state(&s) == RADIO_SESSION_FINISHING);

    c.count = 0;
    pkt.seq = 5;
    assert(radio_session_on_packet(&s, &pkt, 100));
    assert(c.count == 1u);
    static const uint8_t exp_cancel[] = {0x04, 0x34, 0x12, 0x00, 0x00, 0x00, 0x00};
    assert(c.pkts[0].len == 7u && memcmp(c.pkts[0].data, exp_cancel, 7) == 0);
    assert(radio_session_state(&s) == RADIO_SESSION_IDLE);
}

static hosts_addr_t mk_addr(uint8_t type, uint8_t seed)
{
    hosts_addr_t a;
    a.type = type;
    for (int i = 0; i < 6; i++) {
        a.val[i] = (uint8_t)(seed + (uint8_t)i);
    }
    return a;
}

static void test_hosts_reconcile(void)
{
    hosts_table_t t;
    hosts_init(&t);
    assert(t.active == -1);
    assert(t.clock == 0u);
    assert(hosts_count(&t) == 0u);
    assert(hosts_is_empty(&t));
    assert(hosts_active_slot(&t) == NULL);

    hosts_addr_t a = mk_addr(1, 0x10);
    hosts_addr_t b = mk_addr(1, 0x20);
    hosts_addr_t c = mk_addr(0, 0x30);
    hosts_addr_t bonds[2] = {a, b};
    hosts_reconcile(&t, bonds, 2);
    assert(hosts_count(&t) == 2u);
    assert(hosts_find(&t, &a) == 0);
    assert(hosts_find(&t, &b) == 1);
    assert(hosts_find(&t, &c) == -1);
    assert(strcmp(t.slot[0].name, "Computer 1") == 0);
    assert(strcmp(t.slot[1].name, "Computer 2") == 0);
    assert(t.slot[0].used && t.slot[1].used && !t.slot[2].used);
    assert(t.active >= 0 && t.slot[t.active].used);
    assert(hosts_active_slot(&t) != NULL);

    hosts_table_t copy = t;
    hosts_reconcile(&t, bonds, 2);
    assert(memcmp(&t, &copy, sizeof t) == 0);
    hosts_reconcile(&t, bonds, 2);
    assert(memcmp(&t, &copy, sizeof t) == 0);

    hosts_addr_t only_b[1] = {b};
    hosts_reconcile(&t, only_b, 1);
    assert(hosts_count(&t) == 1u);
    assert(hosts_find(&t, &a) < 0);
    assert(hosts_find(&t, &b) == 1);
    assert(t.active == 1);

    hosts_addr_t only_a[1] = {a};
    hosts_reconcile(&t, only_a, 1);
    assert(hosts_count(&t) == 1u);
    assert(hosts_find(&t, &a) == 0);
    assert(t.active == 0);
    assert(strcmp(t.slot[0].name, "Computer 1") == 0);

    t.active = 2;
    hosts_reconcile(&t, only_a, 1);
    assert(t.active == 0);
    t.active = -1;
    hosts_reconcile(&t, only_a, 1);
    assert(t.active == 0);
    t.active = 100;
    hosts_reconcile(&t, only_a, 1);
    assert(t.active == 0);

    hosts_reconcile(&t, NULL, 0);
    assert(hosts_is_empty(&t));
    assert(t.active == -1);

    hosts_addr_t three[3] = {a, b, c};
    hosts_reconcile(&t, three, 3);
    assert(hosts_count(&t) == 3u);
    assert(strcmp(t.slot[2].name, "Computer 3") == 0);
    hosts_addr_t d = mk_addr(1, 0x40);
    hosts_addr_t four[4] = {a, b, c, d};
    hosts_reconcile(&t, four, 4);
    assert(hosts_count(&t) == 3u);
    assert(hosts_find(&t, &d) < 0);
    hosts_table_t full = t;
    hosts_reconcile(&t, four, 4);
    assert(memcmp(&t, &full, sizeof t) == 0);
}

static void test_hosts_lru_and_select(void)
{
    hosts_table_t t;
    hosts_init(&t);
    hosts_addr_t a = mk_addr(1, 0x10);
    hosts_addr_t b = mk_addr(1, 0x20);
    hosts_addr_t c = mk_addr(1, 0x30);
    hosts_addr_t bonds[3] = {a, b, c};
    hosts_reconcile(&t, bonds, 3);
    assert(t.slot[0].last_used < t.slot[1].last_used);
    assert(t.slot[1].last_used < t.slot[2].last_used);

    bool evict = false;
    hosts_addr_t ev;
    memset(&ev, 0, sizeof ev);
    int idx = hosts_choose_slot(&t, &evict, &ev);
    assert(idx == 0);
    assert(evict);
    assert(hosts_addr_eq(&ev, &a));

    uint32_t clock_before = t.clock;
    assert(hosts_select(&t, 0));
    assert(t.active == 0);
    assert(t.clock == clock_before + 1u);
    assert(t.slot[0].last_used == t.clock);
    assert(hosts_select(&t, 2));
    assert(t.active == 2);
    assert(t.slot[2].last_used == t.clock);
    assert(!hosts_select(&t, 3));

    evict = false;
    idx = hosts_choose_slot(&t, &evict, &ev);
    assert(evict);
    assert(idx == 1);
    assert(hosts_addr_eq(&ev, &b));

    assert(hosts_select(&t, 1));
    assert(t.slot[1].last_used == t.clock);
    assert(hosts_select(&t, 0));
    assert(t.slot[0].last_used == t.clock);
    evict = false;
    idx = hosts_choose_slot(&t, &evict, &ev);
    assert(evict);
    assert(idx == 2);
    assert(hosts_addr_eq(&ev, &c));

    hosts_table_t one;
    hosts_init(&one);
    hosts_addr_t oneb[1] = {a};
    hosts_reconcile(&one, oneb, 1);
    evict = true;
    memset(&ev, 0x55, sizeof ev);
    idx = hosts_choose_slot(&one, &evict, &ev);
    assert(idx == 1);
    assert(!evict);

    assert(hosts_adopt(&one, idx, &b));
    assert(one.active == 1);
    assert(one.slot[1].used);
    assert(hosts_addr_eq(&one.slot[1].addr, &b));
    assert(strcmp(one.slot[1].name, "Computer 2") == 0);
    assert(!hosts_adopt(&one, -1, &b));
    assert(!hosts_adopt(&one, RADIO_MAX_HOSTS, &b));
    assert(!hosts_adopt(&one, 0, NULL));

    radio_host_t out[3];
    size_t n = hosts_list(&one, out, 3);
    assert(n == 2u);
    assert(out[0].active == false);
    assert(out[1].active == true);
    assert(strcmp(out[1].name, "Computer 2") == 0);
    assert(hosts_list(&one, out, 1) == 1u);
    assert(hosts_list(&one, NULL, 3) == 0u);

    hosts_table_t gap;
    hosts_init(&gap);
    assert(hosts_adopt(&gap, 1, &a));
    assert(hosts_adopt(&gap, 2, &b));
    assert(hosts_select(&gap, 0));
    assert(gap.active == 1);
    assert(hosts_select(&gap, 1));
    assert(gap.active == 2);
    assert(hosts_select(&gap, 2) == false);
}

static void test_hosts_set_name(void)
{
    hosts_table_t t;
    hosts_init(&t);
    hosts_addr_t a = mk_addr(1, 0x10);
    hosts_addr_t one[1] = {a};
    hosts_reconcile(&t, one, 1);
    uint8_t buf[64];

    assert(hosts_set_name(&t, 0, (const uint8_t *)"Desk", 4));
    assert(strcmp(t.slot[0].name, "Desk") == 0);
    assert(!hosts_set_name(&t, 0, (const uint8_t *)"", 0));
    static const uint8_t xname[] = {'x'};
    assert(!hosts_set_name(&t, 0, NULL, 3));
    assert(hosts_set_name(&t, 0, xname, 1));
    assert(!hosts_set_name(&t, 1, xname, 1));
    assert(!hosts_set_name(&t, -1, xname, 1));
    assert(strcmp(t.slot[0].name, "x") == 0);

    static const uint8_t ctrl[] = {'A', '\t', 'B', '\n', 0x7f, 'C', 0xC2, 0x85, 'D'};
    assert(hosts_set_name(&t, 0, ctrl, sizeof ctrl));
    assert(strcmp(t.slot[0].name, "ABCD") == 0);

    static const uint8_t only_ctrl[] = {'\0', '\r', '\n'};
    assert(!hosts_set_name(&t, 0, only_ctrl, sizeof only_ctrl));
    assert(strcmp(t.slot[0].name, "ABCD") == 0);

    memset(buf, 'a', 17);
    buf[17] = 0xE2;
    buf[18] = 0x82;
    buf[19] = 0xAC;
    assert(hosts_set_name(&t, 0, buf, 20));
    assert(strlen(t.slot[0].name) == 20u);
    assert(memcmp(t.slot[0].name, buf, 20) == 0);

    memset(buf, 'a', 18);
    buf[18] = 0xE2;
    buf[19] = 0x82;
    buf[20] = 0xAC;
    assert(hosts_set_name(&t, 0, buf, 21));
    assert(strlen(t.slot[0].name) == 18u);
    assert(memcmp(t.slot[0].name, buf, 18) == 0);
    assert(t.slot[0].name[18] == '\0');

    memset(buf, 'a', 19);
    buf[19] = 0xC3;
    buf[20] = 0xA9;
    assert(hosts_set_name(&t, 0, buf, 21));
    assert(strlen(t.slot[0].name) == 19u);

    static const uint8_t cont[] = {0x80};
    static const uint8_t overlong[] = {0xC0, 0xAF};
    static const uint8_t surrogate[] = {0xED, 0xA0, 0x80};
    static const uint8_t trunc[] = {0xE2, 0x82};
    static const uint8_t too_big[] = {0xF5, 0x80, 0x80, 0x80};
    static const uint8_t ff[] = {0xFF};
    assert(!hosts_set_name(&t, 0, cont, sizeof cont));
    assert(!hosts_set_name(&t, 0, overlong, sizeof overlong));
    assert(!hosts_set_name(&t, 0, surrogate, sizeof surrogate));
    assert(!hosts_set_name(&t, 0, trunc, sizeof trunc));
    assert(!hosts_set_name(&t, 0, too_big, sizeof too_big));
    assert(!hosts_set_name(&t, 0, ff, sizeof ff));
    assert(strlen(t.slot[0].name) == 19u);
}

static void test_hosts_utf8_null(void)
{
    uint32_t cp = 0;
    size_t pos = 0;
    const uint8_t ch = 'A';
    assert(!hosts_utf8_next(NULL, 1, &pos, &cp));
    assert(!hosts_utf8_next(&ch, 1, NULL, &cp));
    assert(!hosts_utf8_next(&ch, 1, &pos, NULL));
    assert(hosts_utf8_next(&ch, 1, &pos, &cp));
    assert(cp == 'A' && pos == 1u);
}

static void test_hosts_blob(void)
{
    hosts_table_t t;
    hosts_init(&t);
    hosts_addr_t a = mk_addr(1, 0x10);
    hosts_addr_t b = mk_addr(1, 0x20);
    hosts_addr_t bonds[2] = {a, b};
    hosts_reconcile(&t, bonds, 2);
    static const uint8_t office[] = "Office PC";
    assert(hosts_set_name(&t, 0, office, 9));
    assert(hosts_select(&t, 0));

    uint8_t blob[HOSTS_BLOB_SIZE];
    size_t len = 0;
    assert(!hosts_serialize(&t, blob, sizeof blob - 1u, &len));
    assert(hosts_serialize(&t, blob, sizeof blob, &len));
    assert(len == HOSTS_BLOB_SIZE);
    assert(blob[0] == HOSTS_BLOB_VERSION);

    hosts_table_t r;
    hosts_init(&r);
    assert(hosts_deserialize(&r, blob, len));
    assert(memcmp(&r, &t, sizeof t) == 0);

    hosts_table_t untouched = r;
    assert(!hosts_deserialize(&r, blob, len - 1u));
    assert(memcmp(&r, &untouched, sizeof r) == 0);
    uint8_t big[HOSTS_BLOB_SIZE + 1u];
    memcpy(big, blob, sizeof blob);
    big[HOSTS_BLOB_SIZE] = 0;
    assert(!hosts_deserialize(&r, big, sizeof big));
    assert(memcmp(&r, &untouched, sizeof r) == 0);

    uint8_t bad[HOSTS_BLOB_SIZE];
    memcpy(bad, blob, sizeof bad);
    bad[HOSTS_BLOB_SIZE / 2u] ^= 0x01u;
    assert(!hosts_deserialize(&r, bad, sizeof bad));
    assert(memcmp(&r, &untouched, sizeof r) == 0);

    memcpy(bad, blob, sizeof bad);
    bad[0] = (uint8_t)(HOSTS_BLOB_VERSION + 1u);
    assert(!hosts_deserialize(&r, bad, sizeof bad));
    assert(memcmp(&r, &untouched, sizeof r) == 0);

    assert(!hosts_deserialize(&r, NULL, HOSTS_BLOB_SIZE));
    assert(!hosts_deserialize(NULL, blob, len));

    hosts_table_t empty;
    hosts_init(&empty);
    assert(hosts_serialize(&empty, blob, sizeof blob, &len));
    assert(hosts_deserialize(&r, blob, len));
    assert(r.active == -1);
    assert(hosts_count(&r) == 0u);
}

static void test_core_hello(void)
{
    uint8_t buf[32];
    static const uint8_t name[] = "Desk";
    size_t n = radio_pkt_encode(buf, sizeof buf, RADIO_PKT_HELLO, 1, 2, name, 4);
    assert(n == RADIO_HEADER_LEN + 4u);
    radio_pkt_t p;
    assert(radio_pkt_decode(buf, n, &p));
    assert(p.type == RADIO_PKT_HELLO);
    assert(p.payload_len == 4u);
    assert(memcmp(p.payload, name, 4) == 0);
    assert(radio_hello_valid(&p));

    static const uint8_t twenty[20] = "12345678901234567890";
    assert(radio_pkt_encode(buf, sizeof buf, RADIO_PKT_HELLO, 1, 2,
                            twenty, 20) == RADIO_HEADER_LEN + 20u);
    assert(radio_pkt_encode(buf, sizeof buf, RADIO_PKT_HELLO, 1, 2, name, 0) == 0u);
    uint8_t big[21];
    memset(big, 'x', sizeof big);
    assert(radio_pkt_encode(buf, sizeof buf, RADIO_PKT_HELLO, 1, 2, big, 21) == 0u);
    assert(radio_pkt_encode(buf, sizeof buf, RADIO_PKT_STATUS, 1, 0, name, 1) == 0u);
    assert(radio_pkt_encode(buf, sizeof buf, RADIO_PKT_STATUS, 1, 0, NULL, 0)
           == RADIO_HEADER_LEN);

    uint8_t raw[32];
    size_t hn = radio_pkt_encode(raw, sizeof raw, RADIO_PKT_HELLO, 1, 2, name, 4);
    assert(hn == RADIO_HEADER_LEN + 4u);
    radio_pkt_t badp;
    assert(!radio_pkt_decode(raw, RADIO_HEADER_LEN, &badp));

    uint8_t raw21[32];
    raw21[0] = RADIO_PKT_HELLO;
    raw21[1] = 1;
    raw21[2] = 0;
    raw21[3] = 2;
    raw21[4] = 0;
    raw21[5] = 0;
    raw21[6] = 0;
    memset(raw21 + 7, 'x', 21);
    assert(!radio_pkt_decode(raw21, 28, &badp));

    radio_pkt_t hp;
    memset(&hp, 0, sizeof hp);
    hp.type = RADIO_PKT_HELLO;
    hp.session = 1;
    hp.seq = 2;
    hp.payload = name;
    hp.payload_len = 4;
    assert(radio_hello_valid(&hp));
    hp.seq = 1;
    assert(!radio_hello_valid(&hp));
    hp.seq = 3;
    assert(!radio_hello_valid(&hp));
    hp.seq = 2;
    hp.session = 2;
    assert(!radio_hello_valid(&hp));
    hp.session = 1;
    hp.payload_len = 0;
    assert(!radio_hello_valid(&hp));
    hp.payload_len = 21;
    assert(!radio_hello_valid(&hp));
    hp.payload_len = 1;
    hp.type = RADIO_PKT_STATUS;
    assert(!radio_hello_valid(&hp));
    assert(!radio_hello_valid(NULL));

    radio_session_t s;
    radio_session_init(&s, 0x1234, NULL, NULL);
    hp.type = RADIO_PKT_HELLO;
    hp.seq = 2;
    hp.payload_len = 4;
    assert(radio_session_on_packet(&s, &hp, 0));
    hp.seq = 4;
    assert(!radio_session_on_packet(&s, &hp, 0));
}

static void make_status(radio_pkt_t *p, uint16_t session, uint8_t code, uint32_t value)
{
    memset(p, 0, sizeof *p);
    p->type = RADIO_PKT_STATUS;
    p->session = session;
    p->seq = ((uint32_t)code << 24) | (value & 0x00FFFFFFu);
    p->payload = NULL;
    p->payload_len = 0;
}

static void test_core_status(void)
{
    radio_session_t s;
    radio_session_init(&s, 0x1111, NULL, NULL);
    radio_pkt_t p;
    make_status(&p, 0x1111, RADIO_RESULT_TYPED, 42);
    assert(!radio_session_on_packet(&s, &p, 0));
    radio_result_t r = radio_session_result(&s);
    assert(r.kind == RADIO_RESULT_NONE && r.value == 0u && r.serial == 0u);

    static const uint8_t wire[] = {0x08, 0x34, 0x12, 0xAC, 0x04, 0x00, 0x02};
    radio_pkt_t dp;
    assert(radio_pkt_decode(wire, sizeof wire, &dp));
    assert(dp.type == RADIO_PKT_STATUS);
    assert(dp.session == 0x1234u);
    assert(dp.seq == 0x020004ACu);
    assert(dp.payload_len == 0u);
    static const uint8_t wire_payload[] = {0x08, 0x34, 0x12, 0xAC, 0x04, 0x00, 0x02, 0x00};
    assert(!radio_pkt_decode(wire_payload, sizeof wire_payload, &dp));

    radio_session_init(&s, 0x1234, NULL, NULL);
    assert(radio_session_start(&s, 0));
    r = radio_session_result(&s);
    assert(r.kind == RADIO_RESULT_NONE && r.serial == 0u);

    assert(radio_session_on_packet(&s, &dp, 0));
    r = radio_session_result(&s);
    assert(r.kind == RADIO_RESULT_TYPED && r.value == 1196u && r.serial == 1u);

    make_status(&p, 0x1234, RADIO_RESULT_TRANSCRIBING, 0);
    assert(radio_session_on_packet(&s, &p, 0));
    r = radio_session_result(&s);
    assert(r.kind == RADIO_RESULT_TRANSCRIBING && r.value == 0u && r.serial == 2u);

    make_status(&p, 0x9999, RADIO_RESULT_FAILED, 3);
    assert(!radio_session_on_packet(&s, &p, 0));
    r = radio_session_result(&s);
    assert(r.kind == RADIO_RESULT_TRANSCRIBING && r.serial == 2u);

    make_status(&p, 0x1234, RADIO_RESULT_FAILED, 3);
    assert(radio_session_on_packet(&s, &p, 0));
    r = radio_session_result(&s);
    assert(r.kind == RADIO_RESULT_FAILED && r.value == 3u && r.serial == 3u);

    make_status(&p, 0x1234, 0, 0);
    assert(!radio_session_on_packet(&s, &p, 0));
    make_status(&p, 0x1234, 5, 0);
    assert(!radio_session_on_packet(&s, &p, 0));
    make_status(&p, 0x1234, RADIO_RESULT_FAILED, 0);
    assert(!radio_session_on_packet(&s, &p, 0));
    make_status(&p, 0x1234, RADIO_RESULT_FAILED, 8);
    assert(!radio_session_on_packet(&s, &p, 0));
    r = radio_session_result(&s);
    assert(r.serial == 3u);

    radio_session_reinit(&s, 0x1235, NULL, NULL);
    r = radio_session_result(&s);
    assert(r.kind == RADIO_RESULT_FAILED && r.serial == 3u);
    assert(radio_session_start(&s, 0));
    r = radio_session_result(&s);
    assert(r.kind == RADIO_RESULT_NONE && r.value == 0u && r.serial == 3u);

    make_status(&p, 0x1234, RADIO_RESULT_TYPED, 1);
    assert(!radio_session_on_packet(&s, &p, 0));
    make_status(&p, 0x1235, RADIO_RESULT_TYPED, 7);
    assert(radio_session_on_packet(&s, &p, 0));
    r = radio_session_result(&s);
    assert(r.kind == RADIO_RESULT_TYPED && r.value == 7u && r.serial == 4u);

    radio_session_reinit(&s, 0x1236, NULL, NULL);
    make_status(&p, 0x1235, RADIO_RESULT_SENT, 0);
    assert(radio_session_on_packet(&s, &p, 0));
    r = radio_session_result(&s);
    assert(r.kind == RADIO_RESULT_SENT && r.serial == 5u);
}

static void test_serial_across_sessions(void)
{
    radio_session_t s;
    radio_pkt_t p;
    radio_session_init(&s, 0x0200, NULL, NULL);
    assert(radio_session_start(&s, 0));
    make_status(&p, 0x0200, RADIO_RESULT_TYPED, 5);
    assert(radio_session_on_packet(&s, &p, 0));
    radio_result_t r = radio_session_result(&s);
    assert(r.kind == RADIO_RESULT_TYPED && r.value == 5u && r.serial == 1u);

    radio_session_reinit(&s, 0x0201, NULL, NULL);
    assert(radio_session_start(&s, 0));
    r = radio_session_result(&s);
    assert(r.kind == RADIO_RESULT_NONE && r.value == 0u && r.serial == 1u);

    make_status(&p, 0x0200, RADIO_RESULT_SENT, 0);
    assert(!radio_session_on_packet(&s, &p, 0));
    r = radio_session_result(&s);
    assert(r.kind == RADIO_RESULT_NONE && r.serial == 1u);

    make_status(&p, 0x0201, RADIO_RESULT_SENT, 0);
    assert(radio_session_on_packet(&s, &p, 0));
    r = radio_session_result(&s);
    assert(r.kind == RADIO_RESULT_SENT && r.serial == 2u);
}

static void test_edit_session_packets(void)
{
    static const uint8_t exp_edit_start[] = {0x09, 0x34, 0x12, 0x00, 0x00, 0x00, 0x00};
    static const uint8_t exp_start[] = {0x01, 0x35, 0x12, 0x00, 0x00, 0x00, 0x00};
    static const uint8_t exp_audio[] = {0x02, 0x34, 0x12, 0x00, 0x00, 0x00, 0x00, 0x66};
    static const uint8_t exp_end[] = {0x03, 0x34, 0x12, 0x01, 0x00, 0x00, 0x00};
    uint8_t frame = 0x66;
    radio_session_t s;
    capture_t c;
    memset(&c, 0, sizeof c);
    radio_session_init(&s, 0x1234, cap_tx, &c);
    assert(!radio_session_is_edit(&s));

    assert(radio_session_start_edit(&s, 0));
    assert(c.count == 2u);
    assert(radio_session_is_edit(&s));
    assert(c.pkts[0].len == 7u && memcmp(c.pkts[0].data, exp_edit_start, 7) == 0);
    assert(c.pkts[1].len == 7u && memcmp(c.pkts[1].data, exp_edit_start, 7) == 0);
    assert(!radio_session_start_edit(&s, 0));
    assert(!radio_session_start(&s, 0));
    assert(c.count == 2u);

    c.count = 0;
    assert(radio_session_audio(&s, &frame, 1, 0));
    assert(c.pkts[0].len == sizeof exp_audio && memcmp(c.pkts[0].data, exp_audio, sizeof exp_audio) == 0);
    assert(radio_session_end(&s, 100));
    assert(c.count == 2u);
    assert(c.pkts[1].len == sizeof exp_end && memcmp(c.pkts[1].data, exp_end, sizeof exp_end) == 0);
    assert(radio_session_is_edit(&s));

    radio_pkt_t done;
    memset(&done, 0, sizeof done);
    done.type = RADIO_PKT_DONE;
    done.session = 0x1234;
    done.seq = 1;
    assert(radio_session_on_packet(&s, &done, 100));
    assert(radio_session_state(&s) == RADIO_SESSION_IDLE);

    radio_session_reinit(&s, 0x1235, cap_tx, &c);
    assert(!radio_session_is_edit(&s));
    c.count = 0;
    assert(radio_session_start(&s, 0));
    assert(c.count == 2u);
    assert(!radio_session_is_edit(&s));
    assert(c.pkts[0].len == 7u && memcmp(c.pkts[0].data, exp_start, 7) == 0);
    assert(c.pkts[1].len == 7u && memcmp(c.pkts[1].data, exp_start, 7) == 0);
    assert(!radio_session_is_edit(NULL));
}

static void test_edit_gate_requires_hello_and_resets(void)
{
    radio_edit_gate_t gate;
    radio_pkt_t p;
    static const uint8_t name[] = "Desk";

    radio_edit_gate_init(&gate);
    assert(!radio_edit_gate_enabled(&gate));
    memset(&p, 0, sizeof p);
    p.type = RADIO_PKT_EDIT_ENABLE;
    p.session = 1;
    p.seq = 0;
    assert(radio_edit_enable_valid(&p));
    assert(!radio_edit_gate_on_packet(&gate, &p));
    assert(!radio_edit_gate_enabled(&gate));

    memset(&p, 0, sizeof p);
    p.type = RADIO_PKT_HELLO;
    p.session = 1;
    p.seq = 2;
    p.payload = name;
    p.payload_len = 4;
    assert(radio_edit_gate_on_packet(&gate, &p));

    memset(&p, 0, sizeof p);
    p.type = RADIO_PKT_EDIT_ENABLE;
    p.session = 2;
    p.seq = 0;
    assert(!radio_edit_gate_on_packet(&gate, &p));
    p.session = 1;
    p.seq = 1;
    assert(!radio_edit_gate_on_packet(&gate, &p));
    p.seq = 0;
    p.payload = name;
    p.payload_len = 1;
    assert(!radio_edit_gate_on_packet(&gate, &p));
    assert(!radio_edit_enable_valid(&p));
    p.payload = NULL;
    p.payload_len = 0;
    assert(radio_edit_enable_valid(&p));
    assert(!radio_edit_gate_enabled(&gate));
    assert(radio_edit_gate_on_packet(&gate, &p));
    assert(radio_edit_gate_enabled(&gate));

    radio_edit_gate_reset(&gate);
    assert(!radio_edit_gate_enabled(&gate));
    assert(!radio_edit_gate_on_packet(&gate, &p));
    assert(!radio_edit_gate_enabled(&gate));

    memset(&p, 0, sizeof p);
    p.type = RADIO_PKT_HELLO;
    p.session = 2;
    p.seq = 2;
    p.payload = name;
    p.payload_len = 4;
    assert(!radio_edit_gate_on_packet(&gate, &p));
    p.session = 1;
    assert(radio_edit_gate_on_packet(&gate, &p));
    p.type = RADIO_PKT_EDIT_ENABLE;
    p.seq = 0;
    p.payload = NULL;
    p.payload_len = 0;
    assert(radio_edit_gate_on_packet(&gate, &p));
    assert(radio_edit_gate_enabled(&gate));

    radio_edit_gate_reset(NULL);
    radio_edit_gate_init(NULL);
    assert(!radio_edit_gate_on_packet(NULL, &p));
    assert(!radio_edit_gate_on_packet(&gate, NULL));
    assert(!radio_edit_gate_enabled(NULL));
    assert(!radio_edit_enable_valid(NULL));
}

static void test_edit_statuses(void)
{
    radio_session_t s;
    radio_pkt_t p;
    radio_session_init(&s, 0x1234, NULL, NULL);
    assert(radio_session_start_edit(&s, 0));

    static const uint8_t wire_editing[] = {0x08, 0x34, 0x12, 0x00, 0x00, 0x00, 0x06};
    radio_pkt_t dp;
    assert(radio_pkt_decode(wire_editing, sizeof wire_editing, &dp));
    assert(radio_session_on_packet(&s, &dp, 0));
    radio_result_t r = radio_session_result(&s);
    assert(r.kind == RADIO_RESULT_EDITING && r.value == 0u && r.serial == 1u);

    make_status(&p, 0x1234, RADIO_RESULT_UPDATED, 12);
    assert(radio_session_on_packet(&s, &p, 0));
    r = radio_session_result(&s);
    assert(r.kind == RADIO_RESULT_UPDATED && r.value == 12u && r.serial == 2u);

    make_status(&p, 0x9999, RADIO_RESULT_EDIT_FAILED, 7);
    assert(!radio_session_on_packet(&s, &p, 0));
    make_status(&p, 0x1234, RADIO_RESULT_SELECT_TEXT, 0);
    assert(radio_session_on_packet(&s, &p, 0));
    make_status(&p, 0x1234, RADIO_RESULT_EDIT_FAILED, 7);
    assert(radio_session_on_packet(&s, &p, 0));
    make_status(&p, 0x1234, RADIO_RESULT_READY_TO_COPY, 0);
    assert(radio_session_on_packet(&s, &p, 0));
    r = radio_session_result(&s);
    assert(r.kind == RADIO_RESULT_READY_TO_COPY && r.serial == 5u);

    make_status(&p, 0x1234, 5, 0);
    assert(!radio_session_on_packet(&s, &p, 0));
    make_status(&p, 0x1234, RADIO_RESULT_ANSWERED, 0);
    assert(radio_session_on_packet(&s, &p, 0));
    r = radio_session_result(&s);
    assert(r.kind == RADIO_RESULT_ANSWERED && r.value == 0u && r.serial == 6u);
    make_status(&p, 0x1234, RADIO_RESULT_ANSWERED, 0xFFFFFFu);
    assert(radio_session_on_packet(&s, &p, 0));
    r = radio_session_result(&s);
    assert(r.kind == RADIO_RESULT_ANSWERED && r.value == 0xFFFFFFu && r.serial == 7u);
    make_status(&p, 0x1234, RADIO_RESULT_EDITING, 1);
    assert(!radio_session_on_packet(&s, &p, 0));
    make_status(&p, 0x1234, RADIO_RESULT_SELECT_TEXT, 1);
    assert(!radio_session_on_packet(&s, &p, 0));
    make_status(&p, 0x1234, RADIO_RESULT_READY_TO_COPY, 1);
    assert(!radio_session_on_packet(&s, &p, 0));
    make_status(&p, 0x1234, RADIO_RESULT_EDIT_FAILED, 8);
    assert(!radio_session_on_packet(&s, &p, 0));
    make_status(&p, 0x1234, RADIO_RESULT_EDIT_FAILED, 0);
    assert(radio_session_on_packet(&s, &p, 0));
    r = radio_session_result(&s);
    assert(r.kind == RADIO_RESULT_EDIT_FAILED && r.value == 0u && r.serial == 8u);
    make_status(&p, 0x1234, RADIO_RESULT_EDITING, 0);
    p.payload_len = 1;
    assert(!radio_session_on_packet(&s, &p, 0));
    r = radio_session_result(&s);
    assert(r.serial == 8u);

    assert(RADIO_RESULT_EDITING == 6);
    assert(RADIO_RESULT_UPDATED == 7);
    assert(RADIO_RESULT_SELECT_TEXT_FIRST == 8);
    assert(RADIO_RESULT_EDIT_FAILED == 9);
    assert(RADIO_RESULT_EDIT_READY_TO_COPY == 10);
    assert(RADIO_RESULT_ANSWERED == 11);

    make_status(&p, 0x1234, RADIO_RESULT_TASK_WORKING, 0);
    assert(radio_session_on_packet(&s, &p, 0));
    assert(radio_session_result(&s).kind == RADIO_RESULT_TASK_WORKING);
    make_status(&p, 0x1234, RADIO_RESULT_TASK_WORKING, 1);
    assert(!radio_session_on_packet(&s, &p, 0));
    make_status(&p, 0x1234, RADIO_RESULT_TASK_WAITING, 0);
    assert(radio_session_on_packet(&s, &p, 0));
    make_status(&p, 0x1234, RADIO_RESULT_TASK_WAITING, 2);
    assert(!radio_session_on_packet(&s, &p, 0));
    make_status(&p, 0x1234, RADIO_RESULT_TASK_ENDED, RADIO_TASK_FAILED);
    assert(radio_session_on_packet(&s, &p, 0));
    r = radio_session_result(&s);
    assert(r.kind == RADIO_RESULT_TASK_ENDED && r.value == RADIO_TASK_FAILED);
    make_status(&p, 0x1234, RADIO_RESULT_TASK_ENDED, 4);
    assert(!radio_session_on_packet(&s, &p, 0));
    make_status(&p, 0x1234, 15, 0);
    assert(!radio_session_on_packet(&s, &p, 0));
    assert(RADIO_RESULT_TASK_WORKING == 12);
    assert(RADIO_RESULT_TASK_WAITING == 13);
    assert(RADIO_RESULT_TASK_ENDED == 14);
}

static void test_connect_window_policy(void)
{
    assert(radio_connect_choose(false, false, false, false) == RADIO_CONNECT_REJECT);
    assert(radio_connect_choose(false, true, true, false) == RADIO_CONNECT_ACTIVE);
    assert(radio_connect_choose(false, true, false, false) == RADIO_CONNECT_SECURITY);
    assert(radio_connect_choose(false, false, false, true) == RADIO_CONNECT_REJECT);

    assert(radio_connect_choose(true, false, false, false) == RADIO_CONNECT_SECURITY);
    assert(radio_connect_choose(true, false, true, true) == RADIO_CONNECT_SELECT);
    assert(radio_connect_choose(true, true, true, true) == RADIO_CONNECT_ACTIVE);
    assert(radio_connect_choose(true, false, false, true) == RADIO_CONNECT_IGNORE);

    // While the user pairs a new computer, one that already has keys cannot take the link.
    assert(!radio_bond_allowed(true, false));
    assert(radio_bond_allowed(true, true));
    assert(radio_bond_allowed(false, false));

    hosts_table_t t;
    hosts_init(&t);
    hosts_addr_t a = mk_addr(1, 0x10);
    hosts_addr_t b = mk_addr(1, 0x20);
    hosts_addr_t bonds[2] = {a, b};
    hosts_reconcile(&t, bonds, 2);
    hosts_select(&t, 0);
    assert(t.active == 0);
    uint32_t before = t.clock;
    assert(hosts_select(&t, 1));
    assert(t.active == 1);
    assert(t.clock == before + 1u);
    assert(t.slot[1].last_used == t.clock);
}

int main(void)
{
    test_wire_bytes();
    test_encode_rejects();
    test_decode();
    test_start_and_duplicate();
    test_audio_validation();
    test_loss_recovery();
    test_expired_gap();
    test_end_retry_and_timeout();
    test_done_and_stale();
    test_cancel();
    test_ignored_control_and_finishing_resend();
    test_hosts_reconcile();
    test_hosts_lru_and_select();
    test_hosts_set_name();
    test_hosts_utf8_null();
    test_hosts_blob();
    test_core_hello();
    test_core_status();
    test_serial_across_sessions();
    test_edit_session_packets();
    test_edit_gate_requires_hello_and_resets();
    test_edit_statuses();
    test_connect_window_policy();
    printf("radio_test: all passed\n");
    return 0;
}
