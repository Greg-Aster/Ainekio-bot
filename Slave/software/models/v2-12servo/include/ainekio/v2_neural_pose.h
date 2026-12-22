#ifndef AINEKIO_V2_NEURAL_POSE_H
#define AINEKIO_V2_NEURAL_POSE_H

#include "ainekio/protocol.h"
#include "ainekio/v2_motion.h"
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
#define AINEKIO_NP_ALIGN16 alignas(16)
extern "C" {
#else
#define AINEKIO_NP_ALIGN16 _Alignas(16)
#endif

#define AINEKIO_V2_NEURAL_POSE_SCHEMA "ainekio-neural-pose-v1"
#define AINEKIO_V2_NEURAL_POSE_FEATURES 86U
#define AINEKIO_V2_NEURAL_POSE_SAMPLES 15U
#define AINEKIO_V2_NEURAL_POSE_OBS_SIZE (AINEKIO_V2_NEURAL_POSE_FEATURES * AINEKIO_V2_NEURAL_POSE_SAMPLES)
#define AINEKIO_V2_NEURAL_POSE_OBS_STRIDE 1312U /* 41 * 32-byte PIE SIMD blocks */
#define AINEKIO_V2_NEURAL_POSE_H0 512U
#define AINEKIO_V2_NEURAL_POSE_H1 256U
#define AINEKIO_V2_NEURAL_POSE_H2 128U
#define AINEKIO_V2_NEURAL_POSE_ACTIONS 12U
#define AINEKIO_V2_NEURAL_POSE_RING_CAPACITY 16U

/* Quantized NeuralPose v10 ONNX policy weights (1290 -> 512 -> 256 -> 128 -> 12,
 * sagittal-mirror equivariant 2-pass ELU/Tanh residual actor, ~838.5 KiB).
 * Weight matrices are 16-byte aligned and padded to 32-byte row strides for
 * zero-remainder ESP32-P4 RISC-V PIE s8x8 SIMD execution from Octal PSRAM. */
typedef struct {
    AINEKIO_NP_ALIGN16 int8_t weight0_q[AINEKIO_V2_NEURAL_POSE_H0][AINEKIO_V2_NEURAL_POSE_OBS_STRIDE];
    AINEKIO_NP_ALIGN16 int8_t weight1_q[AINEKIO_V2_NEURAL_POSE_H1][AINEKIO_V2_NEURAL_POSE_H0];
    AINEKIO_NP_ALIGN16 int8_t weight2_q[AINEKIO_V2_NEURAL_POSE_H2][AINEKIO_V2_NEURAL_POSE_H1];
    AINEKIO_NP_ALIGN16 int8_t weight3_q[AINEKIO_V2_NEURAL_POSE_ACTIONS][AINEKIO_V2_NEURAL_POSE_H2];
    float obs_mean[AINEKIO_V2_NEURAL_POSE_OBS_SIZE];
    float obs_std[AINEKIO_V2_NEURAL_POSE_OBS_SIZE];
    float scale0[AINEKIO_V2_NEURAL_POSE_H0];
    float bias0[AINEKIO_V2_NEURAL_POSE_H0];
    float scale1[AINEKIO_V2_NEURAL_POSE_H1];
    float bias1[AINEKIO_V2_NEURAL_POSE_H1];
    float scale2[AINEKIO_V2_NEURAL_POSE_H2];
    float bias2[AINEKIO_V2_NEURAL_POSE_H2];
    float scale3[AINEKIO_V2_NEURAL_POSE_ACTIONS];
    float bias3[AINEKIO_V2_NEURAL_POSE_ACTIONS];
    uint16_t obs_mirror_perm[AINEKIO_V2_NEURAL_POSE_OBS_SIZE];
    int8_t obs_mirror_sign[AINEKIO_V2_NEURAL_POSE_OBS_SIZE];
    uint8_t act_mirror_perm[AINEKIO_V2_NEURAL_POSE_ACTIONS];
    int8_t act_mirror_sign[AINEKIO_V2_NEURAL_POSE_ACTIONS];
    float action_scale_mm[3];
    float residual_scale;
    uint16_t h0, h1, h2;
} ainekio_v2_neural_pose_model_t;

extern const ainekio_v2_neural_pose_model_t ainekio_v2_neural_pose_default_model;

/* Per-joint electrical calibration descriptor for PoseManifold initialization. */
typedef struct {
    int32_t home_cd;
    uint16_t home_us;
    float us_per_degree;
    bool invert;
    /* Optional 4th-wire target travel pulse bounds (0 = use [300, 2950] us). */
    uint16_t target_min_us;
    uint16_t target_max_us;
} ainekio_v2_neural_pose_joint_cal_t;

/* Exact C port of PoseManifold / _FastNumPyBody closed 4-bar kinematics. */
typedef struct {
    double home_deg[4][3];
    double pulse_home[4][3];
    double pulse_scale[4][3];
    double low_rad[4][3];
    double high_rad[4][3];
    double target_low_rad[4][3];
    double target_high_rad[4][3];
    double q0_rad[4][3];
    double origin_mm[4][3];
    double dx0[4];
    double dz0[4];
    double crank_branch[4];
    double leg_len[4];
    double inv_leg_len2[4];
    double scale_mm[3];
    double cb0;
    double sb0;
    double tick_us;
    float stand_ref_deg[AINEKIO_V2_NEURAL_POSE_ACTIONS];
    bool valid;
} ainekio_v2_neural_pose_manifold_t;

typedef enum {
    AINEKIO_V2_POSTURE_STAND = 0,
    AINEKIO_V2_POSTURE_SIT = 1,
    AINEKIO_V2_POSTURE_CROUCH = 2,
    AINEKIO_V2_POSTURE_PRONE = 3,
} ainekio_v2_posture_class_t;

/* Working state for 50 Hz NeuralPose execution + local pose_program playback.
 * Designed to share an internal-SRAM union with ainekio_v2_microduck_state_t
 * in output_task so stack usage stays < 300 B with zero heap allocations. */
typedef struct {
    AINEKIO_NP_ALIGN16 int8_t scratch_q0[AINEKIO_V2_NEURAL_POSE_OBS_STRIDE];
    AINEKIO_NP_ALIGN16 int8_t scratch_q1[AINEKIO_V2_NEURAL_POSE_OBS_STRIDE];
    union {
        float obs[AINEKIO_V2_NEURAL_POSE_OBS_SIZE];
        struct {
            float h_a0[AINEKIO_V2_NEURAL_POSE_H0];
            float h_a1[AINEKIO_V2_NEURAL_POSE_H0];
            float h_b0[AINEKIO_V2_NEURAL_POSE_H1];
            float h_b1[AINEKIO_V2_NEURAL_POSE_H1];
        } mlp;
    } scratch;
    double sample_time_s[AINEKIO_V2_NEURAL_POSE_RING_CAPACITY];
    float samples[AINEKIO_V2_NEURAL_POSE_RING_CAPACITY][AINEKIO_V2_NEURAL_POSE_FEATURES];
    unsigned count;
    double last_time_s;
    bool history_initialized;

    ainekio_v2_neural_pose_manifold_t manifold;
    double cmd_q_rad[AINEKIO_V2_NEURAL_POSE_ACTIONS];
    float previous_action[AINEKIO_V2_NEURAL_POSE_ACTIONS];
    float scratch_features[AINEKIO_V2_NEURAL_POSE_FEATURES];
    float scratch_raw_action[AINEKIO_V2_NEURAL_POSE_ACTIONS];

    /* Active pose_program player state */
    ainekio_pose_program_t program;
    uint8_t seg_index;
    uint8_t active_support_mask;
    uint8_t hold_support_mask;
    uint8_t settled_frames;
    uint16_t prev_usable_mask;
    bool has_prev_cmd;
    bool link_loss_settling;
    bool program_active;
    double seg_started_s;
    float hold_goal_deg[AINEKIO_V2_NEURAL_POSE_ACTIONS];
    float hold_goal_foot[AINEKIO_V2_NEURAL_POSE_ACTIONS];
    float live_start_deg[AINEKIO_V2_NEURAL_POSE_ACTIONS];
    float prev_cmd_deg[AINEKIO_V2_NEURAL_POSE_ACTIONS];
    float prev_usable_deg[AINEKIO_V2_NEURAL_POSE_ACTIONS];
    float seg_end_deg[AINEKIO_V2_NEURAL_POSE_ACTIONS];
    float seg_end_foot[AINEKIO_V2_NEURAL_POSE_ACTIONS];
} ainekio_v2_neural_pose_state_t;

void ainekio_v2_neural_pose_reset(ainekio_v2_neural_pose_state_t *state);

bool ainekio_v2_neural_pose_model_valid(const ainekio_v2_neural_pose_model_t *model);

/* Initialize 4-bar PoseManifold from 12-joint electrical calibration.
 * tick_us <= 0 defaults to 4.88 us (25 MHz PCA9685 at 50 Hz, prescale 121). */
bool ainekio_v2_neural_pose_manifold_init(
    ainekio_v2_neural_pose_manifold_t *manifold,
    const ainekio_v2_neural_pose_joint_cal_t joints[AINEKIO_V2_NEURAL_POSE_ACTIONS],
    double tick_us);

/* Forward kinematics in degrees -> body-frame foot coordinates (mm) in physical
 * model leg order [RL, RR, FL, FR]. Returns false if any 4-bar fails closure. */
bool ainekio_v2_neural_pose_forward_deg(
    const ainekio_v2_neural_pose_manifold_t *manifold,
    const float angles_deg[AINEKIO_V2_NEURAL_POSE_ACTIONS],
    float feet_mm_out[4][3]);

/* Project arbitrary 12-joint target angles (deg) onto the closed, calibrated
 * 4-bar manifold and normalized [-1, 1] foot offsets from STAND. */
bool ainekio_v2_neural_pose_project_deg(
    const ainekio_v2_neural_pose_manifold_t *manifold,
    const float angles_deg_in[AINEKIO_V2_NEURAL_POSE_ACTIONS],
    float angles_deg_out[AINEKIO_V2_NEURAL_POSE_ACTIONS],
    float foot_norm_out[AINEKIO_V2_NEURAL_POSE_ACTIONS]);

/* Continuously project normalized foot action [-1, 1]^12 along a 49-step ray
 * from STAND origin onto the connected feasible 4-bar manifold (radians). */
bool ainekio_v2_neural_pose_continuous_decode(
    const ainekio_v2_neural_pose_manifold_t *manifold,
    const float action_norm[AINEKIO_V2_NEURAL_POSE_ACTIONS],
    double q_rad_out[AINEKIO_V2_NEURAL_POSE_ACTIONS]);

/* Step commanded joint state (radians) toward policy action at physical motor
 * speed (545.45 deg/s * clamp(speed_scale, 0.25, 1.0)), handling concave 4-bar
 * toggle boundaries and PCA9685 PWM tick quantization. Outputs both the updated
 * joint frame (centidegrees) and stand-relative feet_mm[4][3]. */
bool ainekio_v2_neural_pose_step_command(
    const ainekio_v2_neural_pose_manifold_t *manifold,
    const float raw_action[AINEKIO_V2_NEURAL_POSE_ACTIONS],
    const double prev_q_rad[AINEKIO_V2_NEURAL_POSE_ACTIONS],
    float speed_scale,
    double next_q_rad_out[AINEKIO_V2_NEURAL_POSE_ACTIONS],
    float applied_action_out[AINEKIO_V2_NEURAL_POSE_ACTIONS],
    float feet_mm_out[4][3],
    ainekio_v2_frame_t *cmd_frame_out);

/* Assemble one 86-float observation frame matching ainekio-neural-pose-v1.
 * Channels absent from usable_mask fall back to cmd_deg and 0.0 velocity. */
bool ainekio_v2_neural_pose_features(
    const ainekio_v2_frame_t *measured,
    uint16_t usable_mask,
    const float cmd_deg[AINEKIO_V2_NEURAL_POSE_ACTIONS],
    bool imu_ok,
    const float orientation_wxyz[4],
    const float gyro_rad_s[3],
    const float accel_m_s2[3],
    const float goal_deg[AINEKIO_V2_NEURAL_POSE_ACTIONS],
    const float goal_foot_norm[AINEKIO_V2_NEURAL_POSE_ACTIONS],
    uint8_t support_mask,
    float speed_scale,
    const float previous_action[AINEKIO_V2_NEURAL_POSE_ACTIONS],
    float features_out[AINEKIO_V2_NEURAL_POSE_FEATURES]);

/* Push timestamped 86-float snapshot and project 15-frame (1,290-float) causal
 * history at 20 ms intervals, replicating samples[0] for slots prior to t_0. */
bool ainekio_v2_neural_pose_observe(
    ainekio_v2_neural_pose_state_t *state,
    double timestamp_s,
    const float features[AINEKIO_V2_NEURAL_POSE_FEATURES],
    float observation_out[AINEKIO_V2_NEURAL_POSE_OBS_SIZE]);

/* Run batch=2 sagittal-mirror equivariant int8 MLP (PIE s8x8 SIMD on ESP32-P4,
 * bit-identical ANSI C on host) and return residual-summed action in [-1, 1]. */
bool ainekio_v2_neural_pose_predict(
    const ainekio_v2_neural_pose_model_t *model,
    const float observation[AINEKIO_V2_NEURAL_POSE_OBS_SIZE],
    int8_t scratch_q0[AINEKIO_V2_NEURAL_POSE_OBS_STRIDE],
    int8_t scratch_q1[AINEKIO_V2_NEURAL_POSE_OBS_STRIDE],
    float scratch_h_a0[AINEKIO_V2_NEURAL_POSE_H0],
    float scratch_h_a1[AINEKIO_V2_NEURAL_POSE_H0],
    float scratch_h_b0[AINEKIO_V2_NEURAL_POSE_H1],
    float scratch_h_b1[AINEKIO_V2_NEURAL_POSE_H1],
    float action_out[AINEKIO_V2_NEURAL_POSE_ACTIONS]);

/* Execute one closed-loop 50 Hz NeuralPose tick for an explicit goal target. */
bool ainekio_v2_neural_pose_step(
    ainekio_v2_neural_pose_state_t *state,
    const ainekio_v2_neural_pose_model_t *model,
    double timestamp_s,
    const ainekio_v2_frame_t *measured,
    uint16_t usable_mask,
    bool imu_ok,
    const float orientation_wxyz[4],
    const float gyro_rad_s[3],
    const float accel_m_s2[3],
    const float goal_deg[AINEKIO_V2_NEURAL_POSE_ACTIONS],
    const float goal_foot_norm[AINEKIO_V2_NEURAL_POSE_ACTIONS],
    uint8_t support_mask,
    float speed_scale,
    ainekio_v2_frame_t *cmd_frame_out,
    float feet_mm_out[4][3]);

ainekio_v2_posture_class_t ainekio_v2_neural_pose_classify_stance(
    const float angles_deg[AINEKIO_V2_NEURAL_POSE_ACTIONS]);

bool ainekio_v2_neural_pose_program_valid(const ainekio_pose_program_t *program);

/* Start or live-supersede a multi-segment pose_program.
 * When preserve_stream is true (C1 live supersession), the existing 15-frame
 * causal observation ring, cmd_q_rad, and previous_action are preserved. */
bool ainekio_v2_neural_pose_program_start(
    ainekio_v2_neural_pose_state_t *state,
    const ainekio_pose_program_t *program,
    const ainekio_v2_frame_t *initial_frame,
    uint16_t usable_mask,
    const ainekio_v2_frame_t *measured,
    double now_s,
    bool preserve_stream);

/* Trigger a smooth 0.4 s grounded 4-leg plant (preserving stand/sit/crouch/prone
 * posture class) if link loss occurs while any paw is lifted (sup != 0xF).
 * Returns true if a 0.4 s settle remains active, or false if already grounded. */
bool ainekio_v2_neural_pose_program_link_loss(
    ainekio_v2_neural_pose_state_t *state,
    double now_s);

/* Advance the active pose_program by one 50 Hz tick. Sets *program_done_out = true
 * once the final segment settles/completes so the caller can hold the final pose. */
bool ainekio_v2_neural_pose_program_tick(
    ainekio_v2_neural_pose_state_t *state,
    const ainekio_v2_neural_pose_model_t *model,
    double now_s,
    const ainekio_v2_frame_t *measured,
    uint16_t usable_mask,
    bool imu_ok,
    const float orientation_wxyz[4],
    const float gyro_rad_s[3],
    const float accel_m_s2[3],
    ainekio_v2_frame_t *cmd_frame_out,
    bool *program_done_out);

#ifdef __cplusplus
}
#endif

#endif
