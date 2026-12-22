#include <assert.h>
#include <stdio.h>

#include "ainekio/core.h"
#include "ainekio/control_codec.h"
#include "ainekio/binary_codec.h"
#include <string.h>

static ainekio_command_t intent_command(uint32_t sequence, ainekio_intent_kind_t intent)
{
    ainekio_command_t command = {
        .sequence = sequence,
        .kind = AINEKIO_COMMAND_INTENT,
    };
    command.data.intent.kind = intent;
    return command;
}

static void test_initial_state_is_safe(void)
{
    ainekio_core_t core;
    ainekio_core_init(&core);

    assert(core.state == AINEKIO_STATE_ACTIVE);
    assert(core.profile == AINEKIO_PROFILE_HOME);
    assert(!core.boot_ready);
    assert(!core.servos_attached);
    assert(AINEKIO_JOINT_MAP_VERSION == 1U);
    assert(ainekio_joint_label(AINEKIO_JOINT_R1)[0] == 'R');
    assert(ainekio_joint_label(AINEKIO_JOINT_L4)[1] == '4');
    assert(ainekio_joint_label(AINEKIO_SERVO_COUNT) == NULL);
}

static void test_stop_holds_neutral_and_explicit_detach_releases_outputs(void)
{
    ainekio_core_t core;
    ainekio_core_init(&core);
    ainekio_core_set_boot_ready(&core, true);
    assert(core.servos_attached);

    ainekio_command_t stand = intent_command(1U, AINEKIO_INTENT_STAND);
    assert(ainekio_core_accept(&core, &stand).accepted);
    assert(core.servos_attached);

    ainekio_command_t stop = {.sequence = 2U, .kind = AINEKIO_COMMAND_STOP};
    assert(ainekio_core_accept(&core, &stop).accepted);
    assert(core.stop_latched);
    assert(core.servos_attached);

    ainekio_command_t profile = {.sequence = 3U, .kind = AINEKIO_COMMAND_PROFILE};
    profile.data.profile = AINEKIO_PROFILE_TETHER;
    assert(ainekio_core_accept(&core, &profile).accepted);
    assert(core.stop_latched);
    assert(core.servos_attached);

    ainekio_command_t neutral = intent_command(4U, AINEKIO_INTENT_NEUTRAL);
    assert(ainekio_core_accept(&core, &neutral).accepted);
    assert(!core.stop_latched);
    assert(core.servos_attached);

    stop.sequence = 5U;
    stop.data.stop.detach = true;
    assert(ainekio_core_accept(&core, &stop).accepted);
    assert(!core.servos_attached);
    ainekio_command_t emote = intent_command(6U, AINEKIO_INTENT_EMOTE);
    assert(ainekio_core_accept(&core, &emote).accepted);
    assert(!core.stop_latched);
    assert(core.servos_attached);
}

static void test_session_boundary_preserves_neutral_hold(void)
{
    ainekio_core_t core;
    ainekio_core_init(&core);
    ainekio_core_set_boot_ready(&core, true);

    ainekio_command_t stand = intent_command(1U, AINEKIO_INTENT_STAND);
    assert(ainekio_core_accept(&core, &stand).accepted);
    assert(core.servos_attached);

    ainekio_core_begin_session(&core, 9U);
    assert(core.epoch == 9U);
    assert(!core.has_sequence);
    assert(core.servos_attached);
    assert(core.stop_latched);
    assert(core.mode == AINEKIO_MODE_NORMAL);
}

static void test_failsafe_preserves_current_output_state(void)
{
    ainekio_core_t core;
    ainekio_core_init(&core);
    ainekio_core_set_boot_ready(&core, true);

    ainekio_command_t stand = intent_command(1U, AINEKIO_INTENT_STAND);
    assert(ainekio_core_accept(&core, &stand).accepted);

    ainekio_core_enter_failsafe(&core);
    assert(core.state == AINEKIO_STATE_FAILSAFE);
    assert(core.servos_attached);
    assert(core.stop_latched);

    ainekio_command_t detach = {
        .sequence = 2U,
        .kind = AINEKIO_COMMAND_STOP,
    };
    detach.data.stop.detach = true;
    assert(ainekio_core_accept(&core, &detach).accepted);
    assert(!core.servos_attached);
    ainekio_core_enter_failsafe(&core);
    assert(!core.servos_attached);
}

static void test_sequence_and_safety_gates(void)
{
    ainekio_core_t core;
    ainekio_core_init(&core);
    ainekio_core_begin_session(&core, 7U);
    ainekio_core_set_boot_ready(&core, true);

    ainekio_command_t walk = intent_command(10U, AINEKIO_INTENT_WALK);
    assert(ainekio_core_accept(&core, &walk).accepted);
    assert(ainekio_core_accept(&core, &walk).rejection == AINEKIO_REJECT_STALE);

    ainekio_core_set_power_guard(&core, AINEKIO_POWER_MOVE_LOCKED);
    walk.sequence = 11U;
    assert(ainekio_core_accept(&core, &walk).rejection == AINEKIO_REJECT_UNSAFE);

    ainekio_command_t neutral = intent_command(12U, AINEKIO_INTENT_NEUTRAL);
    assert(ainekio_core_accept(&core, &neutral).accepted);
}

static void test_cutoff_rejects_all_commands_until_recovery(void)
{
    ainekio_core_t core;
    ainekio_core_init(&core);
    ainekio_core_set_boot_ready(&core, true);
    ainekio_core_set_power_guard(&core, AINEKIO_POWER_CUTOFF);

    assert(core.state == AINEKIO_STATE_DEEP_SLEEP);
    assert(!core.servos_attached);

    ainekio_command_t stop = {.sequence = 1U, .kind = AINEKIO_COMMAND_STOP};
    assert(ainekio_core_accept(&core, &stop).rejection == AINEKIO_REJECT_BUSY);

    ainekio_core_set_power_guard(&core, AINEKIO_POWER_NORMAL);
    assert(core.state == AINEKIO_STATE_ACTIVE);
    ainekio_command_t stand = intent_command(2U, AINEKIO_INTENT_STAND);
    assert(ainekio_core_accept(&core, &stand).accepted);
}

static void test_calibration_gate_and_lifecycle(void)
{
    ainekio_core_t core;
    ainekio_core_init(&core);

    ainekio_command_t servo = {.sequence = 1U, .kind = AINEKIO_COMMAND_SERVO};
    assert(ainekio_core_accept(&core, &servo).rejection == AINEKIO_REJECT_MODE);

    ainekio_command_t mode = {.sequence = 2U, .kind = AINEKIO_COMMAND_MODE};
    mode.data.mode = AINEKIO_MODE_CALIBRATE;
    assert(ainekio_core_accept(&core, &mode).accepted);

    servo.sequence = 3U;
    assert(ainekio_core_accept(&core, &servo).rejection == AINEKIO_REJECT_BUSY);

    ainekio_core_set_boot_ready(&core, true);
    servo.sequence = 4U;
    assert(ainekio_core_accept(&core, &servo).accepted);
    assert(ainekio_command_lifecycle(&servo) == AINEKIO_LIFECYCLE_ACK_ONLY);

    ainekio_command_t face = intent_command(5U, AINEKIO_INTENT_FACE);
    assert(ainekio_command_lifecycle(&face) == AINEKIO_LIFECYCLE_ACK_THEN_DONE);

    ainekio_command_t walk = intent_command(6U, AINEKIO_INTENT_WALK);
    assert(ainekio_core_accept(&core, &walk).lifecycle == AINEKIO_LIFECYCLE_ACK_THEN_DONE);
    walk.sequence = 7U;
    walk.data.intent.data.walk.update_sequence = 6U;
    ainekio_decision_t update = ainekio_core_accept(&core, &walk);
    assert(update.accepted && update.lifecycle == AINEKIO_LIFECYCLE_ACK_ONLY);
    walk.sequence = 8U;
    walk.data.intent.data.walk.controls = 1;
    walk.data.intent.data.walk.speed_percent = 0; /* Finish shares the original completion. */
    update = ainekio_core_accept(&core, &walk);
    assert(update.accepted && update.lifecycle == AINEKIO_LIFECYCLE_ACK_ONLY);

    ainekio_core_set_mode(&core, AINEKIO_MODE_NORMAL);
    assert(core.mode == AINEKIO_MODE_NORMAL);
}

static void test_sequence_can_be_claimed_without_executing_a_command(void)
{
    ainekio_core_t core;
    ainekio_core_init(&core);
    ainekio_core_begin_session(&core, 4U);

    assert(ainekio_core_claim_sequence(&core, 8U) == AINEKIO_REJECT_NONE);
    assert(core.highest_sequence == 8U);
    assert(core.state == AINEKIO_STATE_ACTIVE);
    assert(!core.servos_attached);

    ainekio_command_t stand = intent_command(8U, AINEKIO_INTENT_STAND);
    assert(ainekio_core_accept(&core, &stand).rejection == AINEKIO_REJECT_STALE);
    assert(ainekio_core_claim_sequence(&core, 0U) == AINEKIO_REJECT_MALFORMED);
}

static void test_tether_profile_allows_explicit_media_choices(void)
{
    ainekio_core_t core;
    ainekio_core_init(&core);
    ainekio_core_set_boot_ready(&core, true);
    ainekio_core_begin_session(&core, 1U);
    ainekio_core_set_profile(&core, AINEKIO_PROFILE_TETHER);

    ainekio_command_t camera = {
        .sequence = 1U,
        .kind = AINEKIO_COMMAND_CAMERA,
        .data.camera = {
            .enabled = true,
            .fps = 5U,
            .resolution = AINEKIO_CAMERA_VGA,
        },
    };
    ainekio_decision_t decision = ainekio_core_accept(&core, &camera);
    assert(decision.accepted);

    ainekio_command_t microphone = {
        .sequence = 2U,
        .kind = AINEKIO_COMMAND_MICROPHONE,
        .data.microphone = {
            .enabled = true,
            .gate = AINEKIO_MIC_GATE_OPEN,
        },
    };
    decision = ainekio_core_accept(&core, &microphone);
    assert(decision.accepted);

    microphone.sequence = 3U;
    microphone.data.microphone.gate = AINEKIO_MIC_GATE_VAD;
    assert(ainekio_core_accept(&core, &microphone).accepted);
}

static void test_motion_plan_uses_normal_movement_safety_and_lifecycle(void)
{
    ainekio_core_t core;
    ainekio_core_init(&core);

    ainekio_command_t plan = {
        .sequence = 1U,
        .kind = AINEKIO_COMMAND_MOTION_PLAN,
    };
    plan.data.motion_plan.joint_map_version = AINEKIO_JOINT_MAP_VERSION;
    plan.data.motion_plan.frame_count = 1U;
    plan.data.motion_plan.total_duration_ms = 300U;
    plan.data.motion_plan.frames[0].duration_ms = 300U;

    assert(ainekio_core_accept(&core, &plan).rejection == AINEKIO_REJECT_BUSY);
    ainekio_core_set_boot_ready(&core, true);
    plan.sequence = 2U;
    assert(ainekio_core_accept(&core, &plan).accepted);
    assert(core.servos_attached);
    assert(ainekio_command_lifecycle(&plan) == AINEKIO_LIFECYCLE_ACK_THEN_DONE);

    ainekio_core_set_power_guard(&core, AINEKIO_POWER_MOVE_LOCKED);
    plan.sequence = 3U;
    assert(ainekio_core_accept(&core, &plan).rejection == AINEKIO_REJECT_UNSAFE);
}

static void test_audio_adjustment_decode_preserves_optional_settings(void)
{
    ainekio_control_message_t m;
    const char *mic = "{\"t\":\"mic\",\"seq\":1,\"on\":true,\"gate\":\"wake\",\"gain_db\":36}";
    assert(ainekio_control_decode_for_body(mic, strlen(mic), &m) == AINEKIO_DECODE_OK);
    assert(m.command.data.microphone.has_gain_db && m.command.data.microphone.gain_db == 36);
    assert(m.command.data.microphone.gate == AINEKIO_MIC_GATE_WAKE);
    mic = "{\"t\":\"mic\",\"seq\":2,\"on\":false,\"gate\":\"vad\"}";
    assert(ainekio_control_decode_for_body(mic, strlen(mic), &m) == AINEKIO_DECODE_OK);
    assert(!m.command.data.microphone.has_gain_db);
    const char *wake = "{\"t\":\"wake\",\"seq\":3,\"enabled\":true,\"model\":\"ainekio\",\"threshold\":0.4}";
    assert(ainekio_control_decode_for_body(wake, strlen(wake), &m) == AINEKIO_DECODE_OK);
    assert(m.command.data.wake.has_threshold && m.command.data.wake.threshold == 0.4F);
    wake = "{\"t\":\"wake\",\"seq\":4,\"enabled\":true,\"model\":\"ainekio\"}";
    assert(ainekio_control_decode_for_body(wake, strlen(wake), &m) == AINEKIO_DECODE_OK);
    assert(!m.command.data.wake.has_threshold);
    const char *speaker = "{\"t\":\"speaker\",\"seq\":5,\"volume_percent\":37}";
    assert(ainekio_control_decode_for_body(speaker, strlen(speaker), &m) == AINEKIO_DECODE_OK);
    assert(m.command.kind == AINEKIO_COMMAND_SPEAKER && m.command.data.speaker_volume_percent == 37);
    assert(ainekio_control_decode(speaker, strlen(speaker), &m) != AINEKIO_DECODE_OK);
}

static void test_balance_setting_decode(void)
{
    ainekio_control_message_t m;
    const char *get="{\"t\":\"balance\",\"seq\":6,\"op\":\"get\"}";
    assert(ainekio_control_decode_for_body(get,strlen(get),&m)==AINEKIO_DECODE_OK);
    assert(m.command.kind==AINEKIO_COMMAND_BALANCE && !m.command.data.balance.save);
    assert(ainekio_control_decode(get,strlen(get),&m)!=AINEKIO_DECODE_OK);
    const char *walking="{\"t\":\"balance\",\"seq\":9,\"op\":\"walking\",\"enabled\":true}";
    assert(ainekio_control_decode_for_body(walking,strlen(walking),&m)==AINEKIO_DECODE_OK);
    assert(m.command.data.balance.walking_feedback && m.command.data.balance.enabled && !m.command.data.balance.save);
    walking="{\"t\":\"balance\",\"seq\":9,\"op\":\"walking\",\"enabled\":true,\"strength\":2}";
    assert(ainekio_control_decode_for_body(walking,strlen(walking),&m)!=AINEKIO_DECODE_OK);
    const char *gyro="{\"t\":\"balance\",\"seq\":9,\"op\":\"calibrate_gyro\"}";
    assert(ainekio_control_decode_for_body(gyro,strlen(gyro),&m)==AINEKIO_DECODE_OK);
    assert(m.command.data.balance.calibrate_gyro && !m.command.data.balance.save);
    gyro="{\"t\":\"balance\",\"seq\":9,\"op\":\"calibrate_gyro\",\"enabled\":true}";
    assert(ainekio_control_decode_for_body(gyro,strlen(gyro),&m)!=AINEKIO_DECODE_OK);
    const char *off="{\"t\":\"balance\",\"seq\":7,\"op\":\"save\",\"enabled\":false}";
    assert(ainekio_control_decode_for_body(off,strlen(off),&m)==AINEKIO_DECODE_OK);
    assert(m.command.data.balance.save && !m.command.data.balance.enabled);
    const char *on="{\"t\":\"balance\",\"seq\":8,\"op\":\"save\",\"enabled\":true}";
    assert(ainekio_control_decode_for_body(on,strlen(on),&m)==AINEKIO_DECODE_OK);
    assert(m.command.data.balance.save && m.command.data.balance.enabled);
    const char *tuned="{\"t\":\"balance\",\"seq\":10,\"op\":\"save\",\"enabled\":false,\"strength\":1.5,\"damping\":0,\"roll_deg\":-2,\"pitch_deg\":3}";
    assert(ainekio_control_decode_for_body(tuned,strlen(tuned),&m)==AINEKIO_DECODE_OK);
    assert(m.command.data.balance.has_tuning && m.command.data.balance.strength==1.5F &&
        m.command.data.balance.damping==0.F && m.command.data.balance.roll_deg==-2.F && m.command.data.balance.pitch_deg==3.F);
    const char *invalid[]={
        "{\"t\":\"balance\",\"seq\":9,\"op\":\"save\"}",
        "{\"t\":\"balance\",\"seq\":9,\"op\":\"get\",\"enabled\":false}",
        "{\"t\":\"balance\",\"seq\":9,\"op\":\"save\",\"enabled\":0}"};
    for(unsigned i=0;i<3;i++)assert(ainekio_control_decode_for_body(invalid[i],strlen(invalid[i]),&m)!=AINEKIO_DECODE_OK);
}

static void test_face_feedback_decode(void)
{
    ainekio_control_message_t m;
    const char *set="{\"t\":\"intent\",\"name\":\"face\",\"seq\":1,\"expr\":\"thinking\",\"token\":\"turn1\",\"timeout_ms\":60000,\"background\":true}";
    assert(ainekio_control_decode_for_body(set,strlen(set),&m)==AINEKIO_DECODE_OK);
    const ainekio_face_selection_t *face=&m.command.data.intent.data.face;
    assert(!strcmp(face->expression,"thinking") && !strcmp(face->token,"turn1"));
    assert(face->timeout_ms==60000 && face->background && !face->release);
    assert(!face->has_style && !face->has_hue_deg && !face->has_tint_all && !face->save_theme);
    const char *off="{\"t\":\"intent\",\"name\":\"face\",\"seq\":2,\"release\":true,\"token\":\"turn1\"}";
    assert(ainekio_control_decode_for_body(off,strlen(off),&m)==AINEKIO_DECODE_OK);
    assert(face->release && !strcmp(face->token,"turn1") && !face->expression[0]);
    const char *invalid="{\"t\":\"intent\",\"name\":\"face\",\"seq\":3,\"release\":true}";
    assert(ainekio_control_decode_for_body(invalid,strlen(invalid),&m)!=AINEKIO_DECODE_OK);
    const char *legacy="{\"t\":\"intent\",\"name\":\"face\",\"seq\":4,\"expr\":\"bow\"}";
    assert(ainekio_control_decode_for_body(legacy,strlen(legacy),&m)==AINEKIO_DECODE_OK);
    assert(!strcmp(m.command.data.intent.data.asset,"bow") && !face->timeout_ms && !face->token[0]);

    const char *theme_only="{\"t\":\"intent\",\"name\":\"face\",\"seq\":5,\"style\":\"aperture\",\"hue_deg\":38,\"tint_all\":true}";
    assert(ainekio_control_decode_for_body(theme_only,strlen(theme_only),&m)==AINEKIO_DECODE_OK);
    assert(!face->expression[0] && !face->release);
    assert(face->has_style && face->style==AINEKIO_PROTOCOL_FACE_STYLE_APERTURE);
    assert(face->has_hue_deg && face->hue_deg==38);
    assert(face->has_tint_all && face->tint_all);
    assert(face->save_theme);
    assert(ainekio_control_decode(theme_only,strlen(theme_only),&m)!=AINEKIO_DECODE_OK);

    const char *combined="{\"t\":\"intent\",\"name\":\"face\",\"seq\":6,\"expr\":\"happy\",\"style\":\"mecha_slit\",\"hue_deg\":\"auto\",\"save\":false}";
    assert(ainekio_control_decode_for_body(combined,strlen(combined),&m)==AINEKIO_DECODE_OK);
    assert(!strcmp(face->expression,"happy"));
    assert(face->has_style && face->style==AINEKIO_PROTOCOL_FACE_STYLE_MECHA_SLIT);
    assert(face->has_hue_deg && face->hue_deg==-1);
    assert(!face->has_tint_all && !face->save_theme);
    assert(ainekio_control_decode(combined,strlen(combined),&m)!=AINEKIO_DECODE_OK);

    const char *bad_theme[]={
        "{\"t\":\"intent\",\"name\":\"face\",\"seq\":7}",
        "{\"t\":\"intent\",\"name\":\"face\",\"seq\":8,\"expr\":\"happy\",\"save\":true}",
        "{\"t\":\"intent\",\"name\":\"face\",\"seq\":9,\"release\":true,\"token\":\"turn1\",\"style\":\"visor\"}",
        "{\"t\":\"intent\",\"name\":\"face\",\"seq\":10,\"style\":\"visor\",\"token\":\"turn1\"}",
        "{\"t\":\"intent\",\"name\":\"face\",\"seq\":11,\"hue_deg\":360}",
        "{\"t\":\"intent\",\"name\":\"face\",\"seq\":12,\"hue_deg\":-2}",
        "{\"t\":\"intent\",\"name\":\"face\",\"seq\":13,\"style\":\"bogus\"}",
    };
    for(unsigned i=0;i<sizeof(bad_theme)/sizeof(bad_theme[0]);++i)
        assert(ainekio_control_decode_for_body(bad_theme[i],strlen(bad_theme[i]),&m)!=AINEKIO_DECODE_OK);
}

static void test_camera_chunk_transfer(void)
{
    uint8_t jpeg[10000], reconstructed[10000], wire[4096];
    for (size_t i = 0; i < sizeof(jpeg); ++i) jpeg[i] = (uint8_t)i;
    jpeg[0] = 0xff; jpeg[1] = 0xd8; jpeg[sizeof(jpeg)-2] = 0xff; jpeg[sizeof(jpeg)-1] = 0xd9;
    size_t offset = 0, messages = 0;
    while (offset < sizeof(jpeg)) {
        size_t length;
        assert(ainekio_camera_chunk_encode(42, jpeg, sizeof(jpeg), offset, wire, sizeof(wire), &length) == AINEKIO_BINARY_OK);
        ainekio_binary_frame_t decoded;
        assert(ainekio_binary_decode(wire, length, &decoded) == AINEKIO_BINARY_OK);
        assert(decoded.known_type && decoded.type == AINEKIO_FRAME_CAMERA_CHUNK && decoded.counter == 42);
        const size_t position = (size_t)wire[9] | ((size_t)wire[10] << 8U) | ((size_t)wire[11] << 16U) | ((size_t)wire[12] << 24U);
        assert(position == offset);
        const size_t count = length - 13;
        memcpy(reconstructed + offset, wire + 13, count);
        offset += count;
        ++messages;
    }
    assert(messages == 3 && !memcmp(jpeg, reconstructed, sizeof(jpeg)));
    size_t length;
    assert(ainekio_camera_chunk_encode(42, jpeg, sizeof(jpeg), 0, wire, 13, &length) == AINEKIO_BINARY_CAPACITY);
    assert(ainekio_camera_chunk_encode(42, jpeg, sizeof(jpeg), sizeof(jpeg), wire, sizeof(wire), &length) == AINEKIO_BINARY_FORMAT);
}

static void test_host_walk_wire_and_ack_only_samples(void)
{
    const char *start="{\"t\":\"intent\",\"seq\":1,\"name\":\"walk\",\"dir\":\"fwd\",\"steps\":0,\"speed\":50,\"source\":\"host\",\"geometry\":\"fixture-geometry\",\"reference_cd\":[0,346,-2163,0,346,-2163,0,346,-2163,0,346,-2163],\"twist\":[0.08,0,0.1]}";
    ainekio_control_message_t m;
    assert(ainekio_control_decode_for_body(start,strlen(start),&m)==AINEKIO_DECODE_OK);
    assert(m.command.data.intent.data.walk.host_nominal);
    assert(m.command.data.intent.data.walk.reference_cd[2]==-2163);
    assert(ainekio_command_lifecycle(&m.command)==AINEKIO_LIFECYCLE_ACK_THEN_DONE);
    assert(ainekio_control_decode(start,strlen(start),&m)!=AINEKIO_DECODE_OK);
    const char *sample="{\"t\":\"walk_target\",\"seq\":2,\"walk\":1,\"sample\":4294967295,\"geometry\":\"fixture-geometry\",\"feet_mm\":[1,2,3,4,5,6,7,8,9,10,11,12]}";
    assert(ainekio_control_decode_for_body(sample,strlen(sample),&m)==AINEKIO_DECODE_OK);
    assert(m.command.kind==AINEKIO_COMMAND_WALK_TARGET && m.command.data.walk_target.sample==UINT32_MAX);
    assert(m.command.data.walk_target.walk_sequence==1 && m.command.data.walk_target.feet_mm[3][2]==12);
    assert(ainekio_command_lifecycle(&m.command)==AINEKIO_LIFECYCLE_ACK_ONLY);
    ainekio_core_t core;ainekio_core_init(&core);ainekio_core_begin_session(&core,1);
    const bool attached=core.servos_attached;
    assert(ainekio_core_accept(&core,&m.command).accepted);
    assert(core.stop_latched && core.servos_attached==attached); /* Samples cannot arm/start. */
    assert(ainekio_control_decode(sample,strlen(sample),&m)!=AINEKIO_DECODE_OK);
    const char *bad="{\"t\":\"walk_target\",\"seq\":2,\"walk\":1,\"sample\":1,\"geometry\":\"fixture-geometry\",\"feet_mm\":[1,2,3]}";
    assert(ainekio_control_decode_for_body(bad,strlen(bad),&m)!=AINEKIO_DECODE_OK);
}

static void test_pose_program_decode_and_lifecycle(void)
{
    const char *wire =
        "{\"t\":\"pose_program\",\"seq\":7,\"epoch\":1,\"deadline_ms\":5000,\"segments\":["
        "{\"k\":\"pose\",\"q_cd\":[0,-546,-6208,0,-546,-6208,0,-546,-6208,0,-546,-6208],"
        "\"sup\":15,\"spd\":75,\"dur_ms\":600,\"stand\":true},"
        "{\"k\":\"spline\",\"spd\":80,\"dur_ms\":300,\"settle\":true,"
        "\"t_ms\":[0,300],\"sup\":[15,7],"
        "\"q_cd\":[0,-546,-6208,0,-546,-6208,0,-546,-6208,0,-546,-6208,"
        "0,-546,-6208,0,-546,-6208,0,-546,-6208,1000,3200,-1500],"
        "\"m_dps_x10\":[0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,100,250,-150]},"
        "{\"k\":\"osc\",\"base_cd\":[0,-546,-6208,0,-546,-6208,0,-546,-6208,1000,3200,-1500],"
        "\"end_cd\":[0,-546,-6208,0,-546,-6208,0,-546,-6208,1000,3200,-1500],"
        "\"amp_cd\":[0,0,0,0,0,0,0,0,0,1500,0,0],"
        "\"mask\":512,\"hz_milli\":1800,\"cycles_x100\":200,\"sup\":7,\"spd\":85,\"dur_ms\":1120},"
        "{\"k\":\"hold\",\"dur_ms\":250}"
        "]}";
    ainekio_control_message_t m;
    assert(ainekio_control_decode_for_body(wire, strlen(wire), &m) == AINEKIO_DECODE_OK);
    assert(m.kind == AINEKIO_MESSAGE_POSE_PROGRAM && m.has_command);
    assert(m.command.kind == AINEKIO_COMMAND_POSE_PROGRAM);
    assert(m.command.data.pose_program.segment_count == 4U);
    assert(m.command.data.pose_program.knot_count == 2U);
    assert(m.command.data.pose_program.segments[0].flags == AINEKIO_POSE_FLAG_STAND);
    assert(m.command.data.pose_program.segments[2].osc_mask == 512U);
    assert(ainekio_command_lifecycle(&m.command) == AINEKIO_LIFECYCLE_ACK_THEN_DONE);
    /* V1 non-body decode must reject pose_program. */
    ainekio_control_message_t v1_m;
    assert(ainekio_control_decode(wire, strlen(wire), &v1_m) != AINEKIO_DECODE_OK);

    ainekio_core_t core;
    ainekio_core_init(&core);
    ainekio_core_begin_session(&core, 1);
    ainekio_core_set_boot_ready(&core, true);
    const ainekio_decision_t dec = ainekio_core_accept(&core, &m.command);
    assert(dec.accepted && dec.lifecycle == AINEKIO_LIFECYCLE_ACK_THEN_DONE);
    assert(core.servos_attached && !core.stop_latched && core.state == AINEKIO_STATE_ACTIVE);

    /* Forward-compatible unknown keys are ignored; invalid support mask and mismatched spline duration are rejected. */
    const char *forward_compat =
        "{\"t\":\"pose_program\",\"seq\":8,\"future_hint\":1,\"segments\":[{\"k\":\"hold\",\"dur_ms\":100}]}";
    assert(ainekio_control_decode_for_body(forward_compat, strlen(forward_compat), &m) == AINEKIO_DECODE_OK);
    const char *bad_sup =
        "{\"t\":\"pose_program\",\"seq\":8,\"segments\":[{\"k\":\"pose\",\"q_cd\":[0,0,0,0,0,0,0,0,0,0,0,0],\"sup\":0,\"spd\":50,\"dur_ms\":200}]}";
    assert(ainekio_control_decode_for_body(bad_sup, strlen(bad_sup), &m) != AINEKIO_DECODE_OK);
    const char *bad_spline =
        "{\"t\":\"pose_program\",\"seq\":9,\"segments\":[{\"k\":\"spline\",\"spd\":80,\"dur_ms\":400,"
        "\"t_ms\":[0,300],\"sup\":[15,15],"
        "\"q_cd\":[0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0],"
        "\"m_dps_x10\":[0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0]}]}";
    assert(ainekio_control_decode_for_body(bad_spline, strlen(bad_spline), &m) != AINEKIO_DECODE_OK);
}

int main(void)
{
    {
        ainekio_control_message_t notice;
        const char *start = "{\"t\":\"pong\",\"external_speech\":true,\"external_speech_ms\":1500}";
        assert(ainekio_control_decode_for_body(start, strlen(start), &notice) == AINEKIO_DECODE_OK);
        assert(notice.kind == AINEKIO_MESSAGE_PONG && !notice.has_command && !notice.has_sequence);
        assert(notice.has_external_speech && notice.external_speech && notice.external_speech_ms == 1500);
        const char *end = "{\"t\":\"ping\",\"external_speech\":false}";
        assert(ainekio_control_decode_for_body(end, strlen(end), &notice) == AINEKIO_DECODE_OK);
        assert(notice.has_external_speech && !notice.external_speech && !notice.has_command);
        const char *invalid = "{\"t\":\"pong\",\"external_speech\":1}";
        assert(ainekio_control_decode_for_body(invalid, strlen(invalid), &notice) != AINEKIO_DECODE_OK);
    }
    test_host_walk_wire_and_ack_only_samples();
    test_pose_program_decode_and_lifecycle();
    test_camera_chunk_transfer();
    test_balance_setting_decode();
    test_face_feedback_decode();
    test_audio_adjustment_decode_preserves_optional_settings();
    test_initial_state_is_safe();
    test_stop_holds_neutral_and_explicit_detach_releases_outputs();
    test_session_boundary_preserves_neutral_hold();
    test_failsafe_preserves_current_output_state();
    test_sequence_and_safety_gates();
    test_cutoff_rejects_all_commands_until_recovery();
    test_calibration_gate_and_lifecycle();
    test_sequence_can_be_claimed_without_executing_a_command();
    test_tether_profile_allows_explicit_media_choices();
    test_motion_plan_uses_normal_movement_safety_and_lifecycle();
    puts("ainekio core tests passed");
    return 0;
}
