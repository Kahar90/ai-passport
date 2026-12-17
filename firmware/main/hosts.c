#include "hosts.h"
#include <string.h>

static bool hosts_utf8_next(const uint8_t *s, size_t len, size_t *pos, uint32_t *cp)
{
    if (s == NULL || pos == NULL || cp == NULL) {
        return false;
    }
    size_t i = *pos;
    if (i >= len) {
        return false;
    }
    uint8_t b0 = s[i];
    if (b0 < 0x80u) {
        *cp = b0;
        *pos = i + 1u;
        return true;
    }
    if (b0 >= 0xC2u && b0 <= 0xDFu) {
        if (i + 2u > len || (s[i + 1u] & 0xC0u) != 0x80u) {
            return false;
        }
        *cp = ((uint32_t)(b0 & 0x1Fu) << 6) | (uint32_t)(s[i + 1u] & 0x3Fu);
        *pos = i + 2u;
        return true;
    }
    if (b0 >= 0xE0u && b0 <= 0xEFu) {
        if (i + 3u > len) {
            return false;
        }
        uint8_t b1 = s[i + 1u];
        uint8_t b2 = s[i + 2u];
        if ((b1 & 0xC0u) != 0x80u || (b2 & 0xC0u) != 0x80u) {
            return false;
        }
        if (b0 == 0xE0u && b1 < 0xA0u) {
            return false;
        }
        if (b0 == 0xEDu && b1 > 0x9Fu) {
            return false;
        }
        *cp = ((uint32_t)(b0 & 0x0Fu) << 12) |
              ((uint32_t)(b1 & 0x3Fu) << 6) |
              (uint32_t)(b2 & 0x3Fu);
        *pos = i + 3u;
        return true;
    }
    if (b0 >= 0xF0u && b0 <= 0xF4u) {
        if (i + 4u > len) {
            return false;
        }
        uint8_t b1 = s[i + 1u];
        uint8_t b2 = s[i + 2u];
        uint8_t b3 = s[i + 3u];
        if ((b1 & 0xC0u) != 0x80u || (b2 & 0xC0u) != 0x80u ||
            (b3 & 0xC0u) != 0x80u) {
            return false;
        }
        if (b0 == 0xF0u && b1 < 0x90u) {
            return false;
        }
        if (b0 == 0xF4u && b1 > 0x8Fu) {
            return false;
        }
        *cp = ((uint32_t)(b0 & 0x07u) << 18) |
              ((uint32_t)(b1 & 0x3Fu) << 12) |
              ((uint32_t)(b2 & 0x3Fu) << 6) |
              (uint32_t)(b3 & 0x3Fu);
        *pos = i + 4u;
        return true;
    }
    return false;
}

static bool hosts_cp_is_control(uint32_t cp)
{
    return cp <= 0x1Fu || (cp >= 0x7Fu && cp <= 0x9Fu);
}

static bool hosts_utf8_valid(const uint8_t *s, size_t len)
{
    if (s == NULL) {
        return false;
    }
    size_t pos = 0;
    while (pos < len) {
        uint32_t cp = 0;
        if (!hosts_utf8_next(s, len, &pos, &cp)) {
            return false;
        }
    }
    return true;
}

static bool hosts_name_valid(const uint8_t *s, size_t len)
{
    if (s == NULL || len < 1u || len > (size_t)RADIO_HOST_NAME_MAX ||
        !hosts_utf8_valid(s, len)) {
        return false;
    }
    size_t pos = 0;
    while (pos < len) {
        uint32_t cp = 0;
        if (!hosts_utf8_next(s, len, &pos, &cp) ||
            hosts_cp_is_control(cp)) {
            return false;
        }
    }
    return true;
}

static size_t hosts_default_name(char *out, size_t cap, int slot)
{
    const char *prefix = "Computer ";
    size_t n = 0;
    while (prefix[n] != '\0' && n + 1u < cap) {
        out[n] = prefix[n];
        n++;
    }
    int num = slot + 1;
    char digits[8];
    int d = 0;
    do {
        digits[d++] = (char)('0' + (num % 10));
        num /= 10;
    } while (num > 0 && d < (int)sizeof digits);
    while (d > 0 && n + 1u < cap) {
        out[n++] = digits[--d];
    }
    if (cap > 0u) {
        out[n] = '\0';
    }
    return n;
}

static uint32_t hosts_read_le32(const uint8_t *p)
{
    return (uint32_t)p[0] |
           ((uint32_t)p[1] << 8) |
           ((uint32_t)p[2] << 16) |
           ((uint32_t)p[3] << 24);
}

static void hosts_write_le32(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)(v & 0xFFu);
    p[1] = (uint8_t)((v >> 8) & 0xFFu);
    p[2] = (uint8_t)((v >> 16) & 0xFFu);
    p[3] = (uint8_t)((v >> 24) & 0xFFu);
}

static uint32_t hosts_crc32(const uint8_t *data, size_t len)
{
    uint32_t crc = 0xFFFFFFFFu;
    for (size_t i = 0; i < len; i++) {
        crc ^= data[i];
        for (int b = 0; b < 8; b++) {
            crc = (crc & 1u) ? ((crc >> 1) ^ 0xEDB88320u) : (crc >> 1);
        }
    }
    return crc ^ 0xFFFFFFFFu;
}

static size_t hosts_name_len(const char *name)
{
    if (name == NULL) {
        return 0;
    }
    size_t n = 0;
    while (n <= (size_t)RADIO_HOST_NAME_MAX && name[n] != '\0') {
        n++;
    }
    return n;
}

static bool hosts_table_valid(const hosts_table_t *t)
{
    if (t == NULL) {
        return false;
    }
    if (t->active < -1 || t->active >= (int8_t)RADIO_MAX_HOSTS) {
        return false;
    }
    size_t count = 0;
    for (int i = 0; i < RADIO_MAX_HOSTS; i++) {
        const hosts_slot_t *s = &t->slot[i];
        if (!s->used) {
            continue;
        }
        count++;
        size_t nl = hosts_name_len(s->name);
        if (nl < 1u || nl > (size_t)RADIO_HOST_NAME_MAX) {
            return false;
        }
        if (!hosts_name_valid((const uint8_t *)s->name, nl)) {
            return false;
        }
        for (int j = 0; j < i; j++) {
            if (t->slot[j].used && hosts_addr_eq(&t->slot[j].addr, &s->addr)) {
                return false;
            }
        }
    }
    if (count == 0u) {
        return t->active == -1;
    }
    return t->active >= 0 && t->slot[t->active].used;
}

void hosts_init(hosts_table_t *t)
{
    if (t == NULL) {
        return;
    }
    memset(t, 0, sizeof *t);
    t->active = -1;
}

bool hosts_addr_eq(const hosts_addr_t *a, const hosts_addr_t *b)
{
    if (a == NULL || b == NULL) {
        return false;
    }
    return a->type == b->type && memcmp(a->val, b->val, sizeof a->val) == 0;
}

size_t hosts_count(const hosts_table_t *t)
{
    if (t == NULL) {
        return 0;
    }
    size_t n = 0;
    for (int i = 0; i < RADIO_MAX_HOSTS; i++) {
        if (t->slot[i].used) {
            n++;
        }
    }
    return n;
}

bool hosts_is_empty(const hosts_table_t *t)
{
    return hosts_count(t) == 0u;
}

int hosts_find(const hosts_table_t *t, const hosts_addr_t *addr)
{
    if (t == NULL || addr == NULL) {
        return -1;
    }
    for (int i = 0; i < RADIO_MAX_HOSTS; i++) {
        if (t->slot[i].used && hosts_addr_eq(&t->slot[i].addr, addr)) {
            return i;
        }
    }
    return -1;
}

const hosts_slot_t *hosts_active_slot(const hosts_table_t *t)
{
    if (t == NULL || t->active < 0 || t->active >= (int8_t)RADIO_MAX_HOSTS) {
        return NULL;
    }
    if (!t->slot[t->active].used) {
        return NULL;
    }
    return &t->slot[t->active];
}

void hosts_reconcile(hosts_table_t *t, const hosts_addr_t *bonds, size_t bond_count)
{
    if (t == NULL) {
        return;
    }
    if (bonds == NULL) {
        bond_count = 0;
    }

    for (int i = 0; i < RADIO_MAX_HOSTS; i++) {
        if (!t->slot[i].used) {
            continue;
        }
        bool found = false;
        for (size_t j = 0; j < bond_count; j++) {
            if (hosts_addr_eq(&t->slot[i].addr, &bonds[j])) {
                found = true;
                break;
            }
        }
        if (!found) {
            memset(&t->slot[i], 0, sizeof t->slot[i]);
        }
    }

    for (size_t j = 0; j < bond_count; j++) {
        if (hosts_find(t, &bonds[j]) >= 0) {
            continue;
        }
        int free_slot = -1;
        for (int i = 0; i < RADIO_MAX_HOSTS; i++) {
            if (!t->slot[i].used) {
                free_slot = i;
                break;
            }
        }
        if (free_slot < 0) {
            break;
        }
        hosts_slot_t *s = &t->slot[free_slot];
        memset(s, 0, sizeof *s);
        s->used = true;
        s->addr = bonds[j];
        (void)hosts_default_name(s->name, sizeof s->name, free_slot);
        t->clock++;
        s->last_used = t->clock;
    }

    if (t->active < 0 || t->active >= (int8_t)RADIO_MAX_HOSTS ||
        !t->slot[t->active].used) {
        int best = -1;
        uint32_t best_used = 0;
        for (int i = 0; i < RADIO_MAX_HOSTS; i++) {
            if (!t->slot[i].used) {
                continue;
            }
            if (best < 0 || t->slot[i].last_used > best_used) {
                best = i;
                best_used = t->slot[i].last_used;
            }
        }
        t->active = (int8_t)best;
    }
}

int hosts_choose_slot(const hosts_table_t *t, bool *evict, hosts_addr_t *evict_addr)
{
    if (evict != NULL) {
        *evict = false;
    }
    if (t == NULL) {
        return -1;
    }
    for (int i = 0; i < RADIO_MAX_HOSTS; i++) {
        if (!t->slot[i].used) {
            if (evict_addr != NULL) {
                memset(evict_addr, 0, sizeof *evict_addr);
            }
            return i;
        }
    }
    int victim = -1;
    uint32_t victim_used = 0;
    for (int i = 0; i < RADIO_MAX_HOSTS; i++) {
        if (victim < 0 || t->slot[i].last_used < victim_used) {
            victim = i;
            victim_used = t->slot[i].last_used;
        }
    }
    if (victim < 0) {
        return -1;
    }
    if (evict != NULL) {
        *evict = true;
    }
    if (evict_addr != NULL) {
        *evict_addr = t->slot[victim].addr;
    }
    return victim;
}

bool hosts_adopt(hosts_table_t *t, int slot, const hosts_addr_t *addr)
{
    if (t == NULL || addr == NULL || slot < 0 || slot >= RADIO_MAX_HOSTS) {
        return false;
    }
    hosts_slot_t *s = &t->slot[slot];
    memset(s, 0, sizeof *s);
    s->used = true;
    s->addr = *addr;
    (void)hosts_default_name(s->name, sizeof s->name, slot);
    t->clock++;
    s->last_used = t->clock;
    t->active = (int8_t)slot;
    return true;
}

bool hosts_select(hosts_table_t *t, size_t list_index)
{
    if (t == NULL) {
        return false;
    }
    size_t n = 0;
    for (int i = 0; i < RADIO_MAX_HOSTS; i++) {
        if (!t->slot[i].used) {
            continue;
        }
        if (n == list_index) {
            t->clock++;
            t->slot[i].last_used = t->clock;
            t->active = (int8_t)i;
            return true;
        }
        n++;
    }
    return false;
}

bool hosts_set_name(hosts_table_t *t, int slot, const uint8_t *data, size_t len)
{
    if (t == NULL || slot < 0 || slot >= RADIO_MAX_HOSTS ||
        !t->slot[slot].used) {
        return false;
    }
    if (data == NULL || len == 0u) {
        return false;
    }
    if (!hosts_utf8_valid(data, len)) {
        return false;
    }

    char out[RADIO_HOST_NAME_MAX + 1];
    size_t out_len = 0;
    size_t pos = 0;
    while (pos < len) {
        size_t start = pos;
        uint32_t cp = 0;
        if (!hosts_utf8_next(data, len, &pos, &cp)) {
            return false;
        }
        if (hosts_cp_is_control(cp)) {
            continue;
        }
        size_t n = pos - start;
        if (out_len + n > (size_t)RADIO_HOST_NAME_MAX) {
            break;
        }
        memcpy(out + out_len, data + start, n);
        out_len += n;
    }
    if (out_len == 0u) {
        return false;
    }
    out[out_len] = '\0';
    memcpy(t->slot[slot].name, out, out_len + 1u);
    return true;
}

size_t hosts_list(const hosts_table_t *t, radio_host_t *out, size_t max)
{
    if (t == NULL || out == NULL || max == 0u) {
        return 0u;
    }
    size_t n = 0;
    for (int i = 0; i < RADIO_MAX_HOSTS && n < max; i++) {
        if (!t->slot[i].used) {
            continue;
        }
        memset(&out[n], 0, sizeof out[n]);
        size_t nl = hosts_name_len(t->slot[i].name);
        if (nl > (size_t)RADIO_HOST_NAME_MAX) {
            nl = (size_t)RADIO_HOST_NAME_MAX;
        }
        memcpy(out[n].name, t->slot[i].name, nl);
        out[n].name[nl] = '\0';
        out[n].active = (t->active == (int8_t)i);
        n++;
    }
    return n;
}

bool hosts_serialize(const hosts_table_t *t, uint8_t *out, size_t cap, size_t *out_len)
{
    if (out_len != NULL) {
        *out_len = 0u;
    }
    if (out == NULL || cap < (size_t)HOSTS_BLOB_SIZE || !hosts_table_valid(t)) {
        return false;
    }

    uint8_t *p = out;
    *p++ = (uint8_t)HOSTS_BLOB_VERSION;
    for (int i = 0; i < RADIO_MAX_HOSTS; i++) {
        const hosts_slot_t *s = &t->slot[i];
        if (!s->used) {
            memset(p, 0, HOSTS_SLOT_BLOB_SIZE);
            p += HOSTS_SLOT_BLOB_SIZE;
            continue;
        }
        *p++ = s->addr.type;
        memcpy(p, s->addr.val, sizeof s->addr.val);
        p += sizeof s->addr.val;
        memset(p, 0, RADIO_HOST_NAME_MAX + 1u);
        size_t nl = hosts_name_len(s->name);
        memcpy(p, s->name, nl);
        p += RADIO_HOST_NAME_MAX + 1u;
        hosts_write_le32(p, s->last_used);
        p += 4u;
        *p++ = 1u;
    }
    *p++ = (uint8_t)t->active;
    hosts_write_le32(p, t->clock);
    p += 4u;

    uint32_t crc = hosts_crc32(out, (size_t)HOSTS_BLOB_PAYLOAD);
    hosts_write_le32(p, crc);
    if (out_len != NULL) {
        *out_len = (size_t)HOSTS_BLOB_SIZE;
    }
    return true;
}

bool hosts_deserialize(hosts_table_t *t, const uint8_t *data, size_t len)
{
    if (t == NULL || data == NULL || len != (size_t)HOSTS_BLOB_SIZE) {
        return false;
    }
    if (data[0] != (uint8_t)HOSTS_BLOB_VERSION) {
        return false;
    }
    uint32_t expected = hosts_read_le32(data + HOSTS_BLOB_PAYLOAD);
    if (hosts_crc32(data, (size_t)HOSTS_BLOB_PAYLOAD) != expected) {
        return false;
    }

    hosts_table_t tmp;
    hosts_init(&tmp);
    const uint8_t *p = data + 1u;
    for (int i = 0; i < RADIO_MAX_HOSTS; i++) {
        hosts_addr_t addr;
        addr.type = p[0];
        memcpy(addr.val, p + 1u, sizeof addr.val);
        const uint8_t *name = p + 7u;
        uint32_t last_used = hosts_read_le32(p + 7u + (RADIO_HOST_NAME_MAX + 1u));
        uint8_t used = p[7u + (RADIO_HOST_NAME_MAX + 1u) + 4u];
        p += HOSTS_SLOT_BLOB_SIZE;
        if (used == 0u) {
            continue;
        }
        if (used != 1u) {
            return false;
        }
        size_t nl = 0;
        while (nl <= (size_t)RADIO_HOST_NAME_MAX && name[nl] != '\0') {
            nl++;
        }
        if (nl < 1u || nl > (size_t)RADIO_HOST_NAME_MAX) {
            return false;
        }
        if (!hosts_name_valid(name, nl)) {
            return false;
        }
        tmp.slot[i].used = true;
        tmp.slot[i].addr = addr;
        memcpy(tmp.slot[i].name, name, nl);
        tmp.slot[i].name[nl] = '\0';
        tmp.slot[i].last_used = last_used;
        for (int j = 0; j < i; j++) {
            if (tmp.slot[j].used && hosts_addr_eq(&tmp.slot[j].addr, &addr)) {
                return false;
            }
        }
    }
    uint8_t raw_active = *p++;
    int8_t active;
    if (raw_active == 0xFFu) {
        active = -1;
    } else if (raw_active < (uint8_t)RADIO_MAX_HOSTS) {
        active = (int8_t)raw_active;
    } else {
        return false;
    }
    uint32_t clock = hosts_read_le32(p);
    tmp.clock = clock;
    if (active >= 0) {
        if (!tmp.slot[active].used) {
            return false;
        }
    } else if (hosts_count(&tmp) != 0u) {
        return false;
    }
    tmp.active = active;
    *t = tmp;
    return true;
}
