#include "ainekio/v1_model.h"
#include <assert.h>
#include <math.h>
#include <stdio.h>

static void test_fk_standing_matches_cad(void)
{
    for (unsigned l = 0; l < AINEKIO_V1_LEG_COUNT; ++l) {
        float foot[3] = {0};
        ainekio_v1_leg_fk((ainekio_v1_leg_t)l, 0.0f, 0.0f, foot);
        const ainekio_v1_leg_geom_t *g = &ainekio_v1_legs[l];
        for (int a = 0; a < 3; ++a) {
            const float err = fabsf(foot[a] - g->foot_stand_body_mm[a]);
            assert(err < 0.02f);
        }
    }
    /* Verify +hip swings foot forward (+X) vs -hip, and +knee lifts foot upward (+Z) on ALL 4 legs! */
    for (unsigned l = 0; l < AINEKIO_V1_LEG_COUNT; ++l) {
        float f0[3], fh_fwd[3], fh_back[3], fk[3];
        ainekio_v1_leg_fk((ainekio_v1_leg_t)l, 0.0f, 0.0f, f0);
        ainekio_v1_leg_fk((ainekio_v1_leg_t)l, 15.0f, 0.0f, fh_fwd);
        ainekio_v1_leg_fk((ainekio_v1_leg_t)l, -15.0f, 0.0f, fh_back);
        ainekio_v1_leg_fk((ainekio_v1_leg_t)l, 0.0f, 45.0f, fk);
        assert(fh_fwd[0] > fh_back[0] + 2.0f);
        assert(fk[2] > f0[2] + 10.0f);
    }
}

static void test_ik_roundtrip(void)
{
    const float test_offsets[][3] = {
        { 0.0f, 0.0f, 0.0f },
        { 12.0f, 0.0f, 15.0f },
        { -10.0f, 0.0f, 25.0f },
        { 0.0f, 0.0f, 40.0f },
    };
    for (unsigned l = 0; l < AINEKIO_V1_LEG_COUNT; ++l) {
        for (size_t k = 0; k < sizeof(test_offsets) / sizeof(test_offsets[0]); ++k) {
            float h = 0.0f, kn = 0.0f;
            ainekio_v1_leg_ik_offset((ainekio_v1_leg_t)l, test_offsets[k], &h, &kn);
            float foot[3] = {0};
            ainekio_v1_leg_fk((ainekio_v1_leg_t)l, h, kn, foot);
            const float target_z = ainekio_v1_legs[l].foot_stand_body_mm[2] + test_offsets[k][2];
            assert(fabsf(foot[2] - target_z) < 0.05f);
        }
    }
}

static void test_postures_and_walk(void)
{
    const char *names[] = { "stand", "crouch", "lay_down", "sit", "bow", "stretch", "wave" };
    for (size_t i = 0; i < sizeof(names) / sizeof(names[0]); ++i) {
        float q[AINEKIO_V1_JOINT_COUNT];
        assert(ainekio_v1_posture_angles(names[i], q));
        for (uint8_t j = 0; j < AINEKIO_V1_JOINT_COUNT; ++j) {
            assert(q[j] >= ainekio_v1_joints[j].min_deg && q[j] <= ainekio_v1_joints[j].max_deg);
        }
    }
    for (int step = 0; step < 50; ++step) {
        float q[AINEKIO_V1_JOINT_COUNT];
        ainekio_v1_walk_sample((double)step / 50.0, 1.0f, 0.0f, 0.0f, 1.0f, q);
        for (uint8_t j = 0; j < AINEKIO_V1_JOINT_COUNT; ++j) {
            assert(isfinite(q[j]));
            assert(q[j] >= ainekio_v1_joints[j].min_deg && q[j] <= ainekio_v1_joints[j].max_deg);
        }
    }
}

static void test_microduck_step(void)
{
    assert(ainekio_v1_microduck_model_valid(&ainekio_v1_microduck_default_model));
    assert(ainekio_v1_microduck_default_model.trained);
    assert(fabs(AINEKIO_V1_MICRODUCK_GAIT_HZ - 1.8) < 1e-6);

    /* Zero-twist command must suppress CPG phase oscillator cleanly. */
    float feat_zero[AINEKIO_V1_MICRODUCK_FEATURES] = {0};
    const float zeros8[AINEKIO_V1_JOINT_COUNT] = {0};
    const float quat[4] = { 1.0f, 0.0f, 0.0f, 0.0f };
    const float gyro[3] = { 0.0f, 0.0f, 0.0f };
    const float accel[3] = { 0.0f, 0.0f, 9.81f };
    const float cmd_zero[3] = { 0.0f, 0.0f, 0.0f };
    assert(ainekio_v1_microduck_features(zeros8, zeros8, quat, gyro, accel, cmd_zero, zeros8, 0.37, feat_zero));
    assert(feat_zero[36] == 0.0f && feat_zero[37] == 0.0f);

    /* Unloaded synthetic-IMU rollout at 0.20 m/s must produce real swing lifts & hip sweeps. */
    ainekio_v1_microduck_state_t st;
    ainekio_v1_microduck_reset(&st);
    float pos[AINEKIO_V1_JOINT_COUNT] = {0};
    float vel[AINEKIO_V1_JOINT_COUNT] = {0};
    const float cmd_walk[3] = { 0.20f, 0.0f, 0.0f };
    float targets[AINEKIO_V1_JOINT_COUNT];
    float min_q[AINEKIO_V1_JOINT_COUNT], max_q[AINEKIO_V1_JOINT_COUNT];
    for (uint8_t j = 0; j < AINEKIO_V1_JOINT_COUNT; ++j) {
        min_q[j] = 1e6f;
        max_q[j] = -1e6f;
    }
    const float max_step_deg = AINEKIO_V1_MAX_SPEED_DEG_S * 0.02f; /* 12 deg/tick @ 600 deg/s */
    for (int t = 0; t < 100; ++t) {
        assert(ainekio_v1_microduck_step(&st, &ainekio_v1_microduck_default_model,
                                         0.02 * (double)t, pos, vel, quat, gyro, accel, cmd_walk, targets));
        for (uint8_t j = 0; j < AINEKIO_V1_JOINT_COUNT; ++j) {
            assert(isfinite(targets[j]));
            float delta = targets[j] - pos[j];
            if (delta > max_step_deg) delta = max_step_deg;
            if (delta < -max_step_deg) delta = -max_step_deg;
            vel[j] = delta / 0.02f;
            pos[j] += delta;
            if (t >= 20) {
                if (pos[j] < min_q[j]) min_q[j] = pos[j];
                if (pos[j] > max_q[j]) max_q[j] = pos[j];
            }
        }
    }
    float hip_p2p_sum = 0.0f, knee_p2p_sum = 0.0f;
    for (uint8_t j = 0; j < 4; ++j) hip_p2p_sum += (max_q[j] - min_q[j]);
    for (uint8_t j = 4; j < 8; ++j) {
        knee_p2p_sum += (max_q[j] - min_q[j]);
        assert(max_q[j] >= 35.0f);
    }
    assert((hip_p2p_sum / 4.0f) >= 15.0f);
    assert((knee_p2p_sum / 4.0f) >= 40.0f);
}

int main(void)
{
    test_fk_standing_matches_cad();
    test_ik_roundtrip();
    test_postures_and_walk();
    test_microduck_step();
    printf("v1_model_unit: ALL PASSED\n");
    return 0;
}
