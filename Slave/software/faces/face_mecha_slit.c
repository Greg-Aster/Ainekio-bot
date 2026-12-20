#include "ainekio/face.h"
#include "face_internal.h"
#include <math.h>
#include <string.h>

/* Mecha Dual-Slit procedural skin (320x170 RGB565).
 * Chamfered armored dual-optic visor plates with angular brow/shutter
 * kinematics, outer tactical armor rails & corner HUD ticks, geometric status
 * accents, and a horizontal multi-harmonic voice-oscilloscope bar when talking.
 * Zero heap, < 512 B stack, strict 1px clear border across all 59 expressions. */

static const float MECHA_PI = 3.141592654F;
static const float MECHA_TAU = 6.283185307F;

typedef struct {
    float r, g, b;
} mecha_rgb_t;

typedef struct {
    uint16_t *pixels;
    mecha_rgb_t col;
    float halo_w, halo_inv, halo_str, light;
} mecha_canvas_t;

static float clamp01(float v) { return v < 0.0F ? 0.0F : (v > 1.0F ? 1.0F : v); }
static float ease(float t) { t = clamp01(t); return t * t * (3.0F - 2.0F * t); }
static float blink_curve(float t, float start, float end)
{
    if (t <= start || t >= end) return 1.0F;
    return ease(fabsf(2.0F * (t - start) / (end - start) - 1.0F));
}

static mecha_rgb_t unpack_hex(uint32_t hex)
{
    return (mecha_rgb_t){
        .r = (float)((hex >> 16) & 255U) / 255.0F,
        .g = (float)((hex >> 8) & 255U) / 255.0F,
        .b = (float)(hex & 255U) / 255.0F,
    };
}

static void blend_sdf(const mecha_canvas_t *c, int x, int y, float edge, float core_boost)
{
    if (x <= 1 || x >= AINEKIO_FACE_WIDTH - 2 || y <= 1 || y >= AINEKIO_FACE_HEIGHT - 2) return;
    if (edge >= c->halo_w) return;
    const float scan = (y & 1) ? 0.90F : 1.0F;
    const float h = clamp01(1.0F - (edge > 0.0F ? edge : 0.0F) * c->halo_inv);
    const float cov = clamp01(0.82F - edge);
    const float core = clamp01(-edge - 0.30F) * (0.90F * core_boost);
    const float glow = (cov + h * h * c->halo_str) * c->light * scan;
    const float white = core * c->light * scan;
    const unsigned r = (unsigned)(clamp01(c->col.r * glow + 0.96F * white) * 31.0F + 0.5F);
    const unsigned g = (unsigned)(clamp01(c->col.g * glow + 0.98F * white) * 63.0F + 0.5F);
    const unsigned b = (unsigned)(clamp01(c->col.b * glow + 0.99F * white) * 31.0F + 0.5F);
    uint16_t *p = &c->pixels[y * AINEKIO_FACE_WIDTH + x];
    const unsigned pr = (*p >> 11) & 31U;
    const unsigned pg = (*p >> 5) & 63U;
    const unsigned pb = *p & 31U;
    *p = (uint16_t)(((r > pr ? r : pr) << 11) | ((g > pg ? g : pg) << 5) | (b > pb ? b : pb));
}

static void mecha_seg(const mecha_canvas_t *c, float ax, float ay, float bx, float by,
                      float radius, float core_boost)
{
    const float pad = radius + c->halo_w;
    const float dx = bx - ax, dy = by - ay, len2 = dx * dx + dy * dy;
    const float inv = len2 > 1e-6F ? 1.0F / len2 : 0.0F;
    const float pad2 = pad * pad;
    int x0 = (int)floorf(fminf(ax, bx) - pad);
    int x1 = (int)ceilf(fmaxf(ax, bx) + pad);
    int y0 = (int)floorf(fminf(ay, by) - pad);
    int y1 = (int)ceilf(fmaxf(ay, by) + pad);
    if (x0 < 2) x0 = 2;
    if (x1 > AINEKIO_FACE_WIDTH - 3) x1 = AINEKIO_FACE_WIDTH - 3;
    if (y0 < 2) y0 = 2;
    if (y1 > AINEKIO_FACE_HEIGHT - 3) y1 = AINEKIO_FACE_HEIGHT - 3;
    for (int y = y0; y <= y1; ++y) {
        for (int x = x0; x <= x1; ++x) {
            const float u = clamp01((((float)x - ax) * dx + ((float)y - ay) * dy) * inv);
            const float px = (float)x - ax - u * dx;
            const float py = (float)y - ay - u * dy;
            const float d2 = px * px + py * py;
            if (d2 <= pad2) {
                blend_sdf(c, x, y, sqrtf(d2) - radius, core_boost);
            }
        }
    }
}

/* Solid armored chamfered visor plate centered at (cx, cy).
 * side = +1.0 for left eye, -1.0 for right eye so inward/outward slopes mirror.
 * top_rake / bot_rake tilt the upper and lower armor shutters (+ = inner lower). */
static void draw_visor_plate(const mecha_canvas_t *c, float cx, float cy, float side,
                             float half_w, float half_h, float chamfer,
                             float top_rake, float bot_rake, float slit_dx, bool hollow)
{
    const float max_rake = fmaxf(fabsf(top_rake), fabsf(bot_rake));
    const float pad = c->halo_w + max_rake + 4.0F;
    int x0 = (int)floorf(cx - half_w - pad);
    int x1 = (int)ceilf(cx + half_w + pad);
    int y0 = (int)floorf(cy - half_h - pad);
    int y1 = (int)ceilf(cy + half_h + pad);
    if (x0 < 2) x0 = 2;
    if (x1 > AINEKIO_FACE_WIDTH - 3) x1 = AINEKIO_FACE_WIDTH - 3;
    if (y0 < 2) y0 = 2;
    if (y1 > AINEKIO_FACE_HEIGHT - 3) y1 = AINEKIO_FACE_HEIGHT - 3;

    for (int y = y0; y <= y1; ++y) {
        const float dy = (float)y - cy;
        for (int x = x0; x <= x1; ++x) {
            const float dx = (float)x - cx;
            /* Positive ix points inward toward the nose bridge (x=160). */
            const float ix = dx * side;
            const float nx = ix / (half_w > 1.0F ? half_w : 1.0F);
            const float y_top = -half_h + top_rake * nx;
            const float y_bot = half_h + bot_rake * nx;
            const float d_left = -half_w - dx;
            const float d_right = dx - half_w;
            const float d_x = d_left > d_right ? d_left : d_right;
            const float d_top = y_top - dy;
            const float d_bot = dy - y_bot;
            const float d_y = d_top > d_bot ? d_top : d_bot;
            /* 45-degree chamfer across all four corners. */
            const float local_h = 0.5F * (y_bot - y_top);
            const float local_cy = 0.5F * (y_top + y_bot);
            const float d_chamfer = (fabsf(dx) - (half_w - chamfer) +
                                     fabsf(dy - local_cy) - (local_h - chamfer)) * 0.70710678F;
            float sd = d_x > d_y ? d_x : d_y;
            if (chamfer > 0.0F && d_chamfer > sd) sd = d_chamfer;

            if (hollow) {
                /* Octagonal tactical reticle ring + center targeting pip. */
                const float ring_sd = fabsf(sd + 1.8F) - 1.8F;
                const float pip_d = sqrtf((dx - slit_dx) * (dx - slit_dx) + dy * dy) - 2.6F;
                const float d = ring_sd < pip_d ? ring_sd : pip_d;
                blend_sdf(c, x, y, d, 1.0F);
            } else {
                /* Solid luminous mecha optic plate with crisp inner pupil notch. */
                float core_boost = 1.0F;
                if (sd < -1.0F && half_h > 4.5F) {
                    const float pdx = fabsf(dx - slit_dx);
                    if (pdx < 3.2F && fabsf(dy - local_cy) < local_h * 0.62F) {
                        core_boost = 1.35F; /* Bright targeting core filament */
                    } else if (pdx >= 3.2F && pdx < 5.6F && fabsf(dy - local_cy) < local_h * 0.58F) {
                        /* Subtle vertical pupil-iris notch separation inside plate. */
                        sd = -0.55F;
                        core_boost = 0.25F;
                    }
                }
                blend_sdf(c, x, y, sd, core_boost);
            }
        }
    }
}

static void draw_mecha_eye(const mecha_canvas_t *c, enum ainekio_eye_kind kind,
                           float cx, float cy, float side, float open,
                           float gaze_dx, float anim_phase)
{
    if (open < 0.14F) {
        /* Closed armored shutter seam with outer mechanical latch ticks. */
        mecha_seg(c, cx - 36.0F, cy, cx + 36.0F, cy, 1.6F, 1.0F);
        mecha_seg(c, cx - 36.0F * side, cy - 3.5F, cx - 30.0F * side, cy, 1.3F, 0.85F);
        return;
    }

    const float slit_dx = fmaxf(-16.0F, fminf(16.0F, gaze_dx * 0.85F));

    switch (kind) {
    case EYE_DOT:
        /* Iconic Gundam/tactical raked chamfered visor plate. */
        draw_visor_plate(c, cx, cy, side, 36.0F, 12.5F * open, 8.0F * open,
                         3.8F, 1.6F, slit_dx, false);
        break;
    case EYE_FLAT:
        draw_visor_plate(c, cx, cy, side, 35.0F, 2.4F, 2.0F, 0.0F, 0.0F, slit_dx, false);
        break;
    case EYE_SLANT:
        /* Aggressive combat V-raked visor blade + upper brow armor slash. */
        draw_visor_plate(c, cx, cy + 1.5F, side, 37.0F, 9.5F * open, 6.5F * open,
                         10.5F, 3.5F, slit_dx, false);
        mecha_seg(c, cx - 35.0F * side, cy - 19.0F, cx + 32.0F * side, cy - 4.0F, 1.4F, 0.85F);
        break;
    case EYE_SAD:
        draw_visor_plate(c, cx, cy + 3.0F, side, 35.0F, 10.5F * open, 7.0F * open,
                         -8.5F, -2.5F, slit_dx, false);
        mecha_seg(c, cx - 32.0F * side, cy - 9.0F, cx + 28.0F * side, cy - 19.0F, 1.3F, 0.80F);
        break;
    case EYE_CHEER: {
        /* Angular 3-segment chamfered happy visor arch (^). */
        const float h = 13.0F * open;
        mecha_seg(c, cx - 33.0F, cy + 7.0F, cx - 14.0F, cy - h + 3.0F, 2.8F, 1.05F);
        mecha_seg(c, cx - 14.0F, cy - h + 3.0F, cx + 14.0F, cy - h + 3.0F, 3.0F, 1.10F);
        mecha_seg(c, cx + 14.0F, cy - h + 3.0F, cx + 33.0F, cy + 7.0F, 2.8F, 1.05F);
        mecha_seg(c, cx - 20.0F, cy + 9.0F, cx + 20.0F, cy + 9.0F, 1.3F, 0.75F);
        break;
    }
    case EYE_RING:
        draw_visor_plate(c, cx, cy, side, 32.0F, 17.5F * open, 9.0F * open,
                         1.5F, 0.5F, slit_dx, true);
        /* 4 cardinal lock-on ticks outside the octagonal reticle. */
        mecha_seg(c, cx, cy - 22.0F * open, cx, cy - 17.0F * open, 1.3F, 0.9F);
        mecha_seg(c, cx, cy + 17.0F * open, cx, cy + 22.0F * open, 1.3F, 0.9F);
        mecha_seg(c, cx - 37.0F, cy, cx - 32.0F, cy, 1.3F, 0.9F);
        mecha_seg(c, cx + 32.0F, cy, cx + 37.0F, cy, 1.3F, 0.9F);
        break;
    case EYE_CHEVRON: {
        /* Twin stacked supersonic thrust chevrons (>> / <<). */
        const float h = 14.0F * open;
        for (int k = 0; k < 2; ++k) {
            const float ox = ((float)k * 14.0F - 7.0F) * side;
            const float r = k == 1 ? 2.6F : 1.9F;
            mecha_seg(c, cx + ox - 13.0F * side, cy - h, cx + ox + 8.0F * side, cy, r, 1.0F);
            mecha_seg(c, cx + ox + 8.0F * side, cy, cx + ox - 13.0F * side, cy + h, r, 1.0F);
        }
        break;
    }
    case EYE_CROSS: {
        const float h = 14.5F * open;
        mecha_seg(c, cx - 18.0F, cy - h, cx + 18.0F, cy + h, 2.6F, 1.05F);
        mecha_seg(c, cx + 18.0F, cy - h, cx - 18.0F, cy + h, 2.6F, 1.05F);
        /* Fault corner brackets. */
        mecha_seg(c, cx - 28.0F, cy - h - 2.0F, cx - 28.0F, cy - h + 6.0F, 1.2F, 0.8F);
        mecha_seg(c, cx + 28.0F, cy + h - 6.0F, cx + 28.0F, cy + h + 2.0F, 1.2F, 0.8F);
        break;
    }
    case EYE_HEART: {
        /* Faceted 6-segment low-poly crystal cyber-heart. */
        const float h = open;
        const float pts[7][2] = {
            {0.0F, 17.0F * h}, {-22.0F, -2.0F * h}, {-19.0F, -14.0F * h},
            {-8.0F, -17.0F * h}, {0.0F, -8.0F * h}, {8.0F, -17.0F * h}, {19.0F, -14.0F * h}
        };
        for (int i = 0; i < 6; ++i)
            mecha_seg(c, cx + pts[i][0], cy + pts[i][1], cx + pts[i + 1][0], cy + pts[i + 1][1], 2.4F, 1.05F);
        mecha_seg(c, cx + 19.0F, cy - 14.0F * h, cx + 22.0F, cy - 2.0F * h, 2.4F, 1.05F);
        mecha_seg(c, cx + 22.0F, cy - 2.0F * h, cx, cy + 17.0F * h, 2.4F, 1.05F);
        break;
    }
    case EYE_STAR: {
        /* 4-point mecha burst flare + inner 45-deg diamond facet. */
        const float pulse = 1.0F + 0.10F * sinf(MECHA_TAU * anim_phase);
        const float rx = 26.0F * pulse, ry = 19.0F * open * pulse;
        mecha_seg(c, cx - rx, cy, cx + rx, cy, 2.4F, 1.15F);
        mecha_seg(c, cx, cy - ry, cx, cy + ry, 2.4F, 1.15F);
        const float dx = 10.5F * pulse, dy = 9.5F * open * pulse;
        mecha_seg(c, cx, cy - dy, cx + dx, cy, 1.8F, 1.0F);
        mecha_seg(c, cx + dx, cy, cx, cy + dy, 1.8F, 1.0F);
        mecha_seg(c, cx, cy + dy, cx - dx, cy, 1.8F, 1.0F);
        mecha_seg(c, cx - dx, cy, cx, cy - dy, 1.8F, 1.0F);
        break;
    }
    case EYE_SPIRAL: {
        /* Counter-rotating nested diamond/octagon cyber-vortex rings. */
        for (int ring = 0; ring < 3; ++ring) {
            const float r = (7.0F + (float)ring * 7.5F);
            const float dir = (ring & 1) ? -1.0F : 1.0F;
            const float a0 = dir * MECHA_TAU * anim_phase + (float)ring * 0.55F;
            for (int s = 0; s < 5; ++s) {
                const float p0 = a0 + (float)s * (MECHA_TAU / 6.0F);
                const float p1 = a0 + (float)(s + 1) * (MECHA_TAU / 6.0F);
                mecha_seg(c, cx + r * 1.2F * cosf(p0), cy + r * open * sinf(p0),
                          cx + r * 1.2F * cosf(p1), cy + r * open * sinf(p1), 1.6F, 1.0F);
            }
        }
        break;
    }
    }
}

typedef struct { float at, x, y, tilt, right_open; } mecha_thought_t;
static void mecha_thought(float t, float *x, float *y, float *tilt, float *right_open)
{
    static const mecha_thought_t keys[] = {
        {0.00F,   0.0F,  0.0F,  0.0F, 1.0F},
        {0.12F,   8.0F, -5.0F, -2.5F, 1.0F},
        {0.28F,   8.0F, -5.0F, -2.5F, 1.0F},
        {0.42F, -14.0F, -2.0F,  3.5F, 1.0F},
        {0.53F, -14.0F, -2.0F,  3.5F, 1.0F},
        {0.61F, -10.0F,  0.0F,  4.0F, 0.35F},
        {0.68F, -10.0F,  0.0F,  4.0F, 0.35F},
        {0.78F,   0.0F,  0.0F,  0.0F, 1.0F},
        {1.00F,   0.0F,  0.0F,  0.0F, 1.0F},
    };
    for (size_t i = 1; i < sizeof(keys) / sizeof(keys[0]); ++i) {
        if (t > keys[i].at) continue;
        const mecha_thought_t *a = &keys[i - 1], *b = &keys[i];
        const float u = ease((t - a->at) / (b->at - a->at));
        *x += a->x + (b->x - a->x) * u;
        *y += a->y + (b->y - a->y) * u;
        *tilt = a->tilt + (b->tilt - a->tilt) * u;
        *right_open = a->right_open + (b->right_open - a->right_open) * u;
        return;
    }
}

void ainekio_face_mecha_slit_render_themed(size_t index, uint64_t elapsed_ms, bool talking,
                                           const ainekio_face_theme_t *theme,
                                           uint16_t pixels[AINEKIO_FACE_WIDTH * AINEKIO_FACE_HEIGHT])
{
    if (!pixels) return;
    memset(pixels, 0, AINEKIO_FACE_WIDTH * AINEKIO_FACE_HEIGHT * sizeof(*pixels));
    const ainekio_face_recipe_t *f = ainekio_face_recipe(index);
    if (!f) return;

    const float t = (float)(elapsed_ms % f->period_ms) / (float)f->period_ms;
    const float wave = sinf(MECHA_TAU * t);
    const float cwave = cosf(MECHA_TAU * t);
    const bool speaking = talking || f->animation == ANIM_SPEAK;

    const uint32_t main_hex = ainekio_face_resolve_color(f->color, false, theme);
    const uint32_t raw_acc = (f->color == AINEKIO_COLOR_CYAN) ? AINEKIO_COLOR_TEAL : f->color;
    const uint32_t acc_hex = ainekio_face_resolve_color(raw_acc, true, theme);

    const float pulse = f->animation == ANIM_STILL ? 0.35F : 0.5F + 0.5F * cwave;
    const float halo_w = 8.5F + 3.0F * pulse;
    mecha_canvas_t c = {
        .pixels = pixels,
        .col = unpack_hex(main_hex),
        .halo_w = halo_w,
        .halo_inv = 1.0F / halo_w,
        .halo_str = 0.24F + 0.10F * pulse,
        .light = 1.0F,
    };

    float gx = f->gaze_x * 1.25F;
    float gy = f->gaze_y * 0.85F;
    float tilt = 0.0F;
    float open_l = 1.0F, open_r = 1.0F;

    if (f->animation == ANIM_BOB) gy += 3.5F * wave;
    if (f->animation == ANIM_SWAY) gx += 9.0F * wave;
    if (f->animation == ANIM_LOOK) gx += 5.5F * wave;
    if (f->animation == ANIM_TILT) tilt = 5.0F * wave;
    if (f->animation == ANIM_BREATHE || f->animation == ANIM_PULSE) c.light = 0.90F + 0.10F * cwave;
    if (f->animation == ANIM_BLINK) open_l = fabsf(2.0F * t - 1.0F);
    else if (f->animation == ANIM_BREATHE && t > 0.89F && t < 0.96F) open_l = fabsf((t - 0.925F) / 0.035F);
    open_r = open_l;
    if (f->animation == ANIM_WINK && t > 0.30F && t < 0.60F) open_r = fabsf((t - 0.45F) / 0.15F);
    if (f->animation == ANIM_THINK) {
        mecha_thought(t, &gx, &gy, &tilt, &open_r);
        open_l = blink_curve(t, 0.84F, 0.89F);
        open_r *= open_l;
        c.light = 0.92F + 0.08F * cosf(2.0F * MECHA_TAU * t);
    } else if (f->animation == ANIM_INQUIRE) {
        const float lean = t < 0.22F ? ease(t / 0.22F) :
                           t < 0.50F ? 1.0F :
                           t < 0.76F ? 1.0F - ease((t - 0.50F) / 0.26F) : 0.0F;
        gx += 6.5F * lean;
        gy -= 2.5F * lean;
        tilt = 4.5F * lean;
        open_l = (1.0F + 0.12F * lean) * blink_curve(t, 0.84F, 0.90F);
        open_r = blink_curve(t, 0.84F, 0.90F);
    } else if (f->animation == ANIM_ATTEND) {
        gy -= 2.0F * (1.0F - cwave);
        open_l = 1.0F + 0.08F * wave;
        c.light = 0.88F + 0.12F * cwave;
    }

    if (gx > 22.0F) gx = 22.0F;
    if (gx < -22.0F) gx = -22.0F;
    if (gy > 12.0F) gy = 12.0F;
    if (gy < -12.0F) gy = -12.0F;

    /* 1. Outer Tactical Cheek Armor Rails & Corner HUD Ticks (with subtle parallax). */
    mecha_canvas_t hud = c;
    hud.halo_w = 5.5F;
    hud.halo_inv = 1.0F / 5.5F;
    hud.halo_str = 0.18F;
    hud.light = c.light * 0.62F;
    const float hx = gx * 0.25F, hy = gy * 0.20F;

    for (int mirror = 0; mirror < 2; ++mirror) {
        const float s = mirror ? -1.0F : 1.0F;
        const float bx = mirror ? 320.0F : 0.0F;
        /* Upper chamfered temple armor rail */
        mecha_seg(&hud, bx + s * 16.0F + hx, 58.0F + hy, bx + s * 28.0F + hx, 34.0F + hy, 1.5F, 0.8F);
        mecha_seg(&hud, bx + s * 28.0F + hx, 34.0F + hy, bx + s * 52.0F + hx, 34.0F + hy, 1.5F, 0.8F);
        /* Lower chamfered jaw armor rail */
        mecha_seg(&hud, bx + s * 16.0F + hx, 108.0F + hy, bx + s * 30.0F + hx, 134.0F + hy, 1.5F, 0.8F);
        mecha_seg(&hud, bx + s * 30.0F + hx, 134.0F + hy, bx + s * 58.0F + hx, 134.0F + hy, 1.5F, 0.8F);
        /* Outer HUD corner tick */
        mecha_seg(&hud, bx + s * 14.0F, 81.0F, bx + s * 21.0F, 81.0F, 1.1F, 0.7F);
    }
    /* Central bridge sensor chevron at top center (x=160). */
    hud.col = unpack_hex(acc_hex);
    hud.light = c.light * (0.48F + 0.22F * pulse);
    mecha_seg(&hud, 152.0F, 26.0F, 160.0F, 32.0F, 1.2F, 0.85F);
    mecha_seg(&hud, 160.0F, 32.0F, 168.0F, 26.0F, 1.2F, 0.85F);

    /* 2. Dual Armored Optic Visor Plates. */
    mecha_canvas_t right_c = c;
    if (f->animation == ANIM_THINK) {
        const float rp = 0.5F + 0.5F * cosf(MECHA_TAU * t * 2.0F - MECHA_PI * 0.5F);
        right_c.halo_w = 8.5F + 3.0F * rp;
        right_c.halo_inv = 1.0F / right_c.halo_w;
    }
    draw_mecha_eye(&c, f->left, 98.0F + gx, 82.0F + gy - tilt, 1.0F, open_l, gx, t);
    draw_mecha_eye(&right_c, f->right, 222.0F + gx, 82.0F + gy + tilt, -1.0F, open_r, gx, t);

    /* 3. Angular Tactical Accents. */
    mecha_canvas_t ac = c;
    ac.col = unpack_hex(acc_hex);
    ac.halo_w = 5.5F;
    ac.halo_inv = 1.0F / 5.5F;
    ac.halo_str = 0.20F;

    if (!speaking) {
        switch (f->accent) {
        case ACCENT_NONE:
            break;
        case ACCENT_SMILE:
            mecha_seg(&ac, 140.0F, 122.0F, 149.0F, 128.0F, 1.8F, 1.0F);
            mecha_seg(&ac, 149.0F, 128.0F, 171.0F, 128.0F, 1.9F, 1.0F);
            mecha_seg(&ac, 171.0F, 128.0F, 180.0F, 122.0F, 1.8F, 1.0F);
            break;
        case ACCENT_FROWN:
            mecha_seg(&ac, 141.0F, 131.0F, 150.0F, 124.0F, 1.8F, 1.0F);
            mecha_seg(&ac, 150.0F, 124.0F, 170.0F, 124.0F, 1.9F, 1.0F);
            mecha_seg(&ac, 170.0F, 124.0F, 179.0F, 131.0F, 1.8F, 1.0F);
            break;
        case ACCENT_FLAT_MOUTH:
            mecha_seg(&ac, 143.0F, 126.0F, 177.0F, 126.0F, 1.8F, 1.0F);
            break;
        case ACCENT_OOH:
            /* Hexagonal vocalizer port. */
            mecha_seg(&ac, 153.0F, 120.0F, 167.0F, 120.0F, 1.7F, 1.0F);
            mecha_seg(&ac, 167.0F, 120.0F, 171.0F, 127.0F, 1.7F, 1.0F);
            mecha_seg(&ac, 171.0F, 127.0F, 167.0F, 134.0F, 1.7F, 1.0F);
            mecha_seg(&ac, 167.0F, 134.0F, 153.0F, 134.0F, 1.7F, 1.0F);
            mecha_seg(&ac, 153.0F, 134.0F, 149.0F, 127.0F, 1.7F, 1.0F);
            mecha_seg(&ac, 149.0F, 127.0F, 153.0F, 120.0F, 1.7F, 1.0F);
            break;
        case ACCENT_ZIGZAG:
            for (int i = 0; i < 4; ++i) {
                const float x0 = 140.0F + (float)i * 10.0F;
                const float y0 = (i & 1) ? 131.0F : 123.0F;
                const float y1 = (i & 1) ? 123.0F : 131.0F;
                mecha_seg(&ac, x0, y0, x0 + 10.0F, y1, 1.8F, 1.0F);
            }
            break;
        default:
            break;
        }
    }

    /* Non-mouth accents remain visible alongside speech. */
    switch (f->accent) {
    case ACCENT_TEAR: {
        ac.col = unpack_hex(ainekio_face_resolve_color(AINEKIO_COLOR_CYAN, true, theme));
        const float ty = 104.0F + 18.0F * t;
        mecha_seg(&ac, 246.0F, ty - 6.0F, 243.0F, ty, 1.5F, 1.0F);
        mecha_seg(&ac, 246.0F, ty - 6.0F, 249.0F, ty, 1.5F, 1.0F);
        mecha_seg(&ac, 243.0F, ty, 246.0F, ty + 4.0F, 1.5F, 1.0F);
        mecha_seg(&ac, 249.0F, ty, 246.0F, ty + 4.0F, 1.5F, 1.0F);
        break;
    }
    case ACCENT_SWEAT: {
        ac.col = unpack_hex(ainekio_face_resolve_color(AINEKIO_COLOR_BLUE, true, theme));
        const float sy = 44.0F + 10.0F * t;
        mecha_seg(&ac, 258.0F, sy - 4.0F, 258.0F, sy + 3.0F, 2.2F, 1.0F);
        break;
    }
    case ACCENT_SLEEP: {
        const float zy = 46.0F - 3.0F * wave;
        mecha_seg(&ac, 152.0F, zy, 165.0F, zy, 1.5F, 0.95F);
        mecha_seg(&ac, 165.0F, zy, 152.0F, zy + 11.0F, 1.5F, 0.95F);
        mecha_seg(&ac, 152.0F, zy + 11.0F, 165.0F, zy + 11.0F, 1.5F, 0.95F);
        ac.light = c.light * (0.45F + 0.25F * (1.0F - cwave));
        const float z2y = 35.0F - 2.5F * sinf(MECHA_TAU * t + MECHA_PI * 0.5F);
        mecha_seg(&ac, 174.0F, z2y, 182.0F, z2y, 1.1F, 0.85F);
        mecha_seg(&ac, 182.0F, z2y, 174.0F, z2y + 7.0F, 1.1F, 0.85F);
        mecha_seg(&ac, 174.0F, z2y + 7.0F, 182.0F, z2y + 7.0F, 1.1F, 0.85F);
        break;
    }
    case ACCENT_QUESTION: {
        const float qy = f->animation == ANIM_INQUIRE ? -2.5F * wave : 0.0F;
        mecha_seg(&ac, 154.0F, 44.0F + qy, 166.0F, 44.0F + qy, 1.6F, 1.0F);
        mecha_seg(&ac, 166.0F, 44.0F + qy, 166.0F, 52.0F + qy, 1.6F, 1.0F);
        mecha_seg(&ac, 166.0F, 52.0F + qy, 160.0F, 56.0F + qy, 1.6F, 1.0F);
        mecha_seg(&ac, 160.0F, 56.0F + qy, 160.0F, 60.0F + qy, 1.6F, 1.0F);
        mecha_seg(&ac, 160.0F, 66.0F + qy, 160.0F, 66.0F + qy, 2.0F, 1.0F);
        break;
    }
    case ACCENT_ELLIPSIS:
        if (!speaking) {
            const float cycles = f->animation == ANIM_THINK ? 4.0F : (f->animation == ANIM_ATTEND ? 2.0F : 1.0F);
            for (int i = 0; i < 3; ++i) {
                const float p = 0.5F + 0.5F * cosf(MECHA_TAU * (t * cycles - (float)i / 3.0F));
                ac.light = c.light * (0.35F + 0.65F * p);
                const float px = 142.0F + (float)i * 18.0F;
                mecha_seg(&ac, px - 2.5F, 128.0F - 2.0F * p, px + 2.5F, 128.0F - 2.0F * p, 2.0F + p, 1.0F);
            }
        }
        break;
    case ACCENT_SPEED:
        for (int i = 0; i < 2; ++i) {
            const float sy = 50.0F + (float)i * 8.0F;
            const float off = 5.0F * wave;
            mecha_seg(&ac, 64.0F, sy, 84.0F + off, sy, 1.4F, 0.95F);
            mecha_seg(&ac, 236.0F - off, sy, 256.0F, sy, 1.4F, 0.95F);
        }
        break;
    case ACCENT_BUBBLES:
        for (int i = 0; i < 3; ++i) {
            const float by = 66.0F - fmodf(t + (float)i * 0.33F, 1.0F) * 34.0F;
            const float bx = 148.0F + (float)i * 12.0F;
            const float r = 2.5F + (float)i * 0.8F;
            mecha_seg(&ac, bx - r, by, bx, by - r, 1.1F, 0.9F);
            mecha_seg(&ac, bx, by - r, bx + r, by, 1.1F, 0.9F);
            mecha_seg(&ac, bx + r, by, bx, by + r, 1.1F, 0.9F);
            mecha_seg(&ac, bx, by + r, bx - r, by, 1.1F, 0.9F);
        }
        break;
    case ACCENT_NOTES: {
        const float nx = 152.0F + 2.5F * cwave;
        const float ny = 58.0F + 2.5F * wave;
        mecha_seg(&ac, nx, ny, nx, ny - 16.0F, 1.4F, 0.95F);
        mecha_seg(&ac, nx, ny - 16.0F, nx + 16.0F, ny - 20.0F, 1.6F, 0.95F);
        mecha_seg(&ac, nx + 16.0F, ny - 20.0F, nx + 16.0F, ny - 4.0F, 1.4F, 0.95F);
        mecha_seg(&ac, nx - 2.0F, ny, nx, ny, 2.5F, 1.0F);
        mecha_seg(&ac, nx + 14.0F, ny - 4.0F, nx + 16.0F, ny - 4.0F, 2.5F, 1.0F);
        break;
    }
    case ACCENT_BLUSH: {
        ac.col = unpack_hex(ainekio_face_resolve_color(AINEKIO_COLOR_PINK, true, theme));
        for (int i = 0; i < 3; ++i) {
            const float lx = 66.0F + (float)i * 8.0F;
            const float rx = 238.0F + (float)i * 8.0F;
            mecha_seg(&ac, lx, 110.0F, lx - 4.0F, 119.0F, 1.4F, 0.95F);
            mecha_seg(&ac, rx, 110.0F, rx - 4.0F, 119.0F, 1.4F, 0.95F);
        }
        break;
    }
    default:
        break;
    }

    /* 4. Horizontal Multi-Harmonic Voice-Oscilloscope Bar when talking. */
    if (speaking) {
        mecha_canvas_t osc = c;
        osc.halo_w = 5.0F;
        osc.halo_inv = 1.0F / 5.0F;
        osc.halo_str = 0.22F;
        const float y_mid = 132.0F;
        const float x_start = 94.0F, x_end = 226.0F;

        /* Tactical end-brackets [ ~~~ ] */
        osc.light = c.light * 0.72F;
        mecha_seg(&osc, 86.0F, y_mid - 7.0F, 90.0F, y_mid - 7.0F, 1.1F, 0.85F);
        mecha_seg(&osc, 86.0F, y_mid - 7.0F, 86.0F, y_mid + 7.0F, 1.1F, 0.85F);
        mecha_seg(&osc, 86.0F, y_mid + 7.0F, 90.0F, y_mid + 7.0F, 1.1F, 0.85F);
        mecha_seg(&osc, 230.0F, y_mid - 7.0F, 234.0F, y_mid - 7.0F, 1.1F, 0.85F);
        mecha_seg(&osc, 234.0F, y_mid - 7.0F, 234.0F, y_mid + 7.0F, 1.1F, 0.85F);
        mecha_seg(&osc, 230.0F, y_mid + 7.0F, 234.0F, y_mid + 7.0F, 1.1F, 0.85F);

        osc.light = c.light;
        const float ph = (float)(elapsed_ms % 1600U) * 0.02356F;
        const int segs = 24;
        float prev_x = x_start, prev_y = y_mid;
        for (int i = 1; i <= segs; ++i) {
            const float u = (float)i / (float)segs;
            const float nx = x_start + (x_end - x_start) * u;
            /* Raised-cosine envelope locks waveform endpoints cleanly into brackets. */
            const float env = 0.5F * (1.0F - cosf(MECHA_TAU * u));
            const float amp = env * (7.5F * sinf(ph + u * 18.85F) +
                                     4.2F * cosf(ph * 1.7F - u * 31.4F));
            const float ny = y_mid + amp;
            mecha_seg(&osc, prev_x, prev_y, nx, ny, 1.65F, 1.10F);
            prev_x = nx;
            prev_y = ny;
        }
    }
}
