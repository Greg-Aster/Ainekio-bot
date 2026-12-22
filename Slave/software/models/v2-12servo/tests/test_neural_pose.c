#include "ainekio/v2_neural_pose.h"
#include "ainekio/v2_limits.h"
#include "ainekio/v2_walk.h"
#include <assert.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static bool nearf(float a, float b, float tol)
{
    return fabsf(a - b) <= tol;
}

static const ainekio_v2_neural_pose_joint_cal_t default_v2_cal[12] = {
    {.home_cd = 0, .home_us = 1760, .us_per_degree = 11.111110687f, .invert = false, .target_min_us = 500, .target_max_us = 2800},
    {.home_cd = -3087, .home_us = 2750, .us_per_degree = 11.111110687f, .invert = true, .target_min_us = 500, .target_max_us = 2800},
    {.home_cd = -11768, .home_us = 2870, .us_per_degree = 11.111110687f, .invert = true, .target_min_us = 500, .target_max_us = 2800},
    {.home_cd = 0, .home_us = 1650, .us_per_degree = 11.111110687f, .invert = true, .target_min_us = 500, .target_max_us = 2800},
    {.home_cd = -3087, .home_us = 415, .us_per_degree = 11.111110687f, .invert = false, .target_min_us = 500, .target_max_us = 2800},
    {.home_cd = -11768, .home_us = 440, .us_per_degree = 11.111110687f, .invert = false, .target_min_us = 500, .target_max_us = 2800},
    {.home_cd = 0, .home_us = 1650, .us_per_degree = 11.111110687f, .invert = true, .target_min_us = 500, .target_max_us = 2800},
    {.home_cd = -3087, .home_us = 2740, .us_per_degree = 11.111110687f, .invert = true, .target_min_us = 500, .target_max_us = 2800},
    {.home_cd = -11768, .home_us = 2750, .us_per_degree = 11.111110687f, .invert = true, .target_min_us = 500, .target_max_us = 2800},
    {.home_cd = 0, .home_us = 1700, .us_per_degree = 11.111110687f, .invert = false, .target_min_us = 500, .target_max_us = 2800},
    {.home_cd = -3087, .home_us = 560, .us_per_degree = 11.111110687f, .invert = false, .target_min_us = 500, .target_max_us = 2800},
    {.home_cd = -11768, .home_us = 575, .us_per_degree = 11.111110687f, .invert = false, .target_min_us = 500, .target_max_us = 2800},
};

/* Stream closed-loop or sensor-driven trajectory ticks from stdin for exact
 * host C <-> Python QuantSimActor parity verification.
 * Input format:
 *   INIT <12 initial angles deg>
 *   STEP <t_s> <usable_mask> <12 meas_deg> <12 vel_deg_s> <4 quat_wxyz> <3 gyro> <3 accel> <12 goal_deg> <12 goal_foot> <sup_mask> <speed_scale>
 * Output per STEP:
 *   CMD <12 cmd_deg> <12 applied_action> */
static int run_trace_stdin(void)
{
    static ainekio_v2_neural_pose_state_t state;
    ainekio_v2_neural_pose_reset(&state);
    assert(ainekio_v2_neural_pose_manifold_init(&state.manifold, default_v2_cal, 4.88));
    const ainekio_v2_neural_pose_model_t *model = &ainekio_v2_neural_pose_default_model;
    assert(ainekio_v2_neural_pose_model_valid(model));

    char tag[32];
    while (scanf("%31s", tag) == 1) {
        if (strcmp(tag, "INIT") == 0) {
            ainekio_v2_neural_pose_reset(&state);
            float init_raw[12], init_proj[12];
            for (unsigned j = 0; j < 12U; ++j) {
                if (scanf("%f", &init_raw[j]) != 1) return 2;
            }
            assert(ainekio_v2_neural_pose_project_deg(&state.manifold, init_raw,
                init_proj, state.previous_action));
            for (unsigned j = 0; j < 12U; ++j) {
                state.cmd_q_rad[j] = (double)init_proj[j] * (3.14159265358979323846 / 180.0);
            }
            printf("INIT_OK");
            for (unsigned j = 0; j < 12U; ++j) printf(" %.7f", init_proj[j]);
            for (unsigned j = 0; j < 12U; ++j) printf(" %.7f", state.previous_action[j]);
            printf("\n");
            fflush(stdout);
        } else if (strcmp(tag, "STEP") == 0) {
            double t_s = 0.0;
            unsigned usable_u = 0U, sup_u = 0U;
            ainekio_v2_frame_t meas = {0};
            float quat[4], gyro[3], accel[3], goal_deg[12], goal_foot[12], spd = 1.0f;
            if (scanf("%lf %u", &t_s, &usable_u) != 2) return 2;
            for (unsigned j = 0; j < 12U; ++j) {
                float md = 0.f;
                if (scanf("%f", &md) != 1) return 2;
                meas.position[j] = md * 100.0f;
            }
            for (unsigned j = 0; j < 12U; ++j) {
                float vd = 0.f;
                if (scanf("%f", &vd) != 1) return 2;
                meas.velocity[j] = vd * 100.0f;
            }
            for (unsigned i = 0; i < 4U; ++i) if (scanf("%f", &quat[i]) != 1) return 2;
            for (unsigned i = 0; i < 3U; ++i) if (scanf("%f", &gyro[i]) != 1) return 2;
            for (unsigned i = 0; i < 3U; ++i) if (scanf("%f", &accel[i]) != 1) return 2;
            for (unsigned j = 0; j < 12U; ++j) if (scanf("%f", &goal_deg[j]) != 1) return 2;
            for (unsigned j = 0; j < 12U; ++j) if (scanf("%f", &goal_foot[j]) != 1) return 2;
            if (scanf("%u %f", &sup_u, &spd) != 2) return 2;

            ainekio_v2_frame_t cmd_frame = {0};
            float feet_mm[4][3] = {{0}};
            assert(ainekio_v2_neural_pose_step(&state, model, t_s, &meas,
                (uint16_t)usable_u, true, quat, gyro, accel,
                goal_deg, goal_foot, (uint8_t)sup_u, spd, &cmd_frame, feet_mm));
            printf("CMD");
            for (unsigned j = 0; j < 12U; ++j) {
                printf(" %.7f", state.cmd_q_rad[j] * (180.0 / 3.14159265358979323846));
            }
            for (unsigned j = 0; j < 12U; ++j) {
                printf(" %.7f", state.previous_action[j]);
            }
            printf("\n");
            fflush(stdout);
        } else {
            return 2;
        }
    }
    return 0;
}

int main(int argc, char **argv)
{
    if (argc == 2 && strcmp(argv[1], "--trace-stdin") == 0) {
        return run_trace_stdin();
    }

    const ainekio_v2_neural_pose_model_t *model = &ainekio_v2_neural_pose_default_model;
    assert(ainekio_v2_neural_pose_model_valid(model));
    assert(nearf(model->residual_scale, 0.43f, 1e-6f));
    assert(nearf(model->action_scale_mm[0], 95.0f, 1e-5f));
    assert(nearf(model->action_scale_mm[1], 155.0f, 1e-5f));
    assert(nearf(model->action_scale_mm[2], 180.0f, 1e-5f));

    static ainekio_v2_neural_pose_state_t state;
    memset(&state, 0, sizeof(state));
    assert(ainekio_v2_neural_pose_manifold_init(&state.manifold, default_v2_cal, 4.88));

    /* 1. Verify usable_mask gating & IMU fallback in 86-float feature assembly. */
    ainekio_v2_frame_t meas = {0};
    float cmd_deg[12], goal_deg[12], goal_foot[12], prev_act[12] = {0};
    for (unsigned j = 0; j < 12U; ++j) {
        meas.position[j] = 1000.0f * (float)(j + 1U);  /* 10*(j+1) deg */
        meas.velocity[j] = -500.0f * (float)(j + 1U);  /* -5*(j+1) deg/s */
        cmd_deg[j] = -3.0f * (float)(j + 1U);
        goal_deg[j] = (j % 3U == 1U) ? -5.46f : ((j % 3U == 2U) ? -62.08f : 0.0f);
        goal_foot[j] = 0.0f;
    }
    const uint16_t even_usable = 0x0555U; /* joints 0, 2, 4, 6, 8, 10 usable */
    float feat[AINEKIO_V2_NEURAL_POSE_FEATURES];
    assert(ainekio_v2_neural_pose_features(&meas, even_usable, cmd_deg,
        false, NULL, NULL, NULL, goal_deg, goal_foot, 0xBU /* RL,RR,FR */, 0.75f, prev_act, feat));
    const float deg2rad = 3.14159265358979323846f / 180.0f;
    for (unsigned j = 0; j < 12U; ++j) {
        if ((j % 2U) == 0U) {
            assert(nearf(feat[j], 10.0f * (float)(j + 1U) * deg2rad, 1e-5f));
            assert(nearf(feat[12U + j], -5.0f * (float)(j + 1U) * deg2rad, 1e-5f));
            assert(nearf(feat[24U + j], 1.0f, 1e-6f));
        } else {
            /* Unusable channel MUST fall back to cmd_deg and 0.0 velocity! */
            assert(nearf(feat[j], cmd_deg[j] * deg2rad, 1e-5f));
            assert(nearf(feat[12U + j], 0.0f, 1e-6f));
            assert(nearf(feat[24U + j], 0.0f, 1e-6f));
        }
    }
    /* IMU offline fallback: gyro=[0,0,0], accel_g=[0,0,1], proj_grav=[0,0,-1]. */
    assert(nearf(feat[36], 0.f, 1e-6f) && nearf(feat[37], 0.f, 1e-6f) && nearf(feat[38], 0.f, 1e-6f));
    assert(nearf(feat[39], 0.f, 1e-6f) && nearf(feat[40], 0.f, 1e-6f) && nearf(feat[41], 1.f, 1e-6f));
    assert(nearf(feat[42], 0.f, 1e-6f) && nearf(feat[43], 0.f, 1e-6f) && nearf(feat[44], -1.f, 1e-6f));
    assert(nearf(feat[69], 1.f, 1e-6f) && nearf(feat[70], 1.f, 1e-6f) &&
           nearf(feat[71], 0.f, 1e-6f) && nearf(feat[72], 1.f, 1e-6f));
    assert(nearf(feat[73], 0.75f, 1e-6f));

    /* 2. Verify Step-0 causal ring buffer priming (replicates samples[0], never zeros). */
    ainekio_v2_neural_pose_reset(&state);
    static float obs_a[AINEKIO_V2_NEURAL_POSE_OBS_SIZE];
    static float obs_b[AINEKIO_V2_NEURAL_POSE_OBS_SIZE];
    for (unsigned step = 0; step < 6U; ++step) {
        for (unsigned i = 0; i < AINEKIO_V2_NEURAL_POSE_FEATURES; ++i)
            feat[i] = (float)(step + 1U) * 10.0f + (float)i * 0.01f;
        assert(ainekio_v2_neural_pose_observe(&state, (double)step * 0.02, feat, obs_a));
        for (unsigned k = 0; k < AINEKIO_V2_NEURAL_POSE_SAMPLES; ++k) {
            const float *row = &obs_a[k * AINEKIO_V2_NEURAL_POSE_FEATURES];
            const unsigned expected_step = (k <= step) ? (step - k) : 0U;
            const float expected0 = (float)(expected_step + 1U) * 10.0f;
            assert(nearf(row[0], expected0, 1e-4f));
            assert(nearf(row[85], expected0 + 0.85f, 1e-4f));
        }
    }

    /* 3. Verify exact sagittal-mirror equivariance of batch=2 int8 MLP inference. */
    for (unsigned i = 0; i < AINEKIO_V2_NEURAL_POSE_OBS_SIZE; ++i) {
        obs_a[i] = 0.15f * sinf((float)i * 0.17f);
    }
    /* Ensure goal_foot_t0 in obs_a / obs_b are bounded in [-0.5, 0.5] and consistent. */
    for (unsigned i = 0; i < AINEKIO_V2_NEURAL_POSE_OBS_SIZE; ++i) {
        obs_b[i] = obs_a[model->obs_mirror_perm[i]] * (float)model->obs_mirror_sign[i];
    }
    float act_a[12], act_b[12];
    assert(ainekio_v2_neural_pose_predict(model, obs_a,
        state.scratch_q0, state.scratch_q1,
        state.scratch.mlp.h_a0, state.scratch.mlp.h_a1,
        state.scratch.mlp.h_b0, state.scratch.mlp.h_b1, act_a));
    assert(ainekio_v2_neural_pose_predict(model, obs_b,
        state.scratch_q0, state.scratch_q1,
        state.scratch.mlp.h_a0, state.scratch.mlp.h_a1,
        state.scratch.mlp.h_b0, state.scratch.mlp.h_b1, act_b));
    for (unsigned j = 0; j < 12U; ++j) {
        const float expected_b = act_a[model->act_mirror_perm[j]] * (float)model->act_mirror_sign[j];
        assert(nearf(act_b[j], expected_b, 1e-6f));
    }

    /* 4. Verify concave 4-bar toggle-boundary step_command recovery (overhead stretch
     * [0, 118, 55] deg -> STAND [0, -5.46, -62.08] deg) stays 100% four-bar closed. */
    const float stretch_in[12] = {
        0.f, 118.f, 55.f,
        0.f, 118.f, 55.f,
        0.f, 118.f, 55.f,
        0.f, 118.f, 55.f,
    };
    float stretch_deg[12], stretch_foot[12];
    assert(ainekio_v2_neural_pose_project_deg(&state.manifold, stretch_in, stretch_deg, stretch_foot));
    double q_cur[12];
    for (unsigned j = 0; j < 12U; ++j) {
        q_cur[j] = (double)stretch_deg[j] * (3.14159265358979323846 / 180.0);
    }
    const float zero_action[12] = {0};
    ainekio_v2_frame_t cmd_frame = {0};
    float applied_act[12], feet_mm[4][3];
    for (unsigned tick = 0; tick < 80U; ++tick) {
        assert(ainekio_v2_neural_pose_step_command(&state.manifold, zero_action,
            q_cur, 1.0f, q_cur, applied_act, feet_mm, &cmd_frame));
        assert(ainekio_v2_limits_frame(&cmd_frame));
    }
    for (unsigned leg = 0; leg < 4U; ++leg) {
        assert(nearf(cmd_frame.position[3U * leg + 0U] * 0.01f, 0.0f, 0.5f));
        assert(nearf(cmd_frame.position[3U * leg + 1U] * 0.01f, -5.46f, 0.5f));
        assert(nearf(cmd_frame.position[3U * leg + 2U] * 0.01f, -62.08f, 0.5f));
    }

    /* 5. Verify local pose_program playback (3-leg wave -> link-loss 0.4 s 4-leg plant). */
    ainekio_pose_program_t prog = {0};
    prog.segment_count = 2U;
    prog.knot_count = 2U;
    /* Segment 0: 2-knot C1 spline lifting FR paw (sup = 0x7) */
    prog.segments[0].kind = AINEKIO_POSE_SEGMENT_SPLINE;
    prog.segments[0].speed_pct = 80U;
    prog.segments[0].flags = 0U;
    prog.segments[0].knot_offset = 0U;
    prog.segments[0].knot_count = 2U;
    prog.segments[0].duration_ms = 200U;
    const int16_t stand_cd[12] = {0, -546, -6208, 0, -546, -6208, 0, -546, -6208, 0, -546, -6208};
    const int16_t wave_cd[12] = {0, -546, -6208, 0, -546, -6208, 0, -546, -6208, 0, 3500, -1500};
    prog.knots[0].t_ms = 0U;
    prog.knots[0].support_mask = 0xFU;
    memcpy(prog.knots[0].q_cd, stand_cd, sizeof(stand_cd));
    prog.knots[1].t_ms = 200U;
    prog.knots[1].support_mask = 0x7U; /* FR lifted */
    memcpy(prog.knots[1].q_cd, wave_cd, sizeof(wave_cd));

    /* Segment 1: OSC wave on FR shoulder (joint 9) with sup = 0x7 */
    prog.segments[1].kind = AINEKIO_POSE_SEGMENT_OSC;
    prog.segments[1].support_mask = 0x7U;
    prog.segments[1].speed_pct = 80U;
    prog.segments[1].osc_mask = (uint16_t)(1U << 9U);
    prog.segments[1].hz_milli = 2000U;
    prog.segments[1].cycles_x100 = 200U;
    prog.segments[1].duration_ms = 1000U;
    memcpy(prog.segments[1].base_cd, wave_cd, sizeof(wave_cd));
    memcpy(prog.segments[1].target_cd, wave_cd, sizeof(wave_cd));
    prog.segments[1].amp_cd[9] = 1500;

    ainekio_v2_frame_t plant_frame = {0};
    for (unsigned j = 0; j < 12U; ++j) plant_frame.position[j] = (float)stand_cd[j];
    const float q_up[4] = {1.f, 0.f, 0.f, 0.f};
    const float z3[3] = {0.f, 0.f, 0.f};
    const float g3[3] = {0.f, 0.f, 9.81f};

    assert(ainekio_v2_neural_pose_program_start(&state, &prog, &plant_frame,
        0xFFFU, &plant_frame, 0.0, false));
    bool done = false;
    double now_s = 0.0;
    for (unsigned tick = 0; tick < 15U; ++tick) {
        now_s = (double)tick * 0.02;
        assert(ainekio_v2_neural_pose_program_tick(&state, model, now_s,
            &plant_frame, 0xFFFU, true, q_up, z3, g3, &plant_frame, &done));
        assert(ainekio_v2_limits_frame(&plant_frame));
    }
    assert(!done && state.seg_index == 1U && state.active_support_mask == 0x7U);

    /* Simulate link loss mid-wave (sup == 0x7 != 0xF): must transition to 0.4 s 4-leg plant! */
    assert(ainekio_v2_neural_pose_program_link_loss(&state, now_s));
    assert(state.link_loss_settling);
    for (unsigned tick = 1U; tick <= 22U && !done; ++tick) {
        now_s += 0.02;
        assert(ainekio_v2_neural_pose_program_tick(&state, model, now_s,
            &plant_frame, 0xFFFU, true, q_up, z3, g3, &plant_frame, &done));
        assert(ainekio_v2_limits_frame(&plant_frame));
    }
    assert(done && state.active_support_mask == 0xFU);

    puts("NeuralPose v10 feature assembly, Step-0 ring priming, equivariant int8 MLP, 4-bar manifold, and pose_program player passed.");
    return 0;
}
