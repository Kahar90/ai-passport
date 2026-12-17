#pragma once
#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>
#include "radio.h"

#define HOSTS_BLOB_VERSION 1u
#define HOSTS_SLOT_BLOB_SIZE (1u + 6u + (RADIO_HOST_NAME_MAX + 1u) + 4u + 1u)
#define HOSTS_BLOB_PAYLOAD (1u + (RADIO_MAX_HOSTS * HOSTS_SLOT_BLOB_SIZE) + 1u + 4u)
#define HOSTS_BLOB_SIZE (HOSTS_BLOB_PAYLOAD + 4u)

typedef struct {
    uint8_t type;
    uint8_t val[6];
} hosts_addr_t;

typedef struct {
    hosts_addr_t addr;
    char name[RADIO_HOST_NAME_MAX + 1];
    uint32_t last_used;
    bool used;
} hosts_slot_t;

typedef struct {
    hosts_slot_t slot[RADIO_MAX_HOSTS];
    int8_t active;
    uint32_t clock;
} hosts_table_t;

void hosts_init(hosts_table_t *t);
bool hosts_addr_eq(const hosts_addr_t *a, const hosts_addr_t *b);
size_t hosts_count(const hosts_table_t *t);
bool hosts_is_empty(const hosts_table_t *t);
int hosts_find(const hosts_table_t *t, const hosts_addr_t *addr);
const hosts_slot_t *hosts_active_slot(const hosts_table_t *t);
void hosts_reconcile(hosts_table_t *t, const hosts_addr_t *bonds, size_t bond_count);
int hosts_choose_slot(const hosts_table_t *t, bool *evict, hosts_addr_t *evict_addr);
bool hosts_adopt(hosts_table_t *t, int slot, const hosts_addr_t *addr);
bool hosts_select(hosts_table_t *t, size_t list_index);
bool hosts_set_name(hosts_table_t *t, int slot, const uint8_t *data, size_t len);
size_t hosts_list(const hosts_table_t *t, radio_host_t *out, size_t max);
bool hosts_serialize(const hosts_table_t *t, uint8_t *out, size_t cap, size_t *out_len);
bool hosts_deserialize(hosts_table_t *t, const uint8_t *data, size_t len);
