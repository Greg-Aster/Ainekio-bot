#include "config.h"
#include "board.h"
#include "controller.h"
#include "system.h"
#ifdef CONFIG_AINEKIO_MODEL_V1_8SERVO
#include "ainekio/v1_model.h"
#elif defined(CONFIG_AINEKIO_MODEL_V3_12SERVO)
#include "ainekio/v3_model.h"
#endif

#include <stdio.h>
#include <math.h>
#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>
#include "nvs.h"
#include "esp_system.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"

/* This target owns its NVS namespace. The portable configuration store still
 * owns validation, generation, staged records and commit selection. */
static ainekio_config_store_t store;
static ainekio_config_record_t boot_config;
static bool boot_configured;
static ainekio_p4_robot_settings_t boot_settings, saved_settings;
static SemaphoreHandle_t config_lock;
/* Output snapshots only copy RAM. NVS transactions retain config_lock and
 * never hold this short critical section across validation or flash I/O. */
static portMUX_TYPE snapshot_lock = portMUX_INITIALIZER_UNLOCKED;
static ainekio_p4_calibration_t calibration;
static ainekio_p4_joint_record_t committed;
/* Independent of joint calibration. Readers never take the NVS write lock. */
static _Atomic float motion_rate = AINEKIO_MOTION_RATE_DEFAULT;
static atomic_bool motion_rate_saved;
static _Atomic uint32_t idle_rest_seconds=180;
static atomic_bool idle_rest_saved;
static atomic_bool joint_speed_saved;
static atomic_bool balance_enabled = true;
static atomic_bool walking_feedback_enabled, walking_feedback_saved;
static atomic_bool balance_saved, balance_tuning_saved;
static ainekio_v2_balance_tuning_t balance_tuning=AINEKIO_V2_BALANCE_TUNING_DEFAULT;
typedef struct {
    uint32_t version, enabled;
    ainekio_v2_balance_tuning_t tuning;
} balance_record_t;
typedef struct {
    uint32_t version;
    uint8_t style;
    uint8_t tint_all;
    int16_t hue_deg;
} face_theme_record_t;
_Static_assert(sizeof(face_theme_record_t) == 8U, "Face theme NVS record layout mismatch");
#ifdef CONFIG_AINEKIO_DISPLAY_ILI9341
#define AINEKIO_P4_DEFAULT_FACE_STYLE ((uint32_t)AINEKIO_PROTOCOL_FACE_STYLE_CYCLOPS)
#else
#define AINEKIO_P4_DEFAULT_FACE_STYLE ((uint32_t)AINEKIO_PROTOCOL_FACE_STYLE_VISOR)
#endif
static _Atomic uint32_t face_theme_packed = (0xFFFFU << 16U) | AINEKIO_P4_DEFAULT_FACE_STYLE;
static face_theme_record_t committed_face_theme;
static bool has_committed_face_theme;

static uint32_t pack_face_theme(ainekio_p4_face_theme_t theme)
{
    const uint32_t hue_bits = (uint32_t)(uint16_t)theme.hue_deg;
    return (uint32_t)theme.style |
           (theme.tint_all ? (1U << 8U) : 0U) |
           (theme.saved ? (1U << 9U) : 0U) |
           (hue_bits << 16U);
}

static ainekio_p4_face_theme_t unpack_face_theme(uint32_t packed)
{
    const uint16_t hue_u = (uint16_t)(packed >> 16U);
    const int16_t hue = hue_u >= 0x8000U ? (int16_t)((int32_t)hue_u - 0x10000) : (int16_t)hue_u;
    return (ainekio_p4_face_theme_t){
        .style = (uint8_t)(packed & 0xFFU),
        .hue_deg = hue,
        .tint_all = ((packed >> 8U) & 1U) != 0U,
        .saved = ((packed >> 9U) & 1U) != 0U,
    };
}
static bool tuning_valid(const ainekio_v2_balance_tuning_t *t)
{
    return isfinite(t->strength) && t->strength>=0.F && isfinite(t->damping) && t->damping>=0.F &&
        isfinite(t->roll_deg) && isfinite(t->pitch_deg);
}
_Static_assert(AINEKIO_BODY_JOINT_COUNT == AINEKIO_PCA_BODY_CHANNELS, "Joint/channel count mismatch");

static bool joints_valid(const ainekio_p4_joint_config_t *joints)
{
    if (!ainekio_p4_joints_valid(joints)) return false;
    const ainekio_pca9685_t *output = ainekio_p4_output();
    for (size_t i=0; i<AINEKIO_BODY_JOINT_COUNT; ++i)
        if (!ainekio_pca_pulse_valid(output, joints[i].home_us)) return false;
    return true;
}

static ainekio_store_result_t blob(const char *key, void *data, size_t size, bool write)
{
    nvs_handle_t nvs;
    esp_err_t result = nvs_open("p4_config", write ? NVS_READWRITE : NVS_READONLY, &nvs);
    if (result == ESP_OK) {
        size_t actual = size;
        result = write ? nvs_set_blob(nvs, key, data, size) : nvs_get_blob(nvs, key, data, &actual);
        if (write && result == ESP_OK) result = nvs_commit(nvs);
        if (!write && result == ESP_OK && actual != size) result = ESP_ERR_NVS_INVALID_LENGTH;
        nvs_close(nvs);
    }
    if (result == ESP_OK) return AINEKIO_STORE_OK;
    if (result == ESP_ERR_NVS_NOT_FOUND) return AINEKIO_STORE_NOT_FOUND;
    if (result == ESP_ERR_NVS_INVALID_LENGTH || result == ESP_ERR_NVS_TYPE_MISMATCH)
        return AINEKIO_STORE_CORRUPT;
    return AINEKIO_STORE_IO_ERROR;
}
static const char *slot_key(ainekio_config_slot_t slot)
{
    return slot == AINEKIO_CONFIG_SLOT_A ? "slot_a" : "slot_b";
}
static ainekio_store_result_t read_meta(void *p, ainekio_config_meta_t *m)
{ (void)p; return blob("meta", m, sizeof(*m), false); }
static ainekio_store_result_t write_meta(void *p, const ainekio_config_meta_t *m)
{ (void)p; return blob("meta", (void *)m, sizeof(*m), true); }
static ainekio_store_result_t read_record(void *p, ainekio_config_slot_t s, ainekio_config_record_t *r)
{ (void)p; return blob(slot_key(s), r, sizeof(*r), false); }
static ainekio_store_result_t write_record(void *p, ainekio_config_slot_t s, const ainekio_config_record_t *r)
{ (void)p; return blob(slot_key(s), (void *)r, sizeof(*r), true); }
static ainekio_store_result_t erase_record(void *p, ainekio_config_slot_t slot)
{
    (void)p;
    nvs_handle_t nvs;
    esp_err_t result = nvs_open("p4_config", NVS_READWRITE, &nvs);
    if (result != ESP_OK) return AINEKIO_STORE_IO_ERROR;
    result = nvs_erase_key(nvs, slot_key(slot));
    if (result == ESP_ERR_NVS_NOT_FOUND) result = ESP_OK;
    if (result == ESP_OK) result = nvs_commit(nvs);
    nvs_close(nvs);
    return result == ESP_OK ? AINEKIO_STORE_OK : AINEKIO_STORE_IO_ERROR;
}

esp_err_t ainekio_p4_config_init(void)
{
    config_lock = xSemaphoreCreateMutex();
    if (!config_lock) return ESP_ERR_NO_MEM;
    const ainekio_config_store_port_t port = {
        .read_meta=read_meta, .write_meta=write_meta, .read_record=read_record,
        .write_record=write_record, .erase_record=erase_record,
    };
    ainekio_config_store_init(&store, &port);
    const ainekio_config_load_result_t result = ainekio_config_store_load(&store);
    boot_configured = store.has_active;
    boot_config = store.active;
    saved_settings = (ainekio_p4_robot_settings_t){.version=1};
    const ainekio_store_result_t settings_result = blob("robot_settings", &saved_settings, sizeof(saved_settings), false);
    if (settings_result == AINEKIO_STORE_NOT_FOUND) {
        saved_settings = (ainekio_p4_robot_settings_t){.version=1};
        if (boot_configured) {
            strcpy(saved_settings.robot_id, boot_config.robot_id);
            strcpy(saved_settings.robot_token, boot_config.robot_token);
            strcpy(saved_settings.networks[0].ssid, boot_config.wifi_ssid);
            strcpy(saved_settings.networks[0].password, boot_config.wifi_psk);
            strcpy(saved_settings.networks[0].endpoint, boot_config.endpoint_url);
        }
    } else if (settings_result != AINEKIO_STORE_OK || !ainekio_p4_robot_settings_valid(&saved_settings)) {
        puts("Robot settings unavailable; refusing to use stale credentials.");
        return ESP_FAIL;
    }
    boot_settings = saved_settings;
    boot_configured = boot_settings.robot_id[0] && boot_settings.robot_token[0];
    if (boot_configured) {
        boot_config.schema_version = AINEKIO_NVS_SCHEMA_VERSION;
        boot_config.generation = boot_settings.revision + 1U;
        boot_config.complete = true;
        strcpy(boot_config.robot_id, boot_settings.robot_id);
        strcpy(boot_config.robot_token, boot_settings.robot_token);
        int index = ainekio_p4_network_next(&boot_settings, -1);
        const ainekio_p4_network_profile_t empty = {0};
        const ainekio_p4_network_profile_t *p = index < 0 ? &empty : &boot_settings.networks[index];
        strcpy(boot_config.wifi_ssid, p->ssid);
        strcpy(boot_config.wifi_psk, p->password);
        strcpy(boot_config.endpoint_url, p->endpoint);
        strcpy(boot_config.transport_mode, !strncmp(p->endpoint, "wss://", 6) ? "remote" : "local");
    }
    uint32_t rest=180;
    const bool rest_saved=blob("idle_rest_s",&rest,sizeof rest,false)==AINEKIO_STORE_OK;
    atomic_store(&idle_rest_seconds,rest_saved ? rest : 180);
    atomic_store(&idle_rest_saved,rest_saved);
    float rate = AINEKIO_MOTION_RATE_DEFAULT;
    const ainekio_store_result_t rate_result = blob("motion_rate", &rate, sizeof(rate), false);
    const bool rate_valid = rate_result == AINEKIO_STORE_OK &&
        isfinite(rate) && rate > 0.F;
    atomic_store(&motion_rate, rate_valid ? rate : AINEKIO_MOTION_RATE_DEFAULT);
    atomic_store(&motion_rate_saved, rate_valid);
    if (rate_result != AINEKIO_STORE_NOT_FOUND && !rate_valid)
        puts("Motion speed unavailable; using 2x until a setting is saved.");
#ifdef CONFIG_AINEKIO_MODEL_V1_8SERVO
    float limit = AINEKIO_V1_MAX_SPEED_DEG_S;
#elif defined(CONFIG_AINEKIO_MODEL_V3_12SERVO)
    float limit = AINEKIO_V3_MAX_SPEED_DEG_S;
#else
    float limit = ainekio_v2_joint_speed_default();
#endif
    const ainekio_store_result_t limit_result = blob("joint_speed", &limit, sizeof(limit), false);
    const bool limit_valid = limit_result == AINEKIO_STORE_OK && isfinite(limit) && limit > 0.F;
#ifdef CONFIG_AINEKIO_MODEL_V1_8SERVO
    ainekio_v2_joint_speed_set(limit_valid ? limit : AINEKIO_V1_MAX_SPEED_DEG_S);
#elif defined(CONFIG_AINEKIO_MODEL_V3_12SERVO)
    ainekio_v2_joint_speed_set(limit_valid ? limit : AINEKIO_V3_MAX_SPEED_DEG_S);
#else
    ainekio_v2_joint_speed_set(limit_valid ? limit : ainekio_v2_joint_speed_default());
#endif
    atomic_store(&joint_speed_saved, limit_valid);
    uint8_t walking=0;
    const bool walking_valid=blob("walk_feedback",&walking,sizeof(walking),false)==AINEKIO_STORE_OK && walking<=1;
    atomic_store(&walking_feedback_enabled,walking_valid && walking!=0);
    atomic_store(&walking_feedback_saved,walking_valid);
    uint8_t leveling = 1;
    const ainekio_store_result_t leveling_result = blob("balance_enable", &leveling, sizeof(leveling), false);
    const bool leveling_valid = leveling_result == AINEKIO_STORE_OK && leveling <= 1;
    atomic_store(&balance_enabled, leveling_valid ? leveling != 0 : true);
    atomic_store(&balance_saved, leveling_valid);
    /* Upgrade the original On/Off value without changing the owner's choice. */
    balance_record_t level_config={0};
    const bool level_config_valid=blob("balance_cfg",&level_config,sizeof(level_config),false)==AINEKIO_STORE_OK &&
        level_config.version==1 && level_config.enabled<=1 && tuning_valid(&level_config.tuning);
    balance_tuning=level_config_valid ? level_config.tuning : AINEKIO_V2_BALANCE_TUNING_DEFAULT;
    atomic_store(&balance_tuning_saved,level_config_valid);
    if(level_config_valid) {
        atomic_store(&balance_enabled,level_config.enabled!=0);
        atomic_store(&balance_saved,true);
    }
    face_theme_record_t theme_record = {0};
    const bool theme_valid = blob("face_theme", &theme_record, sizeof(theme_record), false) == AINEKIO_STORE_OK &&
        theme_record.version == 1U &&
        theme_record.style < (uint8_t)AINEKIO_PROTOCOL_FACE_STYLE_COUNT &&
        theme_record.tint_all <= 1U &&
        theme_record.hue_deg >= -1 && theme_record.hue_deg <= 359;
    has_committed_face_theme = theme_valid;
    committed_face_theme = theme_valid ? theme_record : (face_theme_record_t){0};
    atomic_store(&face_theme_packed, pack_face_theme((ainekio_p4_face_theme_t){
        .style = theme_valid ? theme_record.style : (uint8_t)AINEKIO_P4_DEFAULT_FACE_STYLE,
        .hue_deg = theme_valid ? theme_record.hue_deg : -1,
        .tint_all = theme_valid && theme_record.tint_all != 0U,
        .saved = theme_valid,
    }));
    const bool defaults_valid = ainekio_p4_joint_defaults(calibration.joints);
    const ainekio_store_result_t saved = blob("joint_mapping", &committed, sizeof(committed), false);
    if (saved == AINEKIO_STORE_OK && committed.version == 1 && joints_valid(committed.joints)) {
        memcpy(calibration.joints, committed.joints, sizeof(calibration.joints));
        calibration.valid = calibration.saved = calibration.profile_confirmed = true;
    } else if (saved == AINEKIO_STORE_NOT_FOUND && defaults_valid) {
        calibration.valid = calibration.dirty = true;
        puts("No saved joint mapping. Stage and save calibration before automatic Home.");
    }
    calibration.valid = calibration.valid && joints_valid(calibration.joints);
    if (!calibration.valid) puts("Joint settings unreadable or invalid; automatic home disabled. Repair and save calibration.");
    printf("configuration load=%d; configured=%d\n", result, store.has_active);
    return result == AINEKIO_CONFIG_LOAD_IO_ERROR ? ESP_FAIL : ESP_OK;
}

uint32_t ainekio_p4_idle_rest_seconds(void) { return atomic_load(&idle_rest_seconds); }
bool ainekio_p4_idle_rest_saved(void) { return atomic_load(&idle_rest_saved); }
esp_err_t ainekio_p4_idle_rest_save(uint32_t seconds)
{
    if(blob("idle_rest_s",&seconds,sizeof seconds,true)!=AINEKIO_STORE_OK)return ESP_FAIL;
    atomic_store(&idle_rest_seconds,seconds);
    atomic_store(&idle_rest_saved,true);
    return ESP_OK;
}

ainekio_p4_face_theme_t ainekio_p4_face_theme(void)
{
    return unpack_face_theme(atomic_load(&face_theme_packed));
}

const char *ainekio_p4_face_style_key(uint8_t style)
{
    static const char *const keys[AINEKIO_PROTOCOL_FACE_STYLE_COUNT] = {
        "visor", "cyclops", "retro_oled", "mecha_slit", "aperture"
    };
    return style < (uint8_t)AINEKIO_PROTOCOL_FACE_STYLE_COUNT ? keys[style] : "visor";
}

esp_err_t ainekio_p4_face_theme_configure(const uint8_t *style, const int16_t *hue_deg,
                                          const bool *tint_all, bool save)
{
    if (!style && !hue_deg && !tint_all) return ESP_ERR_INVALID_ARG;
    if (style && *style >= (uint8_t)AINEKIO_PROTOCOL_FACE_STYLE_COUNT) return ESP_ERR_INVALID_ARG;
    if (hue_deg && (*hue_deg < -1 || *hue_deg > 359)) return ESP_ERR_INVALID_ARG;
    xSemaphoreTake(config_lock, portMAX_DELAY);
    ainekio_p4_face_theme_t next = unpack_face_theme(atomic_load(&face_theme_packed));
    if (style) next.style = *style;
    if (hue_deg) next.hue_deg = *hue_deg;
    if (tint_all) next.tint_all = *tint_all;
    const face_theme_record_t candidate = {
        .version = 1U,
        .style = next.style,
        .tint_all = next.tint_all ? 1U : 0U,
        .hue_deg = next.hue_deg,
    };
    const bool matches_committed = has_committed_face_theme &&
        committed_face_theme.style == candidate.style &&
        committed_face_theme.tint_all == candidate.tint_all &&
        committed_face_theme.hue_deg == candidate.hue_deg;
    if (save) {
        if (!matches_committed) {
            if (blob("face_theme", (void *)&candidate, sizeof(candidate), true) != AINEKIO_STORE_OK) {
                xSemaphoreGive(config_lock);
                return ESP_FAIL;
            }
            committed_face_theme = candidate;
            has_committed_face_theme = true;
        }
        next.saved = true;
    } else {
        next.saved = matches_committed;
    }
    atomic_store(&face_theme_packed, pack_face_theme(next));
    xSemaphoreGive(config_lock);
    return ESP_OK;
}

bool ainekio_p4_walking_feedback_enabled(void) { return atomic_load(&walking_feedback_enabled); }
bool ainekio_p4_walking_feedback_saved(void) { return atomic_load(&walking_feedback_saved); }
esp_err_t ainekio_p4_walking_feedback_save(bool enabled)
{
    uint8_t value=enabled?1:0;
    if(blob("walk_feedback",&value,sizeof(value),true)!=AINEKIO_STORE_OK)return ESP_FAIL;
    atomic_store(&walking_feedback_enabled,enabled);
    atomic_store(&walking_feedback_saved,true);
    return ESP_OK;
}

bool ainekio_p4_balance_enabled(void) { return atomic_load(&balance_enabled); }
bool ainekio_p4_balance_saved(void) { return atomic_load(&balance_saved); }
ainekio_v2_balance_tuning_t ainekio_p4_balance_tuning(void)
{
    portENTER_CRITICAL(&snapshot_lock);
    const ainekio_v2_balance_tuning_t result=balance_tuning;
    portEXIT_CRITICAL(&snapshot_lock);
    return result;
}
bool ainekio_p4_balance_tuning_saved(void) { return atomic_load(&balance_tuning_saved); }
esp_err_t ainekio_p4_balance_configure(bool enabled,const ainekio_v2_balance_tuning_t *tuning)
{
    const balance_record_t record={.version=1,.enabled=enabled ? 1 : 0,
        .tuning=tuning ? *tuning : ainekio_p4_balance_tuning()};
    if(!tuning_valid(&record.tuning))return ESP_ERR_INVALID_ARG;
    /* Commit the whole selection together; the output task never waits on NVS. */
    if(blob("balance_cfg",(void *)&record,sizeof(record),true)!=AINEKIO_STORE_OK)return ESP_FAIL;
    xSemaphoreTake(config_lock,portMAX_DELAY);
    portENTER_CRITICAL(&snapshot_lock);
    balance_tuning=record.tuning;
    portEXIT_CRITICAL(&snapshot_lock);
    atomic_store(&balance_enabled,enabled);
    atomic_store(&balance_saved,true);
    atomic_store(&balance_tuning_saved,true);
    xSemaphoreGive(config_lock);
    return ESP_OK;
}
esp_err_t ainekio_p4_balance_save(bool enabled)
{ return ainekio_p4_balance_configure(enabled,NULL); }

bool ainekio_p4_joint_speed_saved(void) { return atomic_load(&joint_speed_saved); }
esp_err_t ainekio_p4_joint_speed_save(float limit)
{
    if (!isfinite(limit) || limit <= 0.F) return ESP_ERR_INVALID_ARG;
    if (ainekio_pca_status(ainekio_p4_output()).armed) return ESP_ERR_INVALID_STATE;
    if (blob("joint_speed", &limit, sizeof(limit), true) != AINEKIO_STORE_OK) return ESP_FAIL;
    ainekio_v2_joint_speed_set(limit);
    atomic_store(&joint_speed_saved,true);
    return ESP_OK;
}

float ainekio_p4_motion_rate(void) { return atomic_load(&motion_rate); }
bool ainekio_p4_motion_rate_saved(void) { return atomic_load(&motion_rate_saved); }
esp_err_t ainekio_p4_motion_rate_save(float rate)
{
    if (!isfinite(rate) || rate <= 0.F) return ESP_ERR_INVALID_ARG;
    if (ainekio_pca_status(ainekio_p4_output()).armed) return ESP_ERR_INVALID_STATE;
    const ainekio_store_result_t result = blob("motion_rate", &rate, sizeof(rate), true);
    if (result != AINEKIO_STORE_OK) return ESP_FAIL;
    atomic_store(&motion_rate, rate);
    atomic_store(&motion_rate_saved, true);
    return ESP_OK;
}

const ainekio_config_record_t *ainekio_p4_config(void)
{
    return boot_configured ? &boot_config : NULL;
}

ainekio_p4_calibration_t ainekio_p4_calibration(void)
{
    portENTER_CRITICAL(&snapshot_lock);
    const ainekio_p4_calibration_t result = calibration;
    portEXIT_CRITICAL(&snapshot_lock);
    return result;
}

bool ainekio_p4_home_pulses(uint16_t pulses[AINEKIO_BODY_JOINT_COUNT])
{
    if (!pulses) return false;
    const ainekio_p4_calibration_t state = ainekio_p4_calibration();
    memset(pulses, 0, sizeof(uint16_t) * AINEKIO_BODY_JOINT_COUNT);
    if (!state.valid) return false;
    for (size_t i=0; i<AINEKIO_BODY_JOINT_COUNT; ++i)
        if (state.joints[i].channel >= 0) pulses[state.joints[i].channel] = state.joints[i].home_us;
    return true;
}

bool ainekio_p4_frame_pulses(const ainekio_v2_frame_t *frame,
                           uint16_t pulses[AINEKIO_BODY_JOINT_COUNT])
{
    if (!pulses) return false;
    const ainekio_p4_calibration_t state = ainekio_p4_calibration();
    if (!state.valid || !state.profile_confirmed) { memset(pulses, 0, sizeof(uint16_t) * AINEKIO_BODY_JOINT_COUNT); return false; }
    if (!ainekio_p4_joint_map_frame(state.joints, frame, pulses)) return false;
    for (size_t i=0; i<AINEKIO_BODY_JOINT_COUNT; ++i) {
        if (pulses[i] && !ainekio_pca_pulse_valid(ainekio_p4_output(), pulses[i])) {
            memset(pulses, 0, sizeof(uint16_t) * AINEKIO_BODY_JOINT_COUNT);
            return false;
        }
    }
    return true;
}

esp_err_t ainekio_p4_calibration_stage(uint8_t id, const ainekio_p4_joint_config_t *joint)
{
    if (id >= AINEKIO_P4_ACTIVE_JOINTS || !joint) return ESP_ERR_INVALID_ARG;
    xSemaphoreTake(config_lock, portMAX_DELAY);
    ainekio_p4_calibration_t candidate = calibration;
    candidate.joints[id] = *joint;
    esp_err_t result = ESP_ERR_INVALID_ARG;
    if (joints_valid(candidate.joints)) {
        candidate.valid = true;
        candidate.saved = committed.version == 1 &&
            memcmp(candidate.joints, committed.joints, sizeof(committed.joints)) == 0;
        candidate.dirty = !candidate.saved;
        portENTER_CRITICAL(&snapshot_lock);
        calibration = candidate;
        portEXIT_CRITICAL(&snapshot_lock);
        result = ESP_OK;
    }
    xSemaphoreGive(config_lock);
    return result;
}

esp_err_t ainekio_p4_calibration_save(void)
{
    xSemaphoreTake(config_lock, portMAX_DELAY);
    if (!calibration.valid) { xSemaphoreGive(config_lock); return ESP_ERR_INVALID_STATE; }
    ainekio_p4_joint_record_t candidate = {.version=1};
    memcpy(candidate.joints, calibration.joints, sizeof(candidate.joints));
    const ainekio_store_result_t saved = blob("joint_mapping", &candidate, sizeof(candidate), true);
    if (saved == AINEKIO_STORE_OK) {
        committed = candidate;
        portENTER_CRITICAL(&snapshot_lock);
        calibration.saved = calibration.profile_confirmed = true;
        calibration.dirty = false;
        portEXIT_CRITICAL(&snapshot_lock);
    }
    xSemaphoreGive(config_lock);
    return saved == AINEKIO_STORE_OK ? ESP_OK : ESP_FAIL;
}

static int configure_home(int argc, char **argv)
{
    if (argc == 2) {
        const ainekio_p4_calibration_t state = ainekio_p4_calibration();
        uint16_t home_pulses[AINEKIO_PCA_BODY_CHANNELS];
        ainekio_p4_home_pulses(home_pulses);
        printf("home settings valid=%d saved=%d dirty=%d; 0 means disabled\n", state.valid, state.saved, state.dirty);
        for (size_t i=0; i<AINEKIO_PCA_BODY_CHANNELS; ++i)
            printf("channel=%u home_us=%u\n", (unsigned)i, home_pulses[i]);
        return 0;
    }
    if (argc != 4) {
        puts("config home [channel 0..11] [pulse-us | off]\n"
             "Updates the saved home and restarts. Connect or move plugs only with power off.");
        return 1;
    }
    char *end;
    const unsigned long channel = strtoul(argv[2], &end, 10);
    if (!argv[2][0] || *end || channel >= AINEKIO_PCA_BODY_CHANNELS) return 1;
    unsigned long pulse = 0;
    if (strcmp(argv[3], "off") != 0) {
        pulse = strtoul(argv[3], &end, 10);
        if (!argv[3][0] || *end || pulse > UINT16_MAX ||
            !ainekio_pca_pulse_valid(ainekio_p4_output(), (uint16_t)pulse)) return 1;
    }
    ainekio_p4_calibration_t state = ainekio_p4_calibration();
    size_t id = channel;
    for (size_t i=0; i<AINEKIO_BODY_JOINT_COUNT; ++i)
        if (state.joints[i].channel == (int)channel) { id=i; break; }
    ainekio_p4_joint_config_t candidate = state.joints[id];
    candidate.channel = pulse ? (int8_t)channel : -1;
    if (pulse) candidate.home_us = pulse;
    if (ainekio_p4_calibration_stage(id, &candidate) != ESP_OK) return 1;
    ainekio_pca_disarm(ainekio_p4_output());
    if (ainekio_p4_calibration_save() != ESP_OK) {
        puts("Home settings commit failed; outputs remain disabled.");
        return 1;
    }
    if (ainekio_p4_system_restart() != ESP_OK) {
        puts("Home settings saved, but restart preparation failed; outputs remain disabled.");
        return 1;
    }
    return 0;
}

static bool copy(char *target, size_t capacity, const char *source)
{
    if (strlen(source) >= capacity) return false;
    strcpy(target, source);
    return true;
}

const ainekio_p4_robot_settings_t *ainekio_p4_boot_settings(void) { return &boot_settings; }
ainekio_p4_robot_settings_t ainekio_p4_saved_settings(void)
{
    xSemaphoreTake(config_lock, portMAX_DELAY);
    ainekio_p4_robot_settings_t result = saved_settings;
    xSemaphoreGive(config_lock);
    return result;
}

/* Caller holds config_lock and has disabled outputs. NVS replaces one blob
 * atomically, including identity, credentials and every network profile. */
static esp_err_t commit_settings(const ainekio_p4_robot_settings_t *candidate)
{
    if (!ainekio_p4_robot_settings_valid(candidate)) return ESP_ERR_INVALID_ARG;
    if (blob("robot_settings", (void *)candidate, sizeof(*candidate), true) != AINEKIO_STORE_OK) return ESP_FAIL;
    saved_settings = *candidate;
    return ESP_OK;
}

esp_err_t ainekio_p4_settings_change(const ainekio_robot_settings_command_t *command)
{
    if (ainekio_p4_system_status().restart_pending || ainekio_pca_status(ainekio_p4_output()).armed) return ESP_ERR_INVALID_STATE;
    xSemaphoreTake(config_lock, portMAX_DELAY);
    ainekio_p4_robot_settings_t candidate = saved_settings;
    esp_err_t result = ESP_ERR_INVALID_ARG;
    if (command->operation == AINEKIO_SETTINGS_APPLY) {
        result = command->revision == saved_settings.revision ? ainekio_p4_system_restart() : ESP_ERR_INVALID_STATE;
    } else if (ainekio_p4_robot_settings_update(&candidate, command)) result = commit_settings(&candidate);
    memset(&candidate, 0, sizeof(candidate));
    xSemaphoreGive(config_lock);
    return result;
}

esp_err_t ainekio_p4_config_save_record(const ainekio_config_record_t *record)
{
    if (ainekio_p4_system_status().restart_pending) return ESP_ERR_INVALID_STATE;
    if (!record || !ainekio_config_record_valid(record, true)) return ESP_ERR_INVALID_ARG;
    xSemaphoreTake(config_lock, portMAX_DELAY);
    ainekio_p4_robot_settings_t candidate = saved_settings;
    strcpy(candidate.robot_id, record->robot_id);
    strcpy(candidate.robot_token, record->robot_token);
    int index = 0;
    for (unsigned i=0; i<AINEKIO_NETWORK_SLOTS; ++i)
        if (!strcmp(candidate.networks[i].ssid, record->wifi_ssid)) { index = i; break; }
    strcpy(candidate.networks[index].ssid, record->wifi_ssid);
    strcpy(candidate.networks[index].password, record->wifi_psk);
    strcpy(candidate.networks[index].endpoint, record->endpoint_url);
    for (unsigned i=0; i<AINEKIO_NETWORK_SLOTS; ++i)
        if (!strcmp(candidate.networks[i].ssid, record->wifi_ssid))
            strcpy(candidate.networks[i].password, record->wifi_psk);
    ++candidate.revision;
    esp_err_t result = commit_settings(&candidate);
    memset(&candidate, 0, sizeof(candidate));
    xSemaphoreGive(config_lock);
    return result;
}

esp_err_t ainekio_p4_config_reset_network(void)
{
    if (ainekio_p4_system_status().restart_pending) return ESP_ERR_INVALID_STATE;
    xSemaphoreTake(config_lock, portMAX_DELAY);
    ainekio_p4_robot_settings_t candidate = saved_settings;
    memset(candidate.networks, 0, sizeof(candidate.networks));
    ++candidate.revision;
    esp_err_t result = commit_settings(&candidate);
    memset(&candidate, 0, sizeof(candidate));
    xSemaphoreGive(config_lock);
    return result;
}

int ainekio_p4_config_command(int argc, char **argv)
{
    if (ainekio_p4_system_status().restart_pending) return 1;
    if (argc >= 2 && strcmp(argv[1], "home") == 0) return configure_home(argc, argv);
    ainekio_config_record_t candidate = boot_configured ? boot_config : (ainekio_config_record_t){0};
    candidate.schema_version = AINEKIO_NVS_SCHEMA_VERSION;
    candidate.complete = true;
    candidate.generation = 1; /* The store assigns the next committed generation. */
    if (argc == 3 && strcmp(argv[1], "controller") == 0 && boot_configured) {
        if (strcmp(argv[2], "auto") == 0) candidate.endpoint_url[0] = '\0';
        else if (!copy(candidate.endpoint_url, sizeof(candidate.endpoint_url), argv[2])) return 1;
    } else if (argc == 6) {
        if (!copy(candidate.wifi_ssid, sizeof(candidate.wifi_ssid), argv[1]) ||
            !copy(candidate.wifi_psk, sizeof(candidate.wifi_psk), argv[2]) ||
            (strcmp(argv[3], "auto") != 0 && !copy(candidate.endpoint_url, sizeof(candidate.endpoint_url), argv[3])) ||
            !copy(candidate.robot_id, sizeof(candidate.robot_id), argv[4]) ||
            !copy(candidate.robot_token, sizeof(candidate.robot_token), argv[5])) return 1;
        if (strcmp(argv[3], "auto") == 0) candidate.endpoint_url[0] = '\0';
    } else {
        puts("config <ssid> <psk> <auto | ws(s)://host:port/robot> <robot-id> <token>\n"
             "config controller <auto | ws(s)://host:port/robot> (retains credentials)\n"
             "config home [channel 0..11] [pulse-us | off]\n"
             "Successful configuration commits then restarts at the saved home. Use a private serial terminal.");
        return 1;
    }
    strcpy(candidate.transport_mode, strncmp(candidate.endpoint_url, "wss://", 6) == 0
           ? AINEKIO_TRANSPORT_REMOTE : AINEKIO_TRANSPORT_LOCAL);
    const size_t length = strlen(candidate.endpoint_url);
    if ((length != 0 && (length < 6 || strcmp(candidate.endpoint_url + length - 6, "/robot") != 0)) ||
        !ainekio_config_record_valid(&candidate, true)) {
        puts("Invalid configuration; nothing committed.");
        return 1;
    }
    ainekio_pca_disarm(ainekio_p4_output());
    if (ainekio_p4_config_save_record(&candidate) != ESP_OK) {
        puts("Configuration commit failed; outputs remain disabled.");
        return 1;
    }
    if (ainekio_p4_system_restart() != ESP_OK) {
        puts("Configuration saved, but restart preparation failed; outputs remain disabled.");
        return 1;
    }
    return 0;
}
