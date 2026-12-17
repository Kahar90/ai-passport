#include "radio.h"
#include "radio_core.h"
#include "hosts.h"

#include <string.h>

#include "sdkconfig.h"
#include "esp_err.h"
#include "esp_log.h"
#include "esp_random.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "nvs.h"

#include "nimble/nimble_port.h"
#include "nimble/nimble_port_freertos.h"
#include "nimble/ble.h"
#include "nimble/hci_common.h"
#include "host/ble_hs.h"
#include "host/ble_hs_adv.h"
#include "host/ble_hs_id.h"
#include "host/ble_hs_mbuf.h"
#include "host/ble_gap.h"
#include "host/ble_gatt.h"
#include "host/ble_att.h"
#include "host/ble_sm.h"
#include "host/ble_store.h"
#include "host/ble_uuid.h"
#include "host/util/util.h"
#include "services/gap/ble_svc_gap.h"
#include "services/gatt/ble_svc_gatt.h"

void ble_store_config_init(void);

#define RADIO_DEVICE_NAME "Passport Minutes"
#define RADIO_MIN_MTU 131u
#define RADIO_DEFAULT_MTU 23u
#define RADIO_SETUP_TIMEOUT_MS 30000u
#define RADIO_TICK_MS 50u
#define RADIO_NVS_NAMESPACE "radio"
#define RADIO_NVS_KEY_HOSTS "hosts"
#define RADIO_NVS_KEY_HOSTS_TMP "hosts_tmp"
#define RADIO_MFG_DATA_LEN 9u

static const char *TAG = "radio";

static const ble_uuid128_t s_svc_uuid = BLE_UUID128_INIT(
    0x30, 0xbc, 0x52, 0xfb, 0xbb, 0xd0, 0x2f, 0xae,
    0x23, 0x4c, 0xe2, 0x8f, 0x01, 0x00, 0xdf, 0xd9);

static const ble_uuid128_t s_tx_uuid = BLE_UUID128_INIT(
    0x30, 0xbc, 0x52, 0xfb, 0xbb, 0xd0, 0x2f, 0xae,
    0x23, 0x4c, 0xe2, 0x8f, 0x02, 0x00, 0xdf, 0xd9);

static const ble_uuid128_t s_rx_uuid = BLE_UUID128_INIT(
    0x30, 0xbc, 0x52, 0xfb, 0xbb, 0xd0, 0x2f, 0xae,
    0x23, 0x4c, 0xe2, 0x8f, 0x03, 0x00, 0xdf, 0xd9);

static const ble_uuid128_t s_adv_uuids128[] = {
    BLE_UUID128_INIT(
        0x30, 0xbc, 0x52, 0xfb, 0xbb, 0xd0, 0x2f, 0xae,
        0x23, 0x4c, 0xe2, 0x8f, 0x01, 0x00, 0xdf, 0xd9),
};

static SemaphoreHandle_t s_lock;
static radio_session_t s_session;
static radio_state_t s_state = RADIO_OFFLINE;
static esp_timer_handle_t s_timer;
static uint16_t s_session_id;
static uint16_t s_conn_handle = BLE_HS_CONN_HANDLE_NONE;
static uint16_t s_tx_val_handle;
static uint16_t s_rx_val_handle;
static uint16_t s_mtu = RADIO_DEFAULT_MTU;
static uint32_t s_passkey;
static uint32_t s_setup_deadline_ms;
static uint8_t s_own_addr_type;
static bool s_initialized;
static bool s_shutdown;
static bool s_error;
static bool s_synced;
static bool s_adv_active;
static bool s_connected;
static bool s_authed;
static bool s_subscribed;
static hosts_table_t s_hosts;
static bool s_pair_deadline_valid;
static uint32_t s_pair_deadline_ms;
static bool s_pairing_refused;
static bool s_setup_deadline_valid;
static bool s_host_task_started;
static radio_edit_gate_t s_edit_gate;

static int radio_gatt_access(uint16_t conn_handle, uint16_t attr_handle,
                             struct ble_gatt_access_ctxt *ctxt, void *arg);
static int radio_gap_event(struct ble_gap_event *event, void *arg);
static void radio_session_tx(void *user, const uint8_t *data, size_t len);

static struct ble_gatt_chr_def s_gatt_chrs[] = {
    {
        .uuid = &s_tx_uuid.u,
        .access_cb = radio_gatt_access,
        .arg = (void *)&s_tx_uuid,
        .flags = BLE_GATT_CHR_F_NOTIFY | BLE_GATT_CHR_F_NOTIFY_INDICATE_ENC |
                 BLE_GATT_CHR_F_NOTIFY_INDICATE_AUTHEN,
        .min_key_size = 16,
        .val_handle = &s_tx_val_handle,
    },
    {
        .uuid = &s_rx_uuid.u,
        .access_cb = radio_gatt_access,
        .arg = (void *)&s_rx_uuid,
        .flags = BLE_GATT_CHR_F_WRITE | BLE_GATT_CHR_F_WRITE_ENC |
                 BLE_GATT_CHR_F_WRITE_AUTHEN,
        .min_key_size = 16,
        .val_handle = &s_rx_val_handle,
    },
    { 0 },
};

static struct ble_gatt_svc_def s_gatt_svcs[] = {
    {
        .type = BLE_GATT_SVC_TYPE_PRIMARY,
        .uuid = &s_svc_uuid.u,
        .characteristics = s_gatt_chrs,
    },
    { 0 },
};

static uint32_t radio_now_ms(void)
{
    return (uint32_t)(esp_timer_get_time() / 1000);
}

static void radio_addr_from_ble(hosts_addr_t *out, const ble_addr_t *in)
{
    if (out == NULL) {
        return;
    }
    memset(out, 0, sizeof *out);
    if (in == NULL) {
        return;
    }
    out->type = in->type;
    memcpy(out->val, in->val, sizeof out->val);
}

static ble_addr_t radio_ble_from_addr(const hosts_addr_t *in)
{
    ble_addr_t out;
    memset(&out, 0, sizeof out);
    if (in != NULL) {
        out.type = in->type;
        memcpy(out.val, in->val, sizeof in->val);
    }
    return out;
}

static bool radio_user_is_pairing_locked(uint32_t now)
{
    return s_pair_deadline_valid && (int32_t)(now - s_pair_deadline_ms) < 0;
}

static bool radio_pair_window_open_locked(uint32_t now)
{
    return hosts_is_empty(&s_hosts) || radio_user_is_pairing_locked(now);
}

// NimBLE reports CONNECT only after the link setup finishes, and a computer that starts pairing
// at once sends its pairing events first. Take such a link as the current one.
static bool radio_own_conn_locked(uint16_t conn)
{
    if (s_conn_handle == BLE_HS_CONN_HANDLE_NONE) {
        s_conn_handle = conn;
        s_connected = true;
    }
    return s_connected && conn == s_conn_handle;
}

static void radio_close_window_locked(void)
{
    s_pair_deadline_valid = false;
    s_pair_deadline_ms = 0;
}

// Marks the link unusable and returns the handle to terminate after unlocking.
static uint16_t radio_drop_link_locked(void)
{
    if (!s_connected) {
        return BLE_HS_CONN_HANDLE_NONE;
    }
    s_authed = false;
    s_subscribed = false;
    s_passkey = 0;
    s_setup_deadline_valid = false;
    radio_edit_gate_reset(&s_edit_gate);
    return s_conn_handle;
}

static bool radio_hosts_equal(const hosts_table_t *a, const hosts_table_t *b)
{
    if (a == NULL || b == NULL) {
        return false;
    }
    if (a->active != b->active || a->clock != b->clock) {
        return false;
    }
    for (int i = 0; i < RADIO_MAX_HOSTS; i++) {
        const hosts_slot_t *sa = &a->slot[i];
        const hosts_slot_t *sb = &b->slot[i];
        if (sa->used != sb->used) {
            return false;
        }
        if (!sa->used) {
            continue;
        }
        if (!hosts_addr_eq(&sa->addr, &sb->addr) ||
            sa->last_used != sb->last_used ||
            memcmp(sa->name, sb->name, sizeof sa->name) != 0) {
            return false;
        }
    }
    return true;
}

static int radio_changed_slot(const hosts_table_t *a, const hosts_table_t *b)
{
    for (int i = 0; i < RADIO_MAX_HOSTS; i++) {
        const hosts_slot_t *sa = &a->slot[i];
        const hosts_slot_t *sb = &b->slot[i];
        if (sa->used != sb->used) {
            return i;
        }
        if (!sa->used) {
            continue;
        }
        if (!hosts_addr_eq(&sa->addr, &sb->addr) ||
            sa->last_used != sb->last_used ||
            memcmp(sa->name, sb->name, sizeof sa->name) != 0) {
            return i;
        }
    }
    if (a->active != b->active) {
        return b->active >= 0 ? (int)b->active
                              : (a->active >= 0 ? (int)a->active : -1);
    }
    return -1;
}

static void radio_load_hosts_locked(void)
{
    hosts_init(&s_hosts);
    uint8_t buf[HOSTS_BLOB_SIZE];
    size_t len = sizeof buf;
    nvs_handle_t h;
    esp_err_t err = nvs_open(RADIO_NVS_NAMESPACE, NVS_READONLY, &h);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "hosts nvs open err=%d", (int)err);
        return;
    }
    err = nvs_get_blob(h, RADIO_NVS_KEY_HOSTS, buf, &len);
    if (err == ESP_OK) {
        if (hosts_deserialize(&s_hosts, buf, len)) {
            nvs_close(h);
            return;
        }
        ESP_LOGW(TAG, "hosts blob corrupt");
    }
    len = sizeof buf;
    err = nvs_get_blob(h, RADIO_NVS_KEY_HOSTS_TMP, buf, &len);
    if (err == ESP_OK) {
        hosts_table_t tmp;
        if (hosts_deserialize(&tmp, buf, len)) {
            s_hosts = tmp;
            ESP_LOGW(TAG, "hosts fallback tmp");
        } else {
            ESP_LOGW(TAG, "hosts tmp corrupt");
        }
    }
    nvs_close(h);
}

static void radio_save_hosts_locked(void)
{
    uint8_t buf[HOSTS_BLOB_SIZE];
    size_t len = 0;
    if (!hosts_serialize(&s_hosts, buf, sizeof buf, &len)) {
        ESP_LOGW(TAG, "hosts serialize failed");
        return;
    }
    nvs_handle_t h;
    esp_err_t err = nvs_open(RADIO_NVS_NAMESPACE, NVS_READWRITE, &h);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "hosts nvs open rw err=%d", (int)err);
        return;
    }
    err = nvs_set_blob(h, RADIO_NVS_KEY_HOSTS_TMP, buf, len);
    if (err == ESP_OK) {
        err = nvs_commit(h);
    }
    if (err == ESP_OK) {
        err = nvs_set_blob(h, RADIO_NVS_KEY_HOSTS, buf, len);
    }
    if (err == ESP_OK) {
        err = nvs_commit(h);
    }
    nvs_close(h);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "hosts save err=%d", (int)err);
    }
}

static bool radio_reconcile_hosts_locked(void)
{
    ble_addr_t peers[4];
    int count = 0;
    int rc = ble_store_util_bonded_peers(
        peers, &count, (int)(sizeof peers / sizeof peers[0]));
    if (rc != 0) {
        ESP_LOGW(TAG, "bond query rc=%d", rc);
        return false;
    }
    int cap = (int)(sizeof peers / sizeof peers[0]);
    if (count < 0) {
        count = 0;
    }
    if (count > cap) {
        count = cap;
    }
    hosts_addr_t bonds[4];
    memset(bonds, 0, sizeof bonds);
    for (int i = 0; i < count; i++) {
        radio_addr_from_ble(&bonds[i], &peers[i]);
    }
    hosts_table_t before = s_hosts;
    hosts_reconcile(&s_hosts, bonds, (size_t)count);
    if (radio_hosts_equal(&before, &s_hosts)) {
        return false;
    }
    int slot = radio_changed_slot(&before, &s_hosts);
    radio_save_hosts_locked();
    ESP_LOGI(TAG, "hosts slot=%d event=reconcile", slot);
    return true;
}

static bool radio_peer_matches_active_locked(
    const struct ble_gap_conn_desc *desc)
{
    const hosts_slot_t *act = hosts_active_slot(&s_hosts);
    if (act == NULL || desc == NULL) {
        return false;
    }
    hosts_addr_t addr;
    radio_addr_from_ble(&addr, &desc->peer_id_addr);
    if (hosts_addr_eq(&addr, &act->addr)) {
        return true;
    }
    radio_addr_from_ble(&addr, &desc->peer_ota_addr);
    return hosts_addr_eq(&addr, &act->addr);
}

static int radio_slot_for_desc_locked(const struct ble_gap_conn_desc *desc)
{
    if (desc == NULL) {
        return -1;
    }
    hosts_addr_t addr;
    radio_addr_from_ble(&addr, &desc->peer_id_addr);
    int slot = hosts_find(&s_hosts, &addr);
    if (slot >= 0) {
        return slot;
    }
    radio_addr_from_ble(&addr, &desc->peer_ota_addr);
    return hosts_find(&s_hosts, &addr);
}

static int radio_list_index_for_slot_locked(int slot)
{
    if (slot < 0 || slot >= RADIO_MAX_HOSTS) {
        return -1;
    }
    int n = 0;
    for (int i = 0; i < RADIO_MAX_HOSTS; i++) {
        if (!s_hosts.slot[i].used) {
            continue;
        }
        if (i == slot) {
            return n;
        }
        n++;
    }
    return -1;
}

static void radio_evict_for_pairing_locked(
    const struct ble_gap_conn_desc *desc)
{
    if (desc == NULL || radio_slot_for_desc_locked(desc) >= 0) {
        return;
    }
    bool evict = false;
    hosts_addr_t evict_addr;
    int slot = hosts_choose_slot(&s_hosts, &evict, &evict_addr);
    if (slot < 0 || !evict) {
        return;
    }
    ble_addr_t addr = radio_ble_from_addr(&evict_addr);
    int rc = ble_store_util_delete_peer(&addr);
    if (rc != 0) {
        ESP_LOGW(TAG, "hosts delete evict rc=%d", rc);
    }
}

static bool radio_handle_bond_locked(const struct ble_gap_conn_desc *desc)
{
    if (desc == NULL) {
        return false;
    }
    hosts_addr_t peer;
    radio_addr_from_ble(&peer, &desc->peer_id_addr);
    bool zero = true;
    for (size_t i = 0; i < sizeof peer.val; i++) {
        if (peer.val[i] != 0u) {
            zero = false;
            break;
        }
    }
    if (zero) {
        radio_addr_from_ble(&peer, &desc->peer_ota_addr);
    }
    int slot = hosts_find(&s_hosts, &peer);
    if (slot < 0) {
        hosts_addr_t ota;
        radio_addr_from_ble(&ota, &desc->peer_ota_addr);
        slot = hosts_find(&s_hosts, &ota);
    }
    if (slot < 0) {
        bool evict = false;
        hosts_addr_t evict_addr;
        int chosen = hosts_choose_slot(&s_hosts, &evict, &evict_addr);
        if (chosen < 0) {
            return false;
        }
        if (evict) {
            ble_addr_t ea = radio_ble_from_addr(&evict_addr);
            int rc = ble_store_util_delete_peer(&ea);
            if (rc != 0) {
                ESP_LOGW(TAG, "hosts delete evict rc=%d", rc);
            }
        }
        if (!hosts_adopt(&s_hosts, chosen, &peer)) {
            return false;
        }
        radio_save_hosts_locked();
        ESP_LOGI(TAG, "hosts slot=%d event=adopt", chosen);
        (void)radio_reconcile_hosts_locked();
        return true;
    }
    if (slot == s_hosts.active) {
        return true;
    }
    int list_index = radio_list_index_for_slot_locked(slot);
    if (list_index < 0 || !hosts_select(&s_hosts, (size_t)list_index)) {
        return false;
    }
    radio_save_hosts_locked();
    ESP_LOGI(TAG, "hosts slot=%d event=select", slot);
    (void)radio_reconcile_hosts_locked();
    return true;
}

static int radio_store_status_cb(struct ble_store_status_event *event, void *arg)
{
    (void)arg;
    if (event == NULL) {
        return BLE_HS_EUNKNOWN;
    }
    if (event->event_code == BLE_STORE_EVENT_OVERFLOW) {
        ESP_LOGW(TAG, "store overflow type=%d", event->overflow.obj_type);
        return BLE_HS_ENOMEM;
    }
    return 0;
}

static void radio_refresh_state_locked(void)
{
    if (s_shutdown) {
        s_state = RADIO_OFFLINE;
        return;
    }
    if (!s_initialized || s_error) {
        s_state = RADIO_ERROR;
        return;
    }
    radio_session_state_t ss = radio_session_state(&s_session);
    if (ss == RADIO_SESSION_RECORDING) {
        s_state = RADIO_RECORDING;
        return;
    }
    if (ss == RADIO_SESSION_FINISHING) {
        s_state = RADIO_FINISHING;
        return;
    }
    if (s_connected && s_authed && s_subscribed && s_mtu >= RADIO_MIN_MTU) {
        if (s_setup_deadline_valid) {
            s_setup_deadline_valid = false;
        }
        s_state = RADIO_READY;
    } else if (s_connected) {
        s_state = RADIO_PAIRING;
    } else if (radio_pair_window_open_locked(radio_now_ms())) {
        s_state = RADIO_PAIR_WAIT;
    } else {
        s_state = RADIO_OFFLINE;
    }
}

static void radio_session_reset_locked(void)
{
    radio_session_reinit(&s_session, s_session_id, radio_session_tx, NULL);
}

static uint16_t radio_new_session_locked(void)
{
    s_session_id++;
    if (s_session_id == 0) {
        s_session_id = 1;
    }
    return s_session_id;
}

static void radio_tx_notify_locked(const uint8_t *data, size_t len)
{
    if (s_shutdown || !s_connected || !s_authed || !s_subscribed) {
        return;
    }
    if (s_conn_handle == BLE_HS_CONN_HANDLE_NONE || s_tx_val_handle == 0) {
        return;
    }
    if (data == NULL || len == 0 || len > RADIO_PKT_MAX) {
        return;
    }
    struct os_mbuf *om = ble_hs_mbuf_from_flat(data, (uint16_t)len);
    if (om == NULL) {
        return;
    }
    int rc = ble_gatts_notify_custom(s_conn_handle, s_tx_val_handle, om);
    if (rc != 0) {
        ESP_LOGW(TAG, "notify rc=%d", rc);
    }
}

static void radio_session_tx(void *user, const uint8_t *data, size_t len)
{
    (void)user;
    radio_tx_notify_locked(data, len);
}

static int radio_gatt_access(uint16_t conn_handle, uint16_t attr_handle,
                             struct ble_gatt_access_ctxt *ctxt, void *arg)
{
    (void)attr_handle;
    if (ctxt == NULL) {
        return BLE_ATT_ERR_UNLIKELY;
    }

    if (arg == (void *)&s_rx_uuid &&
        ctxt->op == BLE_GATT_ACCESS_OP_WRITE_CHR) {
        uint8_t buf[RADIO_PKT_MAX];
        uint16_t len = 0;
        int rc = ble_hs_mbuf_to_flat(ctxt->om, buf, (uint16_t)sizeof buf, &len);
        if (rc != 0) {
            return BLE_ATT_ERR_INVALID_ATTR_VALUE_LEN;
        }
        if (s_lock == NULL) {
            return BLE_ATT_ERR_UNLIKELY;
        }
        xSemaphoreTake(s_lock, portMAX_DELAY);
        if (!s_shutdown && !s_error && s_connected && s_authed &&
            conn_handle == s_conn_handle) {
            radio_pkt_t pkt;
            if (radio_pkt_decode(buf, (size_t)len, &pkt)) {
                if (radio_hello_valid(&pkt) && !s_shutdown) {
                    struct ble_gap_conn_desc desc;
                    int slot = -1;
                    if (ble_gap_conn_find(conn_handle, &desc) == 0) {
                        slot = radio_slot_for_desc_locked(&desc);
                    }
                    if (slot >= 0) {
                        char old[RADIO_HOST_NAME_MAX + 1];
                        memcpy(old, s_hosts.slot[slot].name, sizeof old);
                        if (hosts_set_name(&s_hosts, slot, pkt.payload,
                                           pkt.payload_len) &&
                            memcmp(old, s_hosts.slot[slot].name,
                                   sizeof old) != 0) {
                            radio_save_hosts_locked();
                            ESP_LOGI(TAG, "hosts slot=%d event=name", slot);
                        }
                    }
                }
                (void)radio_edit_gate_on_packet(&s_edit_gate, &pkt);
                (void)radio_session_on_packet(&s_session, &pkt, radio_now_ms());
            }
            radio_refresh_state_locked();
        }
        xSemaphoreGive(s_lock);
        return 0;
    }

    if (ctxt->op == BLE_GATT_ACCESS_OP_READ_CHR ||
        ctxt->op == BLE_GATT_ACCESS_OP_READ_DSC) {
        return BLE_ATT_ERR_READ_NOT_PERMITTED;
    }
    return BLE_ATT_ERR_WRITE_NOT_PERMITTED;
}

static void radio_advertise_ex(bool restart)
{
    if (s_lock == NULL) {
        return;
    }
    bool window_open = false;
    bool has_active = false;
    hosts_addr_t active_addr;
    memset(&active_addr, 0, sizeof active_addr);

    xSemaphoreTake(s_lock, portMAX_DELAY);
    if (s_shutdown || !s_initialized || s_error || !s_synced || s_connected) {
        xSemaphoreGive(s_lock);
        return;
    }
    if (!restart && s_adv_active) {
        xSemaphoreGive(s_lock);
        return;
    }
    window_open = radio_pair_window_open_locked(radio_now_ms());
    const hosts_slot_t *act = hosts_active_slot(&s_hosts);
    if (act != NULL) {
        has_active = true;
        active_addr = act->addr;
    }
    if (restart) {
        s_adv_active = false;
    }
    xSemaphoreGive(s_lock);

    if (restart) {
        (void)ble_gap_adv_stop();
    }

    bool filter_conn = has_active && !window_open;
    if (filter_conn) {
        ble_addr_t wl;
        memset(&wl, 0, sizeof wl);
        wl.type = active_addr.type;
        memcpy(wl.val, active_addr.val, sizeof active_addr.val);
        int wrc = ble_gap_wl_set(&wl, 1);
        if (wrc != 0) {
            ESP_LOGW(TAG, "whitelist set rc=%d", wrc);
        }
    } else {
        int wrc = ble_gap_wl_set(NULL, 0);
        if (wrc != 0) {
            ESP_LOGW(TAG, "whitelist clear rc=%d", wrc);
        }
    }

    uint8_t mfg[RADIO_MFG_DATA_LEN];
    mfg[0] = 0xFFu;
    mfg[1] = 0xFFu;
    mfg[2] = window_open ? 1u : 0u;
    memset(&mfg[3], 0, RADIO_MFG_DATA_LEN - 3u);
    if (has_active) {
        memcpy(&mfg[3], active_addr.val, sizeof active_addr.val);
    }

    struct ble_hs_adv_fields fields;
    memset(&fields, 0, sizeof fields);
    fields.flags = BLE_HS_ADV_F_DISC_GEN | BLE_HS_ADV_F_BREDR_UNSUP;
    fields.uuids128 = s_adv_uuids128;
    fields.num_uuids128 = 1;
    fields.uuids128_is_complete = 1;
    int rc = ble_gap_adv_set_fields(&fields);
    if (rc != 0) {
        ESP_LOGW(TAG, "adv fields rc=%d", rc);
        return;
    }

    struct ble_hs_adv_fields rsp;
    memset(&rsp, 0, sizeof rsp);
    rsp.name = (uint8_t *)RADIO_DEVICE_NAME;
    rsp.name_len = (uint8_t)strlen(RADIO_DEVICE_NAME);
    rsp.name_is_complete = 1;
    rsp.mfg_data = mfg;
    rsp.mfg_data_len = (uint8_t)RADIO_MFG_DATA_LEN;
    rc = ble_gap_adv_rsp_set_fields(&rsp);
    if (rc != 0) {
        ESP_LOGW(TAG, "adv rsp rc=%d", rc);
    }

    struct ble_gap_adv_params adv_params;
    memset(&adv_params, 0, sizeof adv_params);
    adv_params.conn_mode = BLE_GAP_CONN_MODE_UND;
    adv_params.disc_mode = BLE_GAP_DISC_MODE_GEN;
    adv_params.itvl_min = BLE_GAP_ADV_FAST_INTERVAL1_MIN;
    adv_params.itvl_max = BLE_GAP_ADV_FAST_INTERVAL1_MIN;
    adv_params.filter_policy =
        filter_conn ? BLE_HCI_ADV_FILT_CONN : BLE_HCI_ADV_FILT_NONE;

    rc = ble_gap_adv_start(s_own_addr_type, NULL, BLE_HS_FOREVER,
                           &adv_params, radio_gap_event, NULL);
    bool shutdown_now = false;
    if (s_lock != NULL) {
        xSemaphoreTake(s_lock, portMAX_DELAY);
        if (rc == 0 || rc == BLE_HS_EALREADY) {
            if (s_shutdown) {
                shutdown_now = true;
                s_adv_active = false;
            } else {
                s_adv_active = true;
            }
        }
        xSemaphoreGive(s_lock);
    }
    if (rc != 0 && rc != BLE_HS_EALREADY) {
        ESP_LOGW(TAG, "adv start rc=%d", rc);
    }
    if (shutdown_now) {
        ble_gap_adv_stop();
    }
}

static void radio_advertise(void)
{
    radio_advertise_ex(false);
}

static void radio_on_reset(int reason)
{
    ESP_LOGW(TAG, "reset reason=%d", reason);
    if (s_lock == NULL) {
        return;
    }
    xSemaphoreTake(s_lock, portMAX_DELAY);
    s_synced = false;
    s_adv_active = false;
    s_conn_handle = BLE_HS_CONN_HANDLE_NONE;
    s_connected = false;
    s_authed = false;
    s_subscribed = false;
    s_mtu = RADIO_DEFAULT_MTU;
    s_passkey = 0;
    s_setup_deadline_valid = false;
    radio_edit_gate_reset(&s_edit_gate);
    radio_session_reset_locked();
    radio_refresh_state_locked();
    xSemaphoreGive(s_lock);
}

static void radio_on_sync(void)
{
    int rc = ble_hs_util_ensure_addr(0);
    if (rc != 0) {
        ESP_LOGW(TAG, "ensure addr rc=%d", rc);
        if (s_lock != NULL) {
            xSemaphoreTake(s_lock, portMAX_DELAY);
            s_error = true;
            radio_refresh_state_locked();
            xSemaphoreGive(s_lock);
        }
        return;
    }
    rc = ble_hs_id_infer_auto(0, &s_own_addr_type);
    if (rc != 0) {
        ESP_LOGW(TAG, "infer addr rc=%d", rc);
        if (s_lock != NULL) {
            xSemaphoreTake(s_lock, portMAX_DELAY);
            s_error = true;
            radio_refresh_state_locked();
            xSemaphoreGive(s_lock);
        }
        return;
    }

    if (s_lock != NULL) {
        xSemaphoreTake(s_lock, portMAX_DELAY);
        s_synced = true;
        (void)radio_reconcile_hosts_locked();
        radio_refresh_state_locked();
        xSemaphoreGive(s_lock);
    }
    radio_advertise();
}

static void radio_timer_cb(void *arg)
{
    (void)arg;
    if (s_lock == NULL) {
        return;
    }
    uint32_t now = radio_now_ms();
    uint16_t term_conn = BLE_HS_CONN_HANDLE_NONE;
    bool pair_expired = false;

    xSemaphoreTake(s_lock, portMAX_DELAY);
    if (!s_shutdown && s_initialized && !s_error) {
        (void)radio_session_tick(&s_session, now);
        if (s_pair_deadline_valid &&
            (int32_t)(now - s_pair_deadline_ms) >= 0) {
            radio_close_window_locked();
            pair_expired = !hosts_is_empty(&s_hosts);
        }
        if (s_setup_deadline_valid && s_connected &&
            (int32_t)(now - s_setup_deadline_ms) >= 0) {
            s_setup_deadline_valid = false;
            s_passkey = 0;
            term_conn = s_conn_handle;
        }
        radio_refresh_state_locked();
    }
    xSemaphoreGive(s_lock);

    if (pair_expired) {
        radio_advertise_ex(true);
    }
    if (term_conn != BLE_HS_CONN_HANDLE_NONE) {
        (void)ble_gap_terminate(term_conn, BLE_ERR_REM_USER_CONN_TERM);
    }
}

static int radio_gap_event(struct ble_gap_event *event, void *arg)
{
    (void)arg;
    if (event == NULL || s_lock == NULL) {
        return 0;
    }

    switch (event->type) {
    case BLE_GAP_EVENT_CONNECT: {
        bool advertise_now = false;
        bool need_security = false;
        bool reject_conn = false;
        uint16_t conn = BLE_HS_CONN_HANDLE_NONE;
        int ota_type = -1;
        int id_type = -1;

        xSemaphoreTake(s_lock, portMAX_DELAY);
        s_adv_active = false;
        if (event->connect.status != 0) {
            s_conn_handle = BLE_HS_CONN_HANDLE_NONE;
            s_connected = false;
            s_authed = false;
            s_subscribed = false;
            s_mtu = RADIO_DEFAULT_MTU;
            s_passkey = 0;
            s_setup_deadline_valid = false;
            radio_edit_gate_reset(&s_edit_gate);
            radio_session_reset_locked();
            radio_refresh_state_locked();
            advertise_now = !s_shutdown;
        } else {
            conn = event->connect.conn_handle;
            if (s_conn_handle != conn) {
                s_passkey = 0;
            }
            s_conn_handle = conn;
            s_connected = true;
            s_authed = false;
            s_subscribed = false;
            s_mtu = RADIO_DEFAULT_MTU;
            radio_edit_gate_reset(&s_edit_gate);
            radio_session_reset_locked();
            s_setup_deadline_ms = radio_now_ms() + RADIO_SETUP_TIMEOUT_MS;
            s_setup_deadline_valid = true;
            bool window_open = radio_pair_window_open_locked(radio_now_ms());
            struct ble_gap_conn_desc desc;
            bool desc_ok = ble_gap_conn_find(conn, &desc) == 0;
            if (desc_ok) {
                ota_type = (int)desc.peer_ota_addr.type;
                id_type = (int)desc.peer_id_addr.type;
            }
            bool matches_active =
                desc_ok && radio_peer_matches_active_locked(&desc);
            bool bonded_ok = desc_ok && desc.sec_state.encrypted &&
                             desc.sec_state.authenticated &&
                             desc.sec_state.bonded;
            bool bond_allowed = radio_bond_allowed(
                radio_user_is_pairing_locked(radio_now_ms()), false);
            switch (bonded_ok && !bond_allowed
                        ? RADIO_CONNECT_REJECT
                        : radio_connect_choose(window_open, matches_active,
                                               bonded_ok, s_shutdown)) {
            case RADIO_CONNECT_REJECT:
                reject_conn = true;
                break;
            case RADIO_CONNECT_ACTIVE:
                s_authed = true;
                break;
            case RADIO_CONNECT_SELECT:
                if (desc_ok && radio_handle_bond_locked(&desc)) {
                    s_authed = true;
                } else {
                    reject_conn = true;
                }
                break;
            case RADIO_CONNECT_SECURITY:
                need_security = true;
                break;
            default:
                break;
            }
            radio_refresh_state_locked();
        }
        xSemaphoreGive(s_lock);

        ESP_LOGI(TAG, "connect status=%d", event->connect.status);
        ESP_LOGI(TAG, "connect peer types ota=%d id=%d", ota_type, id_type);
        if (event->connect.status != 0) {
            if (advertise_now) {
                radio_advertise();
            }
            return 0;
        }
        if (reject_conn) {
            (void)ble_gap_terminate(conn, BLE_ERR_REM_USER_CONN_TERM);
            return 0;
        }
        if (need_security) {
            int rc = ble_gap_security_initiate(conn);
            if (rc != 0 && rc != BLE_HS_EALREADY) {
                ESP_LOGW(TAG, "security initiate rc=%d", rc);
            }
        }
        return 0;
    }

    case BLE_GAP_EVENT_DISCONNECT: {
        bool advertise_now = false;
        xSemaphoreTake(s_lock, portMAX_DELAY);
        s_conn_handle = BLE_HS_CONN_HANDLE_NONE;
        s_connected = false;
        s_authed = false;
        s_subscribed = false;
        s_mtu = RADIO_DEFAULT_MTU;
        s_passkey = 0;
        s_adv_active = false;
        s_setup_deadline_valid = false;
        radio_edit_gate_reset(&s_edit_gate);
        (void)radio_reconcile_hosts_locked();
        radio_session_reset_locked();
        radio_refresh_state_locked();
        advertise_now = !s_shutdown;
        xSemaphoreGive(s_lock);

        ESP_LOGI(TAG, "disconnect reason=%d", event->disconnect.reason);
        if (advertise_now) {
            radio_advertise();
        }
        return 0;
    }

    case BLE_GAP_EVENT_ADV_COMPLETE: {
        bool advertise_now;
        xSemaphoreTake(s_lock, portMAX_DELAY);
        s_adv_active = false;
        advertise_now = !s_shutdown && !s_connected;
        xSemaphoreGive(s_lock);
        ESP_LOGI(TAG, "adv complete reason=%d", event->adv_complete.reason);
        if (advertise_now) {
            radio_advertise();
        }
        return 0;
    }

    case BLE_GAP_EVENT_ENC_CHANGE: {
        bool ok = false;
        bool fail = false;
        uint16_t conn = event->enc_change.conn_handle;
        xSemaphoreTake(s_lock, portMAX_DELAY);
        if (conn == s_conn_handle) {
            if (event->enc_change.status == 0) {
                struct ble_gap_conn_desc desc;
                if (ble_gap_conn_find(conn, &desc) == 0 &&
                    desc.sec_state.encrypted &&
                    desc.sec_state.authenticated &&
                    desc.sec_state.bonded) {
                    if (!radio_bond_allowed(
                            radio_user_is_pairing_locked(radio_now_ms()), s_passkey != 0) ||
                        !radio_handle_bond_locked(&desc)) {
                        fail = true;
                    } else {
                        radio_close_window_locked();
                        s_authed = true;
                        s_passkey = 0;
                        s_setup_deadline_ms =
                            radio_now_ms() + RADIO_SETUP_TIMEOUT_MS;
                        s_setup_deadline_valid = true;
                        ok = true;
                    }
                } else {
                    fail = true;
                }
            } else {
                fail = true;
            }
            if (fail) {
                s_authed = false;
                s_subscribed = false;
                s_passkey = 0;
                s_setup_deadline_valid = false;
                radio_edit_gate_reset(&s_edit_gate);
            }
            radio_refresh_state_locked();
        }
        bool shutdown_now = s_shutdown;
        xSemaphoreGive(s_lock);

        ESP_LOGI(TAG, "enc status=%d ok=%d", event->enc_change.status, (int)ok);
        if (fail && !shutdown_now) {
            (void)ble_gap_terminate(conn, BLE_ERR_REM_USER_CONN_TERM);
        }
        return 0;
    }

    case BLE_GAP_EVENT_PASSKEY_ACTION: {
        uint8_t action = event->passkey.params.action;
        uint16_t conn = event->passkey.conn_handle;
        struct ble_sm_io pkey;
        memset(&pkey, 0, sizeof pkey);
        bool inject = false;
        bool reject_pairing = false;

        if (action == BLE_SM_IOACT_DISP) {
            xSemaphoreTake(s_lock, portMAX_DELAY);
            if (!s_shutdown && radio_own_conn_locked(conn)) {
                bool window_open =
                    radio_pair_window_open_locked(radio_now_ms());
                if (!window_open) {
                    reject_pairing = true;
                    s_pairing_refused = true;
                } else {
                    struct ble_gap_conn_desc desc;
                    if (ble_gap_conn_find(conn, &desc) == 0) {
                        radio_evict_for_pairing_locked(&desc);
                    }
                    s_passkey = 100000u + (uint32_t)(esp_random() % 900000u);
                    pkey.action = BLE_SM_IOACT_DISP;
                    pkey.passkey = s_passkey;
                    s_setup_deadline_ms =
                        radio_now_ms() + RADIO_SETUP_TIMEOUT_MS;
                    s_setup_deadline_valid = true;
                    inject = true;
                    radio_refresh_state_locked();
                }
            }
            xSemaphoreGive(s_lock);
        } else if (action == BLE_SM_IOACT_NUMCMP) {
            xSemaphoreTake(s_lock, portMAX_DELAY);
            if (!s_shutdown && radio_own_conn_locked(conn)) {
                bool window_open =
                    radio_pair_window_open_locked(radio_now_ms());
                if (!window_open) {
                    reject_pairing = true;
                    s_pairing_refused = true;
                } else {
                    pkey.action = BLE_SM_IOACT_NUMCMP;
                    pkey.numcmp_accept = 0;
                    inject = true;
                }
            }
            xSemaphoreGive(s_lock);
        }

        ESP_LOGI(TAG, "passkey action=%d inject=%d reject=%d", action,
                 (int)inject, (int)reject_pairing);
        if (reject_pairing) {
            (void)ble_gap_terminate(conn, BLE_ERR_REM_USER_CONN_TERM);
            return 0;
        }
        if (inject) {
            int rc = ble_sm_inject_io(conn, &pkey);
            if (rc != 0) {
                ESP_LOGW(TAG, "inject io rc=%d", rc);
            }
        }
        return 0;
    }

    case BLE_GAP_EVENT_REPEAT_PAIRING: {
        uint16_t conn = event->repeat_pairing.conn_handle;
        bool reject = false;
        bool retry = false;
        xSemaphoreTake(s_lock, portMAX_DELAY);
        if (!s_shutdown && radio_own_conn_locked(conn) &&
            radio_pair_window_open_locked(radio_now_ms())) {
            struct ble_gap_conn_desc desc;
            if (ble_gap_conn_find(conn, &desc) == 0) {
                ble_addr_t peer = desc.peer_id_addr;
                int rc = ble_store_util_delete_peer(&peer);
                if (rc != 0) {
                    peer = desc.peer_ota_addr;
                    rc = ble_store_util_delete_peer(&peer);
                }
                if (rc != 0) {
                    ESP_LOGW(TAG, "repeat delete rc=%d", rc);
                }
            }
            retry = true;
        } else {
            reject = true;
            if (!s_shutdown) {
                s_pairing_refused = true;
            }
        }
        xSemaphoreGive(s_lock);
        ESP_LOGI(TAG, "repeat pairing reject=%d", (int)reject);
        if (reject) {
            (void)ble_gap_terminate(conn, BLE_ERR_REM_USER_CONN_TERM);
            return BLE_GAP_REPEAT_PAIRING_IGNORE;
        }
        return retry ? BLE_GAP_REPEAT_PAIRING_RETRY
                     : BLE_GAP_REPEAT_PAIRING_IGNORE;
    }

    case BLE_GAP_EVENT_SUBSCRIBE: {
        xSemaphoreTake(s_lock, portMAX_DELAY);
        if (event->subscribe.conn_handle == s_conn_handle &&
            event->subscribe.attr_handle == s_tx_val_handle) {
            if (event->subscribe.reason == BLE_GAP_SUBSCRIBE_REASON_TERM) {
                s_subscribed = false;
            } else {
                s_subscribed = event->subscribe.cur_notify ? true : false;
            }
            radio_refresh_state_locked();
        }
        xSemaphoreGive(s_lock);
        ESP_LOGI(TAG, "subscribe reason=%d notify=%d",
                 event->subscribe.reason,
                 (int)event->subscribe.cur_notify);
        return 0;
    }

    case BLE_GAP_EVENT_MTU: {
        xSemaphoreTake(s_lock, portMAX_DELAY);
        if (event->mtu.conn_handle == s_conn_handle) {
            s_mtu = event->mtu.value;
            radio_refresh_state_locked();
        }
        xSemaphoreGive(s_lock);
        ESP_LOGI(TAG, "mtu value=%d", event->mtu.value);
        return 0;
    }

    case BLE_GAP_EVENT_AUTHORIZE:
        event->authorize.out_response = BLE_GAP_AUTHORIZE_REJECT;
        return 0;

    default:
        return 0;
    }
}

static void radio_host_task(void *param)
{
    (void)param;
    nimble_port_run();
    if (s_lock != NULL) {
        xSemaphoreTake(s_lock, portMAX_DELAY);
        s_host_task_started = false;
        xSemaphoreGive(s_lock);
    }
    nimble_port_freertos_deinit();
}

void radio_init(void)
{
    if (s_lock == NULL) {
        s_lock = xSemaphoreCreateMutex();
    }
    if (s_lock == NULL) {
        s_state = RADIO_ERROR;
        return;
    }

    xSemaphoreTake(s_lock, portMAX_DELAY);
    if (s_initialized || s_shutdown) {
        xSemaphoreGive(s_lock);
        return;
    }
    memset(&s_session, 0, sizeof s_session);
    s_session_id = 0;
    radio_session_init(&s_session, 0, radio_session_tx, NULL);
    s_state = RADIO_OFFLINE;
    s_error = false;
    s_synced = false;
    s_adv_active = false;
    s_connected = false;
    s_authed = false;
    s_subscribed = false;
    s_pair_deadline_valid = false;
    s_pair_deadline_ms = 0;
    s_pairing_refused = false;
    radio_edit_gate_init(&s_edit_gate);
    radio_load_hosts_locked();
    s_conn_handle = BLE_HS_CONN_HANDLE_NONE;
    s_mtu = RADIO_DEFAULT_MTU;
    s_passkey = 0;
    s_setup_deadline_valid = false;
    s_tx_val_handle = 0;
    s_rx_val_handle = 0;
    xSemaphoreGive(s_lock);

    esp_err_t err = nimble_port_init();
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "port init err=%d", (int)err);
        xSemaphoreTake(s_lock, portMAX_DELAY);
        s_error = true;
        radio_refresh_state_locked();
        xSemaphoreGive(s_lock);
        return;
    }

    ble_hs_cfg.reset_cb = radio_on_reset;
    ble_hs_cfg.sync_cb = radio_on_sync;
    ble_hs_cfg.store_status_cb = radio_store_status_cb;
    ble_hs_cfg.sm_io_cap = BLE_SM_IO_CAP_DISP_ONLY;
    ble_hs_cfg.sm_bonding = 1;
    ble_hs_cfg.sm_mitm = 1;
    ble_hs_cfg.sm_sc = 1;
    ble_hs_cfg.sm_our_key_dist |= BLE_SM_PAIR_KEY_DIST_ENC | BLE_SM_PAIR_KEY_DIST_ID;
    ble_hs_cfg.sm_their_key_dist |= BLE_SM_PAIR_KEY_DIST_ENC | BLE_SM_PAIR_KEY_DIST_ID;

    ble_svc_gap_init();
    ble_svc_gatt_init();
    int rc = ble_gatts_count_cfg(s_gatt_svcs);
    if (rc != 0) {
        ESP_LOGE(TAG, "gatt count rc=%d", rc);
        xSemaphoreTake(s_lock, portMAX_DELAY);
        s_error = true;
        radio_refresh_state_locked();
        xSemaphoreGive(s_lock);
        (void)nimble_port_deinit();
        return;
    }
    rc = ble_gatts_add_svcs(s_gatt_svcs);
    if (rc != 0) {
        ESP_LOGE(TAG, "gatt add rc=%d", rc);
        xSemaphoreTake(s_lock, portMAX_DELAY);
        s_error = true;
        radio_refresh_state_locked();
        xSemaphoreGive(s_lock);
        (void)nimble_port_deinit();
        return;
    }
    rc = ble_svc_gap_device_name_set(RADIO_DEVICE_NAME);
    if (rc != 0) {
        ESP_LOGW(TAG, "gap name rc=%d", rc);
    }
    ble_store_config_init();

    const esp_timer_create_args_t timer_args = {
        .callback = radio_timer_cb,
        .arg = NULL,
        .dispatch_method = ESP_TIMER_TASK,
        .name = "radio",
    };
    if (esp_timer_create(&timer_args, &s_timer) != ESP_OK ||
        esp_timer_start_periodic(s_timer, (uint64_t)RADIO_TICK_MS * 1000u) != ESP_OK) {
        ESP_LOGE(TAG, "timer init failed");
        xSemaphoreTake(s_lock, portMAX_DELAY);
        s_error = true;
        radio_refresh_state_locked();
        xSemaphoreGive(s_lock);
        (void)nimble_port_deinit();
        return;
    }

    xSemaphoreTake(s_lock, portMAX_DELAY);
    s_initialized = true;
    s_host_task_started = true;
    radio_refresh_state_locked();
    xSemaphoreGive(s_lock);

    nimble_port_freertos_init(radio_host_task);
    ESP_LOGI(TAG, "init state=%d", (int)radio_state());
}

void radio_shutdown(void)
{
    uint16_t conn = BLE_HS_CONN_HANDLE_NONE;
    bool stop_host = false;
    bool should_stop_adv = false;

    if (s_lock == NULL) {
        s_shutdown = true;
        s_state = RADIO_OFFLINE;
        return;
    }

    xSemaphoreTake(s_lock, portMAX_DELAY);
    if (s_shutdown) {
        xSemaphoreGive(s_lock);
        return;
    }
    s_shutdown = true;
    conn = s_conn_handle;
    s_adv_active = false;
    s_conn_handle = BLE_HS_CONN_HANDLE_NONE;
    s_connected = false;
    s_authed = false;
    s_subscribed = false;
    s_mtu = RADIO_DEFAULT_MTU;
    s_passkey = 0;
    s_setup_deadline_valid = false;
    radio_edit_gate_reset(&s_edit_gate);
    radio_session_reset_locked();
    s_state = RADIO_OFFLINE;
    should_stop_adv = s_initialized;
    stop_host = s_initialized && s_host_task_started;
    xSemaphoreGive(s_lock);

    if (s_timer != NULL) {
        esp_timer_stop(s_timer);
        esp_timer_delete(s_timer);
        s_timer = NULL;
    }

    if (should_stop_adv) {
        (void)ble_gap_adv_stop();
    }
    if (conn != BLE_HS_CONN_HANDLE_NONE) {
        (void)ble_gap_terminate(conn, BLE_ERR_REM_USER_CONN_TERM);
    }
    if (stop_host) {
        int rc = nimble_port_stop();
        if (rc == 0) {
            (void)nimble_port_deinit();
        } else {
            ESP_LOGW(TAG, "port stop rc=%d", rc);
        }
    }
    xSemaphoreTake(s_lock, portMAX_DELAY);
    s_initialized = false;
    s_synced = false;
    s_host_task_started = false;
    xSemaphoreGive(s_lock);
    ESP_LOGI(TAG, "shutdown");
}

radio_state_t radio_state(void)
{
    if (s_lock == NULL) {
        return s_state;
    }
    xSemaphoreTake(s_lock, portMAX_DELAY);
    radio_state_t st = s_state;
    xSemaphoreGive(s_lock);
    return st;
}

uint32_t radio_passkey(void)
{
    if (s_lock == NULL) {
        return s_passkey;
    }
    xSemaphoreTake(s_lock, portMAX_DELAY);
    uint32_t passkey = s_passkey;
    xSemaphoreGive(s_lock);
    return passkey;
}

size_t radio_hosts(radio_host_t *out, size_t max)
{
    if (s_lock == NULL) {
        return 0;
    }
    xSemaphoreTake(s_lock, portMAX_DELAY);
    size_t count = hosts_list(&s_hosts, out, max);
    xSemaphoreGive(s_lock);
    return count;
}

// The disconnect event starts advertising again, so restart it here only without a link.
static void radio_restart_link(uint16_t conn)
{
    if (conn != BLE_HS_CONN_HANDLE_NONE) {
        (void)ble_gap_terminate(conn, BLE_ERR_REM_USER_CONN_TERM);
    } else {
        radio_advertise_ex(true);
    }
}

bool radio_select_host(size_t index)
{
    if (s_lock == NULL) {
        return false;
    }
    bool ok = false;
    uint16_t conn = BLE_HS_CONN_HANDLE_NONE;

    xSemaphoreTake(s_lock, portMAX_DELAY);
    if (!s_shutdown && !s_error && s_initialized &&
        hosts_select(&s_hosts, index)) {
        ok = true;
        radio_save_hosts_locked();
        ESP_LOGI(TAG, "hosts slot=%d event=select", (int)s_hosts.active);
        conn = radio_drop_link_locked();
        radio_refresh_state_locked();
    }
    xSemaphoreGive(s_lock);

    if (!ok) {
        return false;
    }
    radio_restart_link(conn);
    return true;
}

void radio_pair_open(void)
{
    if (s_lock == NULL) {
        return;
    }
    bool restart = false;
    uint16_t conn = BLE_HS_CONN_HANDLE_NONE;
    xSemaphoreTake(s_lock, portMAX_DELAY);
    if (!s_shutdown && !s_error && s_initialized) {
        s_pair_deadline_ms = radio_now_ms() + RADIO_PAIR_WINDOW_MS;
        s_pair_deadline_valid = true;
        conn = radio_drop_link_locked();
        radio_refresh_state_locked();
        restart = true;
    }
    xSemaphoreGive(s_lock);
    if (restart) {
        radio_restart_link(conn);
    }
}

void radio_pair_close(void)
{
    if (s_lock == NULL) {
        return;
    }
    bool restart = false;
    uint16_t conn = BLE_HS_CONN_HANDLE_NONE;
    xSemaphoreTake(s_lock, portMAX_DELAY);
    if (!s_shutdown && !s_error && s_initialized && !s_authed) {
        restart = radio_pair_window_open_locked(radio_now_ms()) || s_connected;
        radio_close_window_locked();
        conn = radio_drop_link_locked();
        radio_refresh_state_locked();
    }
    xSemaphoreGive(s_lock);
    if (restart) {
        radio_restart_link(conn);
    }
}

uint32_t radio_pair_remaining_ms(void)
{
    if (s_lock == NULL) {
        return 0;
    }
    uint32_t remaining = 0;
    xSemaphoreTake(s_lock, portMAX_DELAY);
    if (!s_shutdown && !s_error && s_initialized &&
        !hosts_is_empty(&s_hosts) && s_pair_deadline_valid) {
        uint32_t now = radio_now_ms();
        int32_t left = (int32_t)(s_pair_deadline_ms - now);
        if (left > 0) {
            remaining = (uint32_t)left;
        }
    }
    xSemaphoreGive(s_lock);
    return remaining;
}

bool radio_take_pairing_refused(void)
{
    if (s_lock == NULL) {
        return false;
    }
    xSemaphoreTake(s_lock, portMAX_DELAY);
    bool refused = s_pairing_refused;
    s_pairing_refused = false;
    xSemaphoreGive(s_lock);
    return refused;
}

radio_result_t radio_result(void)
{
    radio_result_t result = {RADIO_RESULT_NONE, 0, 0};
    if (s_lock == NULL) {
        return result;
    }
    xSemaphoreTake(s_lock, portMAX_DELAY);
    result = radio_session_result(&s_session);
    xSemaphoreGive(s_lock);
    return result;
}

bool radio_edit_enabled(void)
{
    if (s_lock == NULL) {
        return false;
    }
    xSemaphoreTake(s_lock, portMAX_DELAY);
    bool enabled = !s_shutdown && !s_error && s_initialized &&
                   s_connected && s_authed &&
                   radio_edit_gate_enabled(&s_edit_gate);
    xSemaphoreGive(s_lock);
    return enabled;
}

static bool radio_start_locked(bool edit)
{
    if (!s_shutdown && !s_error && s_initialized &&
        s_state == RADIO_READY && s_connected && s_authed && s_subscribed &&
        s_mtu >= RADIO_MIN_MTU &&
        s_conn_handle != BLE_HS_CONN_HANDLE_NONE &&
        radio_session_state(&s_session) == RADIO_SESSION_IDLE) {
        if (edit && !radio_edit_gate_enabled(&s_edit_gate)) {
            return false;
        }
        uint16_t id = radio_new_session_locked();
        radio_session_reinit(&s_session, id, radio_session_tx, NULL);
        bool started = edit ? radio_session_start_edit(&s_session, radio_now_ms())
                            : radio_session_start(&s_session, radio_now_ms());
        if (started) {
            radio_refresh_state_locked();
            return s_state == RADIO_RECORDING;
        }
        radio_session_reset_locked();
        radio_refresh_state_locked();
    }
    return false;
}

bool radio_start(void)
{
    if (s_lock == NULL) {
        return false;
    }
    xSemaphoreTake(s_lock, portMAX_DELAY);
    bool ok = radio_start_locked(false);
    xSemaphoreGive(s_lock);
    return ok;
}

bool radio_start_edit(void)
{
    if (s_lock == NULL) {
        return false;
    }
    xSemaphoreTake(s_lock, portMAX_DELAY);
    bool ok = radio_start_locked(true);
    xSemaphoreGive(s_lock);
    return ok;
}

bool radio_audio(const uint8_t *opus, size_t bytes)
{
    if (s_lock == NULL) {
        return false;
    }
    bool ok = false;
    xSemaphoreTake(s_lock, portMAX_DELAY);
    if (!s_shutdown && s_state == RADIO_RECORDING &&
        radio_session_state(&s_session) == RADIO_SESSION_RECORDING) {
        ok = radio_session_audio(&s_session, opus, bytes, radio_now_ms());
    }
    xSemaphoreGive(s_lock);
    return ok;
}

void radio_end(void)
{
    if (s_lock == NULL) {
        return;
    }
    xSemaphoreTake(s_lock, portMAX_DELAY);
    if (!s_shutdown && s_state == RADIO_RECORDING &&
        radio_session_state(&s_session) == RADIO_SESSION_RECORDING) {
        (void)radio_session_end(&s_session, radio_now_ms());
        radio_refresh_state_locked();
    }
    xSemaphoreGive(s_lock);
}

void radio_cancel(void)
{
    if (s_lock == NULL) {
        return;
    }
    xSemaphoreTake(s_lock, portMAX_DELAY);
    if (!s_shutdown &&
        (s_state == RADIO_RECORDING || s_state == RADIO_FINISHING)) {
        radio_session_cancel(&s_session, radio_now_ms());
        radio_refresh_state_locked();
    }
    xSemaphoreGive(s_lock);
}

