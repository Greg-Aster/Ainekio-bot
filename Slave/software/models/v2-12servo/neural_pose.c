#ifdef ESP_PLATFORM
#include "sdkconfig.h"
#endif
#include "ainekio/v2_neural_pose.h"
#include "ainekio/v2_walk.h"
#include "walk_data.h"
#include <float.h>
#include <math.h>
#include <string.h>

#define NP_PI 3.14159265358979323846
#define NP_TWO_PI 6.28318530717958647692
#define NP_DEG2RAD (NP_PI / 180.0)
#define NP_RAD2DEG (180.0 / NP_PI)
#define NP_PI_F 3.14159265358979323846f
#define NP_TWO_PI_F 6.28318530717958647692f
#define NP_DEG2RAD_F (NP_PI_F / 180.0f)
#define NP_RAD2DEG_F (180.0f / NP_PI_F)
#define NP_CARRIER_HOME_MARGIN_DEG 3.0
#define NP_MOTOR_NO_LOAD_DEG_S 545.4545454545455
#define NP_MOTOR_NO_LOAD_DEG_S_F 545.45454545f

static const float np_stand_deg[12] = {
    0.0f, -5.46f, -62.08f,
    0.0f, -5.46f, -62.08f,
    0.0f, -5.46f, -62.08f,
    0.0f, -5.46f, -62.08f,
};
static const float np_sit_deg[12] = {
    0.0f, -21.8f, -10.64f,
    0.0f, -21.8f, -10.64f,
    0.0f, 13.74f, -65.79f,
    0.0f, 13.74f, -65.79f,
};
static const float np_crouch_deg[12] = {
    0.0f, -21.5f, -36.0f,
    0.0f, -21.5f, -36.0f,
    0.0f, -21.5f, -36.0f,
    0.0f, -21.5f, -36.0f,
};
static const float np_rest_deg[12] = {
    0.0f, -21.8f, 19.98f,
    0.0f, -21.8f, 19.98f,
    0.0f, -21.8f, 19.98f,
    0.0f, -21.8f, 19.98f,
};
static const double np_shoulder_limits_deg[4][2] = {
    {-28.0, 10.0}, /* rear_left */
    {-28.0, 10.0}, /* rear_right */
    {-30.0, 20.0}, /* front_left */
    {-30.0, 20.0}, /* front_right */
};

static inline float clampf(float v, float lo, float hi)
{
    return v < lo ? lo : (v > hi ? hi : v);
}

static inline double clampd(double v, double lo, double hi)
{
    return v < lo ? lo : (v > hi ? hi : v);
}

static inline double wrap_rad(double x)
{
    while (x > NP_PI) x -= NP_TWO_PI;
    while (x < -NP_PI) x += NP_TWO_PI;
    return x;
}

static inline float eluf(float x)
{
    return x >= 0.f ? x : expm1f(x);
}

void ainekio_v2_neural_pose_reset(ainekio_v2_neural_pose_state_t *state)
{
    (void)v2_walk_key_phases;
    (void)v2_walk_back_key_phases;
    if (!state) return;
    const ainekio_v2_neural_pose_manifold_t saved_manifold = state->manifold;
    memset(state, 0, sizeof(*state));
    state->manifold = saved_manifold;
}

bool ainekio_v2_neural_pose_model_valid(const ainekio_v2_neural_pose_model_t *model)
{
    if (!model) return false;
    if (model->h0 != AINEKIO_V2_NEURAL_POSE_H0 ||
        model->h1 != AINEKIO_V2_NEURAL_POSE_H1 ||
        model->h2 != AINEKIO_V2_NEURAL_POSE_H2) return false;
    if (!isfinite(model->residual_scale) || model->residual_scale <= 0.f || model->residual_scale > 2.f)
        return false;
    for (unsigned a = 0; a < 3U; ++a)
        if (!isfinite(model->action_scale_mm[a]) || model->action_scale_mm[a] <= 0.f) return false;
    for (unsigned i = 0; i < AINEKIO_V2_NEURAL_POSE_OBS_SIZE; ++i) {
        if (!isfinite(model->obs_mean[i]) || !isfinite(model->obs_std[i]) || model->obs_std[i] <= 0.f)
            return false;
        if (model->obs_mirror_perm[i] >= AINEKIO_V2_NEURAL_POSE_OBS_SIZE) return false;
        if (model->obs_mirror_sign[i] != -1 && model->obs_mirror_sign[i] != 1) return false;
    }
    for (unsigned j = 0; j < AINEKIO_V2_NEURAL_POSE_ACTIONS; ++j) {
        if (model->act_mirror_perm[j] >= AINEKIO_V2_NEURAL_POSE_ACTIONS) return false;
        if (model->act_mirror_sign[j] != -1 && model->act_mirror_sign[j] != 1) return false;
        if (!isfinite(model->bias3[j]) || !isfinite(model->scale3[j]) || model->scale3[j] < 0.f) return false;
    }
    for (unsigned j = 0; j < AINEKIO_V2_NEURAL_POSE_H0; ++j)
        if (!isfinite(model->bias0[j]) || !isfinite(model->scale0[j]) || model->scale0[j] < 0.f) return false;
    for (unsigned j = 0; j < AINEKIO_V2_NEURAL_POSE_H1; ++j)
        if (!isfinite(model->bias1[j]) || !isfinite(model->scale1[j]) || model->scale1[j] < 0.f) return false;
    for (unsigned j = 0; j < AINEKIO_V2_NEURAL_POSE_H2; ++j)
        if (!isfinite(model->bias2[j]) || !isfinite(model->scale2[j]) || model->scale2[j] < 0.f) return false;
    return true;
}

/* =========================================================================
 * Exact 4-Bar Closed-Chain Kinematics (C port of _FastNumPyBody / PoseManifold)
 * Zero-trig angle wrapping, precomputed linkage constants, and 4-probe ray
 * fast-path cut per-tick IK calls from 196 to 16 while preserving < 1e-5 deg
 * closed-loop parity with Python float64 PoseManifold.
 * ========================================================================= */

static inline bool np_circle(double d2, double radius, double other, double *along, double *height)
{
    const double low = radius - other;
    const double high = radius + other;
    if (!isfinite(d2) || d2 <= 1e-8 || d2 < low * low || d2 > high * high) return false;
    *along = (radius * radius - other * other + d2) / (2.0 * d2);
    const double rad = radius * radius / d2 - (*along) * (*along);
    *height = sqrt(rad > 0.0 ? rad : 0.0);
    return true;
}

static bool np_seed_leg(const ainekio_v2_neural_pose_manifold_t *m,
    const double q[3], double *dx, double *dz,
    double *bc, double *bs, double *lc, double *ls)
{
    const double a = q[1] + (double)V2_ALPHA_ZERO;
    const double t = q[2] + (double)V2_THETA_ZERO;
    *dx = (double)V2_O_X + (double)V2_PRIMARY * cos(a);
    *dz = (double)V2_O_Z + (double)V2_PRIMARY * sin(a);
    const double x = (double)V2_C_X + (double)V2_INPUT * cos(t) - *dx;
    const double z = (double)V2_C_Z + (double)V2_INPUT * sin(t) - *dz;
    double along = 0.0, height = 0.0;
    if (!np_circle(x * x + z * z, (double)V2_PICKUP, (double)V2_ROD, &along, &height))
        return false;
    height *= (double)V2_BRANCH;
    *bc = (along * x - height * z) * (1.0 / (double)V2_PICKUP);
    *bs = (along * z + height * x) * (1.0 / (double)V2_PICKUP);
    *lc = (*bc) * m->cb0 + (*bs) * m->sb0;
    *ls = (*bs) * m->cb0 - (*bc) * m->sb0;
    return true;
}

static bool np_forward_leg(const ainekio_v2_neural_pose_manifold_t *m,
    unsigned leg, const double q[3], double foot_mm[3])
{
    if (!isfinite(q[0]) || !isfinite(q[1]) || !isfinite(q[2])) return false;
    double dx, dz, bc, bs, lc, ls;
    if (!np_seed_leg(m, q, &dx, &dz, &bc, &bs, &lc, &ls)) return false;
    const v2_walk_leg_t *g = &v2_walk_legs[(leg + 2U) % 4U];
    const double ch = cos(q[0]);
    const double sh = sin(q[0]);
    const double ref0 = (double)g->reference[0];
    const double ref2 = (double)g->reference[2];
    const double x = dx + lc * ref0 - ls * ref2;
    const double y = (double)g->mechanism_translation[1] + (double)g->reference[1];
    const double z = (double)g->mechanism_translation[2] + dz + ls * ref0 + lc * ref2;
    const double px = (double)g->mechanism_translation[0] + (double)g->mirror * x;
    const double py = ch * y - sh * z;
    const double pz = sh * y + ch * z;
    foot_mm[0] = (double)g->shoulder_translation[0] + (double)g->shoulder_sign[0] * px;
    foot_mm[1] = (double)g->shoulder_translation[1] + (double)g->shoulder_sign[1] * py;
    foot_mm[2] = (double)g->shoulder_translation[2] + (double)g->shoulder_sign[2] * pz;
    return true;
}

static bool np_inverse_leg(const ainekio_v2_neural_pose_manifold_t *m,
    unsigned leg, const double target_mm[3], double q_out[3])
{
    const v2_walk_leg_t *g = &v2_walk_legs[(leg + 2U) % 4U];
    const double vx = (target_mm[0] - (double)g->shoulder_translation[0]) * (double)g->shoulder_sign[0];
    const double vy = (target_mm[1] - (double)g->shoulder_translation[1]) * (double)g->shoulder_sign[1];
    const double vz = (target_mm[2] - (double)g->shoulder_translation[2]) * (double)g->shoulder_sign[2];
    const double y = (double)g->mechanism_translation[1] + (double)g->reference[1];
    const double norm = vy * vy + vz * vz;
    const double zz = norm - y * y;
    if (!isfinite(zz) || zz < 0.0 || norm < 1e-8) return false;
    double z = -sqrt(zz);
    const double inv_norm = 1.0 / norm;
    const double hc = (y * vy + z * vz) * inv_norm;
    const double hs = (y * vz - z * vy) * inv_norm;
    const double x = (vx - (double)g->mechanism_translation[0]) * (double)g->mirror - (double)V2_O_X;
    z = z - (double)g->mechanism_translation[2] - (double)V2_O_Z;
    double along = 0.0, height = 0.0;
    if (!np_circle(x * x + z * z, (double)V2_PRIMARY, m->leg_len[leg], &along, &height))
        return false;
    const double ax = (double)V2_O_X + along * x - height * z;
    const double az = (double)V2_O_Z + along * z + height * x;
    const double bx = (double)V2_O_X + along * x + height * z;
    const double bz = (double)V2_O_Z + along * z - height * x;
    const double da = (ax - m->dx0[leg]) * (ax - m->dx0[leg]) + (az - m->dz0[leg]) * (az - m->dz0[leg]);
    const double db = (bx - m->dx0[leg]) * (bx - m->dx0[leg]) + (bz - m->dz0[leg]) * (bz - m->dz0[leg]);
    const double dx = (da <= db) ? ax : bx;
    const double dz = (da <= db) ? az : bz;
    const double lx = x + (double)V2_O_X - dx;
    const double lz = z + (double)V2_O_Z - dz;
    const double ref0 = (double)g->reference[0];
    const double ref2 = (double)g->reference[2];
    const double inv_l2 = m->inv_leg_len2[leg];
    const double lc = (lx * ref0 + lz * ref2) * inv_l2;
    const double ls = (lz * ref0 - lx * ref2) * inv_l2;
    const double bc = m->cb0 * lc - m->sb0 * ls;
    const double bs = m->sb0 * lc + m->cb0 * ls;
    const double ex = dx + (double)V2_PICKUP * bc;
    const double ez = dz + (double)V2_PICKUP * bs;
    const double cx = ex - (double)V2_C_X;
    const double cz = ez - (double)V2_C_Z;
    double ca = 0.0, cht = 0.0;
    if (!np_circle(cx * cx + cz * cz, (double)V2_INPUT, (double)V2_ROD, &ca, &cht))
        return false;

    const double px0 = (double)V2_C_X + ca * cx + cht * cz;
    const double pz0 = (double)V2_C_Z + ca * cz - cht * cx;
    const double ang0 = wrap_rad(atan2(pz0 - (double)V2_C_Z, px0 - (double)V2_C_X) - (double)V2_THETA_ZERO);
    const bool ok0 = ((cx * (pz0 - (double)V2_C_Z) - cz * (px0 - (double)V2_C_X)) * m->crank_branch[leg] > 0.0) &&
                     (((px0 - dx) * (ez - dz) - (pz0 - dz) * (ex - dx)) * (double)V2_BRANCH >= 0.0);

    const double px1 = (double)V2_C_X + ca * cx - cht * cz;
    const double pz1 = (double)V2_C_Z + ca * cz + cht * cx;
    const double ang1 = wrap_rad(atan2(pz1 - (double)V2_C_Z, px1 - (double)V2_C_X) - (double)V2_THETA_ZERO);
    const bool ok1 = ((cx * (pz1 - (double)V2_C_Z) - cz * (px1 - (double)V2_C_X)) * m->crank_branch[leg] > 0.0) &&
                     (((px1 - dx) * (ez - dz) - (pz1 - dz) * (ex - dx)) * (double)V2_BRANCH >= 0.0);

    if (!ok0 && !ok1) return false;
    const double d0 = fabs(wrap_rad(ang0 - m->q0_rad[leg][2]));
    const double d1 = fabs(wrap_rad(ang1 - m->q0_rad[leg][2]));
    const bool choose0 = ok0 && (!ok1 || d0 <= d1);
    q_out[0] = atan2(hs, hc);
    q_out[1] = wrap_rad(atan2(dz - (double)V2_O_Z, dx - (double)V2_O_X) - (double)V2_ALPHA_ZERO);
    q_out[2] = choose0 ? ang0 : ang1;
    return true;
}

static inline bool np_pulse_valid_leg(const ainekio_v2_neural_pose_manifold_t *m,
    unsigned leg, const double q[3])
{
    for (unsigned j = 0; j < 3U; ++j) {
        const double pulse = floor(m->pulse_home[leg][j] +
            (q[j] * NP_RAD2DEG - m->home_deg[leg][j]) * m->pulse_scale[leg][j] + 0.5);
        if (!isfinite(pulse) || pulse < 1.0 || pulse > 65535.0) return false;
        if (j > 0U && (pulse < 300.0 || pulse > 2950.0)) return false;
    }
    return true;
}

static bool np_bounded_leg(const ainekio_v2_neural_pose_manifold_t *m,
    unsigned leg, const double q_in[3], unsigned max_iters, double q_out[3], double pts_out[3])
{
    const double *lo = m->low_rad[leg];
    const double *hi = m->high_rad[leg];
    const bool outside = (q_in[0] < lo[0] || q_in[0] > hi[0] ||
                          q_in[1] < lo[1] || q_in[1] > hi[1] ||
                          q_in[2] < lo[2] || q_in[2] > hi[2]);
    double local_pt[3];
    double *pt_dst = pts_out ? pts_out : local_pt;
    if (!outside) {
        q_out[0] = q_in[0];
        q_out[1] = q_in[1];
        q_out[2] = q_in[2];
        return np_forward_leg(m, leg, q_out, pt_dst);
    }
    double q[3] = {
        clampd(q_in[0], lo[0], hi[0]),
        clampd(q_in[1], lo[1], hi[1]),
        clampd(q_in[2], lo[2], hi[2]),
    };
    if (max_iters == 0U) {
        memcpy(q_out, q, sizeof(q));
        return np_forward_leg(m, leg, q_out, pt_dst);
    }
    double target[3];
    const bool target_ok = np_forward_leg(m, leg, q_in, target);
    if (!target_ok) {
        memcpy(q_out, q, sizeof(q));
        return np_forward_leg(m, leg, q_out, pt_dst);
    }
    const double probe_step = NP_PI / 18000.0;
    for (unsigned iter = 0; iter < max_iters; ++iter) {
        double pos[3];
        if (!np_forward_leg(m, leg, q, pos)) break;
        const double ex = target[0] - pos[0];
        const double ey = target[1] - pos[1];
        const double ez = target[2] - pos[2];
        const double cost = ex * ex + ey * ey + ez * ez;
        if (cost < 1e-8) break;
        double jac[2][3];
        bool deriv_ok = true;
        for (unsigned j = 0; j < 2U; ++j) {
            const double step = (q[j + 1U] + probe_step <= hi[j + 1U]) ? probe_step : -probe_step;
            if (q[j + 1U] + step < lo[j + 1U]) {
                deriv_ok = false;
                break;
            }
            double probe[3] = {q[0], q[1], q[2]};
            probe[j + 1U] += step;
            double p[3];
            if (!np_forward_leg(m, leg, probe, p)) {
                deriv_ok = false;
                break;
            }
            const double inv_step = 1.0 / step;
            jac[j][0] = (p[0] - pos[0]) * inv_step;
            jac[j][1] = (p[1] - pos[1]) * inv_step;
            jac[j][2] = (p[2] - pos[2]) * inv_step;
        }
        if (!deriv_ok) break;
        const double a = jac[0][0] * jac[0][0] + jac[0][1] * jac[0][1] + jac[0][2] * jac[0][2];
        const double b = jac[0][0] * jac[1][0] + jac[0][1] * jac[1][1] + jac[0][2] * jac[1][2];
        const double d = jac[1][0] * jac[1][0] + jac[1][1] * jac[1][1] + jac[1][2] * jac[1][2];
        const double e = jac[0][0] * ex + jac[0][1] * ey + jac[0][2] * ez;
        const double f = jac[1][0] * ex + jac[1][1] * ey + jac[1][2] * ez;
        const double det = a * d - b * b;
        const double a_safe = a > 1e-12 ? a : 1e-12;
        const double d_safe = d > 1e-12 ? d : 1e-12;
        double sa = (det > 1e-12) ? (d * e - b * f) / det : (e / a_safe);
        double sb = (det > 1e-12) ? (a * f - b * e) / det : (f / d_safe);
        if ((q[1] <= lo[1] && sa < 0.0) || (q[1] >= hi[1] && sa > 0.0)) {
            sa = 0.0;
            sb = f / d_safe;
        }
        if ((q[2] <= lo[2] && sb < 0.0) || (q[2] >= hi[2] && sb > 0.0)) {
            sb = 0.0;
            sa = e / a_safe;
        }
        bool improved = false;
        double frac = 1.0;
        for (unsigned trial = 0; trial < 8U; ++trial, frac *= 0.5) {
            const double probe[3] = {
                q[0],
                clampd(q[1] + frac * sa, lo[1], hi[1]),
                clampd(q[2] + frac * sb, lo[2], hi[2]),
            };
            double p[3];
            if (!np_forward_leg(m, leg, probe, p)) continue;
            const double rx = target[0] - p[0];
            const double ry = target[1] - p[1];
            const double rz = target[2] - p[2];
            if (rx * rx + ry * ry + rz * rz < cost) {
                memcpy(q, probe, sizeof(q));
                improved = true;
                break;
            }
        }
        if (!improved) break;
    }
    memcpy(q_out, q, sizeof(q));
    return np_forward_leg(m, leg, q_out, pt_dst);
}

static void np_continuous_decode_leg(const ainekio_v2_neural_pose_manifold_t *m,
    unsigned leg, const double act[3], const double prev_q_hint[3], double q_out[3])
{
    const double *lo = m->low_rad[leg];
    const double *hi = m->high_rad[leg];
    const double dx = act[0] * m->scale_mm[0];
    const double dy = act[1] * m->scale_mm[1];
    const double dz = act[2] * m->scale_mm[2];

    /* 1-probe local-continuity fast path: during 50 Hz closed-loop tracking,
     * prev_q_hint is already on the connected (crank_branch, V2_BRANCH) sheet.
     * When s = 1.0 solves cleanly within 22 deg of prev_q_hint (any 4-bar
     * toggle branch flip jumps > 70 deg) and lies in bounds + pulse-valid,
     * q_inv(1.0) == q_grid[48] in a single IK evaluation per leg. */
    {
        const double *ref_q = prev_q_hint ? prev_q_hint : m->q0_rad[leg];
        const double one_probe_max = 22.0 * NP_DEG2RAD;
        const double target1[3] = {
            m->origin_mm[leg][0] + dx,
            m->origin_mm[leg][1] + dy,
            m->origin_mm[leg][2] + dz,
        };
        double q1[3];
        if (np_inverse_leg(m, leg, target1, q1) &&
            fabs(q1[0] - ref_q[0]) <= one_probe_max &&
            fabs(q1[1] - ref_q[1]) <= one_probe_max &&
            fabs(q1[2] - ref_q[2]) <= one_probe_max &&
            q1[0] >= lo[0] && q1[0] <= hi[0] &&
            q1[1] >= lo[1] && q1[1] <= hi[1] &&
            q1[2] >= lo[2] && q1[2] <= hi[2] &&
            np_pulse_valid_leg(m, leg, q1)) {
            q_out[0] = q1[0];
            q_out[1] = q1[1];
            q_out[2] = q1[2];
            return;
        }
    }

    /* 4-probe connected-ray fast path from STAND origin for large initial jumps. */
    {
        const double fast_smooth_max = 24.0 * NP_DEG2RAD;
        double q_prev[3] = {m->q0_rad[leg][0], m->q0_rad[leg][1], m->q0_rad[leg][2]};
        double q_probe[3] = {0.0, 0.0, 0.0};
        bool fast_ok = true;
        for (unsigned p = 1U; p <= 4U; ++p) {
            const double s = 0.25 * (double)p;
            const double target[3] = {
                m->origin_mm[leg][0] + dx * s,
                m->origin_mm[leg][1] + dy * s,
                m->origin_mm[leg][2] + dz * s,
            };
            if (!np_inverse_leg(m, leg, target, q_probe)) {
                fast_ok = false;
                break;
            }
            const double d0 = fabs(q_probe[0] - q_prev[0]);
            const double d1 = fabs(q_probe[1] - q_prev[1]);
            const double d2 = fabs(q_probe[2] - q_prev[2]);
            if (d0 > fast_smooth_max || d1 > fast_smooth_max || d2 > fast_smooth_max) {
                fast_ok = false;
                break;
            }
            q_prev[0] = q_probe[0];
            q_prev[1] = q_probe[1];
            q_prev[2] = q_probe[2];
        }
        if (fast_ok &&
            q_probe[0] >= lo[0] && q_probe[0] <= hi[0] &&
            q_probe[1] >= lo[1] && q_probe[1] <= hi[1] &&
            q_probe[2] >= lo[2] && q_probe[2] <= hi[2] &&
            np_pulse_valid_leg(m, leg, q_probe)) {
            q_out[0] = q_probe[0];
            q_out[1] = q_probe[1];
            q_out[2] = q_probe[2];
            return;
        }
    }

    enum { GRID_STEPS = 49, SUB_STEPS = 13 };
    double q_grid[GRID_STEPS][3];
    bool geom_ok[GRID_STEPS];
    const double smooth_max = 18.0 * NP_DEG2RAD;
    const double sub_smooth_max = 12.0 * NP_DEG2RAD;

    unsigned idx_lo = 0U;
    bool conn = true;
    for (unsigned s_i = 0; s_i < GRID_STEPS; ++s_i) {
        const double s = (double)s_i * (1.0 / (double)(GRID_STEPS - 1));
        const double target[3] = {
            m->origin_mm[leg][0] + dx * s,
            m->origin_mm[leg][1] + dy * s,
            m->origin_mm[leg][2] + dz * s,
        };
        geom_ok[s_i] = np_inverse_leg(m, leg, target, q_grid[s_i]);
        if (s_i == 0U) {
            if (!geom_ok[0]) {
                memcpy(q_grid[0], m->q0_rad[leg], sizeof(q_grid[0]));
                geom_ok[0] = true;
            }
            idx_lo = 0U;
        } else if (conn) {
            double max_diff = 0.0;
            for (unsigned j = 0; j < 3U; ++j) {
                const double d = fabs(q_grid[s_i][j] - q_grid[s_i - 1U][j]);
                if (d > max_diff) max_diff = d;
            }
            if (geom_ok[s_i] && max_diff <= smooth_max) {
                idx_lo = s_i;
            } else {
                conn = false;
            }
        } else {
            break;
        }
    }

    double q_geom[3] = {q_grid[idx_lo][0], q_grid[idx_lo][1], q_grid[idx_lo][2]};
    if (idx_lo < (unsigned)(GRID_STEPS - 1)) {
        const double s_lo = (double)idx_lo * (1.0 / (double)(GRID_STEPS - 1));
        const double s_hi = (double)(idx_lo + 1U) * (1.0 / (double)(GRID_STEPS - 1));
        double q_prev[3] = {q_geom[0], q_geom[1], q_geom[2]};
        for (unsigned k = 1U; k + 1U < SUB_STEPS; ++k) {
            const double u = (double)k * (1.0 / (double)(SUB_STEPS - 1));
            const double s = s_lo + u * (s_hi - s_lo);
            const double target[3] = {
                m->origin_mm[leg][0] + dx * s,
                m->origin_mm[leg][1] + dy * s,
                m->origin_mm[leg][2] + dz * s,
            };
            double q_sub[3];
            if (!np_inverse_leg(m, leg, target, q_sub)) break;
            double max_diff = 0.0;
            for (unsigned j = 0; j < 3U; ++j) {
                const double d = fabs(q_sub[j] - q_prev[j]);
                if (d > max_diff) max_diff = d;
            }
            if (max_diff > sub_smooth_max) break;
            memcpy(q_geom, q_sub, sizeof(q_geom));
            memcpy(q_prev, q_sub, sizeof(q_prev));
        }
    }

    const bool inb = (q_geom[0] >= lo[0] && q_geom[0] <= hi[0] &&
                      q_geom[1] >= lo[1] && q_geom[1] <= hi[1] &&
                      q_geom[2] >= lo[2] && q_geom[2] <= hi[2]);
    double q_cand[3];
    bool cand_ok = false;
    if (inb) {
        memcpy(q_cand, q_geom, sizeof(q_cand));
        cand_ok = np_pulse_valid_leg(m, leg, q_cand);
    } else {
        const bool pok = np_bounded_leg(m, leg, q_geom, 4U, q_cand, NULL);
        cand_ok = pok && np_pulse_valid_leg(m, leg, q_cand);
    }
    if (cand_ok) {
        memcpy(q_out, q_cand, sizeof(q_cand));
        return;
    }

    /* Strict in-bounds ray fallback */
    unsigned strict_idx = 0U;
    for (unsigned s_i = 1U; s_i <= idx_lo; ++s_i) {
        const double *qg = q_grid[s_i];
        const bool s_inb = (qg[0] >= lo[0] && qg[0] <= hi[0] &&
                            qg[1] >= lo[1] && qg[1] <= hi[1] &&
                            qg[2] >= lo[2] && qg[2] <= hi[2]);
        if (s_inb && np_pulse_valid_leg(m, leg, qg)) {
            strict_idx = s_i;
        } else {
            break;
        }
    }
    memcpy(q_out, q_grid[strict_idx], sizeof(q_grid[strict_idx]));
}

bool ainekio_v2_neural_pose_manifold_init(
    ainekio_v2_neural_pose_manifold_t *manifold,
    const ainekio_v2_neural_pose_joint_cal_t joints[AINEKIO_V2_NEURAL_POSE_ACTIONS],
    double tick_us)
{
    if (!manifold || !joints) return false;
    memset(manifold, 0, sizeof(*manifold));
    manifold->scale_mm[0] = 95.0;
    manifold->scale_mm[1] = 155.0;
    manifold->scale_mm[2] = 180.0;
    manifold->cb0 = cos((double)V2_BETA_ZERO);
    manifold->sb0 = sin((double)V2_BETA_ZERO);
    manifold->tick_us = (isfinite(tick_us) && tick_us > 0.0) ? tick_us : 4.88;

    float low_cd[12], high_cd[12];
    for (unsigned leg = 0; leg < 4U; ++leg) {
        const v2_walk_leg_t *g = &v2_walk_legs[(leg + 2U) % 4U];
        const double l2 = (double)g->reference[0] * (double)g->reference[0] +
                          (double)g->reference[2] * (double)g->reference[2];
        manifold->leg_len[leg] = sqrt(l2);
        manifold->inv_leg_len2[leg] = 1.0 / l2;

        for (unsigned j = 0; j < 3U; ++j) {
            const unsigned idx = 3U * leg + j;
            if (!isfinite(joints[idx].us_per_degree) || joints[idx].us_per_degree <= 0.f ||
                joints[idx].home_us == 0U) return false;
            const double home = (double)joints[idx].home_cd * 0.01;
            const double phome = (double)joints[idx].home_us;
            const double pscale = (joints[idx].invert ? -1.0 : 1.0) * (double)joints[idx].us_per_degree;
            manifold->home_deg[leg][j] = home;
            manifold->pulse_home[leg][j] = phome;
            manifold->pulse_scale[leg][j] = pscale;

            const double a = home + (300.0 - phome) / pscale;
            const double b = home + (2950.0 - phome) / pscale;
            double lo_deg = fmin(a, b);
            double hi_deg = fmax(a, b);
            low_cd[idx] = (float)(lo_deg * 100.0);
            high_cd[idx] = (float)(hi_deg * 100.0);

            if (j == 0U) {
                lo_deg = np_shoulder_limits_deg[leg][0];
                hi_deg = np_shoulder_limits_deg[leg][1];
            } else if (j == 1U) {
                const double floor_deg = home + NP_CARRIER_HOME_MARGIN_DEG;
                if (floor_deg > lo_deg) lo_deg = floor_deg;
            }
            if (lo_deg > hi_deg) return false;
            manifold->low_rad[leg][j] = lo_deg * NP_DEG2RAD;
            manifold->high_rad[leg][j] = hi_deg * NP_DEG2RAD;

            double t_lo_rad = manifold->low_rad[leg][j];
            double t_hi_rad = manifold->high_rad[leg][j];
            if (joints[idx].target_min_us > 0U && joints[idx].target_max_us > joints[idx].target_min_us) {
                const double ta = home + ((double)joints[idx].target_min_us - phome) / pscale;
                const double tb = home + ((double)joints[idx].target_max_us - phome) / pscale;
                const double tlo = fmin(ta, tb) * NP_DEG2RAD;
                const double thi = fmax(ta, tb) * NP_DEG2RAD;
                if (tlo > t_lo_rad && tlo < t_hi_rad) t_lo_rad = tlo;
                if (thi < t_hi_rad && thi > t_lo_rad) t_hi_rad = thi;
            }
            manifold->target_low_rad[leg][j] = t_lo_rad;
            manifold->target_high_rad[leg][j] = t_hi_rad;
        }
    }

    /* Fit fixed STAND origin using the authoritative bounded four-bar solver. */
    ainekio_v2_frame_t ref_frame = {0};
    for (unsigned idx = 0; idx < 12U; ++idx) {
        ref_frame.position[idx] = np_stand_deg[idx] * 100.f;
    }
    low_cd[0] = low_cd[3] = low_cd[6] = low_cd[9] = -18000.f;
    high_cd[0] = high_cd[3] = high_cd[6] = high_cd[9] = 18000.f;
    if (!ainekio_v2_feet_bounded(&ref_frame, low_cd, high_cd)) return false;

    for (unsigned leg = 0; leg < 4U; ++leg) {
        for (unsigned j = 0; j < 3U; ++j) {
            manifold->q0_rad[leg][j] = (double)ref_frame.position[3U * leg + j] * 0.01 * NP_DEG2RAD;
        }
        double bc, bs, lc, ls;
        if (!np_seed_leg(manifold, manifold->q0_rad[leg], &manifold->dx0[leg], &manifold->dz0[leg],
                &bc, &bs, &lc, &ls)) return false;
        const double oldt = (double)V2_THETA_ZERO + manifold->q0_rad[leg][2];
        manifold->crank_branch[leg] =
            (manifold->dx0[leg] + (double)V2_PICKUP * bc - (double)V2_C_X) * sin(oldt) -
            (manifold->dz0[leg] + (double)V2_PICKUP * bs - (double)V2_C_Z) * cos(oldt);
        if (!np_forward_leg(manifold, leg, manifold->q0_rad[leg], manifold->origin_mm[leg]))
            return false;
    }
    manifold->valid = true;
    float stand_foot_unused[12];
    if (!ainekio_v2_neural_pose_project_deg(manifold, np_stand_deg,
            manifold->stand_ref_deg, stand_foot_unused)) {
        memcpy(manifold->stand_ref_deg, np_stand_deg, sizeof(manifold->stand_ref_deg));
    }
    return true;
}

bool ainekio_v2_neural_pose_forward_deg(
    const ainekio_v2_neural_pose_manifold_t *manifold,
    const float angles_deg[AINEKIO_V2_NEURAL_POSE_ACTIONS],
    float feet_mm_out[4][3])
{
    if (!manifold || !manifold->valid || !angles_deg || !feet_mm_out) return false;
    for (unsigned leg = 0; leg < 4U; ++leg) {
        const double q[3] = {
            (double)angles_deg[3U * leg + 0U] * NP_DEG2RAD,
            (double)angles_deg[3U * leg + 1U] * NP_DEG2RAD,
            (double)angles_deg[3U * leg + 2U] * NP_DEG2RAD,
        };
        double pt[3];
        if (!np_forward_leg(manifold, leg, q, pt)) return false;
        feet_mm_out[leg][0] = (float)pt[0];
        feet_mm_out[leg][1] = (float)pt[1];
        feet_mm_out[leg][2] = (float)pt[2];
    }
    return true;
}

bool ainekio_v2_neural_pose_project_deg(
    const ainekio_v2_neural_pose_manifold_t *manifold,
    const float angles_deg_in[AINEKIO_V2_NEURAL_POSE_ACTIONS],
    float angles_deg_out[AINEKIO_V2_NEURAL_POSE_ACTIONS],
    float foot_norm_out[AINEKIO_V2_NEURAL_POSE_ACTIONS])
{
    if (!manifold || !manifold->valid || !angles_deg_in || !angles_deg_out || !foot_norm_out)
        return false;
    for (unsigned leg = 0; leg < 4U; ++leg) {
        double q_clamped[3];
        for (unsigned j = 0; j < 3U; ++j) {
            const double raw = (double)angles_deg_in[3U * leg + j];
            const double q_in = (isfinite(raw) ? raw : (double)np_stand_deg[3U * leg + j]) * NP_DEG2RAD;
            q_clamped[j] = clampd(q_in, manifold->target_low_rad[leg][j], manifold->target_high_rad[leg][j]);
        }
        double q_b[3], pts[3];
        if (!np_bounded_leg(manifold, leg, q_clamped, 6U, q_b, pts)) {
            memcpy(q_b, manifold->q0_rad[leg], sizeof(q_b));
            if (!np_forward_leg(manifold, leg, q_b, pts)) return false;
        }
        double norm[3];
        double clamped_pts[3];
        for (unsigned a = 0; a < 3U; ++a) {
            norm[a] = clampd((pts[a] - manifold->origin_mm[leg][a]) / manifold->scale_mm[a], -1.0, 1.0);
            clamped_pts[a] = manifold->origin_mm[leg][a] + norm[a] * manifold->scale_mm[a];
        }
        double q_inv[3];
        const bool geom_ok = np_inverse_leg(manifold, leg, clamped_pts, q_inv);
        double max_branch_diff = 0.0;
        if (geom_ok) {
            for (unsigned j = 0; j < 3U; ++j) {
                const double d = fabs(q_inv[j] - q_b[j]);
                if (d > max_branch_diff) max_branch_diff = d;
            }
        }
        const bool branch_ok = geom_ok && (max_branch_diff <= 125.0 * NP_DEG2RAD);
        double q_c[3];
        bool leg_ok = false;
        if (branch_ok) {
            for (unsigned j = 0; j < 3U; ++j) {
                q_c[j] = clampd(q_inv[j], manifold->low_rad[leg][j], manifold->high_rad[leg][j]);
            }
            const bool planar_inb =
                (q_inv[1] >= manifold->low_rad[leg][1] && q_inv[1] <= manifold->high_rad[leg][1] &&
                 q_inv[2] >= manifold->low_rad[leg][2] && q_inv[2] <= manifold->high_rad[leg][2]);
            double dummy_pt[3];
            const bool closed_ok = planar_inb ? true : np_forward_leg(manifold, leg, q_c, dummy_pt);
            leg_ok = closed_ok && np_pulse_valid_leg(manifold, leg, q_c);
        }
        if (!leg_ok) {
            np_continuous_decode_leg(manifold, leg, norm, q_b, q_c);
        }
        double pts_c[3];
        if (!np_forward_leg(manifold, leg, q_c, pts_c)) {
            memcpy(q_c, manifold->q0_rad[leg], sizeof(q_c));
            memcpy(pts_c, manifold->origin_mm[leg], sizeof(pts_c));
        }
        for (unsigned j = 0; j < 3U; ++j) {
            angles_deg_out[3U * leg + j] = (float)(q_c[j] * NP_RAD2DEG);
            foot_norm_out[3U * leg + j] = (float)clampd(
                (pts_c[j] - manifold->origin_mm[leg][j]) / manifold->scale_mm[j], -1.0, 1.0);
        }
    }
    return true;
}

bool ainekio_v2_neural_pose_continuous_decode(
    const ainekio_v2_neural_pose_manifold_t *manifold,
    const float action_norm[AINEKIO_V2_NEURAL_POSE_ACTIONS],
    double q_rad_out[AINEKIO_V2_NEURAL_POSE_ACTIONS])
{
    if (!manifold || !manifold->valid || !action_norm || !q_rad_out) return false;
    for (unsigned leg = 0; leg < 4U; ++leg) {
        const double act[3] = {
            clampd((double)action_norm[3U * leg + 0U], -1.0, 1.0),
            clampd((double)action_norm[3U * leg + 1U], -1.0, 1.0),
            clampd((double)action_norm[3U * leg + 2U], -1.0, 1.0),
        };
        np_continuous_decode_leg(manifold, leg, act, NULL, &q_rad_out[3U * leg]);
    }
    return true;
}

bool ainekio_v2_neural_pose_step_command(
    const ainekio_v2_neural_pose_manifold_t *manifold,
    const float raw_action[AINEKIO_V2_NEURAL_POSE_ACTIONS],
    const double prev_q_rad[AINEKIO_V2_NEURAL_POSE_ACTIONS],
    float speed_scale,
    double next_q_rad_out[AINEKIO_V2_NEURAL_POSE_ACTIONS],
    float applied_action_out[AINEKIO_V2_NEURAL_POSE_ACTIONS],
    float feet_mm_out[4][3],
    ainekio_v2_frame_t *cmd_frame_out)
{
    if (!manifold || !manifold->valid || !raw_action || !prev_q_rad ||
        !next_q_rad_out || !applied_action_out || !feet_mm_out)
        return false;
    for (unsigned i = 0; i < 12U; ++i)
        if (!isfinite(raw_action[i]) || !isfinite(prev_q_rad[i])) return false;

    /* geomspace(0.001, 1.0, 24) precomputed ratios for concave toggle-boundary fallback */
    static const double geom_alphas[24] = {
        0.0010000000000000000, 0.0013503140378698732, 0.0018233480008684407, 0.0024620924014946257,
        0.0033245979322709417, 0.0044892512582186077, 0.0060618989934975716, 0.0081854673070690289,
        0.0110529514112602159, 0.0149249554505182906, 0.0201533768594173317, 0.0272133876837530879,
        0.0367466194073668808, 0.0496194760300290289, 0.0670018750350959099, 0.0904735724234929357,
        0.1221677348996791844, 0.1649648074098020776, 0.2227542951999556386, 0.3007882518043100237,
        0.4061585988376979964, 0.5484416576121015007, 0.7405684692262441975, 1.0000000000000000000,
    };

    const double spd = clampd(isfinite(speed_scale) ? (double)speed_scale : 1.0, 0.25, 1.0);
    const double max_travel = (NP_MOTOR_NO_LOAD_DEG_S * spd * NP_DEG2RAD) * 0.02;

    if (cmd_frame_out) memset(cmd_frame_out, 0, sizeof(*cmd_frame_out));

    for (unsigned leg = 0; leg < 4U; ++leg) {
        const double prev[3] = {
            prev_q_rad[3U * leg + 0U],
            prev_q_rad[3U * leg + 1U],
            prev_q_rad[3U * leg + 2U],
        };
        const double act[3] = {
            clampd((double)raw_action[3U * leg + 0U], -1.0, 1.0),
            clampd((double)raw_action[3U * leg + 1U], -1.0, 1.0),
            clampd((double)raw_action[3U * leg + 2U], -1.0, 1.0),
        };
        double goal[3];
        np_continuous_decode_leg(manifold, leg, act, prev, goal);

        double leg_max = 1e-12;
        double delta[3];
        for (unsigned j = 0; j < 3U; ++j) {
            delta[j] = goal[j] - prev[j];
            const double ad = fabs(delta[j]);
            if (ad > leg_max) leg_max = ad;
        }
        const double u = (max_travel < leg_max) ? (max_travel / leg_max) : 1.0;
        const double cand[3] = {
            prev[0] + u * delta[0],
            prev[1] + u * delta[1],
            prev[2] + u * delta[2],
        };

        double q_b[3], pts_b[3];
        bool have_pts = false;
        bool ok = np_bounded_leg(manifold, leg, cand, 4U, q_b, pts_b) &&
                  np_pulse_valid_leg(manifold, leg, q_b);
        if (ok) have_pts = true;

        if (!ok) {
            /* Straight-line chord in (carrier, crank) crossed the concave 4-bar
             * toggle boundary: step along the closed foot-space manifold. */
            double pts_prev[3], pts_goal[3];
            if (np_forward_leg(manifold, leg, prev, pts_prev) &&
                np_forward_leg(manifold, leg, goal, pts_goal)) {
                double act_prev[3], act_goal[3];
                for (unsigned a = 0; a < 3U; ++a) {
                    act_prev[a] = (pts_prev[a] - manifold->origin_mm[leg][a]) / manifold->scale_mm[a];
                    act_goal[a] = (pts_goal[a] - manifold->origin_mm[leg][a]) / manifold->scale_mm[a];
                }
                int best_within = -1;
                int first_any = -1;
                double best_q[3] = {0.0, 0.0, 0.0}, best_pt[3] = {0.0, 0.0, 0.0};
                double first_q[3] = {0.0, 0.0, 0.0}, first_pt[3] = {0.0, 0.0, 0.0};
                for (int k = 0; k < 24; ++k) {
                    const double alpha = geom_alphas[k];
                    const double probe_act[3] = {
                        act_prev[0] + alpha * (act_goal[0] - act_prev[0]),
                        act_prev[1] + alpha * (act_goal[1] - act_prev[1]),
                        act_prev[2] + alpha * (act_goal[2] - act_prev[2]),
                    };
                    double q_probe[3], probe_pt[3];
                    np_continuous_decode_leg(manifold, leg, probe_act, prev, q_probe);
                    const bool p_ok = np_forward_leg(manifold, leg, q_probe, probe_pt) &&
                                      np_pulse_valid_leg(manifold, leg, q_probe);
                    if (!p_ok) continue;
                    double step_sz = 0.0;
                    for (unsigned j = 0; j < 3U; ++j) {
                        const double d = fabs(q_probe[j] - prev[j]);
                        if (d > step_sz) step_sz = d;
                    }
                    if (step_sz > 1e-5) {
                        if (first_any < 0) {
                            first_any = k;
                            memcpy(first_q, q_probe, sizeof(first_q));
                            memcpy(first_pt, probe_pt, sizeof(first_pt));
                        }
                        if (step_sz <= max_travel * 1.15) {
                            best_within = k;
                            memcpy(best_q, q_probe, sizeof(best_q));
                            memcpy(best_pt, probe_pt, sizeof(best_pt));
                        }
                    }
                }
                if (best_within >= 0) {
                    memcpy(q_b, best_q, sizeof(q_b));
                    memcpy(pts_b, best_pt, sizeof(pts_b));
                    ok = true;
                    have_pts = true;
                } else if (first_any >= 0) {
                    memcpy(q_b, first_q, sizeof(q_b));
                    memcpy(pts_b, first_pt, sizeof(pts_b));
                    ok = true;
                    have_pts = true;
                }
            }
        }

        const double *q_sel = ok ? q_b : prev;
        for (unsigned j = 0; j < 3U; ++j) {
            next_q_rad_out[3U * leg + j] = q_sel[j];
            if (cmd_frame_out) {
                cmd_frame_out->position[3U * leg + j] = (float)(q_sel[j] * (NP_RAD2DEG * 100.0));
            }
        }
        if (!have_pts && !np_forward_leg(manifold, leg, q_sel, pts_b)) {
            memcpy(pts_b, manifold->origin_mm[leg], sizeof(pts_b));
        }
        for (unsigned a = 0; a < 3U; ++a) {
            const double df = pts_b[a] - manifold->origin_mm[leg][a];
            feet_mm_out[leg][a] = (float)df;
            applied_action_out[3U * leg + a] = (float)clampd(df / manifold->scale_mm[a], -1.0, 1.0);
        }
    }
    return true;
}

/* =========================================================================
 * 86-Float Feature Assembly, Step-0 Primed Ring Buffer & Batch=2 PIE SIMD MLP
 * ========================================================================= */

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
    float features_out[AINEKIO_V2_NEURAL_POSE_FEATURES])
{
    if (!cmd_deg || !goal_deg || !goal_foot_norm || !previous_action || !features_out)
        return false;
    for (unsigned j = 0; j < 12U; ++j) {
        if (!isfinite(cmd_deg[j]) || !isfinite(goal_deg[j]) ||
            !isfinite(goal_foot_norm[j]) || !isfinite(previous_action[j]))
            return false;
        const bool usable = measured && ((usable_mask & (uint16_t)(1U << j)) != 0U) &&
                            isfinite(measured->position[j]) && isfinite(measured->velocity[j]);
        const double pos_deg = usable ? ((double)measured->position[j] * 0.01) : (double)cmd_deg[j];
        const double vel_deg_s = usable ? ((double)measured->velocity[j] * 0.01) : 0.0;
        features_out[0U + j] = (float)(pos_deg * NP_DEG2RAD);
        features_out[12U + j] = (float)(vel_deg_s * NP_DEG2RAD);
        features_out[24U + j] = usable ? 1.0f : 0.0f;
        features_out[45U + j] = (float)((double)goal_deg[j] * NP_DEG2RAD);
        features_out[57U + j] = clampf(goal_foot_norm[j], -1.0f, 1.0f);
        features_out[74U + j] = clampf(previous_action[j], -1.0f, 1.0f);
    }

    bool valid_imu = imu_ok && orientation_wxyz && gyro_rad_s && accel_m_s2;
    if (valid_imu) {
        for (unsigned i = 0; i < 4U; ++i)
            if (!isfinite(orientation_wxyz[i])) valid_imu = false;
        for (unsigned a = 0; a < 3U; ++a)
            if (!isfinite(gyro_rad_s[a]) || !isfinite(accel_m_s2[a])) valid_imu = false;
    }
    if (valid_imu) {
        for (unsigned a = 0; a < 3U; ++a) {
            features_out[36U + a] = gyro_rad_s[a];
            features_out[39U + a] = (float)((double)accel_m_s2[a] / 9.81);
        }
        double w = (double)orientation_wxyz[0];
        double x = (double)orientation_wxyz[1];
        double y = (double)orientation_wxyz[2];
        double z = (double)orientation_wxyz[3];
        const double n = sqrt(w * w + x * x + y * y + z * z);
        if (n < 1e-6) {
            features_out[42] = 0.0f;
            features_out[43] = 0.0f;
            features_out[44] = -1.0f;
        } else {
            w /= n;
            x /= n;
            y /= n;
            z /= n;
            features_out[42] = (float)(-2.0 * (x * z - w * y));
            features_out[43] = (float)(-2.0 * (y * z + w * x));
            features_out[44] = (float)(1.0 - 2.0 * (w * w + z * z));
        }
    } else {
        features_out[36] = 0.0f;
        features_out[37] = 0.0f;
        features_out[38] = 0.0f;
        features_out[39] = 0.0f;
        features_out[40] = 0.0f;
        features_out[41] = 1.0f;
        features_out[42] = 0.0f;
        features_out[43] = 0.0f;
        features_out[44] = -1.0f;
    }

    for (unsigned leg = 0; leg < 4U; ++leg) {
        features_out[69U + leg] = ((support_mask >> leg) & 1U) ? 1.0f : 0.0f;
    }
    features_out[73] = clampf(isfinite(speed_scale) ? speed_scale : 0.5f, 0.1f, 1.0f);
    return true;
}

bool ainekio_v2_neural_pose_observe(
    ainekio_v2_neural_pose_state_t *state,
    double timestamp_s,
    const float features[AINEKIO_V2_NEURAL_POSE_FEATURES],
    float observation_out[AINEKIO_V2_NEURAL_POSE_OBS_SIZE])
{
    if (!state || !features || !observation_out || !isfinite(timestamp_s) || timestamp_s < 0.0)
        return false;
    for (unsigned i = 0; i < AINEKIO_V2_NEURAL_POSE_FEATURES; ++i)
        if (!isfinite(features[i])) return false;

    if (!state->history_initialized || timestamp_s < state->last_time_s) {
        state->count = 0U;
        state->history_initialized = true;
    }
    state->last_time_s = timestamp_s;

    if (state->count > 0U && state->sample_time_s[state->count - 1U] == timestamp_s) {
        memcpy(state->samples[state->count - 1U], features,
            sizeof(float) * AINEKIO_V2_NEURAL_POSE_FEATURES);
    } else {
        if (state->count == AINEKIO_V2_NEURAL_POSE_RING_CAPACITY) {
            memmove(&state->sample_time_s[0], &state->sample_time_s[1],
                sizeof(double) * (AINEKIO_V2_NEURAL_POSE_RING_CAPACITY - 1U));
            memmove(&state->samples[0], &state->samples[1],
                sizeof(state->samples[0]) * (AINEKIO_V2_NEURAL_POSE_RING_CAPACITY - 1U));
            --state->count;
        }
        state->sample_time_s[state->count] = timestamp_s;
        memcpy(state->samples[state->count], features,
            sizeof(float) * AINEKIO_V2_NEURAL_POSE_FEATURES);
        ++state->count;
    }

    while (state->count > 1U &&
           state->sample_time_s[1] < timestamp_s - (double)AINEKIO_V2_NEURAL_POSE_SAMPLES * 0.02) {
        memmove(&state->sample_time_s[0], &state->sample_time_s[1],
            sizeof(double) * (state->count - 1U));
        memmove(&state->samples[0], &state->samples[1],
            sizeof(state->samples[0]) * (state->count - 1U));
        --state->count;
    }

    for (unsigned index = 0; index < AINEKIO_V2_NEURAL_POSE_SAMPLES; ++index) {
        const double target_s = timestamp_s - (double)index * 0.02 + 1e-9;
        float *dest = &observation_out[index * AINEKIO_V2_NEURAL_POSE_FEATURES];
        int matched = -1;
        for (int s = (int)state->count - 1; s >= 0; --s) {
            if (state->sample_time_s[s] <= target_s) {
                matched = s;
                break;
            }
        }
        /* Replicate earliest frame samples[0] for causal slots prior to t_0
         * (matches PoseObservationHistory.project in contract.py:173). */
        const unsigned src_idx = (matched >= 0) ? (unsigned)matched : 0U;
        memcpy(dest, state->samples[src_idx], sizeof(float) * AINEKIO_V2_NEURAL_POSE_FEATURES);
    }
    return true;
}

static inline int8_t quant_s8_elem(float v)
{
    int32_t q = v >= 0.f ? (int32_t)(v + 0.5f) : (int32_t)(v - 0.5f);
    if (q < -127) q = -127;
    else if (q > 127) q = 127;
    return (int8_t)q;
}

static void quantize_vec_s8(const float *src, unsigned n, unsigned padded_n,
    int8_t *dst, float *scale_out)
{
    float max_abs = 0.f;
    for (unsigned i = 0; i < n; ++i) {
        const float a = fabsf(src[i]);
        if (a > max_abs) max_abs = a;
    }
    if (max_abs <= 1e-12f) {
        memset(dst, 0, padded_n);
        *scale_out = 0.f;
        return;
    }
    const float scale = max_abs / 127.f;
    const float inv_scale = 127.f / max_abs;
    for (unsigned i = 0; i < n; ++i) {
        dst[i] = quant_s8_elem(src[i] * inv_scale);
    }
    if (padded_n > n) {
        memset(&dst[n], 0, padded_n - n);
    }
    *scale_out = scale;
}

static bool quantize_obs_pair_s8(const ainekio_v2_neural_pose_model_t *model,
    const float observation[AINEKIO_V2_NEURAL_POSE_OBS_SIZE],
    int8_t q0_out[AINEKIO_V2_NEURAL_POSE_OBS_STRIDE],
    int8_t q1_out[AINEKIO_V2_NEURAL_POSE_OBS_STRIDE],
    float *scale0_out,
    float *scale1_out,
    float goal_foot_t0_out[AINEKIO_V2_NEURAL_POSE_ACTIONS])
{
    for (unsigned j = 0; j < AINEKIO_V2_NEURAL_POSE_ACTIONS; ++j) {
        goal_foot_t0_out[j] = observation[57U + j];
    }
    float max0 = 0.f, max1 = 0.f;
    for (unsigned i = 0; i < AINEKIO_V2_NEURAL_POSE_OBS_SIZE; ++i) {
        const float x0 = observation[i];
        if (!isfinite(x0)) return false;
        const float mean = model->obs_mean[i];
        const float std = model->obs_std[i];
        const float n0 = (x0 - mean) / std;
        const float x1 = observation[model->obs_mirror_perm[i]] * (float)model->obs_mirror_sign[i];
        const float n1 = (x1 - mean) / std;
        const float a0 = fabsf(n0);
        const float a1 = fabsf(n1);
        if (a0 > max0) max0 = a0;
        if (a1 > max1) max1 = a1;
    }

    const float s0 = (max0 > 1e-12f) ? (max0 / 127.f) : 0.f;
    const float s1 = (max1 > 1e-12f) ? (max1 / 127.f) : 0.f;
    const float inv0 = (max0 > 1e-12f) ? (127.f / max0) : 0.f;
    const float inv1 = (max1 > 1e-12f) ? (127.f / max1) : 0.f;

    for (unsigned i = 0; i < AINEKIO_V2_NEURAL_POSE_OBS_SIZE; ++i) {
        const float mean = model->obs_mean[i];
        const float std = model->obs_std[i];
        const float n0 = (observation[i] - mean) / std;
        const float x1 = observation[model->obs_mirror_perm[i]] * (float)model->obs_mirror_sign[i];
        const float n1 = (x1 - mean) / std;
        q0_out[i] = quant_s8_elem(n0 * inv0);
        q1_out[i] = quant_s8_elem(n1 * inv1);
    }
    memset(&q0_out[AINEKIO_V2_NEURAL_POSE_OBS_SIZE], 0,
        AINEKIO_V2_NEURAL_POSE_OBS_STRIDE - AINEKIO_V2_NEURAL_POSE_OBS_SIZE);
    memset(&q1_out[AINEKIO_V2_NEURAL_POSE_OBS_SIZE], 0,
        AINEKIO_V2_NEURAL_POSE_OBS_STRIDE - AINEKIO_V2_NEURAL_POSE_OBS_SIZE);
    *scale0_out = s0;
    *scale1_out = s1;
    return true;
}

static inline int32_t dot_s8_scalar(const int8_t *w, const int8_t *x, unsigned n)
{
    int32_t acc0 = 0, acc1 = 0, acc2 = 0, acc3 = 0;
    unsigned i = 0;
    for (; i + 8U <= n; i += 8U) {
        acc0 += (int32_t)w[i + 0U] * (int32_t)x[i + 0U] + (int32_t)w[i + 1U] * (int32_t)x[i + 1U];
        acc1 += (int32_t)w[i + 2U] * (int32_t)x[i + 2U] + (int32_t)w[i + 3U] * (int32_t)x[i + 3U];
        acc2 += (int32_t)w[i + 4U] * (int32_t)x[i + 4U] + (int32_t)w[i + 5U] * (int32_t)x[i + 5U];
        acc3 += (int32_t)w[i + 6U] * (int32_t)x[i + 6U] + (int32_t)w[i + 7U] * (int32_t)x[i + 7U];
    }
    int32_t acc = (acc0 + acc1) + (acc2 + acc3);
    for (; i < n; ++i) acc += (int32_t)w[i] * (int32_t)x[i];
    return acc;
}

/* Software-pipelined 32-wide s8x8 dot product using ESP32-P4 RISC-V PIE SIMD.
 * All NeuralPose layers have padded row lengths >= 128 and divisible by 32
 * (1312, 512, 256, 128). Avoids direct CSR 0x7f2 writes and hardware loops
 * (0x2b) so FreeRTOS lazy PIE context save/restore traps cleanly. */
static inline int32_t dot_s8_c32(const int8_t *x, const int8_t *w, unsigned cols_c32)
{
#if defined(ESP_PLATFORM) && defined(CONFIG_IDF_TARGET_ESP32P4)
    if (((((uintptr_t)x | (uintptr_t)w) & 15U) == 0U) &&
        cols_c32 >= 64U && (cols_c32 & 31U) == 0U) {
        int32_t result = 0;
        const int32_t c32 = (int32_t)(cols_c32 >> 5U) - 1;
        __asm__ volatile (
            "esp.zero.xacc                          \n\t"
            "mv     x30, %[in]                      \n\t"
            "mv     x31, %[flt]                     \n\t"
            "esp.vld.128.ip  q0, x30, 16            \n\t"
            "esp.vld.128.ip  q2, x30, 16            \n\t"
            "esp.vld.128.ip  q1, x31, 16            \n\t"
            "esp.vld.128.ip  q3, x31, 16            \n\t"
            "mv     x29, %[c32]                     \n\t"
            "1:                                     \n\t"
            "esp.vmulas.s8.xacc.ld.ip q0, x30, 16, q0, q1 \n\t"
            "esp.vld.128.ip  q1, x31, 16            \n\t"
            "esp.vmulas.s8.xacc.ld.ip q2, x30, 16, q2, q3 \n\t"
            "esp.vld.128.ip  q3, x31, 16            \n\t"
            "addi   x29, x29, -1                    \n\t"
            "bnez   x29, 1b                         \n\t"
            "esp.vmulas.s8.xacc  q0, q1             \n\t"
            "esp.vmulas.s8.xacc  q2, q3             \n\t"
            "esp.movx.r.xacc.l   x30                \n\t"
            "mv     %[res], x30                     \n\t"
            : [res] "=r"(result)
            : [in] "r"(x), [flt] "r"(w), [c32] "r"(c32)
            : "x29", "x30", "x31"
        );
        return result;
    }
#endif
    return dot_s8_scalar(w, x, cols_c32);
}

bool ainekio_v2_neural_pose_predict(
    const ainekio_v2_neural_pose_model_t *model,
    const float observation[AINEKIO_V2_NEURAL_POSE_OBS_SIZE],
    int8_t scratch_q0[AINEKIO_V2_NEURAL_POSE_OBS_STRIDE],
    int8_t scratch_q1[AINEKIO_V2_NEURAL_POSE_OBS_STRIDE],
    float scratch_h_a0[AINEKIO_V2_NEURAL_POSE_H0],
    float scratch_h_a1[AINEKIO_V2_NEURAL_POSE_H0],
    float scratch_h_b0[AINEKIO_V2_NEURAL_POSE_H1],
    float scratch_h_b1[AINEKIO_V2_NEURAL_POSE_H1],
    float action_out[AINEKIO_V2_NEURAL_POSE_ACTIONS])
{
    if (!model || model->h0 != AINEKIO_V2_NEURAL_POSE_H0 ||
        model->h1 != AINEKIO_V2_NEURAL_POSE_H1 ||
        model->h2 != AINEKIO_V2_NEURAL_POSE_H2 ||
        !isfinite(model->residual_scale) || model->residual_scale <= 0.f || model->residual_scale > 2.f ||
        !observation || !scratch_q0 || !scratch_q1 || !scratch_h_a0 || !scratch_h_a1 ||
        !scratch_h_b0 || !scratch_h_b1 || !action_out)
        return false;

    float in_s0 = 0.f, in_s1 = 0.f;
    float goal_foot_t0[AINEKIO_V2_NEURAL_POSE_ACTIONS];
    if (!quantize_obs_pair_s8(model, observation, scratch_q0, scratch_q1,
            &in_s0, &in_s1, goal_foot_t0))
        return false;

    /* Layer 0: 1312 -> 512 (ELU). Each PSRAM weight row streams once into L1
     * D-cache for q0 and hits L1 immediately for sagittal-mirrored q1. */
    for (unsigned j = 0; j < AINEKIO_V2_NEURAL_POSE_H0; ++j) {
        const int8_t *w_row = model->weight0_q[j];
        const int32_t acc0 = dot_s8_c32(scratch_q0, w_row, AINEKIO_V2_NEURAL_POSE_OBS_STRIDE);
        const int32_t acc1 = dot_s8_c32(scratch_q1, w_row, AINEKIO_V2_NEURAL_POSE_OBS_STRIDE);
        const float ws = model->scale0[j];
        const float b = model->bias0[j];
        scratch_h_a0[j] = eluf(b + (float)acc0 * (ws * in_s0));
        scratch_h_a1[j] = eluf(b + (float)acc1 * (ws * in_s1));
    }

    /* Layer 1: 512 -> 256 (ELU) */
    quantize_vec_s8(scratch_h_a0, AINEKIO_V2_NEURAL_POSE_H0, AINEKIO_V2_NEURAL_POSE_H0, scratch_q0, &in_s0);
    quantize_vec_s8(scratch_h_a1, AINEKIO_V2_NEURAL_POSE_H0, AINEKIO_V2_NEURAL_POSE_H0, scratch_q1, &in_s1);
    for (unsigned j = 0; j < AINEKIO_V2_NEURAL_POSE_H1; ++j) {
        const int8_t *w_row = model->weight1_q[j];
        const int32_t acc0 = dot_s8_c32(scratch_q0, w_row, AINEKIO_V2_NEURAL_POSE_H0);
        const int32_t acc1 = dot_s8_c32(scratch_q1, w_row, AINEKIO_V2_NEURAL_POSE_H0);
        const float ws = model->scale1[j];
        const float b = model->bias1[j];
        scratch_h_b0[j] = eluf(b + (float)acc0 * (ws * in_s0));
        scratch_h_b1[j] = eluf(b + (float)acc1 * (ws * in_s1));
    }

    /* Layer 2: 256 -> 128 (ELU) */
    quantize_vec_s8(scratch_h_b0, AINEKIO_V2_NEURAL_POSE_H1, AINEKIO_V2_NEURAL_POSE_H1, scratch_q0, &in_s0);
    quantize_vec_s8(scratch_h_b1, AINEKIO_V2_NEURAL_POSE_H1, AINEKIO_V2_NEURAL_POSE_H1, scratch_q1, &in_s1);
    for (unsigned j = 0; j < AINEKIO_V2_NEURAL_POSE_H2; ++j) {
        const int8_t *w_row = model->weight2_q[j];
        const int32_t acc0 = dot_s8_c32(scratch_q0, w_row, AINEKIO_V2_NEURAL_POSE_H1);
        const int32_t acc1 = dot_s8_c32(scratch_q1, w_row, AINEKIO_V2_NEURAL_POSE_H1);
        const float ws = model->scale2[j];
        const float b = model->bias2[j];
        scratch_h_a0[j] = eluf(b + (float)acc0 * (ws * in_s0));
        scratch_h_a1[j] = eluf(b + (float)acc1 * (ws * in_s1));
    }

    /* Layer 3: 128 -> 12 (Tanh) + sagittal unmirror average + residual */
    quantize_vec_s8(scratch_h_a0, AINEKIO_V2_NEURAL_POSE_H2, AINEKIO_V2_NEURAL_POSE_H2, scratch_q0, &in_s0);
    quantize_vec_s8(scratch_h_a1, AINEKIO_V2_NEURAL_POSE_H2, AINEKIO_V2_NEURAL_POSE_H2, scratch_q1, &in_s1);
    float y0[AINEKIO_V2_NEURAL_POSE_ACTIONS];
    float y1[AINEKIO_V2_NEURAL_POSE_ACTIONS];
    for (unsigned j = 0; j < AINEKIO_V2_NEURAL_POSE_ACTIONS; ++j) {
        const int8_t *w_row = model->weight3_q[j];
        const int32_t acc0 = dot_s8_c32(scratch_q0, w_row, AINEKIO_V2_NEURAL_POSE_H2);
        const int32_t acc1 = dot_s8_c32(scratch_q1, w_row, AINEKIO_V2_NEURAL_POSE_H2);
        const float ws = model->scale3[j];
        const float b = model->bias3[j];
        const float z0 = b + (float)acc0 * (ws * in_s0);
        const float z1 = b + (float)acc1 * (ws * in_s1);
        if (!isfinite(z0) || !isfinite(z1)) return false;
        y0[j] = tanhf(z0);
        y1[j] = tanhf(z1);
    }
    for (unsigned j = 0; j < AINEKIO_V2_NEURAL_POSE_ACTIONS; ++j) {
        const float y1_unmir = y1[model->act_mirror_perm[j]] * (float)model->act_mirror_sign[j];
        const float res = 0.5f * (y0[j] + y1_unmir);
        action_out[j] = clampf(goal_foot_t0[j] + model->residual_scale * res, -1.0f, 1.0f);
    }
    return true;
}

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
    float feet_mm_out[4][3])
{
    if (!state || !state->manifold.valid || !model) return false;
    float cmd_deg[AINEKIO_V2_NEURAL_POSE_ACTIONS];
    for (unsigned j = 0; j < AINEKIO_V2_NEURAL_POSE_ACTIONS; ++j) {
        cmd_deg[j] = (float)(state->cmd_q_rad[j] * NP_RAD2DEG);
    }
    if (!ainekio_v2_neural_pose_features(measured, usable_mask, cmd_deg,
            imu_ok, orientation_wxyz, gyro_rad_s, accel_m_s2,
            goal_deg, goal_foot_norm, support_mask, speed_scale,
            state->previous_action, state->scratch_features))
        return false;
    if (!ainekio_v2_neural_pose_observe(state, timestamp_s,
            state->scratch_features, state->scratch.obs))
        return false;
    if (!ainekio_v2_neural_pose_predict(model, state->scratch.obs,
            state->scratch_q0, state->scratch_q1,
            state->scratch.mlp.h_a0, state->scratch.mlp.h_a1,
            state->scratch.mlp.h_b0, state->scratch.mlp.h_b1,
            state->scratch_raw_action))
        return false;

    float local_feet[4][3];
    float (*feet_dst)[3] = feet_mm_out ? feet_mm_out : local_feet;
    if (!ainekio_v2_neural_pose_step_command(&state->manifold,
            state->scratch_raw_action, state->cmd_q_rad, speed_scale,
            state->cmd_q_rad, state->previous_action, feet_dst, cmd_frame_out))
        return false;
    return true;
}

/* =========================================================================
 * Local 50 Hz pose_program Player (pose, C1 Hermite spline, osc, hold,
 * early-settle + mid-step guard, and 0.4 s 4-leg link-loss stance plant)
 * ========================================================================= */

ainekio_v2_posture_class_t ainekio_v2_neural_pose_classify_stance(
    const float angles_deg[AINEKIO_V2_NEURAL_POSE_ACTIONS])
{
    if (!angles_deg) return AINEKIO_V2_POSTURE_STAND;
    const float rear_cr = 0.5f * (angles_deg[2] + angles_deg[5]);
    const float front_cr = 0.5f * (angles_deg[8] + angles_deg[11]);
    if (rear_cr > -22.0f && front_cr > -22.0f) return AINEKIO_V2_POSTURE_PRONE;
    if (rear_cr > -28.0f && (front_cr <= -35.0f || (front_cr - rear_cr) <= -20.0f))
        return AINEKIO_V2_POSTURE_SIT;
    if (rear_cr >= -48.0f && rear_cr <= -22.0f && front_cr >= -48.0f && front_cr <= -22.0f)
        return AINEKIO_V2_POSTURE_CROUCH;
    return AINEKIO_V2_POSTURE_STAND;
}

static uint8_t infer_support_mask(const ainekio_v2_neural_pose_manifold_t *m,
    const float angles_deg[12])
{
    float feet[4][3];
    if (!ainekio_v2_neural_pose_forward_deg(m, angles_deg, feet)) return 0xFU;
    float min_z = feet[0][2], max_z = feet[0][2];
    for (unsigned l = 1U; l < 4U; ++l) {
        if (feet[l][2] < min_z) min_z = feet[l][2];
        if (feet[l][2] > max_z) max_z = feet[l][2];
    }
    if (max_z - min_z <= 8.0f) return 0xFU;
    uint8_t mask = 0U;
    for (unsigned l = 0; l < 4U; ++l) {
        if ((feet[l][2] - min_z) <= 10.0f) mask |= (uint8_t)(1U << l);
    }
    return mask ? mask : 0xFU;
}

static void extract_live_angles_deg(const ainekio_v2_neural_pose_state_t *state,
    uint16_t usable_mask, const ainekio_v2_frame_t *measured, float out_deg[12])
{
    for (unsigned j = 0; j < 12U; ++j) {
        const bool usable = measured && ((usable_mask & (uint16_t)(1U << j)) != 0U) &&
                            isfinite(measured->position[j]);
        out_deg[j] = usable ? (measured->position[j] * 0.01f)
                            : (float)(state->cmd_q_rad[j] * NP_RAD2DEG);
    }
}

static void prepare_current_segment(ainekio_v2_neural_pose_state_t *state,
    uint16_t usable_mask, const ainekio_v2_frame_t *measured, double now_s)
{
    state->seg_started_s = now_s;
    state->settled_frames = 0U;
    state->prev_usable_mask = 0U;
    state->has_prev_cmd = false;
    extract_live_angles_deg(state, usable_mask, measured, state->live_start_deg);

    if (state->seg_index >= state->program.segment_count) return;
    const ainekio_pose_segment_t *seg = &state->program.segments[state->seg_index];
    float raw_deg[12];
    if (seg->kind == AINEKIO_POSE_SEGMENT_POSE || seg->kind == AINEKIO_POSE_SEGMENT_OSC) {
        for (unsigned j = 0; j < 12U; ++j) raw_deg[j] = (float)seg->target_cd[j] * 0.01f;
        (void)ainekio_v2_neural_pose_project_deg(&state->manifold, raw_deg,
            state->seg_end_deg, state->seg_end_foot);
    } else if (seg->kind == AINEKIO_POSE_SEGMENT_SPLINE && seg->knot_count >= 2U) {
        const unsigned last_k = (unsigned)seg->knot_offset + (unsigned)seg->knot_count - 1U;
        for (unsigned j = 0; j < 12U; ++j)
            raw_deg[j] = (float)state->program.knots[last_k].q_cd[j] * 0.01f;
        (void)ainekio_v2_neural_pose_project_deg(&state->manifold, raw_deg,
            state->seg_end_deg, state->seg_end_foot);
    } else {
        memcpy(state->seg_end_deg, state->hold_goal_deg, sizeof(state->seg_end_deg));
        memcpy(state->seg_end_foot, state->hold_goal_foot, sizeof(state->seg_end_foot));
    }
}

/* Evaluate goal_foot_norm directly from forward kinematics when closed & in
 * bounds, falling back to full manifold projection only if a spline chord
 * touches a 4-bar or travel limit. */
static void fast_goal_deg_and_foot(const ainekio_v2_neural_pose_manifold_t *m,
    const float raw_deg[12], float out_deg[12], float out_foot[12])
{
    bool all_inb_closed = true;
    double pts_all[4][3];
    for (unsigned leg = 0; leg < 4U; ++leg) {
        const double q[3] = {
            (double)raw_deg[3U * leg + 0U] * NP_DEG2RAD,
            (double)raw_deg[3U * leg + 1U] * NP_DEG2RAD,
            (double)raw_deg[3U * leg + 2U] * NP_DEG2RAD,
        };
        if (q[0] < m->low_rad[leg][0] || q[0] > m->high_rad[leg][0] ||
            q[1] < m->low_rad[leg][1] || q[1] > m->high_rad[leg][1] ||
            q[2] < m->low_rad[leg][2] || q[2] > m->high_rad[leg][2] ||
            !np_forward_leg(m, leg, q, pts_all[leg])) {
            all_inb_closed = false;
            break;
        }
    }
    if (all_inb_closed) {
        for (unsigned leg = 0; leg < 4U; ++leg) {
            for (unsigned j = 0; j < 3U; ++j) {
                out_deg[3U * leg + j] = raw_deg[3U * leg + j];
                out_foot[3U * leg + j] = (float)clampd(
                    (pts_all[leg][j] - m->origin_mm[leg][j]) / m->scale_mm[j], -1.0, 1.0);
            }
        }
        return;
    }
    (void)ainekio_v2_neural_pose_project_deg(m, raw_deg, out_deg, out_foot);
}

bool ainekio_v2_neural_pose_program_valid(const ainekio_pose_program_t *program)
{
    if (!program || program->segment_count == 0U ||
        program->segment_count > AINEKIO_POSE_PROGRAM_MAX_SEGMENTS ||
        program->knot_count > AINEKIO_POSE_PROGRAM_MAX_KNOTS)
        return false;
    for (unsigned s = 0; s < program->segment_count; ++s) {
        const ainekio_pose_segment_t *seg = &program->segments[s];
        if (seg->kind > AINEKIO_POSE_SEGMENT_HOLD) return false;
        if (seg->duration_ms < 20U || seg->duration_ms > 30000U) return false;
        if (seg->kind != AINEKIO_POSE_SEGMENT_HOLD &&
            (seg->speed_pct < 10U || seg->speed_pct > 100U)) return false;
        if (seg->kind != AINEKIO_POSE_SEGMENT_HOLD &&
            seg->kind != AINEKIO_POSE_SEGMENT_SPLINE &&
            (seg->support_mask == 0U || seg->support_mask > 0xFU))
            return false;
        if (seg->kind == AINEKIO_POSE_SEGMENT_SPLINE) {
            if (seg->knot_count < 2U ||
                (unsigned)seg->knot_offset + (unsigned)seg->knot_count > program->knot_count)
                return false;
            uint16_t prev_t = 0U;
            for (unsigned k = 0; k < seg->knot_count; ++k) {
                const ainekio_pose_knot_t *kn = &program->knots[seg->knot_offset + k];
                if (kn->support_mask == 0U || kn->support_mask > 0xFU) return false;
                if (k == 0U && kn->t_ms != 0U) return false;
                if (k > 0U && kn->t_ms <= prev_t) return false;
                prev_t = kn->t_ms;
            }
        } else if (seg->kind == AINEKIO_POSE_SEGMENT_OSC) {
            if (seg->osc_mask == 0U || seg->osc_mask > 0xFFFU ||
                seg->hz_milli < 100U || seg->hz_milli > 6000U ||
                seg->cycles_x100 < 10U || seg->cycles_x100 > 5000U)
                return false;
        }
    }
    return true;
}

bool ainekio_v2_neural_pose_program_start(
    ainekio_v2_neural_pose_state_t *state,
    const ainekio_pose_program_t *program,
    const ainekio_v2_frame_t *initial_frame,
    uint16_t usable_mask,
    const ainekio_v2_frame_t *measured,
    double now_s,
    bool preserve_stream)
{
    if (!state || !state->manifold.valid || !ainekio_v2_neural_pose_program_valid(program) ||
        !isfinite(now_s) || now_s < 0.0)
        return false;

    const bool can_preserve = preserve_stream && state->history_initialized && state->count > 0U;
    if (!can_preserve) {
        if (!initial_frame) return false;
        state->count = 0U;
        state->history_initialized = false;
        state->last_time_s = 0.0;
        float init_raw_deg[12];
        for (unsigned j = 0; j < 12U; ++j) {
            const bool usable = measured && ((usable_mask & (uint16_t)(1U << j)) != 0U) &&
                                isfinite(measured->position[j]);
            init_raw_deg[j] = usable ? (measured->position[j] * 0.01f)
                                     : (initial_frame->position[j] * 0.01f);
        }
        float init_proj_deg[12];
        if (!ainekio_v2_neural_pose_project_deg(&state->manifold, init_raw_deg,
                init_proj_deg, state->previous_action))
            return false;
        for (unsigned j = 0; j < 12U; ++j) {
            state->cmd_q_rad[j] = (double)init_proj_deg[j] * NP_DEG2RAD;
            state->hold_goal_deg[j] = init_proj_deg[j];
            state->hold_goal_foot[j] = state->previous_action[j];
        }
        state->hold_support_mask = infer_support_mask(&state->manifold, init_proj_deg);
    } else {
        float cur_cmd_deg[12];
        for (unsigned j = 0; j < 12U; ++j)
            cur_cmd_deg[j] = (float)(state->cmd_q_rad[j] * NP_RAD2DEG);
        (void)ainekio_v2_neural_pose_project_deg(&state->manifold, cur_cmd_deg,
            state->hold_goal_deg, state->hold_goal_foot);
        state->hold_support_mask = state->active_support_mask ? state->active_support_mask : 0xFU;
    }

    state->program = *program;
    state->seg_index = 0U;
    state->active_support_mask = state->hold_support_mask;
    state->link_loss_settling = false;
    state->program_active = true;
    prepare_current_segment(state, usable_mask, measured, now_s);
    return true;
}

bool ainekio_v2_neural_pose_program_link_loss(
    ainekio_v2_neural_pose_state_t *state,
    double now_s)
{
    if (!state || !state->program_active || !state->manifold.valid) return false;
    if (state->link_loss_settling) return true;
    if ((state->active_support_mask & 0xFU) == 0xFU) {
        state->program_active = false;
        return false;
    }
    float cur_deg[12];
    for (unsigned j = 0; j < 12U; ++j) {
        cur_deg[j] = (float)(state->cmd_q_rad[j] * NP_RAD2DEG);
    }
    const ainekio_v2_posture_class_t cls = ainekio_v2_neural_pose_classify_stance(cur_deg);
    const float *anchor = np_stand_deg;
    if (cls == AINEKIO_V2_POSTURE_SIT) anchor = np_sit_deg;
    else if (cls == AINEKIO_V2_POSTURE_CROUCH) anchor = np_crouch_deg;
    else if (cls == AINEKIO_V2_POSTURE_PRONE) anchor = np_rest_deg;

    memset(&state->program, 0, sizeof(state->program));
    state->program.segment_count = 1U;
    ainekio_pose_segment_t *seg = &state->program.segments[0];
    seg->kind = AINEKIO_POSE_SEGMENT_POSE;
    seg->support_mask = 0xFU;
    seg->speed_pct = 65U;
    seg->flags = (cls == AINEKIO_V2_POSTURE_STAND) ? AINEKIO_POSE_FLAG_STAND : 0U;
    seg->duration_ms = 400U;
    for (unsigned j = 0; j < 12U; ++j) {
        seg->target_cd[j] = (int16_t)lroundf(anchor[j] * 100.0f);
    }
    state->seg_index = 0U;
    state->link_loss_settling = true;
    prepare_current_segment(state, 0U, NULL, now_s);
    return true;
}

static void sample_current_segment(const ainekio_v2_neural_pose_state_t *state,
    double elapsed_s, float goal_deg[12], float goal_foot[12],
    uint8_t *support_out, float *speed_scale_out)
{
    const ainekio_pose_segment_t *seg = &state->program.segments[state->seg_index];
    if (seg->kind == AINEKIO_POSE_SEGMENT_POSE) {
        memcpy(goal_deg, state->seg_end_deg, sizeof(float) * 12U);
        memcpy(goal_foot, state->seg_end_foot, sizeof(float) * 12U);
        *support_out = seg->support_mask & 0xFU;
        *speed_scale_out = clampf((float)seg->speed_pct * 0.01f, 0.1f, 1.0f);
        return;
    }
    if (seg->kind == AINEKIO_POSE_SEGMENT_SPLINE) {
        const unsigned k0_base = seg->knot_offset;
        const unsigned k_cnt = seg->knot_count;
        const ainekio_pose_knot_t *knots = &state->program.knots[k0_base];
        const float elapsed_ms = (float)(elapsed_s * 1000.0);
        *speed_scale_out = clampf((float)seg->speed_pct * 0.01f, 0.1f, 1.0f);
        if (elapsed_ms <= (float)knots[0].t_ms) {
            float raw[12];
            for (unsigned j = 0; j < 12U; ++j) raw[j] = (float)knots[0].q_cd[j] * 0.01f;
            fast_goal_deg_and_foot(&state->manifold, raw, goal_deg, goal_foot);
            *support_out = knots[0].support_mask & 0xFU;
            return;
        }
        if (elapsed_ms >= (float)knots[k_cnt - 1U].t_ms) {
            memcpy(goal_deg, state->seg_end_deg, sizeof(float) * 12U);
            memcpy(goal_foot, state->seg_end_foot, sizeof(float) * 12U);
            *support_out = knots[k_cnt - 1U].support_mask & 0xFU;
            return;
        }
        unsigned iv = 0U;
        for (unsigned k = 0; k + 1U < k_cnt; ++k) {
            if (elapsed_ms < (float)knots[k + 1U].t_ms) {
                iv = k;
                break;
            }
        }
        const float t0 = (float)knots[iv].t_ms;
        const float t1 = (float)knots[iv + 1U].t_ms;
        const float dt_ms = t1 - t0;
        const float dt_s = dt_ms * 0.001f;
        const float u = clampf((elapsed_ms - t0) / dt_ms, 0.0f, 1.0f);
        const float u2 = u * u;
        const float u3 = u2 * u;
        const float h00 = 2.0f * u3 - 3.0f * u2 + 1.0f;
        const float h10 = u3 - 2.0f * u2 + u;
        const float h01 = -2.0f * u3 + 3.0f * u2;
        const float h11 = u3 - u2;
        float raw[12];
        for (unsigned j = 0; j < 12U; ++j) {
            const float q0 = (float)knots[iv].q_cd[j] * 0.01f;
            const float q1 = (float)knots[iv + 1U].q_cd[j] * 0.01f;
            const float m0 = (float)knots[iv].m_dps_x10[j] * 0.1f;
            const float m1 = (float)knots[iv + 1U].m_dps_x10[j] * 0.1f;
            raw[j] = h00 * q0 + h10 * dt_s * m0 + h01 * q1 + h11 * dt_s * m1;
        }
        fast_goal_deg_and_foot(&state->manifold, raw, goal_deg, goal_foot);
        *support_out = knots[iv].support_mask & 0xFU;
        return;
    }
    if (seg->kind == AINEKIO_POSE_SEGMENT_OSC) {
        const float hz = (float)seg->hz_milli * 0.001f;
        const float cycles = (float)seg->cycles_x100 * 0.01f;
        const float osc_dur = cycles / hz;
        const float el_f = (float)elapsed_s;
        *support_out = seg->support_mask & 0xFU;
        *speed_scale_out = clampf((float)seg->speed_pct * 0.01f, 0.1f, 1.0f);
        if (el_f < osc_dur) {
            float cand[12];
            const float s_val = sinf(NP_TWO_PI_F * hz * el_f);
            for (unsigned j = 0; j < 12U; ++j) {
                const float base = (float)seg->base_cd[j] * 0.01f;
                if ((seg->osc_mask & (uint16_t)(1U << j)) != 0U) {
                    const float amp = (float)seg->amp_cd[j] * 0.01f;
                    cand[j] = base + amp * s_val;
                } else {
                    cand[j] = base;
                }
            }
            (void)ainekio_v2_neural_pose_project_deg(&state->manifold, cand, goal_deg, goal_foot);
        } else {
            memcpy(goal_deg, state->seg_end_deg, sizeof(float) * 12U);
            memcpy(goal_foot, state->seg_end_foot, sizeof(float) * 12U);
        }
        return;
    }
    /* HOLD */
    memcpy(goal_deg, state->hold_goal_deg, sizeof(float) * 12U);
    memcpy(goal_foot, state->hold_goal_foot, sizeof(float) * 12U);
    *support_out = state->hold_support_mask ? state->hold_support_mask : 0xFU;
    *speed_scale_out = 0.5f;
}

static bool gyro_settled(bool imu_ok, const float gyro_rad_s[3])
{
    if (!imu_ok || !gyro_rad_s) return true;
    if (!isfinite(gyro_rad_s[0]) || !isfinite(gyro_rad_s[1]) || !isfinite(gyro_rad_s[2]))
        return true;
    const float n2 = gyro_rad_s[0] * gyro_rad_s[0] +
                     gyro_rad_s[1] * gyro_rad_s[1] +
                     gyro_rad_s[2] * gyro_rad_s[2];
    return sqrtf(n2) <= 0.44f;
}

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
    bool *program_done_out)
{
    if (!state || !model || !cmd_frame_out || !program_done_out) return false;
    *program_done_out = false;
    if (!state->program_active || state->seg_index >= state->program.segment_count) {
        state->program_active = false;
        *program_done_out = true;
        return true;
    }

    const ainekio_pose_segment_t *seg = &state->program.segments[state->seg_index];
    const double elapsed = (now_s > state->seg_started_s) ? (now_s - state->seg_started_s) : 0.0;

    float goal_deg[12], goal_foot[12];
    uint8_t sup_mask = 0xFU;
    float spd_scale = 0.5f;
    sample_current_segment(state, elapsed, goal_deg, goal_foot, &sup_mask, &spd_scale);
    state->active_support_mask = sup_mask;

    if (!ainekio_v2_neural_pose_step(state, model, now_s, measured, usable_mask,
            imu_ok, orientation_wxyz, gyro_rad_s, accel_m_s2,
            goal_deg, goal_foot, sup_mask, spd_scale, cmd_frame_out, NULL))
        return false;

    /* Evaluate exact segment completion & early-settle / mid-step criteria
     * matching experiments/freestyle/neural_pose/executor.py. */
    const double dur_s = (double)seg->duration_ms * 0.001;
    const bool is_terminal_motion = (state->seg_index + 1U == state->program.segment_count);
    bool seg_done = false;

    if (state->link_loss_settling) {
        /* Smooth 0.4 s link-loss plant runs strictly for its bounded 400 ms budget. */
        seg_done = (elapsed >= dur_s);
    } else if (seg->kind == AINEKIO_POSE_SEGMENT_HOLD || seg->kind == AINEKIO_POSE_SEGMENT_OSC) {
        seg_done = (elapsed >= dur_s);
    } else if (seg->kind == AINEKIO_POSE_SEGMENT_SPLINE) {
        const bool settle_end = (seg->flags & AINEKIO_POSE_FLAG_SETTLE) != 0U;
        if (!settle_end) {
            seg_done = (elapsed >= dur_s);
        } else if (elapsed >= dur_s) {
            const uint8_t end_sup =
                state->program.knots[seg->knot_offset + seg->knot_count - 1U].support_mask & 0xFU;
            const bool tight_end = ((seg->flags & AINEKIO_POSE_FLAG_STAND) != 0U) ||
                                   (is_terminal_motion && end_sup == 0xFU);
            const double max_total_s = dur_s + (tight_end ? 0.65 : 0.20);
            unsigned n_errs = 0U;
            float max_err = 0.f, sum_err = 0.f;
            for (unsigned j = 0; j < 12U; ++j) {
                if (measured && ((usable_mask & (uint16_t)(1U << j)) != 0U) &&
                    isfinite(measured->position[j])) {
                    const float e = fabsf(measured->position[j] * 0.01f - state->seg_end_deg[j]);
                    if (e > max_err) max_err = e;
                    sum_err += e;
                    ++n_errs;
                }
            }
            if (n_errs > 0U &&
                max_err <= (tight_end ? 5.5f : 9.0f) &&
                (sum_err / (float)n_errs) <= (tight_end ? 3.0f : 5.0f) &&
                gyro_settled(imu_ok, gyro_rad_s)) {
                ++state->settled_frames;
                if (state->settled_frames >= 2U) seg_done = true;
            } else {
                state->settled_frames = 0U;
            }
            if (elapsed >= max_total_s) seg_done = true;
        }
    } else if (seg->kind == AINEKIO_POSE_SEGMENT_POSE) {
        float cmd_deg_now[12];
        float cmd_step_max = 0.f;
        for (unsigned j = 0; j < 12U; ++j) {
            cmd_deg_now[j] = (float)(state->cmd_q_rad[j] * NP_RAD2DEG);
            if (state->has_prev_cmd) {
                const float ds = fabsf(cmd_deg_now[j] - state->prev_cmd_deg[j]);
                if (ds > cmd_step_max) cmd_step_max = ds;
            }
            state->prev_cmd_deg[j] = cmd_deg_now[j];
        }
        state->has_prev_cmd = true;

        float max_stand_diff = 0.f;
        float max_live_delta = 0.f;
        uint16_t active_set = 0U;
        for (unsigned j = 0; j < 12U; ++j) {
            const float sd = fabsf(state->seg_end_deg[j] - state->manifold.stand_ref_deg[j]);
            if (sd > max_stand_diff) max_stand_diff = sd;
            const float ld = fabsf(state->seg_end_deg[j] - state->live_start_deg[j]);
            if (ld > max_live_delta) max_live_delta = ld;
            if (ld > 2.0f) active_set |= (uint16_t)(1U << j);
        }
        const bool is_stand_op = ((seg->flags & AINEKIO_POSE_FLAG_STAND) != 0U) ||
                                 (max_stand_diff <= 1.5f);
        const bool tight_terminal = is_stand_op || (is_terminal_motion && (sup_mask == 0xFU));
        const bool large_excursion = ((seg->flags & AINEKIO_POSE_FLAG_FROM_NONSTANDING) != 0U) ||
                                     (max_live_delta > 45.0f);
        const float host_slew = NP_MOTOR_NO_LOAD_DEG_S_F * clampf(spd_scale, 0.25f, 1.0f);
        const float base_min_s = large_excursion
            ? (is_stand_op ? 0.85f : (tight_terminal ? 0.50f : 0.45f))
            : (is_stand_op ? 0.35f : (tight_terminal ? 0.24f : 0.18f));
        const float slew_min_s = max_live_delta / host_slew +
            ((is_stand_op && large_excursion) ? 0.24f : 0.08f);
        const double min_settle_s = (double)fmaxf(base_min_s, slew_min_s);
        const float max_stance_tol = is_stand_op ? 5.0f : (tight_terminal ? 6.0f : 13.0f);
        const float mean_tol = is_stand_op ? 2.5f : (tight_terminal ? 3.5f : 7.0f);
        const float max_step_tol = tight_terminal ? 0.6f : 1.2f;
        const uint8_t req_frames = is_stand_op ? 4U : (tight_terminal ? 3U : 2U);
        const double max_budget_s = tight_terminal ? (double)fmaxf((float)dur_s + 2.2f, 4.4f) : dur_s;

        unsigned n_usable = 0U, n_active_errs = 0U, n_all_steps = 0U, n_active_steps = 0U;
        unsigned n_free = 0U, n_stance = 0U, n_sh = 0U;
        float sum_usable_err = 0.f, sum_active_err = 0.f;
        float max_free_err = 0.f, max_stance_err = 0.f, max_sh_err = 0.f;
        float max_all_step = 0.f, max_active_step = 0.f, max_cmd_meas_gap = 0.f;
        uint16_t curr_usable_mask = 0U;
        float curr_usable_vals[12] = {0};

        for (unsigned j = 0; j < 12U; ++j) {
            if (measured && ((usable_mask & (uint16_t)(1U << j)) != 0U) &&
                isfinite(measured->position[j])) {
                const float val = measured->position[j] * 0.01f;
                curr_usable_mask |= (uint16_t)(1U << j);
                curr_usable_vals[j] = val;
                const float err_i = fabsf(val - state->seg_end_deg[j]);
                ++n_usable;
                sum_usable_err += err_i;
                const float gap = fabsf(cmd_deg_now[j] - val);
                if (gap > max_cmd_meas_gap) max_cmd_meas_gap = gap;

                if ((state->prev_usable_mask & (uint16_t)(1U << j)) != 0U) {
                    const float st = fabsf(val - state->prev_usable_deg[j]);
                    if (st > max_all_step) max_all_step = st;
                    ++n_all_steps;
                    if (active_set == 0U || ((active_set & (uint16_t)(1U << j)) != 0U)) {
                        if (st > max_active_step) max_active_step = st;
                        ++n_active_steps;
                    }
                }
                if ((j % 3U) == 0U) {
                    if (err_i > max_sh_err) max_sh_err = err_i;
                    ++n_sh;
                }
                if (((sup_mask >> (j / 3U)) & 1U) == 0U) {
                    if (err_i > max_free_err) max_free_err = err_i;
                    ++n_free;
                } else {
                    if (err_i > max_stance_err) max_stance_err = err_i;
                    ++n_stance;
                }
                if (active_set == 0U || ((active_set & (uint16_t)(1U << j)) != 0U)) {
                    sum_active_err += err_i;
                    ++n_active_errs;
                }
            }
        }
        const bool had_prev = (state->prev_usable_mask != 0U);
        state->prev_usable_mask = curr_usable_mask;
        memcpy(state->prev_usable_deg, curr_usable_vals, sizeof(curr_usable_vals));

        if (elapsed >= min_settle_s && had_prev && n_usable >= 6U) {
            const float mean_err = (n_active_errs > 0U)
                ? (sum_active_err / (float)n_active_errs)
                : (sum_usable_err / (float)n_usable);
            bool stand_cmd_ok = true;
            if (is_stand_op) {
                float max_cmd_err = 0.f, max_sh_cmd_err = 0.f;
                for (unsigned j = 0; j < 12U; ++j) {
                    const float ce = fabsf(cmd_deg_now[j] - state->seg_end_deg[j]);
                    if (ce > max_cmd_err) max_cmd_err = ce;
                    if ((j % 3U) == 0U && ce > max_sh_cmd_err) max_sh_cmd_err = ce;
                }
                stand_cmd_ok = (max_cmd_err <= 5.0f) && (max_sh_cmd_err <= 3.5f) &&
                               (n_sh == 0U || max_sh_err <= 3.5f);
            }
            const bool cmd_steady_ok = (!tight_terminal) ||
                                       (cmd_step_max <= max_step_tol && max_cmd_meas_gap <= 4.5f);
            const bool step_ok = tight_terminal
                ? (n_all_steps == 0U || max_all_step <= max_step_tol)
                : (n_active_steps == 0U || max_active_step <= max_step_tol);
            const bool settled_now =
                (n_free == 0U || max_free_err <= 5.5f) &&
                (n_stance == 0U || max_stance_err <= max_stance_tol) &&
                (mean_err <= mean_tol) &&
                step_ok &&
                stand_cmd_ok &&
                cmd_steady_ok &&
                gyro_settled(imu_ok, gyro_rad_s);
            if (settled_now) {
                ++state->settled_frames;
                if (state->settled_frames >= req_frames) seg_done = true;
            } else {
                state->settled_frames = 0U;
            }
        } else {
            state->settled_frames = 0U;
        }

        if (!seg_done && elapsed >= dur_s) {
            float max_cmd_goal_err = 0.f;
            for (unsigned j = 0; j < 12U; ++j) {
                const float ce = fabsf(cmd_deg_now[j] - state->seg_end_deg[j]);
                if (ce > max_cmd_goal_err) max_cmd_goal_err = ce;
            }
            const bool mid_step_active = tight_terminal && (
                max_cmd_goal_err > 5.5f ||
                (max_cmd_meas_gap > 4.5f &&
                 (cmd_step_max > 0.35f || (n_all_steps > 0U && max_all_step > 0.35f))));
            const double effective_budget_s = mid_step_active ? (max_budget_s + 2.6) : max_budget_s;
            if (!tight_terminal ||
                ((n_stance == 0U || max_stance_err <= 5.5f) &&
                 max_cmd_meas_gap <= 4.5f && max_cmd_goal_err <= 5.5f) ||
                elapsed >= effective_budget_s) {
                seg_done = true;
            }
        }
    }

    if (seg_done) {
        if (seg->kind != AINEKIO_POSE_SEGMENT_HOLD) {
            memcpy(state->hold_goal_deg, state->seg_end_deg, sizeof(state->hold_goal_deg));
            memcpy(state->hold_goal_foot, state->seg_end_foot, sizeof(state->hold_goal_foot));
            state->hold_support_mask = (seg->kind == AINEKIO_POSE_SEGMENT_SPLINE)
                ? (state->program.knots[seg->knot_offset + seg->knot_count - 1U].support_mask & 0xFU)
                : (seg->support_mask & 0xFU);
            state->active_support_mask = state->hold_support_mask;
        }
        ++state->seg_index;
        if (state->seg_index >= state->program.segment_count) {
            state->program_active = false;
            state->link_loss_settling = false;
            *program_done_out = true;
        } else {
            prepare_current_segment(state, usable_mask, measured, now_s);
        }
    }
    return true;
}
