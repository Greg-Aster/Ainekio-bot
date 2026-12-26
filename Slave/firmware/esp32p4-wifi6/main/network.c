#include "network.h"
#include "logs.h"
#include "board.h"
#include "config.h"
#include "controller.h"
#include "ota.h"
#include "portal.h"
#include "storage.h"
#include "system.h"
#include "ainekio/provisioning.h"

#include <inttypes.h>
#include <stdatomic.h>
#include <stdio.h>
#include <string.h>
#include "esp_event.h"
#include "esp_hosted.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_netif.h"
#include "esp_netif_sntp.h"
#include "esp_random.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "nvs.h"

static atomic_bool online, manual_ap, retry, lost, initialized, ap_running;
static atomic_bool maintenance;
static atomic_bool portal_ready;
static atomic_int wifi_issue;
static portMUX_TYPE display_lock = portMUX_INITIALIZER_UNLOCKED;
static ainekio_connection_network_t display_status;

ainekio_connection_network_t ainekio_p4_network_display_status(void)
{
    portENTER_CRITICAL(&display_lock);
    ainekio_connection_network_t status = display_status;
    portEXIT_CRITICAL(&display_lock);
    return status;
}

static void publish_display_status(const ainekio_connection_network_t *status)
{
    portENTER_CRITICAL(&display_lock);
    display_status = *status;
    portEXIT_CRITICAL(&display_lock);
}
#ifdef AINEKIO_C6_IMAGE_INCLUDED
static atomic_bool update_c6;
extern const uint8_t c6_firmware_start[] asm("_binary_c6_firmware_start");
extern const uint8_t c6_firmware_end[] asm("_binary_c6_firmware_end");

static void update_coprocessor(void)
{
    atomic_store(&maintenance, true);
    ainekio_p4_controller_quiesce();
    const size_t size = c6_firmware_end - c6_firmware_start;
    ESP_LOGI("network", "C6 update bytes=%u SHA256=%s", (unsigned)size, AINEKIO_C6_SHA256);
    esp_hosted_coprocessor_fwver_t version = {0};
    const bool known_version = esp_hosted_get_coprocessor_fwversion(&version) == ESP_OK;
    /* Espressif's host_performs_slave_ota example distinguishes pre-2.6
     * firmware (end activates) from >=2.6 (separate activate RPC). */
    const bool activate = known_version && (version.major1 > 2 || (version.major1 == 2 && version.minor1 >= 6));
    esp_err_t result = esp_hosted_slave_ota_begin();
    uint8_t chunk[1024];
    size_t offset = 0;
    while (result == ESP_OK && offset < size) {
        size_t count = size - offset;
        if (count > sizeof(chunk)) count = sizeof(chunk);
        memcpy(chunk, c6_firmware_start + offset, count);
        result = esp_hosted_slave_ota_write(chunk, count);
        if (result == ESP_OK) offset += count;
    }
    if (result == ESP_OK) result = esp_hosted_slave_ota_end();
    if (result == ESP_OK && activate) result = esp_hosted_slave_ota_activate();
    if (result != ESP_OK) {
        ESP_LOGE("network", "C6 update failed at %u/%u: %s; maintenance remains latched",
                 (unsigned)offset, (unsigned)size, esp_err_to_name(result));
        return;
    }
    ESP_LOGI("network", "C6 image transferred; restarting to verify actual firmware and networking");
    vTaskDelay(pdMS_TO_TICKS(3000));
    esp_restart();
}
#endif
static char ap_name[33], ap_key[64];
static atomic_int network_index = -1;
static atomic_uint network_generation;
static portMUX_TYPE advance_lock = portMUX_INITIALIZER_UNLOCKED;
static bool advance_requested;
static uint32_t advance_generation;
int ainekio_p4_network_index(void) { return atomic_load(&network_index); }
uint32_t ainekio_p4_network_generation(void) { return atomic_load(&network_generation); }
static esp_err_t select_network(int index)
{
    const ainekio_p4_network_profile_t *p = &ainekio_p4_boot_settings()->networks[index];
    wifi_config_t sta = {0};
    memcpy(sta.sta.ssid, p->ssid, strlen(p->ssid));
    memcpy(sta.sta.password, p->password, strlen(p->password));
    sta.sta.threshold.authmode = p->password[0] ? WIFI_AUTH_WPA2_PSK : WIFI_AUTH_OPEN;
    esp_err_t result = esp_wifi_set_config(WIFI_IF_STA, &sta);
    if (result == ESP_OK) atomic_store(&network_index, index);
    return result;
}
static esp_netif_t *station;

bool ainekio_p4_network_online(void) { return atomic_load(&online) && !atomic_load(&maintenance); }
bool ainekio_p4_network_setup_active(void) { return atomic_load(&ap_running) && !atomic_load(&maintenance); }
bool ainekio_p4_network_initialized(void) { return atomic_load(&initialized); }

static void event(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    (void)arg;
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        const bool was_online = atomic_exchange(&online, false);
        atomic_fetch_add(&network_generation, 1);
        atomic_store(&lost, true);
        const unsigned reason = ((wifi_event_sta_disconnected_t *)data)->reason;
        atomic_store(&wifi_issue, reason == WIFI_REASON_NO_AP_FOUND ? AINEKIO_SCREEN_WIFI_NOT_FOUND :
            reason == WIFI_REASON_AUTH_FAIL || reason == WIFI_REASON_4WAY_HANDSHAKE_TIMEOUT ?
            AINEKIO_SCREEN_WIFI_REJECTED : AINEKIO_SCREEN_WIFI_LOST);
        if (was_online) ainekio_p4_controller_connection_lost();
        ESP_LOGI("network", "Station disconnected reason=%u", ((wifi_event_sta_disconnected_t *)data)->reason);
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        atomic_fetch_add(&network_generation, 1);
        atomic_store(&online, true);
        atomic_store(&wifi_issue, AINEKIO_SCREEN_WIFI_UNKNOWN);
        const ip_event_got_ip_t *ip = data;
        ESP_LOGI("network", "Station IPv4=" IPSTR, IP2STR(&ip->ip_info.ip));
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_AP_STACONNECTED) {
        ESP_LOGI("network", "Setup AP client associated");
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_AP_STADISCONNECTED) {
        ESP_LOGI("network", "Setup AP client disconnected");
    }
}

static esp_err_t setup_ap(bool enable)
{
    ESP_LOGI("network", "Setup AP %s", enable ? "starting" : "stopping");
    esp_err_t result = esp_wifi_set_mode(enable ? WIFI_MODE_APSTA : WIFI_MODE_STA);
    if (result == ESP_OK) {
        atomic_store(&ap_running, enable);
        /* Keep the same HTTP owner for authenticated station maintenance.
         * The setup handlers still enforce setup-AP interface admission. */
        result = ainekio_p4_portal_start();
        atomic_store(&portal_ready, enable && result == ESP_OK);
        if (result != ESP_OK) ESP_LOGE("network", "Setup portal: %s", esp_err_to_name(result));
    }
    return result;
}

static void update_display_status(const ainekio_provisioning_t *provision, uint64_t now_ms)
{
    const int index = ainekio_p4_network_index();
    ainekio_connection_network_t status = {
        .wifi_online = ainekio_p4_network_online(),
        .has_saved_wifi = provision->has_active_wifi,
        .portal_ready = atomic_load(&portal_ready),
        .wifi_issue = atomic_load(&wifi_issue),
    };
    uint64_t deadline = 0;
    if (provision->setup_ap_running || ainekio_p4_network_setup_active())
        status.phase = AINEKIO_SCREEN_SETUP;
    else if (status.wifi_online) status.phase = AINEKIO_SCREEN_WIFI_ONLINE;
    else if (provision->state == AINEKIO_PROVISION_STATE_AUTOMATIC_RETRY) {
        status.phase = AINEKIO_SCREEN_RETRY;
        deadline = provision->state_started_ms + AINEKIO_SETUP_AP_OFF_MS;
    } else {
        status.phase = AINEKIO_SCREEN_SEARCHING;
        deadline = provision->state_started_ms + AINEKIO_WIFI_CONNECT_TIMEOUT_MS;
    }
    if (deadline > now_ms) status.seconds_remaining = (deadline - now_ms + 999) / 1000;
    if (index >= 0) snprintf(status.ssid, sizeof(status.ssid), "%s",
        ainekio_p4_boot_settings()->networks[index].ssid);
    snprintf(status.setup_ssid, sizeof(status.setup_ssid), "%s", ap_name);
    snprintf(status.setup_password, sizeof(status.setup_password), "%s", ap_key);
    esp_netif_ip_info_t ip;
    if (status.wifi_online && esp_netif_get_ip_info(station, &ip) == ESP_OK)
        snprintf(status.address, sizeof(status.address), IPSTR, IP2STR(&ip.ip));
    esp_netif_t *ap = esp_netif_get_handle_from_ifkey("WIFI_AP_DEF");
    if (status.portal_ready && ap && esp_netif_get_ip_info(ap, &ip) == ESP_OK)
        snprintf(status.setup_address, sizeof(status.setup_address), IPSTR, IP2STR(&ip.ip));
    else status.portal_ready = false;
    publish_display_status(&status);
}

static void network_task(void *arg)
{
    (void)arg;
    const ainekio_config_record_t *config = ainekio_p4_config();
    const ainekio_p4_robot_settings_t *settings = ainekio_p4_boot_settings();
    const int first_network = ainekio_p4_network_next(settings, -1);
    const bool has_wifi = first_network >= 0;
    /* Network initialization can block or fail without blocking board startup,
     * the console, or the independent output supervisor. */
    esp_err_t result = esp_hosted_init();
    if (result != ESP_OK) goto failed;
    result = esp_netif_init();
    if (result == ESP_OK) result = esp_event_loop_create_default();
    if (result != ESP_OK) goto failed;
    station = esp_netif_create_default_wifi_sta();
    if (!station || !esp_netif_create_default_wifi_ap()) { result = ESP_ERR_NO_MEM; goto failed; }
    result = esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, event, NULL);
    if (result == ESP_OK) result = esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, event, NULL);
    if (result != ESP_OK) goto failed;
    wifi_init_config_t init = WIFI_INIT_CONFIG_DEFAULT();
    result = esp_wifi_init(&init);
    if (result != ESP_OK) goto failed;
    result = esp_wifi_set_storage(WIFI_STORAGE_RAM);
    if (result != ESP_OK) goto failed;
    esp_hosted_coprocessor_fwver_t version = {0};
    result = esp_hosted_get_coprocessor_fwversion(&version);
    if (result == ESP_OK)
        ESP_LOGI("network", "C6 firmware=%" PRIu32 ".%" PRIu32 ".%" PRIu32 " rev=%" PRId32,
                 version.major1, version.minor1, version.patch1, version.revision);
    else ESP_LOGE("network", "C6 firmware query failed: %s; pairing UNVERIFIED", esp_err_to_name(result));
    wifi_config_t ap = {.ap={.ssid_len=strlen(ap_name), .channel=1, .max_connection=2, .authmode=ap_key[0] ? WIFI_AUTH_WPA2_PSK : WIFI_AUTH_OPEN}};
    memcpy(ap.ap.ssid, ap_name, strlen(ap_name));
    memcpy(ap.ap.password, ap_key, strlen(ap_key));
    result = esp_wifi_set_mode(WIFI_MODE_APSTA);
    if (result == ESP_OK) result = esp_wifi_set_config(WIFI_IF_AP, &ap);
    if (has_wifi && result == ESP_OK) result = select_network(first_network);
    if (result == ESP_OK) result = esp_wifi_set_mode(has_wifi ? WIFI_MODE_STA : WIFI_MODE_APSTA);
    if (result == ESP_OK) result = esp_wifi_start();
    if (result != ESP_OK) goto failed;
    {
        /* Hosted forwards this to the C6. Keep command traffic awake instead
         * of waiting for the AP's DTIM while JPEG data shares the link. */
        const esp_err_t set_power_save = esp_wifi_set_ps(WIFI_PS_NONE);
        wifi_ps_type_t power_save = WIFI_PS_NONE;
        const esp_err_t query = esp_wifi_get_ps(&power_save);
        char report[128];
        snprintf(report, sizeof(report), "C6 Wi-Fi power_save=%d set=%s query=%s (0=none, 1=min, 2=max)",
                 (int)power_save, esp_err_to_name(set_power_save), esp_err_to_name(query));
        ainekio_p4_log_stage(report);
        ESP_LOGI("network", "%s", report);
    }
    atomic_store(&initialized, true);
    atomic_store(&ap_running, !has_wifi);
    {
        const esp_err_t portal = ainekio_p4_portal_start();
        atomic_store(&portal_ready, !has_wifi && portal == ESP_OK);
        if (portal != ESP_OK)
            ESP_LOGE("network", "Setup portal unavailable; serial configuration remains available");
    }
    /* SDMMC initialization is not thread-safe. Hosted has finished claiming
     * slot 1 before the independent removable-card task may claim slot 0. */
    if (ainekio_p4_storage_start() != ESP_OK) ESP_LOGE("network", "Storage task could not start");
    ainekio_provisioning_t provision;
    ainekio_provisioning_init(&provision, has_wifi ? AINEKIO_CONFIG_STATUS_VALID : AINEKIO_CONFIG_STATUS_MISSING,
                              esp_timer_get_time() / 1000U);
    uint64_t last_connect_ms = 0, profile_started_ms = esp_timer_get_time() / 1000U;
    bool time_service_started = false;
    for (;;) {
#ifdef AINEKIO_C6_IMAGE_INCLUDED
        if (atomic_exchange(&update_c6, false)) update_coprocessor();
#endif
        if (atomic_load(&maintenance)) { vTaskDelay(pdMS_TO_TICKS(100)); continue; }
        const uint64_t now_ms = esp_timer_get_time() / 1000U;
        bool needs_tls_time = false;
        for (unsigned i=0; i<AINEKIO_NETWORK_SLOTS; ++i)
            if (settings->networks[i].ssid[0] && !strncmp(settings->networks[i].endpoint, "wss://", 6))
                needs_tls_time = true;
        if (!time_service_started && atomic_load(&online) && config && needs_tls_time) {
            /* TLS needs wall-clock certificate validation. Time sync never
             * blocks board startup; command deadlines remain monotonic. */
            esp_sntp_config_t time_config = ESP_NETIF_SNTP_DEFAULT_CONFIG("pool.ntp.org");
            time_config.wait_for_sync = false;
            const esp_err_t time_result = esp_netif_sntp_init(&time_config);
            time_service_started = true;
            if (time_result != ESP_OK) ESP_LOGE("network", "TLS time service: %s", esp_err_to_name(time_result));
        }
        if (atomic_exchange(&lost, false)) ainekio_provisioning_on_wifi_lost(&provision, now_ms);
        if (atomic_exchange(&manual_ap, false)) {
            ainekio_provisioning_request_manual(&provision, AINEKIO_PROVISION_REASON_DASHBOARD_REQUEST, now_ms);
        }
        if (atomic_exchange(&retry, false)) {
            ainekio_provisioning_init(&provision, has_wifi ? AINEKIO_CONFIG_STATUS_VALID : AINEKIO_CONFIG_STATUS_MISSING, now_ms);
            if (has_wifi) setup_ap(false);
        }
        ainekio_provisioning_tick(&provision, now_ms);
        /* AP+STA can retain its address throughout manual setup. Returning to
         * station operation must report that existing link; there may be no
         * new GOT_IP event to finish the provisioning transition. */
        if (atomic_load(&online)) ainekio_provisioning_on_active_wifi_ip(&provision, now_ms);
        const ainekio_provision_actions_t actions = ainekio_provisioning_take_actions(&provision);
        if (actions & AINEKIO_PROVISION_ACTION_START_SETUP_AP) setup_ap(true);
        if (actions & AINEKIO_PROVISION_ACTION_STOP_SETUP_AP) setup_ap(false);
        bool do_advance = false;
        uint32_t req_generation = 0;
        portENTER_CRITICAL(&advance_lock);
        if (advance_requested) {
            do_advance = true;
            req_generation = advance_generation;
            advance_requested = false;
        }
        portEXIT_CRITICAL(&advance_lock);
        if (do_advance && has_wifi && !atomic_load(&maintenance) &&
            !atomic_load(&ap_running) && !provision.setup_ap_running &&
            !ainekio_p4_ota_busy() && req_generation == atomic_load(&network_generation)) {
            const int current = ainekio_p4_network_index();
            const int next = ainekio_p4_network_next(settings, current);
            if (next >= 0 && next != current) {
                ESP_LOGI("network", "No reachable gateway on slot %d (%s); switching to slot %d (%s)",
                         current, settings->networks[current].ssid, next, settings->networks[next].ssid);
                atomic_store(&online, false);
                atomic_fetch_add(&network_generation, 1);
                ainekio_provisioning_on_wifi_lost(&provision, now_ms);
                (void)esp_wifi_disconnect();
                result = select_network(next);
                if (result != ESP_OK) ESP_LOGW("network", "Profile switch failed: %s", esp_err_to_name(result));
                profile_started_ms = now_ms;
                last_connect_ms = 0;
            }
        }
        if (atomic_load(&online)) profile_started_ms = now_ms;
        if (has_wifi && !atomic_load(&online) &&
            !atomic_load(&ap_running) && !provision.setup_ap_running &&
            now_ms - profile_started_ms >= 15000U) {
            const int next = ainekio_p4_network_next(settings, ainekio_p4_network_index());
            if (next != ainekio_p4_network_index()) {
                (void)esp_wifi_disconnect();
                result = select_network(next);
                if (result != ESP_OK) ESP_LOGW("network", "Profile switch failed: %s", esp_err_to_name(result));
            }
            profile_started_ms = now_ms;
        }
        if (has_wifi && !atomic_load(&online) &&
            ((actions & AINEKIO_PROVISION_ACTION_CONNECT_ACTIVE_WIFI) || now_ms - last_connect_ms >= 5000U)) {
            result = esp_wifi_connect();
            last_connect_ms = now_ms;
            if (result != ESP_OK) ESP_LOGW("network", "Station connect: %s", esp_err_to_name(result));
        }
        update_display_status(&provision, now_ms);
        vTaskDelay(pdMS_TO_TICKS(100));
    }
failed:
    publish_display_status(&(ainekio_connection_network_t){.phase=AINEKIO_SCREEN_WIFI_FAILED});
    ESP_LOGE("network", "Network initialization failed: %s; outputs disabled, console available", esp_err_to_name(result));
    vTaskDelete(NULL);
}

esp_err_t ainekio_p4_network_prepare(void)
{
    uint8_t mac[6];
    esp_read_mac(mac, ESP_MAC_BASE);
    snprintf(ap_name, sizeof(ap_name), "Ainekio-P4-%02X%02X%02X", mac[3], mac[4], mac[5]);
    const ainekio_p4_robot_settings_t *settings = ainekio_p4_boot_settings();
    if (settings->setup_password_set) {
        strcpy(ap_key, settings->setup_password);
        return ESP_OK;
    }
    nvs_handle_t nvs;
    esp_err_t result = nvs_open("p4_network", NVS_READWRITE, &nvs);
    if (result != ESP_OK) return result;
    size_t key_size = sizeof(ap_key);
    result = nvs_get_str(nvs, "setup_key", ap_key, &key_size);
    if (result == ESP_ERR_NVS_NOT_FOUND) {
        snprintf(ap_key, sizeof(ap_key), "%08" PRIx32 "%08" PRIx32, esp_random(), esp_random());
        result = nvs_set_str(nvs, "setup_key", ap_key);
        if (result == ESP_OK) result = nvs_commit(nvs);
    }
    nvs_close(nvs);
    if (result != ESP_OK || strlen(ap_key) != 16) return result == ESP_OK ? ESP_ERR_INVALID_STATE : result;
    return ESP_OK;
}

esp_err_t ainekio_p4_network_start(void)
{
    if (!ainekio_p4_wifi_password_valid(ap_key, sizeof(ap_key), false)) return ESP_ERR_INVALID_STATE;
    return xTaskCreate(network_task, "network", 8192, NULL, 4, NULL) == pdPASS ? ESP_OK : ESP_ERR_NO_MEM;
}

esp_err_t ainekio_p4_network_setup(void)
{
    if (!atomic_load(&initialized) || atomic_load(&maintenance)) return ESP_ERR_INVALID_STATE;
    atomic_store(&manual_ap, true);
    return ESP_OK;
}

esp_err_t ainekio_p4_network_retry(void)
{
    if (!atomic_load(&initialized) || atomic_load(&maintenance)) return ESP_ERR_INVALID_STATE;
    atomic_store(&retry, true);
    return ESP_OK;
}

bool ainekio_p4_network_advance(uint32_t failed_generation)
{
    if (!atomic_load(&initialized) || atomic_load(&maintenance) ||
        atomic_load(&ap_running) || ainekio_p4_ota_busy())
        return false;
    const ainekio_p4_robot_settings_t *settings = ainekio_p4_boot_settings();
    const int current = ainekio_p4_network_index();
    const int next = ainekio_p4_network_next(settings, current);
    if (next < 0 || next == current || failed_generation != atomic_load(&network_generation))
        return false;
    portENTER_CRITICAL(&advance_lock);
    advance_requested = true;
    advance_generation = failed_generation;
    portEXIT_CRITICAL(&advance_lock);
    return true;
}

esp_err_t ainekio_p4_network_reset(void)
{
    if (ainekio_p4_system_status().restart_pending) return ESP_ERR_INVALID_STATE;
    ainekio_pca_emergency_disable(ainekio_p4_output(), AINEKIO_PCA_FAULT_EMERGENCY);
    esp_err_t result = ainekio_p4_config_reset_network();
    return result == ESP_OK ? ainekio_p4_system_restart() : result;
}

void ainekio_p4_network_suspend(void)
{
    atomic_store(&maintenance, true);
    (void)ainekio_p4_portal_stop();
    (void)esp_wifi_stop();
    atomic_store(&online, false);
    atomic_store(&ap_running, false);
}

int ainekio_p4_network_command(int argc, char **argv)
{
#ifdef AINEKIO_C6_IMAGE_INCLUDED
    if (argc == 2 && strcmp(argv[1], "c6-update") == 0) {
        if (!atomic_load(&initialized) || atomic_load(&maintenance)) return 1;
        atomic_store(&maintenance, true);
        ainekio_pca_emergency_disable(ainekio_p4_output(), AINEKIO_PCA_FAULT_EMERGENCY);
        atomic_store(&update_c6, true);
        return 0;
    }
#endif
    if (argc == 2 && strcmp(argv[1], "ap") == 0) return ainekio_p4_network_setup() == ESP_OK ? 0 : 1;
    else if (argc == 2 && strcmp(argv[1], "retry") == 0) return ainekio_p4_network_retry() == ESP_OK ? 0 : 1;
    else if (argc == 2 && strcmp(argv[1], "reset") == 0) return ainekio_p4_network_reset() == ESP_OK ? 0 : 1;
    else if (argc == 2 && strcmp(argv[1], "key") == 0) printf("Setup SSID=%s password=%s\n", ap_name, ap_key);
    else if (argc != 1) return 1;
    printf("network initialized=%d station=%d setup_ap=%d SSID=%s\n",
           atomic_load(&initialized), atomic_load(&online), atomic_load(&ap_running), ap_name);
    if (atomic_load(&online)) {
        esp_netif_ip_info_t info;
        if (esp_netif_get_ip_info(station, &info) == ESP_OK) printf("station ip=" IPSTR "\n", IP2STR(&info.ip));
    }
    return 0;
}
