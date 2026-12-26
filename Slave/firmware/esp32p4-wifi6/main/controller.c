#include "controller.h"
#include "controller_motion.h"
#include "body_readings.h"
#include "imu_telemetry.h"
#include "ainekio/p4_imu.h"
#include "esp_random.h"
#include "esp_sleep.h"
#include "board.h"
#include "config.h"
#include "ainekio/v2_limits.h"
#include "network.h"
#include "gateway_selection.h"
#include "body.h"
#include "servo_feedback.h"
#include "display.h"
#include "system.h"
#include "storage.h"
#include "ota.h"
#include "ainekio/p4_media.h"
#include "ainekio/binary_codec.h"
#include "ainekio/admission.h"
#include "ainekio/control_encode.h"
#include "ainekio/v2_motion.h"
#include "ainekio/v2_walk.h"
#include "ainekio/v2_microduck.h"
#ifdef CONFIG_AINEKIO_MODEL_V1_8SERVO
#include "ainekio/v1_model.h"
#elif defined(CONFIG_AINEKIO_MODEL_V3_12SERVO)
#include "ainekio/v3_model.h"
#endif

#include <inttypes.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <errno.h>
#include <string.h>
#include "cJSON.h"
#include "esp_crt_bundle.h"
#include "esp_app_desc.h"
#include "esp_log.h"
#include "esp_system.h"
#include "esp_wifi.h"
#include "esp_heap_caps.h"
#include "esp_timer.h"
#include "esp_websocket_client.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"

/* Allow TCP's initial retransmission plus one 500 ms slow-timer interval.
 * The old 100 ms control / 1000 ms camera sends aborted before lwIP's
 * configured loss recovery. A separate WebSocket RX lock lets incoming
 * commands continue during a blocked send. */
#define LINK_SEND_TIMEOUT_MS (CONFIG_LWIP_TCP_RTO_TIME + 500)

typedef struct {
    uint64_t connection, output_generation, received_us;
    bool admitted_stop;
    ainekio_control_message_t message;
} request_t;
typedef struct {
    uint64_t connection;
    char *text;
} reply_t;
typedef struct {
    uint64_t connection;
    uint32_t sequence;
    char text[192];
} media_event_t;
typedef struct {
    uint64_t connection;
    uint8_t *bytes;
    size_t length;
    size_t offset;
    uint32_t done_sequence;
    bool wake_word;
    bool camera;
    char metadata[192];
} packet_t;

static portMUX_TYPE admission_lock = portMUX_INITIALIZER_UNLOCKED;
static ainekio_admission_t admission;
static QueueHandle_t requests, replies;
static QueueHandle_t audio_packets, camera_packets, media_events;
static TaskHandle_t link_handle;
enum { MEDIA_SEND_BYTES = 4096 };
static uint8_t *camera_send_buffer;
/* Only this command's completion waits for its ACK/NAK to enter replies.
 * Media streaming and unrelated completions never wait for command execution. */
static atomic_uint pending_sequence;
static atomic_uint microphone_counter, microphone_tx_drops, camera_tx_drops;
/* Written/read only by the link task, for failed-send diagnostics. */
static uint32_t last_media_send_us, last_media_send_bytes;
static atomic_uint stopped_sequence;
static atomic_uchar camera_fps;
static atomic_bool initialized, reconnect, quiesced;
static atomic_bool telemetry_requested;
/* Single link-task owner. reply() copies messages before this workspace is
 * reused; large JSON serialization must not nest a 5 KiB local buffer under
 * the link task and newlib's floating-point formatting stack. */
enum { STATUS_TEXT_BYTES = 5120 };
static char *status_text;
static ainekio_p4_feedback_snapshot_t *feedback_sample;
static ainekio_p4_feedback_observation_t *feedback_observation;
static atomic_int display_link_state, display_rejection;
/* One WebSocket instance at a time. The link task drains/stops the old client
 * before creating another; queued results can never cross into its successor. */
static uint64_t link_generation;
static uint32_t sensor_boot_id;
uint32_t ainekio_p4_controller_sensor_boot_id(void){return sensor_boot_id;}
static bool boot_reported;
static atomic_uint wake_reports;

/* Pre-V3 P4 releases startup-stack RAM only after the scheduler starts.
 * Allocate the receive workspace with the controller queues, not in BSS,
 * so twelve-joint payload capacity cannot consume the idle-task boot heap. */
static char *receive_text;
static size_t receive_used, frame_received;
static uint8_t receive_opcode;
typedef struct {
    bool active, ready;
    uint32_t network_generation;
    esp_err_t result;
    size_t count;
    char endpoints[AINEKIO_DISCOVERY_MAX_RESULTS][AINEKIO_DISCOVERY_ENDPOINT_CAPACITY];
} gateway_discovery_t;
static portMUX_TYPE discovery_lock = portMUX_INITIALIZER_UNLOCKED;
static gateway_discovery_t discovery;

static void cancel_audio(uint64_t connection, ainekio_cancel_code_t code);
static void telemetry(uint64_t connection);
static bool current_connection(uint64_t connection);

static uint64_t now_us(void) { return esp_timer_get_time(); }
static void wake_link(void) { if (link_handle) xTaskNotifyGive(link_handle); }
static void enter(void) { portENTER_CRITICAL(&admission_lock); }
static void leave(void) { portEXIT_CRITICAL(&admission_lock); }

ainekio_connection_gateway_t ainekio_p4_controller_display_status(void)
{
    enter();
    const bool authenticated = admission.authenticated, connected = admission.connected;
    leave();
    if (authenticated) return AINEKIO_SCREEN_GATEWAY_ONLINE;
    const int rejection = atomic_load(&display_rejection);
    if (rejection) return rejection;
    if (connected) return AINEKIO_SCREEN_GATEWAY_HANDSHAKE;
    return atomic_load(&display_link_state);
}

/* Caller holds admission_lock. Transport retirement and actuator power have
 * separate ownership; the body decides how its accepted motion finishes. */
static void close_link_locked(void)
{
    atomic_store(&display_link_state, AINEKIO_SCREEN_GATEWAY_UNAVAILABLE);
    const bool had_controller = admission.authenticated;
    const uint64_t connection = admission.generation;
    if (admission.connected) ainekio_admission_close(&admission, admission.generation);
    if (had_controller) ainekio_p4_body_connection_lost(connection);
    atomic_store(&reconnect, true);
}

static void fail_link(void)
{
    enter();close_link_locked();leave();
}

void ainekio_p4_controller_connection_lost(void) { fail_link(); }

/* The transport may wait for TCP buffer space without retiring a healthy
 * session. Wi-Fi loss, shutdown and the existing supervisor own cancellation. */
bool ainekio_p4_controller_transport_active(void)
{
    return !atomic_load(&reconnect) && !atomic_load(&quiesced);
}

/* Caller holds admission_lock. Reject a late frame before it can refresh
 * stale admission; the supervisor handles link teardown. */
static bool control_current(uint64_t connection, uint64_t now)
{
    if (ainekio_admission_check_stale(&admission, now)) {
        close_link_locked();
        return false;
    }
    return ainekio_admission_control(&admission, connection, now);
}

void ainekio_p4_controller_quiesce(void)
{
    atomic_store(&quiesced, true);
    enter();
    ainekio_admission_close(&admission, admission.generation);
    ainekio_pca_emergency_disable(ainekio_p4_output(), AINEKIO_PCA_FAULT_EMERGENCY);
    leave();
    atomic_store(&reconnect, true);
}

static void reply(uint64_t connection, const char *text)
{
    reply_t response = {.connection=connection, .text=strdup(text)};
    if (!response.text) { fail_link(); return; }
    if (xQueueSend(replies, &response, 0) != pdTRUE) {
        free(response.text);
        fail_link();
    }
    wake_link();
}

static void nak(uint64_t connection, const ainekio_control_message_t *m, ainekio_reject_reason_t reason)
{
    char text[180];
    ainekio_p4_rejection(m,reason,text,sizeof text);
    reply(connection, text);
}

/* Sample existing counters outside the output task; serialization never runs
 * in the servo/I2C loop. These observations do not change timing admission. */
static size_t append_motion_diagnostics(char *text, size_t capacity, size_t length)
{
    const ainekio_pca_status_t output = ainekio_pca_status(ainekio_p4_output());
    const ainekio_p4_body_timing_t timing = ainekio_p4_body_timing();
    const ainekio_p4_body_status_t motion = ainekio_p4_body_status();
    const ainekio_p4_gyro_calibration_status_t gyro=ainekio_p4_imu_status().gyro_calibration;
    const ainekio_p4_face_theme_t face_theme = ainekio_p4_face_theme();
    const int added = snprintf(text + length - 1U, capacity - length + 1U,
        ",\"face\":\"%s\",\"face_style\":\"%s\",\"face_hue\":%d,\"face_tint_all\":%s,\"face_style_saved\":%s"
        ",\"gait_cadence\":{\"automatic_run\":%s,\"cycles_s\":%.6g,\"requested_cycles_s\":%.6g,\"stride_percent\":%.6g,\"requested_stride_percent\":%.6g},\"speed_limited\":%s,\"joint_speed_limit_deg_s\":%.9g,\"clock_ms\":%" PRIu64 ",\"output_fault\":%u,\"controller_queue_depth\":%u,"
        "\"output_timing\":{\"last_io_us\":%" PRIu64 ",\"max_io_us\":%" PRIu64
        ",\"transfers\":%" PRIu32 ",\"failures\":%" PRIu32 ",\"budget_us\":%" PRIu64
        ",\"last_esp_error\":%d},"
        "\"motion_timing\":{\"frames\":%" PRIu32 ",\"last_calculation_us\":%" PRIu32
        ",\"max_calculation_us\":%" PRIu32 ",\"last_frame_us\":%" PRIu32
        ",\"max_frame_us\":%" PRIu32 ",\"max_request_us\":%" PRIu32
        ",\"over_2ms\":%" PRIu32 ",\"over_5ms\":%" PRIu32 ",\"queue_depth\":%" PRIu32
        ",\"stack_free_bytes\":%" PRIu32 ",\"internal_min_bytes\":%" PRIu32
        ",\"psram_free_bytes\":%" PRIu32 ",\"psram_min_bytes\":%" PRIu32 "},"
        "\"walking_feedback\":{\"enabled\":%s,\"active\":%s,\"reduced\":%s,\"heading_error_rad\":%.6g,\"turn_percent\":%.6g},"
        "\"balance\":{\"enabled\":%s,\"active\":%s,\"reduced\":%s,\"settled\":%s,\"settle_deg\":%.3g,\"wake_deg\":%.3g,\"roll_rad\":%.6g,\"pitch_rad\":%.6g,"
        "\"roll_correction_rad\":%.6g,\"pitch_correction_rad\":%.6g,"
        "\"legs_valid\":%s,\"extension_mm\":[%.4g,%.4g,%.4g,%.4g],"
        "\"joint_delta_deg\":[%.4g,%.4g,%.4g,%.4g,%.4g,%.4g,%.4g,%.4g,%.4g,%.4g,%.4g,%.4g],"
        "\"joint_feedback\":{\"available\":%s,\"active\":%s,\"reduced\":%s,"
        "\"mode\":\"actuator_tracking\",\"gain\":0,\"tracking_rate_s\":4,\"body_lag_rad\":[%.5g,%.5g],\"tolerance_us\":%.3g,\"error_deg\":[%.4g,%.4g,%.4g,%.4g,%.4g,%.4g,%.4g,%.4g,%.4g,%.4g,%.4g,%.4g],"
        "\"trim_deg\":[%.4g,%.4g,%.4g,%.4g,%.4g,%.4g,%.4g,%.4g,%.4g,%.4g,%.4g,%.4g]},"
        "\"gyro_calibration\":{\"phase\":%u,\"samples\":%u,\"target\":%u,\"error\":%d,"
        "\"bias_rad_s\":[%.6g,%.6g,%.6g],\"deviation_rad_s\":[%.6g,%.6g,%.6g]}}}",
        ainekio_p4_display_face(), ainekio_p4_face_style_key(face_theme.style),
        (int)face_theme.hue_deg, face_theme.tint_all ? "true" : "false",
        face_theme.saved ? "true" : "false",
        motion.automatic_run ? "true" : "false", (double)motion.gait_cycles_s,
        (double)motion.gait_requested_cycles_s, (double)motion.stride_percent, (double)motion.requested_stride_percent,
        motion.speed_limited ? "true" : "false", ainekio_v2_gait_joint_speed_limit(),
        now_us()/1000U, (unsigned)output.fault, (unsigned)uxQueueMessagesWaiting(requests),
        output.last_io_us, output.max_io_us, output.io_transfers, output.io_failures,
        AINEKIO_PCA_IO_BUDGET_US, (int)ainekio_p4_i2c_error(), timing.frames,
        timing.last_calculation_us, timing.calculation_us, timing.last_frame_us, timing.frame_us,
        timing.request_us, timing.over_2ms, timing.over_5ms, timing.queue_depth,
        timing.stack_free_bytes,
        (uint32_t)heap_caps_get_minimum_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT),
        (uint32_t)heap_caps_get_free_size(MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT),
        (uint32_t)heap_caps_get_minimum_free_size(MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT),
        ainekio_p4_walking_feedback_enabled()?"true":"false",
        (output.armed && motion.walking_feedback_active)?"true":"false",
        motion.walking_feedback_reduced?"true":"false",
        (double)motion.walking_heading_error_rad,(double)motion.walking_turn_percent,
        ainekio_p4_balance_enabled()?"true":"false",
        (ainekio_p4_balance_enabled() && output.armed && motion.balance_active)?"true":"false",motion.balance_reduced?"true":"false",
        (output.armed && motion.balance_settled)?"true":"false",BALANCE_SETTLE_DEG,BALANCE_WAKE_DEG,
        (double)motion.body_roll_rad,(double)motion.body_pitch_rad,
        (double)motion.balance_roll_rad,(double)motion.balance_pitch_rad,
        motion.balance_legs_valid?"true":"false",
        (double)motion.balance_extension_mm[0],(double)motion.balance_extension_mm[1],
        (double)motion.balance_extension_mm[2],(double)motion.balance_extension_mm[3],
        (double)motion.balance_joint_delta_deg[0],(double)motion.balance_joint_delta_deg[1],(double)motion.balance_joint_delta_deg[2],
        (double)motion.balance_joint_delta_deg[3],(double)motion.balance_joint_delta_deg[4],(double)motion.balance_joint_delta_deg[5],
        (double)motion.balance_joint_delta_deg[6],(double)motion.balance_joint_delta_deg[7],(double)motion.balance_joint_delta_deg[8],
        (double)motion.balance_joint_delta_deg[9],(double)motion.balance_joint_delta_deg[10],(double)motion.balance_joint_delta_deg[11],
        motion.balance_tracking_available?"true":"false",
        (output.armed && motion.balance_tracking_active)?"true":"false",motion.balance_tracking_reduced?"true":"false",
        (double)motion.balance_tracking_lag_rad[0],(double)motion.balance_tracking_lag_rad[1],
        BALANCE_SHAFT_TOLERANCE_US,
        (double)motion.balance_tracking_error_deg[0],(double)motion.balance_tracking_error_deg[1],(double)motion.balance_tracking_error_deg[2],
        (double)motion.balance_tracking_error_deg[3],(double)motion.balance_tracking_error_deg[4],(double)motion.balance_tracking_error_deg[5],
        (double)motion.balance_tracking_error_deg[6],(double)motion.balance_tracking_error_deg[7],(double)motion.balance_tracking_error_deg[8],
        (double)motion.balance_tracking_error_deg[9],(double)motion.balance_tracking_error_deg[10],(double)motion.balance_tracking_error_deg[11],
        (double)motion.balance_tracking_trim_deg[0],(double)motion.balance_tracking_trim_deg[1],(double)motion.balance_tracking_trim_deg[2],
        (double)motion.balance_tracking_trim_deg[3],(double)motion.balance_tracking_trim_deg[4],(double)motion.balance_tracking_trim_deg[5],
        (double)motion.balance_tracking_trim_deg[6],(double)motion.balance_tracking_trim_deg[7],(double)motion.balance_tracking_trim_deg[8],
        (double)motion.balance_tracking_trim_deg[9],(double)motion.balance_tracking_trim_deg[10],(double)motion.balance_tracking_trim_deg[11],
        gyro.phase,gyro.samples,AINEKIO_GYRO_CALIBRATION_SAMPLES,(int)gyro.error,
        (double)gyro.bias_rad_s[0],(double)gyro.bias_rad_s[1],(double)gyro.bias_rad_s[2],
        (double)gyro.deviation_rad_s[0],(double)gyro.deviation_rad_s[1],(double)gyro.deviation_rad_s[2]);
    /* Motion and balance fields fit with the NAK in 3584 bytes and with
     * the bounded status catalog in 5120 bytes. snprintf also bounds writes. */
    return length - 1U + (size_t)added;
}

static void execution_failed(uint64_t connection, uint32_t sequence, esp_err_t error)
{
    const ainekio_p4_system_status_t system = ainekio_p4_system_status();
    const ainekio_pca_status_t output = ainekio_pca_status(ainekio_p4_output());
    char text[3584];
    const size_t length = ainekio_p4_execution_error(sequence,error,output.fault,
        system.restart_pending,system.state,text,sizeof(text));
    append_motion_diagnostics(text, sizeof(text), length);
    reply(connection, text);
}

static void heartbeat(uint64_t connection, bool pong)
{
    char text[512];
    const ainekio_p4_media_status_t media = ainekio_p4_media_status();
    const char *gate = media.microphone_gate == AINEKIO_MIC_GATE_WAKE ? "wake" :
                       media.microphone_gate == AINEKIO_MIC_GATE_VAD ? "vad" : "open";
    snprintf(text, sizeof(text), "{\"t\":\"%s\",\"clock_ms\":%" PRIu64
             ",\"audio\":{\"on\":%s,\"listening\":%s,\"gate\":\"%s\",\"gain_db\":%u,"
             "\"wake_enabled\":%s,\"wake_threshold\":%.5f,\"rms\":%.6f,\"peak\":%.6f,\"capturing\":%s,\"speaker_busy\":%s,\"speaker_volume_percent\":%u,\"external_speech\":%s,"
             "\"vad_mode\":%u,\"silence_ms\":%u,\"max_recording_ms\":%u}}",
             pong ? "pong" : "ping", now_us() / 1000U,
             media.microphone_enabled ? "true" : "false", media.microphone_listening ? "true" : "false",
             gate, (unsigned)media.microphone_gain_db, media.wake_enabled ? "true" : "false",
             (double)media.wake_threshold, (double)media.microphone_rms, (double)media.microphone_peak,
             media.utterance_open ? "true" : "false", media.speaker_busy ? "true" : "false",
             (unsigned)media.speaker_volume_percent, media.external_speech ? "true" : "false",
             (unsigned)media.vad_mode, (unsigned)media.silence_ms, (unsigned)media.max_recording_ms);
    reply(connection, text);
}

static const char *const base_commands[] = {
    "stop", "say", "face", "stand", "neutral", "walk", "backward", "left", "right", "crawl", "run",
    "crab", "crab_right", "crab_forward", "crab_backward", "crab_turn_left", "crab_turn_right"
#if defined(CONFIG_AINEKIO_MODEL_V1_8SERVO) || defined(CONFIG_AINEKIO_MODEL_V3_12SERVO)
    , "crouch", "lay_down", "rest", "sleep", "sit", "bow", "play_bow", "stretch", "wave"
#endif
};
enum { BASE_COMMAND_COUNT = sizeof(base_commands) / sizeof(base_commands[0]) };

static ainekio_capabilities_t capabilities(const ainekio_p4_media_status_t *media,
    const ainekio_p4_calibration_t *calibration, const char **commands)
{
    size_t count = BASE_COMMAND_COUNT;
    memcpy(commands, base_commands, sizeof(base_commands));
#if !defined(CONFIG_AINEKIO_MODEL_V1_8SERVO) && !defined(CONFIG_AINEKIO_MODEL_V3_12SERVO)
    for (size_t i = 0; i < ainekio_v2_clip_count; ++i) {
        bool duplicate = false;
        for (size_t j = 0; j < count; ++j)
            if (strcmp(commands[j], ainekio_v2_clips[i].command) == 0) duplicate = true;
        if (!duplicate) commands[count++] = ainekio_v2_clips[i].command;
    }
#endif
    return (ainekio_capabilities_t){.commands=commands, .command_count=count,
        .motion=calibration->valid && calibration->profile_confirmed && atomic_load(&initialized), .camera=media->camera_ready,
        .microphone=media->microphone_ready, .speaker=media->speaker_ready, .wake=media->wake_ready,
        .profile=true, .power=true, .storage=true, .display=ainekio_p4_display_ready(),
        .motion_reason=!calibration->valid ? "Joint calibration is invalid." : !calibration->profile_confirmed ? "Review and Save joint calibration for the current servo profile." : NULL,
        .display_reason=ainekio_p4_display_ready() ? NULL : "Display driver is unavailable.",
        .camera_reason=media->camera_ready ? NULL : "OV5647 camera is not ready.",
        .microphone_reason=media->microphone_ready ? NULL : "Onboard audio input is not ready.",
        .speaker_reason=media->speaker_ready ? NULL : "Onboard audio output is not ready."};
}

static void hello(uint64_t connection)
{
    const ainekio_config_record_t *config = ainekio_p4_config();
    const ainekio_p4_media_status_t media = ainekio_p4_media_status();
    const ainekio_p4_calibration_t calibration = ainekio_p4_calibration();
    const char *commands[BASE_COMMAND_COUNT + ainekio_v2_clip_count];
    const ainekio_capabilities_t caps = capabilities(&media, &calibration, commands);
    const char *features[] = {
        AINEKIO_MOTION_TARGETS_FEATURE, AINEKIO_MOTION_CURVES_FEATURE, "command_deadline_v1",
        "body_capabilities_v1", "body_commands_v1", "body_calibration_v2", "storage_control_v1",
        "walk_controls_v2", AINEKIO_WALK_STEERING_FEATURE, AINEKIO_WALK_LATERAL_FEATURE,
        AINEKIO_WALK_NOMINAL_FEATURE,
#if !defined(CONFIG_AINEKIO_MODEL_V1_8SERVO) && !defined(CONFIG_AINEKIO_MODEL_V3_12SERVO)
        AINEKIO_NEURAL_POSE_FEATURE,
#endif
        "run_gait_v1", "crab_gait_v1", "motion_speed_v1", "joint_speed_limit_v1",
        "balance_control_v1", "balance_tuning_v1", "balance_feedback_v1", "walking_feedback_v1",
        "servo_feedback_v1", "robot_settings_v1", "camera_profiles_v1", "camera_adaptive_v1",
        AINEKIO_CAMERA_MOTION_EXPOSURE_FEATURE, AINEKIO_GATEWAY_SWITCHING_FEATURE,
        "audio_input_v1", AINEKIO_FACE_FEEDBACK_FEATURE, AINEKIO_FACE_STYLE_FEATURE
    };
    const ainekio_hello_t message = {.firmware=esp_app_get_description()->version,
        .robot_id=config->robot_id, .auth_token=config->robot_token,
        .features=features, .feature_count=sizeof(features)/sizeof(features[0]),
        .model=AINEKIO_P4_MODEL_NAME, .clock_ms=now_us()/1000U, .capabilities=&caps};
    char text[4096];
    if (ainekio_encode_hello(&message, text, sizeof(text))) reply(connection, text);
    else fail_link();
}

static void received(void)
{
    if (atomic_load(&quiesced)) return;
    request_t request = {.connection=link_generation, .received_us=now_us()};
    if (ainekio_control_decode_for_body(receive_text, receive_used, &request.message) != AINEKIO_DECODE_OK) {
        fail_link(); return;
    }
    ainekio_control_message_t *m = &request.message;
    enter();
    if (m->kind == AINEKIO_MESSAGE_WELCOME) {
        const bool valid = ainekio_admission_welcome(&admission, request.connection,
            m->data.welcome.epoch, m->data.welcome.profile, m->data.welcome.deadline_supported, now_us());
        leave();
        if (!valid) fail_link();
        else {
            atomic_store(&display_rejection, 0);
            atomic_store(&stopped_sequence, 0);
            ainekio_p4_media_session(request.connection);
            if (m->has_external_speech) ainekio_p4_media_external_speech(m->external_speech, m->external_speech_ms);
            if (ainekio_p4_system_profile(m->data.welcome.profile) != ESP_OK ||
                ainekio_p4_system_authenticated() != ESP_OK) { fail_link(); return; }
            /* The status serializer has a 5 KiB workspace. Keep it out of
             * the nested WebSocket receive/decode stack; the link owner
             * publishes the same current status asynchronously. */
            atomic_store(&telemetry_requested, true);
            ESP_LOGI("controller", "Selected controller authenticated epoch=%" PRIu32, m->data.welcome.epoch);
        }
        return;
    }
    if (!control_current(request.connection, now_us())) {
        leave();
        nak(request.connection, m, AINEKIO_REJECT_STALE);
        return;
    }
    if (m->has_command && m->command.kind == AINEKIO_COMMAND_STOP) {
        const ainekio_decision_t decision = ainekio_p4_stop_accept(&admission,
            ainekio_p4_output(),request.connection,m,request.received_us,now_us());
        leave();
        if (decision.accepted) {
            atomic_store(&stopped_sequence, m->sequence);
            /* Serialize body/media cancellation after any command already
             * applying. Admission has retired older queued command sequences. */
            request.admitted_stop = true;
            if (xQueueSend(requests, &request, 0) != pdTRUE) fail_link();
        } else nak(request.connection, m, decision.rejection);
        return;
    }
    request.output_generation = ainekio_pca_status(ainekio_p4_output()).generation;
    leave();
    if ((m->kind == AINEKIO_MESSAGE_PING || m->kind == AINEKIO_MESSAGE_PONG) && m->has_external_speech)
        ainekio_p4_media_external_speech(m->external_speech, m->external_speech_ms);
    if (m->kind == AINEKIO_MESSAGE_PING) heartbeat(request.connection, true);
    else if (m->kind == AINEKIO_MESSAGE_PONG) return;
    else if (m->has_command) {
        if (xQueueSend(requests, &request, 0) != pdTRUE) fail_link();
    } else fail_link();
}

static void websocket_event(void *arg, esp_event_base_t base, int32_t id, void *event_data)
{
    (void)arg; (void)base;
    if (id == WEBSOCKET_EVENT_CONNECTED) {
        receive_used = frame_received = 0;
        receive_opcode = 0;
        enter();
        if (atomic_load(&quiesced)) { leave(); fail_link(); return; }
        link_generation = ainekio_admission_open(&admission);
        leave();
        hello(link_generation);
    } else if (id == WEBSOCKET_EVENT_DISCONNECTED || id == WEBSOCKET_EVENT_ERROR) {
        enter();
        if (!admission.connected || link_generation == admission.generation) close_link_locked();
        leave();
        wake_link();
    } else if (id == WEBSOCKET_EVENT_DATA) {
        const esp_websocket_event_data_t *data = event_data;
        if (data->op_code >= 8) {
            /* Observe the existing server close reason; IDF still owns all
             * close handling. A timeout alone is not an authentication error. */
            if (data->op_code == 8 && data->payload_offset == 0 && data->data_len >= 2) {
                const unsigned code = ((unsigned char)data->data_ptr[0] << 8) |
                                      (unsigned char)data->data_ptr[1];
                const ainekio_connection_gateway_t status = ainekio_connection_close_status(code);
                if (status == AINEKIO_SCREEN_GATEWAY_AUTH_FAILED ||
                    status == AINEKIO_SCREEN_GATEWAY_PROTOCOL_FAILED)
                    atomic_store(&display_rejection, status);
            }
            return;
        }
        if (data->payload_offset == 0) {
            if ((data->op_code != 0 && receive_opcode != 0) ||
                (data->op_code == 0 && receive_opcode == 0) || data->op_code > 2) { fail_link(); return; }
            if (data->op_code != 0) receive_opcode = data->op_code;
            frame_received = 0;
        }
        if (data->data_len < 0 || data->payload_len < 0 || data->payload_offset < 0 ||
            (size_t)data->payload_offset != frame_received ||
            data->data_len > data->payload_len - data->payload_offset ||
            receive_used + (size_t)data->data_len > AINEKIO_BODY_CONTROL_MAX_BYTES ||
            (receive_opcode == 2 && receive_used + (size_t)data->data_len >
             AINEKIO_BINARY_HEADER_BYTES + AINEKIO_AUDIO_PAYLOAD_BYTES)) { fail_link(); return; }
        memcpy(receive_text + receive_used, data->data_ptr, data->data_len);
        receive_used += data->data_len;
        frame_received += data->data_len;
        if (data->fin && frame_received == (size_t)data->payload_len) {
            receive_text[receive_used] = '\0';
            if (receive_opcode == 1) received();
            else {
                enter();
                const bool current = control_current(link_generation, now_us());
                leave();
                ainekio_binary_frame_t frame;
                if (!current || ainekio_binary_decode((uint8_t *)receive_text, receive_used, &frame) != AINEKIO_BINARY_OK ||
                    frame.type != AINEKIO_FRAME_SPEAKER_PCM) fail_link();
                else if (ainekio_p4_media_tts_push(frame.payload) != ESP_OK)
                    cancel_audio(link_generation, AINEKIO_CANCEL_OVERFLOW);
            }
            receive_used = frame_received = 0;
            receive_opcode = 0;
        }
    }
}

static void media_event(uint64_t connection, uint32_t sequence, const char *text)
{
    media_event_t event = {.connection=connection, .sequence=sequence};
    if (strlen(text) >= sizeof(event.text)) { fail_link(); return; }
    strcpy(event.text, text);
    if (xQueueSend(media_events, &event, 0) != pdTRUE) fail_link();
    wake_link();
}

static void microphone(void *context, uint64_t session, const uint8_t *pcm)
{
    (void)context;
    packet_t packet = {.connection=session};
    packet.length = AINEKIO_BINARY_HEADER_BYTES + AINEKIO_AUDIO_PAYLOAD_BYTES;
    packet.bytes = malloc(packet.length);
    if (!packet.bytes) { atomic_fetch_add(&microphone_tx_drops, 1); return; }
    size_t length;
    if (ainekio_binary_encode(AINEKIO_FRAME_MIC_PCM, atomic_fetch_add(&microphone_counter, 1),
        pcm, AINEKIO_AUDIO_PAYLOAD_BYTES, packet.bytes, packet.length, &length) != AINEKIO_BINARY_OK ||
        xQueueSend(audio_packets, &packet, 0) != pdTRUE) {
        free(packet.bytes);
        atomic_fetch_add(&microphone_tx_drops, 1);
    }
    wake_link();
}

static void audio_done(void *context, uint64_t session, uint32_t sequence, esp_err_t result)
{
    (void)context;
    ainekio_p4_body_activity();
    char text[192];
    if (result == ESP_OK) ainekio_encode_done(sequence, text, sizeof(text));
    else ainekio_encode_nak(true, sequence, AINEKIO_NAK_BUSY, "audio playback failed", text, sizeof(text));
    media_event(session, sequence, text);
}

static void gate_event(void *context, uint64_t session, bool open, bool wake_word)
{
    (void)context;
    if (!current_connection(session)) return;
    /* The microphone task owns these boundaries. As on S3, the first PCM
     * counter identifies the recording and its independently delivered still. */
    static uint64_t utterance_session, utterance_started_us;
    static uint32_t utterance_id;
    static bool utterance_open, utterance_wake_triggered;
    if (open) {
        utterance_session = session;
        utterance_started_us = now_us();
        utterance_id = atomic_load(&microphone_counter);
        utterance_open = true;
        utterance_wake_triggered = wake_word;
    }
    const bool correlated = utterance_open && utterance_session == session;
    enter();
    const bool normal = admission.core.mode == AINEKIO_MODE_NORMAL;
    leave();
    ainekio_p4_body_activity();
    ainekio_p4_body_listen(open && normal);
    /* Boundaries share the PCM FIFO: start must precede pre-roll and close
     * must follow the last sample, even while the link task is delayed. */
    packet_t packet = {.connection=session, .wake_word=wake_word};
    ainekio_encode_event(open ? AINEKIO_EVENT_VAD_OPEN : AINEKIO_EVENT_VAD_CLOSE,
        correlated, utterance_id, packet.metadata, sizeof(packet.metadata));
    if (xQueueSend(audio_packets, &packet, 0) != pdTRUE) fail_link();
    wake_link();
    if (!open && correlated) {
        const bool snapshot_due = utterance_wake_triggered &&
            now_us() - utterance_started_us >= UINT64_C(300000); /* S3 speech threshold. */
        utterance_open = false;
        if (snapshot_due) {
            const esp_err_t result = ainekio_p4_media_snapshot(AINEKIO_CAMERA_ORIGIN_AUDIO, utterance_id);
            if (result != ESP_OK)
                ESP_LOGW("controller", "Wake speech snapshot enqueue failed: %s", esp_err_to_name(result));
        }
    }
}

static void camera_failed(void *context, uint64_t session, ainekio_camera_origin_t origin,
                          uint32_t origin_id, esp_err_t result)
{
    (void)context;
    if (origin == AINEKIO_CAMERA_ORIGIN_REQUEST) {
        char text[192];
        ainekio_encode_nak(true, origin_id, AINEKIO_NAK_BUSY, "camera capture or transmit queue failed", text, sizeof(text));
        media_event(session, origin_id, text);
    } else if (origin == AINEKIO_CAMERA_ORIGIN_AUDIO) {
        ESP_LOGW("controller", "Wake speech snapshot %" PRIu32 " failed: %s", origin_id, esp_err_to_name(result));
    }
}

static void camera_frame(void *context, uint64_t session, ainekio_camera_origin_t origin,
                         uint32_t origin_id, ainekio_camera_resolution_t resolution,
                         uint32_t counter, uint64_t frame_completed_us, const uint8_t *jpeg, size_t length)
{
    (void)context;
    if (length > AINEKIO_MAX_JPEG_BYTES) { camera_failed(NULL, session, origin, origin_id, ESP_ERR_INVALID_SIZE); return; }
    packet_t packet = {.connection=session, .length=length+AINEKIO_BINARY_HEADER_BYTES,
        .done_sequence=origin == AINEKIO_CAMERA_ORIGIN_REQUEST ? origin_id : 0, .camera=true};
    packet.bytes = heap_caps_malloc(packet.length, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    size_t encoded;
    if (!packet.bytes || !ainekio_encode_camera_meta(resolution, atomic_load(&camera_fps), counter,
        origin, origin_id, frame_completed_us, sensor_boot_id, packet.metadata, sizeof(packet.metadata)) ||
        ainekio_binary_encode(AINEKIO_FRAME_CAMERA_JPEG, counter, jpeg, length,
            packet.bytes, packet.length, &encoded) != AINEKIO_BINARY_OK ||
        xQueueSend(camera_packets, &packet, 0) != pdTRUE) {
        free(packet.bytes);
        atomic_fetch_add(&camera_tx_drops, 1);
        camera_failed(NULL, session, origin, origin_id, ESP_ERR_NO_MEM);
    }
    wake_link();
    if (origin != AINEKIO_CAMERA_ORIGIN_NONE) ainekio_p4_storage_capture(jpeg, length);
    else {
        static const unsigned widths[] = {320, 640, 1024};
        static const unsigned heights[] = {240, 480, 768};
        if (resolution <= AINEKIO_CAMERA_XGA)
            ainekio_p4_video_frame(jpeg, length, widths[resolution], heights[resolution], atomic_load(&camera_fps));
    }
}

esp_err_t ainekio_p4_controller_media_start(void)
{
    const ainekio_p4_media_callbacks_t callbacks = {.microphone=microphone, .audio_done=audio_done,
        .gate=gate_event, .camera_frame=camera_frame, .camera_failed=camera_failed};
    return ainekio_p4_media_start(&callbacks);
}

static void telemetry(uint64_t connection)
{
    const ainekio_p4_media_status_t media = ainekio_p4_media_status();
    const ainekio_p4_system_status_t system = ainekio_p4_system_status();
    const ainekio_p4_calibration_t calibration = ainekio_p4_calibration();
    const ainekio_pca_status_t output = ainekio_pca_status(ainekio_p4_output());
    wifi_ap_record_t ap = {0};
    esp_wifi_sta_get_ap_info(&ap);
    enter();
    const ainekio_mode_t mode = admission.core.mode;
    const ainekio_body_state_t state = system.state == AINEKIO_STATE_DOZING ||
        system.state == AINEKIO_STATE_DEEP_SLEEP ? system.state : admission.core.state;
    leave();
    const ainekio_camera_capture_t capture = ainekio_p4_media_camera_capture();
    ainekio_status_t status = {.rssi=ap.rssi, .state=state, .uptime_seconds=system.uptime_ms/1000U,
        .free_heap=system.heap_free, .sd_available=ainekio_p4_storage_status().mounted,
        .camera_ready=media.camera_ready, .camera_drops=media.camera_failures+atomic_load(&camera_tx_drops),
        .camera_capture=&capture,
        .speaker_underruns=media.speaker_underruns,
        .microphone_drops=media.microphone_drops+atomic_load(&microphone_tx_drops),
        .wake_enabled=media.wake_enabled, .wake_ready=media.wake_ready};
    memcpy(status.wake_model, media.wake_model, sizeof(status.wake_model));
    if (!status.wake_model[0]) strcpy(status.wake_model, AINEKIO_DEFAULT_WAKE_MODEL);
    const char *commands[BASE_COMMAND_COUNT + ainekio_v2_clip_count];
    const ainekio_capabilities_t caps = capabilities(&media, &calibration, commands);
    ainekio_body_status_fields_t body = {.mode=mode, .output_ready=output.ready,
        .output_armed=output.armed, .output_fault=output.fault,
        .calibration_dirty=calibration.dirty, .calibration_saved=calibration.saved,
        .power_monitor_ready=system.battery_available, .microphone_ready=media.microphone_ready,
        .speaker_ready=media.speaker_ready, .display_ready=ainekio_p4_display_ready(), .capabilities=&caps};
    status.body = &body;
    char *text = status_text;
    size_t length = ainekio_encode_status(&status, text, STATUS_TEXT_BYTES);
    if (!length) { fail_link(); return; }
    append_motion_diagnostics(text, STATUS_TEXT_BYTES, length);
    reply(connection, text);
    /* Existing telemetry cadence and link; no additional acquisition task or
     * serialization inside the servo loop. Suppress periodic stand-range
     * calibration health events during active walking so normal stride travel
     * outside the [500, 2800] us capture interval does not trigger false
     * servo_feedback_fault body events; per-frame IMU telemetry still carries
     * joint_feedback on every tick. */
    if(!ainekio_p4_body_status().gait_valid) {
        cJSON *feedback=cJSON_CreateObject();
        if(feedback) {
            cJSON_AddStringToObject(feedback,"t","event");
            cJSON_AddStringToObject(feedback,"name","servo_feedback");
            cJSON_AddItemToObject(feedback,"data",ainekio_p4_feedback_health_json());
            char *encoded=cJSON_PrintUnformatted(feedback);
            if(encoded){reply(connection,encoded);free(encoded);}
            cJSON_Delete(feedback);
        }
    }
    if (status.uptime_seconds % 5U == 0U) {
        /* Store changing measurements, not the repeated command catalog. */
        body.capabilities = NULL;
        length = ainekio_encode_status(&status, text, STATUS_TEXT_BYTES);
        if (length) length = append_motion_diagnostics(text, STATUS_TEXT_BYTES, length);
        if (length) ainekio_p4_storage_record(1, text, length);
    }
}

static bool current_connection(uint64_t generation)
{
    enter();
    const bool current = admission.connected && admission.generation == generation;
    leave();
    return current;
}

/* One call sends one complete wire message. A JPEG remains owned here across
 * calls, allowing audio/control messages between its chunks on the same socket. */
static bool send_packet(esp_websocket_client_handle_t client, packet_t *packet)
{
    if (current_connection(packet->connection) &&
        (!packet->done_sequence || packet->done_sequence > atomic_load(&stopped_sequence))) {
        const uint64_t started = now_us();
        const size_t metadata_length = packet->offset ? 0 : strlen(packet->metadata);
        const TickType_t metadata_timeout = pdMS_TO_TICKS(LINK_SEND_TIMEOUT_MS);
        bool metadata_ok = metadata_length == 0 ||
            esp_websocket_client_send_text(client, packet->metadata, metadata_length, metadata_timeout) == (int)metadata_length;
        if (metadata_ok && packet->wake_word) {
            char text[80];
            const size_t length = ainekio_encode_event(AINEKIO_EVENT_WAKE_WORD, false, 0, text, sizeof(text));
            metadata_ok = esp_websocket_client_send_text(client, text, length, pdMS_TO_TICKS(LINK_SEND_TIMEOUT_MS)) == (int)length;
        }
        const uint8_t *bytes = packet->bytes;
        size_t length = packet->length;
        bool encoded = true;
        if (packet->camera) {
            const uint8_t *header = packet->bytes;
            const uint32_t counter = (uint32_t)header[1] | ((uint32_t)header[2] << 8U) |
                ((uint32_t)header[3] << 16U) | ((uint32_t)header[4] << 24U);
            encoded = ainekio_camera_chunk_encode(counter, header + AINEKIO_BINARY_HEADER_BYTES,
                packet->length - AINEKIO_BINARY_HEADER_BYTES, packet->offset,
                camera_send_buffer, MEDIA_SEND_BYTES, &length) == AINEKIO_BINARY_OK;
            bytes = camera_send_buffer;
        }
        const bool failed = !metadata_ok || !encoded || !current_connection(packet->connection) ||
            (length && esp_websocket_client_send_bin(client, (const char *)bytes,
                length, pdMS_TO_TICKS(LINK_SEND_TIMEOUT_MS)) != (int)length);
        last_media_send_us = (uint32_t)(now_us() - started);
        last_media_send_bytes = length;
        if (failed) {
            ESP_LOGW("controller", "TX media failed: camera=%d bytes=%u elapsed_us=%" PRIu32 " metadata_ok=%d",
                     packet->camera, (unsigned)packet->length, last_media_send_us, metadata_ok);
            fail_link();
        }
        else {
            if (packet->camera) {
                packet->offset += length - AINEKIO_BINARY_HEADER_BYTES - AINEKIO_CAMERA_CHUNK_HEADER_BYTES;
                if (packet->offset < packet->length - AINEKIO_BINARY_HEADER_BYTES) return false;
            }
            if (packet->done_sequence) {
                char text[80];
                ainekio_encode_done(packet->done_sequence, text, sizeof(text));
                reply(packet->connection, text);
            }
        }
    }
    free(packet->bytes);
    packet->bytes = NULL;
    return true;
}

static void send_media(esp_websocket_client_handle_t client, packet_t *camera, bool telemetry_due)
{
    packet_t packet;
    for (UBaseType_t ready = uxQueueMessagesWaiting(audio_packets);
         ready && !atomic_load(&reconnect) && xQueueReceive(audio_packets, &packet, 0) == pdTRUE; --ready)
        send_packet(client, &packet);
    /* Yield camera chunk transmission when a 50 Hz IMU/feedback frame or
     * outbound control reply is already waiting on the link. */
    if (telemetry_due || uxQueueMessagesWaiting(replies) != 0) return;
    if (!camera->bytes && xQueuePeek(camera_packets, &packet, 0) == pdTRUE &&
        (!packet.done_sequence || (packet.done_sequence != atomic_load(&pending_sequence) &&
                                  uxQueueMessagesWaiting(replies) == 0))) {
        xQueueReceive(camera_packets, camera, 0);
    }
    if (camera->bytes && !atomic_load(&reconnect)) send_packet(client, camera);
}

static void discovery_task(void *arg)
{
    (void)arg;
    char endpoints[AINEKIO_DISCOVERY_MAX_RESULTS][AINEKIO_DISCOVERY_ENDPOINT_CAPACITY] = {{0}};
    size_t count = 0;
    const esp_err_t result = ainekio_local_gateways_discover(endpoints,
        AINEKIO_DISCOVERY_MAX_RESULTS, &count);
    portENTER_CRITICAL(&discovery_lock);
    memcpy(discovery.endpoints, endpoints, sizeof(endpoints));
    discovery.result = result;
    discovery.count = count;
    discovery.ready = true;
    discovery.active = false;
    portEXIT_CRITICAL(&discovery_lock);
    wake_link();
    vTaskDelete(NULL);
}

static bool discovery_busy(uint32_t network_generation)
{
    portENTER_CRITICAL(&discovery_lock);
    const bool busy = (discovery.active || discovery.ready) &&
                      discovery.network_generation == network_generation;
    portEXIT_CRITICAL(&discovery_lock);
    return busy;
}

static bool request_discovery(uint32_t network_generation)
{
    bool start = false, already = false;
    portENTER_CRITICAL(&discovery_lock);
    if (discovery.ready && discovery.network_generation != network_generation) {
        discovery.ready = false;
    }
    if (!discovery.active && !discovery.ready) {
        discovery.active = true;
        discovery.network_generation = network_generation;
        start = true;
    } else if (discovery.network_generation == network_generation) {
        already = true;
    }
    portEXIT_CRITICAL(&discovery_lock);
    if (!start) return already;
    if (xTaskCreate(discovery_task, "gateway_discovery", 12288, NULL, 4, NULL) != pdPASS) {
        portENTER_CRITICAL(&discovery_lock);
        discovery.active = false;
        portEXIT_CRITICAL(&discovery_lock);
        ESP_LOGW("controller", "Local gateway discovery task could not start");
        return false;
    }
    return true;
}

static bool collect_discovery(ainekio_p4_gateway_selection_t *selection,
                              const ainekio_p4_robot_settings_t *settings,
                              uint32_t network_generation)
{
    esp_err_t result = ESP_OK;
    size_t count = 0;
    bool ready = false, current = false;
    portENTER_CRITICAL(&discovery_lock);
    if (discovery.ready) {
        ready = true;
        current = discovery.network_generation == network_generation;
        result = discovery.result;
        count = discovery.count;
        if (current) memcpy(selection->discovered, discovery.endpoints, sizeof(discovery.endpoints));
        discovery.ready = false;
    }
    portEXIT_CRITICAL(&discovery_lock);
    if (!ready || !current) return false;
    if (result != ESP_OK && result != ESP_ERR_NOT_FOUND)
        ESP_LOGW("controller", "Local gateway discovery: %s", esp_err_to_name(result));
    ainekio_p4_gateway_discovered(selection, settings, result == ESP_OK ? count : 0);
    return selection->count == 0 && !ainekio_p4_gateway_endpoint(selection, settings)[0];
}

static void link_task(void *arg)
{
    (void)arg;
    link_handle = xTaskGetCurrentTaskHandle();
    const ainekio_config_record_t *config = ainekio_p4_config();
    const ainekio_p4_robot_settings_t *settings = ainekio_p4_boot_settings();
    ainekio_p4_gateway_selection_t selection = {.network=-1, .profile=-1, .discovery_slot=-1};
    uint32_t selected_network_generation = UINT32_MAX;
    uint64_t unauthenticated_since_us = 0;
    for (;;) {
        if (!config || atomic_load(&quiesced) || !ainekio_p4_network_online()) { vTaskDelay(pdMS_TO_TICKS(100)); continue; }
        const int network = ainekio_p4_network_index();
        const uint32_t network_generation = ainekio_p4_network_generation();
        if (network != selection.network || network_generation != selected_network_generation) {
            atomic_store(&display_rejection, 0);
            atomic_store(&display_link_state, AINEKIO_SCREEN_GATEWAY_SEARCHING);
            ainekio_p4_gateway_select_network(&selection, settings, network);
            selected_network_generation = network_generation;
            unauthenticated_since_us = now_us();
        }
        const bool empty_discovery = collect_discovery(&selection, settings, network_generation);
        if (empty_discovery) {
            if (selection.failed_cycles >= 2 &&
                now_us() - unauthenticated_since_us >= AINEKIO_NETWORK_ROTATE_TIMEOUT_US &&
                !ainekio_p4_ota_busy() && !ainekio_p4_system_status().restart_pending &&
                !ainekio_p4_network_setup_active() &&
                ainekio_p4_network_advance(network_generation)) {
                unauthenticated_since_us = now_us();
                vTaskDelay(pdMS_TO_TICKS(100));
                continue;
            }
            atomic_store(&display_link_state, AINEKIO_SCREEN_GATEWAY_UNAVAILABLE);
            vTaskDelay(pdMS_TO_TICKS(1000));
            continue;
        }
        if (selection.needs_discovery) {
            if (request_discovery(network_generation)) {
                selection.needs_discovery = false;
            }
        }
        const char *endpoint = ainekio_p4_gateway_endpoint(&selection, settings);
        if (!endpoint[0]) {
            if (discovery_busy(network_generation)) {
                atomic_store(&display_link_state, AINEKIO_SCREEN_GATEWAY_SEARCHING);
                ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(100));
                continue;
            }
            if (!selection.needs_discovery) {
                ainekio_p4_gateway_discovered(&selection, settings, 0);
            }
            atomic_store(&display_link_state, AINEKIO_SCREEN_GATEWAY_UNAVAILABLE);
            vTaskDelay(pdMS_TO_TICKS(1000)); continue;
        }
        atomic_store(&display_link_state, AINEKIO_SCREEN_GATEWAY_CONNECTING);
        ESP_LOGI("controller", "Connecting to Body Control at %s", endpoint);
        atomic_store(&reconnect, false);
        const esp_websocket_client_config_t options = {
            .uri=endpoint, .disable_auto_reconnect=true,
            .task_prio=5, .task_stack=16384, .buffer_size=MEDIA_SEND_BYTES,
            .network_timeout_ms=LINK_SEND_TIMEOUT_MS, .crt_bundle_attach=esp_crt_bundle_attach,
        };
        const uint64_t started = now_us();
        esp_websocket_client_handle_t client = esp_websocket_client_init(&options);
        if (!client) {
            ESP_LOGW("controller", "Gateway client initialization failed");
            ainekio_p4_gateway_failed(&selection, settings);
            vTaskDelay(pdMS_TO_TICKS(1000)); continue;
        }
        esp_err_t error = esp_websocket_register_events(client, WEBSOCKET_EVENT_ANY, websocket_event, NULL);
        atomic_store(&telemetry_requested, false);
        if (error == ESP_OK) error = esp_websocket_client_start(client);
        uint64_t last_ping = now_us(), last_status = now_us(), last_imu = 0;
        ainekio_p4_body_event_t event = {0};
        bool have_body_event = false, session_authenticated = false;
        packet_t camera = {0};
        while (error == ESP_OK && !atomic_load(&reconnect) && !atomic_load(&quiesced) &&
               ainekio_p4_network_online() && network_generation == ainekio_p4_network_generation()) {
            enter();
            const bool authenticated = admission.authenticated;
            leave();
            if (authenticated && !session_authenticated) {
                session_authenticated = true;
                ainekio_p4_gateway_authenticated(&selection);
            }
            if (authenticated && atomic_exchange(&telemetry_requested, false)) {
                telemetry(link_generation);
                last_status = now_us();
            }
            if (ainekio_p4_gateway_connect_expired(started, now_us(), authenticated)) {
                ESP_LOGW("controller", "Gateway did not authenticate within 10 seconds");
                break;
            }
            if (authenticated && now_us() - last_imu >= UINT64_C(20000)) {
                const ainekio_p4_imu_status_t sensor = ainekio_p4_imu_status();
                /* Reuse the link-task serialization workspace. Feedback is a
                 * completed ADC snapshot, not an acquisition or motor command. */
                char *sensing=status_text;
                ainekio_p4_feedback_snapshot(feedback_sample);
                const ainekio_p4_calibration_t mapping=ainekio_p4_calibration();
                uint16_t targets[12];ainekio_p4_body_pulses(targets);
                ainekio_p4_feedback_observe(feedback_sample,mapping.joints,targets,feedback_observation);
                feedback_observation->device_us=now_us();
                feedback_observation->stalled_joints=ainekio_p4_body_status().stalled_joints;
                const ainekio_p4_execution_t motion=ainekio_p4_body_execution_at(sensor.attitude.timestamp_us);
                char face_token[AINEKIO_ASSET_NAME_MAX+1U];
                ainekio_p4_display_token(sensor.attitude.timestamp_us/1000U,face_token);
                if (ainekio_imu_telemetry(&sensor,
                        sensor_boot_id, &motion, face_token, feedback_observation,
                        sensing, STATUS_TEXT_BYTES)) reply(link_generation, sensing);
                const unsigned wakes = atomic_exchange(&wake_reports, 0);
                if (!boot_reported || wakes) {
                    const bool resumed = boot_reported || esp_sleep_get_wakeup_cause() != ESP_SLEEP_WAKEUP_UNDEFINED;
                    snprintf(sensing, STATUS_TEXT_BYTES,
                        "{\"t\":\"event\",\"name\":\"%s\",\"reason\":\"%s\",\"event_id\":\"%" PRIu32 ":%" PRIu64 "\",\"clock_us\":%" PRIu64 "}",
                        boot_reported ? "wake" : "boot", resumed ? "wake_from_sleep" : "boot",
                        sensor_boot_id, now_us(), now_us());
                    reply(link_generation, sensing);
                    boot_reported = true;
                }
                last_imu = now_us();
            }
            reply_t message;
            while (xQueueReceive(replies, &message, 0) == pdTRUE) {
                enter();
                const bool current = admission.connected && admission.generation == message.connection;
                leave();
                if (current) {
                    const uint64_t started = now_us();
                    if (esp_websocket_client_send_text(client, message.text, strlen(message.text), pdMS_TO_TICKS(LINK_SEND_TIMEOUT_MS)) != (int)strlen(message.text)) {
                        ESP_LOGW("controller", "TX control failed: bytes=%u elapsed_us=%" PRIu64
                                 " last_media_bytes=%" PRIu32 " last_media_us=%" PRIu32,
                                 (unsigned)strlen(message.text), now_us()-started,
                                 last_media_send_bytes, last_media_send_us);
                        fail_link();
                    }
                }
                free(message.text);
            }
            if (!have_body_event) have_body_event = ainekio_p4_body_event(&event);
            if (authenticated && have_body_event && (!event.sequence || event.sequence != atomic_load(&pending_sequence))) {
                char notice[320];
                if (ainekio_p4_body_notice(&event,sensor_boot_id,notice,sizeof notice))
                    reply(link_generation,notice);
                if (!event.jam_observation && event.sequence && current_connection(event.connection)) {
                    char result[192];
                    const uint32_t stopped = atomic_load(&stopped_sequence);
                    if (ainekio_p4_body_receipt(&event,stopped,result,sizeof result))
                        reply(event.connection,result);
                    else if (event.result != ESP_OK && event.sequence > stopped)
                        execution_failed(event.connection,event.sequence,event.result);
                }
                have_body_event = false;
            }
            media_event_t media;
            if (xQueuePeek(media_events, &media, 0) == pdTRUE &&
                (!media.sequence || media.sequence != atomic_load(&pending_sequence))) {
                xQueueReceive(media_events, &media, 0);
                if (current_connection(media.connection)) reply(media.connection, media.text);
            }
            send_media(client, &camera, authenticated && now_us() - last_imu >= UINT64_C(20000));
            /* The gateway requires a clock observation younger than one second.
             * Leave margin for scheduling and network delay within that window. */
            if (now_us() - last_ping >= UINT64_C(250000)) {
                enter();
                const bool authenticated = admission.authenticated;
                const uint64_t generation = admission.generation;
                leave();
                if (authenticated) {
                    heartbeat(generation, false);
                    const uint64_t interval = ainekio_p4_system_status().profile == AINEKIO_PROFILE_TETHER ?
                        UINT64_C(30000000) : UINT64_C(5000000);
                    if (now_us() - last_status >= interval) { telemetry(generation); last_status=now_us(); }
                }
                last_ping = now_us();
            }
            /* Sleep only when no ready media/control work remains. Producers
             * wake this task immediately; bound the timeout by the remaining
             * 50 Hz IMU/feedback interval so early wakeups never stretch a
             * 20 ms telemetry period into 20 ms + wakeup_elapsed. */
            const uint64_t imu_elapsed = now_us() - last_imu;
            const bool imu_due = authenticated && imu_elapsed >= UINT64_C(20000);
            if (!imu_due && !camera.bytes && !uxQueueMessagesWaiting(replies) &&
                !uxQueueMessagesWaiting(audio_packets) && !uxQueueMessagesWaiting(camera_packets) &&
                !uxQueueMessagesWaiting(media_events)) {
                const uint32_t wait_ms = authenticated ?
                    (uint32_t)((UINT64_C(20000) - imu_elapsed + 999U) / 1000U) : 20U;
                ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(wait_ms ? wait_ms : 1U));
            }
        }
        free(camera.bytes);
        fail_link();
        enter();
        ainekio_admission_close(&admission, link_generation);
        leave();
        if(ainekio_p4_media_status().speaker_busy)ainekio_p4_body_activity();
        ainekio_p4_body_listen(false);
        ainekio_p4_media_disconnect();
        esp_websocket_client_stop(client);
        esp_websocket_client_destroy(client);
        if (session_authenticated) {
            unauthenticated_since_us = now_us();
            ainekio_p4_gateway_authenticated(&selection);
        }
        ESP_LOGI("controller", "Gateway connection ended; trying the next candidate");
        ainekio_p4_gateway_failed(&selection, settings);
        if (selection.failed_cycles >= 2 &&
            now_us() - unauthenticated_since_us >= AINEKIO_NETWORK_ROTATE_TIMEOUT_US &&
            !ainekio_p4_ota_busy() && !ainekio_p4_system_status().restart_pending &&
            !ainekio_p4_network_setup_active() &&
            ainekio_p4_network_advance(network_generation)) {
            unauthenticated_since_us = now_us();
            vTaskDelay(pdMS_TO_TICKS(100));
            continue;
        }
        vTaskDelay(pdMS_TO_TICKS(1000));
    }
}

void ainekio_p4_controller_supervise(void)
{
    if (!atomic_load(&initialized)) return;
    enter();
    const bool stale = ainekio_admission_check_stale(&admission, now_us());
    if (stale) close_link_locked();
    leave();
    if (stale) {
        ESP_LOGW("controller", "Control heartbeat lost; reconnecting to Body Control");
    }
}

/* Keep the 4 KiB JSON workspace on this call's stack, not in control_task's
 * permanent frame. Inlining it reserved that space even on execution_failed,
 * whose separate diagnostics serializer then exhausted the 12 KiB task stack. */
static __attribute__((noinline)) void calibration_status(const request_t *request)
{
    cJSON *message=ainekio_p4_calibration_json(request->message.sequence);
    char text[4096];
    if (message && cJSON_PrintPreallocated(message,text,sizeof text,false)) reply(request->connection,text);
    else fail_link();
    cJSON_Delete(message);
}

static void balance_status(const request_t *request)
{
    char text[512];
    const ainekio_v2_balance_tuning_t tuning=ainekio_p4_balance_tuning();
    const bool enabled = ainekio_p4_balance_enabled();
    const bool active = enabled && ainekio_pca_status(ainekio_p4_output()).armed &&
        ainekio_p4_body_status().balance_active;
    snprintf(text, sizeof(text), "{\"t\":\"balance_status\",\"seq\":%lu,\"enabled\":%s,\"saved\":%s,\"active\":%s,\"strength\":%.9g,\"damping\":%.9g,\"roll_deg\":%.9g,\"pitch_deg\":%.9g,\"tuning_saved\":%s,\"walking_enabled\":%s,\"walking_saved\":%s}",
        (unsigned long)request->message.sequence, enabled ? "true" : "false",
        ainekio_p4_balance_saved() ? "true" : "false", active ? "true" : "false",
        (double)tuning.strength,(double)tuning.damping,(double)tuning.roll_deg,(double)tuning.pitch_deg,
        ainekio_p4_balance_tuning_saved() ? "true" : "false",
        ainekio_p4_walking_feedback_enabled()?"true":"false",ainekio_p4_walking_feedback_saved()?"true":"false");
    reply(request->connection, text);
}

static void motion_speed_status(const request_t *request)
{
    char text[320];
    const float rate = ainekio_p4_motion_rate();
    ainekio_p4_motion_speed_json(request->message.sequence,rate,ainekio_p4_motion_rate_saved(),
        ainekio_v2_gait_joint_speed_limit(),ainekio_p4_joint_speed_saved(),text,sizeof text);
    reply(request->connection, text);
}

static void storage_status(const request_t *request)
{
    const ainekio_p4_storage_status_t status = ainekio_p4_storage_status();
    cJSON *message = cJSON_CreateObject();
    if (!message) { fail_link(); return; }
    cJSON_AddStringToObject(message, "t", "storage_status");
    cJSON_AddNumberToObject(message, "seq", request->message.sequence);
    cJSON_AddBoolToObject(message, "available", true);
    cJSON_AddBoolToObject(message, "mounted", status.mounted);
    cJSON_AddBoolToObject(message, "busy", status.busy);
    cJSON_AddNumberToObject(message, "total_bytes", status.total_bytes);
    cJSON_AddNumberToObject(message, "free_bytes", status.free_bytes > status.total_bytes ? status.total_bytes : status.free_bytes);
    cJSON_AddNumberToObject(message, "dropped_records", status.dropped_records);
    cJSON_AddStringToObject(message, "error", status.last_error == ESP_OK ? "" : esp_err_to_name(status.last_error));
    char text[768];
    if (cJSON_PrintPreallocated(message, text, sizeof(text), false)) reply(request->connection, text);
    else fail_link();
    cJSON_Delete(message);
}

static esp_err_t calibrate(const request_t *request)
{
    const ainekio_command_t *command = &request->message.command;
    const typeof(command->data.calibration) *c = &command->data.calibration;
    if (c->operation == AINEKIO_CALIBRATION_GET) return ESP_OK;
    if (c->operation == AINEKIO_CALIBRATION_SAVE) {
        ainekio_pca_disarm(ainekio_p4_output());
        return ainekio_p4_calibration_save();
    }
    if (c->operation == AINEKIO_CALIBRATION_SET) {
        const ainekio_p4_calibration_t current = ainekio_p4_calibration();
        if (c->id < 0 || c->id >= (int)AINEKIO_P4_ACTIVE_JOINTS) return ESP_ERR_INVALID_ARG;
        ainekio_p4_joint_config_t joint = current.joints[c->id];
        joint.channel = c->channel;
        joint.home_us = c->home_us;
        joint.invert = c->invert;
        if (c->has_mapping) { joint.home_cd = c->home_cd; joint.us_per_degree = c->us_per_degree; }
        /* Changing the channel map invalidates every queued pulse frame. */
        ainekio_pca_disarm(ainekio_p4_output());
        return ainekio_p4_calibration_stage(c->id, &joint);
    }
    const ainekio_p4_calibration_t state = ainekio_p4_calibration();
    if (!state.valid) return ESP_ERR_INVALID_STATE;
    if (c->operation == AINEKIO_CALIBRATION_HOME && c->id < 0) {
        uint16_t pulses[AINEKIO_PCA_BODY_CHANNELS];
        if (!ainekio_p4_home_pulses(pulses)) return ESP_ERR_INVALID_STATE;
        return ainekio_p4_body_home(request->output_generation, pulses);
    }
    if (c->id < 0 || c->id >= (int)AINEKIO_P4_ACTIVE_JOINTS) return ESP_ERR_INVALID_ARG;
    const ainekio_p4_joint_config_t *joint = &state.joints[c->id];
    if (joint->channel < 0) return ESP_ERR_INVALID_STATE;
    const uint16_t pulse = c->operation == AINEKIO_CALIBRATION_HOME ? joint->home_us : c->pulse_us;
    /* Manual and generated pulses use the same driver timer capacity. */
    return ainekio_p4_body_move(request->output_generation, joint->channel, pulse);
}

static void done(uint64_t connection, uint32_t sequence)
{
    char text[80];
    ainekio_encode_done(sequence, text, sizeof(text));
    reply(connection, text);
}

static void cancel_audio(uint64_t connection, ainekio_cancel_code_t code)
{
    const uint32_t sequence = ainekio_p4_media_audio_cancel();
    if(sequence)ainekio_p4_body_activity();
    if (sequence) {
        char text[100];
        ainekio_encode_cancelled(sequence, code, text, sizeof(text));
        reply(connection, text);
    }
}

static void robot_settings_status(const request_t *request)
{
    const ainekio_p4_robot_settings_t s = ainekio_p4_saved_settings();
    cJSON *message = cJSON_CreateObject();
    if (!message) { fail_link(); return; }
    cJSON_AddStringToObject(message, "t", "robot_settings_status");
    cJSON_AddNumberToObject(message, "seq", request->message.sequence);
    cJSON_AddNumberToObject(message, "revision", s.revision);
    cJSON_AddNumberToObject(message, "active_index", ainekio_p4_network_index());
    cJSON_AddBoolToObject(message, "pending_restart", s.revision != ainekio_p4_boot_settings()->revision);
    cJSON_AddBoolToObject(message, "setup_open", s.setup_password_set && !s.setup_password[0]);
    cJSON *profiles = cJSON_AddArrayToObject(message, "networks");
    for (unsigned i=0; profiles && i<AINEKIO_NETWORK_SLOTS; ++i) {
        if (!s.networks[i].ssid[0]) continue;
        cJSON *p = cJSON_CreateObject();
        if (!p) { cJSON_Delete(message); fail_link(); return; }
        cJSON_AddItemToArray(profiles, p);
        cJSON_AddNumberToObject(p, "index", i);
        cJSON_AddStringToObject(p, "ssid", s.networks[i].ssid);
        cJSON_AddStringToObject(p, "endpoint", s.networks[i].endpoint);
        cJSON_AddBoolToObject(p, "open", !s.networks[i].password[0]);
    }
    char *text = cJSON_PrintUnformatted(message);
    if (text) { reply(request->connection, text); cJSON_free(text); }
    else fail_link();
    cJSON_Delete(message);
}

static esp_err_t apply(const request_t *request)
{
    const ainekio_command_t *command = &request->message.command;
    if (command->kind != AINEKIO_COMMAND_STOP && ainekio_p4_ota_busy()) return ESP_ERR_INVALID_STATE;
    if (command->kind != AINEKIO_COMMAND_STOP && ainekio_p4_system_status().restart_pending)
        return ESP_ERR_INVALID_STATE;
    switch (command->kind) {
    case AINEKIO_COMMAND_STOP:
        ainekio_p4_display_restore();
        cancel_audio(request->connection, AINEKIO_CANCEL_STOP);
        ainekio_p4_media_cancel_snapshots();
        return ainekio_p4_body_execute(request->output_generation, request->connection, command);
    case AINEKIO_COMMAND_BODY_CALIBRATION: return calibrate(request);
    case AINEKIO_COMMAND_BALANCE: {
        if(command->data.balance.walking_feedback)
            return ainekio_p4_walking_feedback_save(command->data.balance.enabled);
        if(command->data.balance.calibrate_gyro)return ainekio_p4_imu_calibrate_gyro();
        if(!command->data.balance.save)return ESP_OK;
        const ainekio_v2_balance_tuning_t tuning={command->data.balance.strength,
            command->data.balance.damping,command->data.balance.roll_deg,command->data.balance.pitch_deg};
        return ainekio_p4_balance_configure(command->data.balance.enabled,
            command->data.balance.has_tuning ? &tuning : NULL);
    }
    case AINEKIO_COMMAND_MOTION_SPEED:
        if (!command->data.motion_speed.save) return ESP_OK;
        ainekio_pca_disarm(ainekio_p4_output());
        {
            const esp_err_t result = ainekio_p4_body_prepare(ainekio_pca_status(ainekio_p4_output()).generation);
            if (result != ESP_OK) return result;
        }
        return command->data.motion_speed.has_joint_speed_limit
            ? ainekio_p4_joint_speed_save(command->data.motion_speed.joint_speed_limit_deg_s)
            : ainekio_p4_motion_rate_save(command->data.motion_speed.rate);
    case AINEKIO_COMMAND_ROBOT_SETTINGS: {
        const ainekio_robot_settings_command_t *s = &command->data.robot_settings;
        if (s->operation == AINEKIO_SETTINGS_GET) return ESP_OK;
        const ainekio_p4_robot_settings_t saved = ainekio_p4_saved_settings();
        if (s->revision != saved.revision) return ESP_ERR_INVALID_STATE;
        ainekio_pca_disarm(ainekio_p4_output());
        esp_err_t result = ainekio_p4_body_prepare(ainekio_pca_status(ainekio_p4_output()).generation);
        if (result != ESP_OK) return result;
        return ainekio_p4_settings_change(s);
    }
    case AINEKIO_COMMAND_STORAGE:
        if (command->data.storage_operation == AINEKIO_STORAGE_RETRY) return ainekio_p4_storage_retry();
        if (command->data.storage_operation == AINEKIO_STORAGE_CLEAR) return ainekio_p4_storage_clear();
        return ESP_OK;
    case AINEKIO_COMMAND_WAKE_CONFIG:
        ainekio_pca_disarm(ainekio_p4_output());
        return ainekio_p4_media_wake_configure(command->data.wake.enabled, command->data.wake.model,
            command->data.wake.has_threshold ? &command->data.wake.threshold : NULL);
    case AINEKIO_COMMAND_WALK_TARGET:
    case AINEKIO_COMMAND_MOTION_PLAN:
    case AINEKIO_COMMAND_POSE_PROGRAM:
        return ainekio_p4_body_execute(request->output_generation, request->connection, command);
    case AINEKIO_COMMAND_INTENT:
        if (command->data.intent.kind == AINEKIO_INTENT_FACE)
            return ainekio_p4_display_select(&command->data.intent.data.face);
        if (command->data.intent.kind == AINEKIO_INTENT_SAY)
            return ainekio_p4_media_say(command->sequence, command->data.intent.data.asset);
        return ainekio_p4_body_execute(request->output_generation, request->connection, command);
    case AINEKIO_COMMAND_MODE:
        if (command->data.mode == AINEKIO_MODE_CALIBRATE) {
            ainekio_pca_disarm(ainekio_p4_output());
            return ainekio_p4_body_prepare(ainekio_pca_status(ainekio_p4_output()).generation);
        }
        return ainekio_p4_body_hold(request->output_generation);
    case AINEKIO_COMMAND_PROFILE:
        return ainekio_p4_system_profile(command->data.profile);
    case AINEKIO_COMMAND_STATE:
        if (command->data.state.request != AINEKIO_STATE_REQUEST_IDLE)
            cancel_audio(request->connection, AINEKIO_CANCEL_STOP);
        {
            const ainekio_body_state_t before = ainekio_p4_system_status().state;
            const esp_err_t result = ainekio_p4_system_state(command->data.state.request, command->data.state.sleep_seconds);
            if (result == ESP_OK && command->data.state.request == AINEKIO_STATE_REQUEST_IDLE &&
                (before == AINEKIO_STATE_DOZING || before == AINEKIO_STATE_DEEP_SLEEP))
                atomic_fetch_add(&wake_reports, 1);
            return result;
        }
    case AINEKIO_COMMAND_MICROPHONE:
        return ainekio_p4_media_microphone(command->data.microphone.enabled, command->data.microphone.gate,
            command->data.microphone.has_gain_db ? &command->data.microphone.gain_db : NULL,
            &command->data.microphone.speech);
    case AINEKIO_COMMAND_SPEAKER:
        return ainekio_p4_media_speaker_volume(command->data.speaker_volume_percent);
    case AINEKIO_COMMAND_CAMERA:
        {
            if (command->data.camera.has_controls) return ESP_ERR_INVALID_ARG;
            esp_err_t result = ainekio_p4_media_camera_configure(command->data.camera.enabled,
                command->data.camera.fps, command->data.camera.resolution,
                command->data.camera.has_snapshot_resolution ? &command->data.camera.snapshot_resolution : NULL,
                command->data.camera.has_max_exposure_us ? &command->data.camera.max_exposure_us : NULL);
            if (result == ESP_OK) atomic_store(&camera_fps, command->data.camera.enabled ? command->data.camera.fps : 0);
            return result;
        }
    case AINEKIO_COMMAND_SNAPSHOT:
        return ainekio_p4_media_snapshot(AINEKIO_CAMERA_ORIGIN_REQUEST, command->sequence);
    case AINEKIO_COMMAND_TTS:
        if (command->data.tts_operation == AINEKIO_TTS_START)
            return ainekio_p4_media_tts_start(command->sequence);
        if (command->data.tts_operation == AINEKIO_TTS_END) return ainekio_p4_media_tts_end();
        cancel_audio(request->connection, AINEKIO_CANCEL_STOP);
        return ESP_OK;
    default: return ESP_ERR_NOT_SUPPORTED;
    }
}

static void control_task(void *arg)
{
    /* One consumer owns this preallocated command workspace. Keeping the
     * multi-joint request off this task stack leaves room for diagnostic
     * formatting on rejected requests, including during OTA quiescence. */
    request_t *request = arg;
    for (;;) {
        if (xQueueReceive(requests, request, portMAX_DELAY) != pdTRUE) continue;
        atomic_store(&pending_sequence, request->message.command.sequence);
        const ainekio_command_t *command = &request->message.command;
        const ainekio_p4_system_status_t system = ainekio_p4_system_status();
        enter();
        ainekio_core_set_profile(&admission.core, system.profile);
        if (system.state == AINEKIO_STATE_DOZING || system.state == AINEKIO_STATE_DEEP_SLEEP)
            ainekio_core_set_state(&admission.core, system.state);
        const ainekio_profile_t previous_profile = admission.core.profile;
        const ainekio_body_state_t previous_state = admission.core.state;
        const ainekio_mode_t previous_mode = admission.core.mode;
        const bool model_supported = (command->kind == AINEKIO_COMMAND_MOTION_PLAN ||
            command->kind == AINEKIO_COMMAND_WALK_TARGET ||
            command->kind == AINEKIO_COMMAND_POSE_PROGRAM) ?
            ainekio_p4_body_supports(command) : (command->kind != AINEKIO_COMMAND_INTENT || command->data.intent.kind == AINEKIO_INTENT_SAY ||
             command->data.intent.kind == AINEKIO_INTENT_FACE ||
             ainekio_p4_body_supports(command));
        ainekio_core_set_boot_ready(&admission.core, true);
        const bool current = admission.connected && admission.authenticated && admission.generation == request->connection;
        const ainekio_decision_t decision = request->admitted_stop ?
            (ainekio_decision_t){.accepted=current, .rejection=AINEKIO_REJECT_STALE} :
            ainekio_admission_accept(&admission, request->connection,
                &request->message, request->received_us, now_us(), model_supported);
        leave();
        if (!decision.accepted) nak(request->connection, &request->message, decision.rejection);
        else {
            const esp_err_t result = atomic_load(&quiesced) ? ESP_ERR_INVALID_STATE : apply(request);
            if (result != ESP_OK) {
                enter();
                if (admission.generation == request->connection) {
                    if (command->kind == AINEKIO_COMMAND_PROFILE) admission.core.profile = previous_profile;
                    admission.core.state = previous_state;
                    if (command->kind == AINEKIO_COMMAND_MODE) admission.core.mode = previous_mode;
                }
                leave();
                execution_failed(request->connection, request->message.sequence, result);
            } else {
                if(command->kind==AINEKIO_COMMAND_INTENT || command->kind==AINEKIO_COMMAND_MOTION_PLAN ||
                   command->kind==AINEKIO_COMMAND_POSE_PROGRAM ||
                   command->kind==AINEKIO_COMMAND_STOP || command->kind==AINEKIO_COMMAND_SNAPSHOT ||
                   command->kind==AINEKIO_COMMAND_TTS || command->kind==AINEKIO_COMMAND_STATE ||
                   command->kind==AINEKIO_COMMAND_CAMERA || command->kind==AINEKIO_COMMAND_MICROPHONE ||
                   command->kind==AINEKIO_COMMAND_SPEAKER || command->kind==AINEKIO_COMMAND_WAKE_CONFIG ||
                   command->kind==AINEKIO_COMMAND_MODE || command->kind==AINEKIO_COMMAND_PROFILE)
                    ainekio_p4_body_activity();
                char text[80];
                ainekio_encode_ack(command->sequence,
                    command->kind == AINEKIO_COMMAND_STATE ? command->data.state.sleep_seconds : 0, text, sizeof(text));
                reply(request->connection, text);
                if (command->kind == AINEKIO_COMMAND_INTENT && command->data.intent.kind == AINEKIO_INTENT_FACE) {
                    done(request->connection, command->sequence);
                    const ainekio_face_selection_t *face = &command->data.intent.data.face;
                    if (face->has_style || face->has_hue_deg || face->has_tint_all) {
                        atomic_store(&telemetry_requested, true);
                        wake_link();
                    }
                }
                if (command->kind == AINEKIO_COMMAND_BODY_CALIBRATION) calibration_status(request);
                if (command->kind == AINEKIO_COMMAND_STORAGE) storage_status(request);
                if (command->kind == AINEKIO_COMMAND_ROBOT_SETTINGS) robot_settings_status(request);
                if (command->kind == AINEKIO_COMMAND_BALANCE) balance_status(request);
                if (command->kind == AINEKIO_COMMAND_MOTION_SPEED) motion_speed_status(request);
                if (command->kind == AINEKIO_COMMAND_STATE && command->data.state.request == AINEKIO_STATE_REQUEST_SLEEP)
                    done(request->connection, command->sequence);
            }
        }
        atomic_store(&pending_sequence, 0);
    }
}

esp_err_t ainekio_p4_controller_start(void)
{
    sensor_boot_id=esp_random();
    const uint32_t allowed = AINEKIO_COMMAND_MASK(AINEKIO_COMMAND_WALK_TARGET) |
        AINEKIO_COMMAND_MASK(AINEKIO_COMMAND_POSE_PROGRAM) |
        AINEKIO_COMMAND_MASK(AINEKIO_COMMAND_MOTION_PLAN) |
        AINEKIO_COMMAND_MASK(AINEKIO_COMMAND_INTENT) |
        AINEKIO_COMMAND_MASK(AINEKIO_COMMAND_STOP) | AINEKIO_COMMAND_MASK(AINEKIO_COMMAND_MODE) |
        AINEKIO_COMMAND_MASK(AINEKIO_COMMAND_BODY_CALIBRATION) | AINEKIO_COMMAND_MASK(AINEKIO_COMMAND_PROFILE) |
        AINEKIO_COMMAND_MASK(AINEKIO_COMMAND_STATE) | AINEKIO_COMMAND_MASK(AINEKIO_COMMAND_CAMERA) |
        AINEKIO_COMMAND_MASK(AINEKIO_COMMAND_SNAPSHOT) | AINEKIO_COMMAND_MASK(AINEKIO_COMMAND_MICROPHONE) |
        AINEKIO_COMMAND_MASK(AINEKIO_COMMAND_TTS) | AINEKIO_COMMAND_MASK(AINEKIO_COMMAND_WAKE_CONFIG) |
        AINEKIO_COMMAND_MASK(AINEKIO_COMMAND_STORAGE) | AINEKIO_COMMAND_MASK(AINEKIO_COMMAND_MOTION_SPEED) |
        AINEKIO_COMMAND_MASK(AINEKIO_COMMAND_ROBOT_SETTINGS) | AINEKIO_COMMAND_MASK(AINEKIO_COMMAND_SPEAKER) | AINEKIO_COMMAND_MASK(AINEKIO_COMMAND_BALANCE);
    ainekio_admission_init(&admission, allowed, true);
    receive_text = malloc(AINEKIO_BODY_CONTROL_MAX_BYTES+1);
    status_text = malloc(STATUS_TEXT_BYTES);
    feedback_sample = malloc(sizeof(*feedback_sample));
    feedback_observation = malloc(sizeof(*feedback_observation));
    request_t *control_request = malloc(sizeof(*control_request));
    requests = xQueueCreate(8, sizeof(request_t));
    replies = xQueueCreate(16, sizeof(reply_t));
    audio_packets = xQueueCreate(8, sizeof(packet_t));
    camera_packets = xQueueCreate(2, sizeof(packet_t));
    camera_send_buffer = malloc(MEDIA_SEND_BYTES);
    media_events = xQueueCreate(8, sizeof(media_event_t));
    if (!receive_text || !status_text || !feedback_sample || !feedback_observation ||
        !control_request || !requests || !replies || !audio_packets || !camera_packets || !media_events || !camera_send_buffer) return ESP_ERR_NO_MEM;
    ESP_ERROR_CHECK(ainekio_p4_body_start());
    atomic_store(&initialized, true);
    if (xTaskCreate(control_task, "body_control", 12288, control_request, 5, NULL) != pdPASS ||
        xTaskCreate(link_task, "controller", 14336, NULL, 5, NULL) != pdPASS) return ESP_ERR_NO_MEM;
    return ESP_OK;
}

int ainekio_p4_home_command(int argc, char **argv)
{
    (void)argv;
    if (argc != 1 || !atomic_load(&initialized) || atomic_load(&quiesced) || ainekio_p4_ota_busy()) return 1;
    const uint64_t generation = ainekio_pca_status(ainekio_p4_output()).generation;
    uint16_t pulses[AINEKIO_PCA_BODY_CHANNELS];
    if (!ainekio_p4_home_pulses(pulses)) return 1;
    const esp_err_t result = ainekio_p4_body_home(generation, pulses);
    printf("home: %s\n", esp_err_to_name(result));
    return result == ESP_OK ? 0 : 1;
}

int ainekio_p4_controller_command(int argc, char **argv)
{
    (void)argc; (void)argv;
    enter();
    const uint64_t generation = admission.generation;
    const uint32_t epoch = admission.core.epoch;
    const bool connected = admission.connected, authenticated = admission.authenticated;
    leave();
    const ainekio_config_record_t *config = ainekio_p4_config();
    printf("controller configured=%d connected=%d authenticated=%d generation=%" PRIu64 " epoch=%" PRIu32 "\n",
           config != NULL, connected, authenticated, generation, epoch);
    const ainekio_p4_media_status_t media = ainekio_p4_media_status();
    printf("motion=%d display=%d camera=%d microphone=%d speaker=%d wake=%d\n",
           ainekio_p4_calibration().valid && atomic_load(&initialized),
           ainekio_p4_display_ready(),
           media.camera_ready, media.microphone_ready, media.speaker_ready, media.wake_ready);
    printf("microphone minimum_free_stack=%" PRIu32 " bytes capturing=%d listening_feedback=%d\n",
           ainekio_p4_media_microphone_stack_free(), media.utterance_open,
           ainekio_p4_body_status().listening_feedback);
#ifdef CONFIG_AINEKIO_MODEL_V1_8SERVO
    printf("installed model=%s geometry=%s joints=%u neural_gait_trained=%d\n",
           AINEKIO_P4_MODEL_NAME, ainekio_v1_geometry_id, AINEKIO_V1_JOINT_COUNT,
           ainekio_v1_microduck_default_model.trained);
#elif defined(CONFIG_AINEKIO_MODEL_V3_12SERVO)
    printf("installed model=%s geometry=%s joints=%u neural_gait_trained=%d\n",
           AINEKIO_P4_MODEL_NAME, AINEKIO_V3_GEOMETRY_ID, AINEKIO_V3_JOINT_COUNT,
           ainekio_v3_microduck_default_model.trained);
#else
    printf("installed walk=%s joints=%u hardware_qualified=%d; use gait for geometric diagnostics\n",
           ainekio_v2_walk_id, AINEKIO_V2_JOINT_COUNT, ainekio_v2_walk_hardware_qualified);
#endif
    const ainekio_p4_body_timing_t timing=ainekio_p4_body_timing();
    printf("motion timing frames=%" PRIu32 " max_calculation_us=%" PRIu32 " max_frame_us=%" PRIu32
           " max_request_us=%" PRIu32 " over_2ms=%" PRIu32 " over_5ms=%" PRIu32
           " body_stack_free_bytes=%" PRIu32 "\n",timing.frames,timing.calculation_us,timing.frame_us,
           timing.request_us,timing.over_2ms,timing.over_5ms,timing.stack_free_bytes);
    printf("internal_heap_free=%u internal_heap_minimum=%u\n",
           (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL|MALLOC_CAP_8BIT),
           (unsigned)heap_caps_get_minimum_free_size(MALLOC_CAP_INTERNAL|MALLOC_CAP_8BIT));
#if !defined(CONFIG_AINEKIO_MODEL_V1_8SERVO) && !defined(CONFIG_AINEKIO_MODEL_V3_12SERVO)
    for (size_t i = 0; i < ainekio_v2_clip_count; ++i)
        printf("installed %s duration_ms=%" PRIu64 " hardware_qualified=%d\n",
               ainekio_v2_clips[i].command, ainekio_v2_clips[i].duration_us / 1000U,
               ainekio_v2_clips[i].hardware_qualified);
#endif
    return 0;
}

int ainekio_p4_gait_command(int argc, char **argv)
{
#ifdef CONFIG_AINEKIO_MODEL_V1_8SERVO
    if (argc < 2) {
        puts("gait walk <elapsed-ms> | gait <posture: stand|crouch|lay_down|sit|bow|stretch|wave>");
        return 1;
    }
    float out_deg[AINEKIO_V1_JOINT_COUNT] = {0};
    if (strcmp(argv[1], "walk") == 0) {
        const unsigned long elapsed = argc >= 3 ? strtoul(argv[2], NULL, 10) : 1000UL;
        if (ainekio_v1_microduck_default_model.trained) {
            ainekio_v1_microduck_state_t st;
            ainekio_v1_microduck_reset(&st);
            const float q_upright[4] = {1.f, 0.f, 0.f, 0.f};
            const float z3[3] = {0.f, 0.f, 0.f}, g3[3] = {0.f, 0.f, 9.81f};
            const float cmd[3] = {0.20f, 0.f, 0.f};
            float q[8] = {0}, dq[8] = {0};
            uint64_t max_us = 0;
            for (unsigned long ms = 0; ms <= elapsed; ms += 20) {
                const uint64_t t0 = now_us();
                ainekio_v1_microduck_step(&st, &ainekio_v1_microduck_default_model,
                    (double)ms / 1000.0, q, dq, q_upright, z3, g3, cmd, out_deg);
                const uint64_t dt_us = now_us() - t0;
                if (dt_us > max_us) max_us = dt_us;
                for (unsigned j = 0; j < 8; ++j) {
                    dq[j] = (out_deg[j] - q[j]) / 0.02f;
                    q[j] = out_deg[j];
                }
            }
            printf("v1 neural_gait elapsed_ms=%lu max_tick_us=%" PRIu64 " geometry=%s no_PWM=1\n",
                elapsed, max_us, ainekio_v1_geometry_id);
        } else {
            ainekio_v1_walk_sample((double)elapsed / 700.0, 0.75f, 0.0f, 0.0f, 1.0f, out_deg);
            printf("v1 analytic_trot elapsed_ms=%lu geometry=%s no_PWM=1\n",
                elapsed, ainekio_v1_geometry_id);
        }
    } else {
        if (!ainekio_v1_posture_angles(argv[1], out_deg)) return 1;
        printf("v1 posture=%s geometry=%s no_PWM=1\n", argv[1], ainekio_v1_geometry_id);
    }
    for (unsigned j = 0; j < AINEKIO_V1_JOINT_COUNT; ++j)
        printf("%s (%s) deg=%.3f\n", ainekio_v1_joints[j].label, ainekio_v1_joints[j].name,
            (double)out_deg[j]);
    return 0;
#elif defined(CONFIG_AINEKIO_MODEL_V3_12SERVO)
    if (argc < 2) {
        puts("gait walk <elapsed-ms> | gait <posture: stand|crouch|lay_down|sit|bow|stretch|wave_fr|wave_fl>");
        return 1;
    }
    float out_deg[AINEKIO_V3_JOINT_COUNT] = {0};
    if (strcmp(argv[1], "walk") == 0) {
        const unsigned long elapsed = argc >= 3 ? strtoul(argv[2], NULL, 10) : 1000UL;
        if (ainekio_v3_microduck_default_model.trained) {
            ainekio_v3_microduck_state_t st;
            ainekio_v3_microduck_reset(&st);
            const float q_upright[4] = {1.f, 0.f, 0.f, 0.f};
            const float z3[3] = {0.f, 0.f, 0.f}, g3[3] = {0.f, 0.f, 9.81f};
            const float cmd[3] = {0.35f, 0.f, 0.f};
            float q[12] = {0}, dq[12] = {0};
            uint64_t max_us = 0;
            for (unsigned long ms = 0; ms <= elapsed; ms += 20) {
                const uint64_t t0 = now_us();
                ainekio_v3_microduck_step(&st, &ainekio_v3_microduck_default_model,
                    (double)ms / 1000.0, q, dq, q_upright, z3, g3, cmd, out_deg);
                const uint64_t dt_us = now_us() - t0;
                if (dt_us > max_us) max_us = dt_us;
                for (unsigned j = 0; j < 12; ++j) {
                    dq[j] = (out_deg[j] - q[j]) / 0.02f;
                    q[j] = out_deg[j];
                }
            }
            printf("v3 neural_gait elapsed_ms=%lu max_tick_us=%" PRIu64 " geometry=%s no_PWM=1\n",
                elapsed, max_us, AINEKIO_V3_GEOMETRY_ID);
        } else {
            ainekio_v3_analytic_trot((double)elapsed * AINEKIO_V3_MICRODUCK_GAIT_HZ / 1000.0,
                0.35f, 0.0f, 0.0f, out_deg);
            printf("v3 analytic_trot elapsed_ms=%lu geometry=%s no_PWM=1\n",
                elapsed, AINEKIO_V3_GEOMETRY_ID);
        }
    } else {
        if (!ainekio_v3_posture_angles(argv[1], out_deg)) return 1;
        printf("v3 posture=%s geometry=%s no_PWM=1\n", argv[1], AINEKIO_V3_GEOMETRY_ID);
    }
    for (unsigned j = 0; j < AINEKIO_V3_JOINT_COUNT; ++j)
        printf("%u (%s) deg=%.3f\n", j, ainekio_v3_joints[j].name, (double)out_deg[j]);
    return 0;
#else
    const bool walk = (argc == 4 || argc == 5 || argc == 6) && (strcmp(argv[1], "walk") == 0 || strcmp(argv[1], "run") == 0);
    if (!walk && argc != 3) {
        puts("gait walk|run <steps 1..10> <elapsed-ms> [speed-percent 0..200 | stride-percent rate]\n"
             "gait <installed-command> <elapsed-ms>; list names with controller\n"
             "Samples installed CAD motion only; never drives PWM or reports movement completion.");
        return 1;
    }
    char *end;
    unsigned long steps = 0;
    if (walk) {
        errno = 0;
        steps = strtoul(argv[2], &end, 10);
        if (errno || *end || end == argv[2] || steps < 1 || steps > 10) return 1;
    }
    const char *time_arg = argv[walk ? 3 : 2];
    errno = 0;
    const unsigned long elapsed = strtoul(time_arg, &end, 10);
    if (errno || *end || end == time_arg || time_arg[0] == '-' || elapsed > (walk ? 120000UL : 60400UL)) return 1;
    ainekio_v2_frame_t frame;
    if (walk) {
        ainekio_command_t request = {.kind=AINEKIO_COMMAND_INTENT, .sequence=1};
        request.data.intent.kind=AINEKIO_INTENT_WALK;
        request.data.intent.data.walk.steps=(uint8_t)steps;
        request.data.intent.data.walk.gait=strcmp(argv[1], "run")==0?AINEKIO_GAIT_RUN:AINEKIO_GAIT_WALK;
        if (argc >= 5) {
            errno = 0; double first = strtod(argv[4], &end);
            if (errno || *end || end == argv[4]) return 1;
            if (argc == 5) { request.data.intent.data.walk.controls=1; request.data.intent.data.walk.speed_percent=first; }
            else {
                errno = 0; double rate = strtod(argv[5], &end);
                if (errno || *end || end == argv[5] || first < 1.) return 1;
                request.data.intent.data.walk.controls=2; request.data.intent.data.walk.stride_percent=first; request.data.intent.data.walk.motion_rate=rate;
            }
        }
        ainekio_v2_walk_state_t state={0};
        ainekio_v2_microduck_state_t md_state={0};
        const uint64_t begin_at = now_us();
        if (!ainekio_v2_walk_accept(&state, &request, 0)) return 1;
        ainekio_v2_microduck_reset(&md_state);
        const ainekio_v2_frame_t ref_frame = state.pose.frame;
        double anchors[4][3] = {{0}};
        if (!ainekio_v2_contact_forward(&state.pose, anchors, true)) return 1;
        const uint64_t begin_us = now_us() - begin_at;
        uint64_t maximum_tick_us = 0, previous_tick_us = 0, maximum_finish_gap_us = 0;
        unsigned samples = 0, over_interval = 0;
        unsigned long sampled_ms = 0;
        bool solver_ok = true;
        const float q_upright[4] = {1.f, 0.f, 0.f, 0.f};
        const float zero3[3] = {0.f, 0.f, 0.f};
        const float grav3[3] = {0.f, 0.f, 9.81f};
        const float cmd_twist[3] = {(float)(0.15 * state.target.stride_percent / 100.0), 0.f, 0.f};
        for (unsigned long ms = 0; ms < elapsed && !state.complete;) {
            ms += elapsed - ms < 20 ? elapsed - ms : 20;
            const uint64_t tick_at = now_us();
            float feet_mm[4][3], applied[4][3], fit[4];
            solver_ok = ainekio_v2_microduck_step(&md_state, &ainekio_v2_microduck_default_model,
                (double)ms / 1000.0, &state.pose.frame, q_upright, zero3, grav3, cmd_twist, feet_mm) &&
                ainekio_v2_nominal_foot_pose(&ref_frame, (const float (*)[3])feet_mm,
                    NULL, NULL, NULL, &state.pose, anchors, applied, fit);
            state.phase = (double)ms / 800.0;
            if (state.phase >= state.end_phase) state.complete = true;
            const uint64_t tick_us = now_us() - tick_at;
            if (tick_us > maximum_tick_us) maximum_tick_us = tick_us;
            if (tick_us > UINT64_C(20000)) ++over_interval;
            /* Estimate ideal scheduled completion spacing; this excludes PWM I/O.
               The output task's real 40 ms write-progress guard is unchanged. */
            if (samples) {
                const uint64_t start_gap_us = previous_tick_us > UINT64_C(20000) ?
                                              previous_tick_us : UINT64_C(20000);
                const uint64_t finish_gap_us = start_gap_us + tick_us - previous_tick_us;
                if (finish_gap_us > maximum_finish_gap_us) maximum_finish_gap_us = finish_gap_us;
            }
            previous_tick_us = tick_us;
            sampled_ms = ms;
            ++samples;
            if (!solver_ok) break;
            vTaskDelay(1); /* Offline evaluation must still yield to networking and the watchdog. */
        }
        frame = state.pose.frame;
        printf("walk timing: begin_us=%" PRIu64 " max_tick_us=%" PRIu64
               " samples=%u over_20ms=%u max_ideal_finish_gap_us=%" PRIu64
               " sampled_ms=%lu complete=%d solver_ok=%d sample_interval_us=20000 no_PWM=1\n",
               begin_us, maximum_tick_us, samples, over_interval, maximum_finish_gap_us,
               sampled_ms, state.complete, solver_ok);
        if (!solver_ok) return 1;
        printf("%s steps=%lu stride=%.3f rate=%.3f run_blend=%.3f phase=%d cycle=%u hardware_ready=0 geometry=%s\n",
               argv[1], steps, state.target.stride_percent, state.target.motion_rate, state.pose.run_blend, frame.phase, frame.cycle, ainekio_v2_walk_geometry_id);
    } else {
        size_t index;
        if (!ainekio_v2_clip_find(argv[1], &index) ||
            !ainekio_v2_clip_sample(index, (uint64_t)elapsed*1000U, &frame)) return 1;
        printf("%s duration_ms=%" PRIu64 " phase=%d hardware_ready=0\n",
               ainekio_v2_clips[index].command, ainekio_v2_clips[index].duration_us / 1000U,
               frame.phase);
    }
    for (size_t j=0; j<AINEKIO_V2_JOINT_COUNT; ++j)
        printf("%s CAD_cdeg=%.5f cdeg_s=%.5f cdeg_s2=%.5f\n",ainekio_v2_joints[j].name,
               (double)frame.position[j],(double)frame.velocity[j],(double)frame.acceleration[j]);
    return 0;
#endif
}
