#include "ainekio/face.h"
#include "face_internal.h"
#include <math.h>
#include <string.h>

/* Precision 6-Blade Aperture Iris procedural skin (320x170 RGB565).
 * Features 6 overlapping tangential shutter blades that physically twist to
 * dilate and constrict a regular hexagonal optical aperture, paired with a
 * vernier degree barrel, expressive gimbal attitude wings, radial 12-sector
 * harmonic voice ring, and clean geometric emotion filaments & accents.
 * Zero heap, < 512 B stack, strict 1px clear border across all 59 expressions. */

static const float AP_PI = 3.141592654F;
static const float AP_TAU = 6.283185307F;
static const float AP_TAN30 = 0.577350269F;

typedef struct {
    float r, g, b;
} ap_rgb_t;

enum ap_core_mode {
    AP_CORE_HEX = 0,
    AP_CORE_CHEER,
    AP_CORE_SAD,
    AP_CORE_RING,
    AP_CORE_TARGET,
    AP_CORE_HEART,
    AP_CORE_STAR,
    AP_CORE_SPIRAL,
    AP_CORE_CROSS
};

static float clamp01(float v) { return v < 0.0F ? 0.0F : (v > 1.0F ? 1.0F : v); }
static float ease(float t) { t = clamp01(t); return t * t * (3.0F - 2.0F * t); }
static float smoothstep(float a, float b, float x) { return ease((x - a) / (b - a)); }
static float blink_curve(float t, float start, float end)
{
    if (t <= start || t >= end) return 1.0F;
    return ease(fabsf(2.0F * (t - start) / (end - start) - 1.0F));
}

static ap_rgb_t unpack_hex(uint32_t hex)
{
    return (ap_rgb_t){
        .r = (float)((hex >> 16) & 255U) / 255.0F,
        .g = (float)((hex >> 8) & 255U) / 255.0F,
        .b = (float)(hex & 255U) / 255.0F,
    };
}

static uint16_t pack_rgb565(float r, float g, float b)
{
    const unsigned ri = (unsigned)(clamp01(r) * 31.0F + 0.5F);
    const unsigned gi = (unsigned)(clamp01(g) * 63.0F + 0.5F);
    const unsigned bi = (unsigned)(clamp01(b) * 31.0F + 0.5F);
    return (uint16_t)((ri << 11) | (gi << 5) | bi);
}

static void add_glow(float *ar, float *ag, float *ab, ap_rgb_t col,
                     float edge, float halo_inv, float halo_str, float light)
{
    if (edge >= 1.0F / halo_inv) return;
    const float h = clamp01(1.0F - (edge > 0.0F ? edge : 0.0F) * halo_inv);
    const float cov = clamp01(0.84F - edge);
    const float core = clamp01(-edge - 0.18F) * 0.90F;
    const float g = (cov + h * h * halo_str) * light;
    const float r = col.r * g + 0.95F * core * light;
    const float gr = col.g * g + 0.98F * core * light;
    const float b = col.b * g + 0.99F * core * light;
    if (r > *ar) *ar = r;
    if (gr > *ag) *ag = gr;
    if (b > *ab) *ab = b;
}

static void add_soft(float *ar, float *ag, float *ab, ap_rgb_t col, float intensity)
{
    if (intensity <= 0.0F) return;
    *ar += col.r * intensity;
    *ag += col.g * intensity;
    *ab += col.b * intensity;
}

static void blend_seg_565(uint16_t *pixels, ap_rgb_t col, float ax, float ay,
                          float bx, float by, float radius, float halo_w, float light)
{
    const float pad = radius + halo_w;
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
        const float scan = (y & 1) ? 0.91F : 1.0F;
        for (int x = x0; x <= x1; ++x) {
            const float u = clamp01((((float)x - ax) * dx + ((float)y - ay) * dy) * inv);
            const float px = (float)x - ax - u * dx;
            const float py = (float)y - ay - u * dy;
            const float d2 = px * px + py * py;
            if (d2 <= pad2) {
                const float edge = sqrtf(d2) - radius;
                const float h = clamp01(1.0F - (edge > 0.0F ? edge : 0.0F) / halo_w);
                const float cov = clamp01(0.84F - edge);
                const float core = clamp01(-edge - 0.18F) * 0.90F;
                const float g = (cov + h * h * 0.26F) * light * scan;
                const unsigned r = (unsigned)(clamp01(col.r * g + 0.95F * core * light * scan) * 31.0F + 0.5F);
                const unsigned gr = (unsigned)(clamp01(col.g * g + 0.98F * core * light * scan) * 63.0F + 0.5F);
                const unsigned b = (unsigned)(clamp01(col.b * g + 0.99F * core * light * scan) * 31.0F + 0.5F);
                uint16_t *p = &pixels[y * AINEKIO_FACE_WIDTH + x];
                const unsigned pr = (*p >> 11) & 31U, pg = (*p >> 5) & 63U, pb = *p & 31U;
                *p = (uint16_t)(((r > pr ? r : pr) << 11) | ((gr > pg ? gr : pg) << 5) | (b > pb ? b : pb));
            }
        }
    }
}

static float sd_heart_ap(float x, float y, float scale)
{
    float px = fabsf(x) / scale;
    float py = (-y + 0.30F * scale) / scale;
    if (px + py > 1.0F) {
        const float dx = px - 0.25F, dy = py - 0.75F;
        return (sqrtf(dx * dx + dy * dy) - 0.35355339F) * scale;
    }
    const float dx1 = px, dy1 = py - 1.0F;
    const float m = 0.5F * fmaxf(px + py, 0.0F);
    const float dx2 = px - m, dy2 = py - m;
    const float d2 = fminf(dx1 * dx1 + dy1 * dy1, dx2 * dx2 + dy2 * dy2);
    const float sgn = (px - py) >= 0.0F ? 1.0F : -1.0F;
    return sqrtf(d2) * sgn * scale;
}

static float sd_star5_ap(float x, float y, float r_out, float rot)
{
    const float cr = cosf(rot), sr = sinf(rot);
    const float rx = x * cr - y * sr;
    const float ry = x * sr + y * cr;
    const float d = sqrtf(rx * rx + ry * ry);
    const float ang = atan2f(ry, rx) + AP_PI * 0.5F;
    float sector = fmodf(ang + AP_TAU * 2.0F, AP_TAU / 5.0F);
    if (sector > AP_PI / 5.0F) sector = (AP_TAU / 5.0F) - sector;
    const float r_in = r_out * 0.42F;
    const float tx = r_out, ty = 0.0F;
    const float vx = r_in * cosf(AP_PI / 5.0F), vy = r_in * sinf(AP_PI / 5.0F);
    const float px = d * cosf(sector), py = d * sinf(sector);
    const float ex = vx - tx, ey = vy - ty;
    const float u = clamp01(((px - tx) * ex + (py - ty) * ey) / (ex * ex + ey * ey));
    const float qx = px - (tx + u * ex), qy = py - (ty + u * ey);
    const float dist = sqrtf(qx * qx + qy * qy);
    const float cross = (px - tx) * ey - (py - ty) * ex;
    return cross >= 0.0F ? -dist : dist;
}

void ainekio_face_aperture_render_themed(size_t index, uint64_t elapsed_ms, bool talking,
                                         const ainekio_face_theme_t *theme,
                                         uint16_t pixels[AINEKIO_FACE_WIDTH * AINEKIO_FACE_HEIGHT])
{
    if (!pixels) return;
    memset(pixels, 0, AINEKIO_FACE_WIDTH * AINEKIO_FACE_HEIGHT * sizeof(*pixels));
    const ainekio_face_recipe_t *f = ainekio_face_recipe(index);
    if (!f) return;

    const float t = (float)(elapsed_ms % f->period_ms) / (float)f->period_ms;
    const float wave = sinf(AP_TAU * t);
    const float cwave = cosf(AP_TAU * t);
    const bool speaking = talking || f->animation == ANIM_SPEAK;

    const uint32_t main_hex = ainekio_face_resolve_color(f->color, false, theme);
    const uint32_t raw_acc = (f->color == AINEKIO_COLOR_CYAN) ? AINEKIO_COLOR_TEAL : f->color;
    const uint32_t acc_hex = ainekio_face_resolve_color(raw_acc, true, theme);
    const ap_rgb_t col = unpack_hex(main_hex);
    const ap_rgb_t acc_col = unpack_hex(acc_hex);

    float light = 1.0F;
    float pulse = f->animation == ANIM_STILL ? 0.35F : 0.5F + 0.5F * cwave;

    enum ap_core_mode cmode = AP_CORE_HEX;
    float r_ap_base = 22.5F;
    float blade_rot = 0.14F + 0.05F * wave;
    float pan_x = f->gaze_x * 1.90F;
    float pan_y = f->gaze_y * 0.65F;
    /* wing_roll tilts left/right wings antisymmetrically (curious/thinking/tilt);
     * wing_rake pitches both outer wing tips up (- = fierce V-brow) or down (+ = sad/sleepy). */
    float wing_roll = 0.0F;
    float wing_rake = 0.0F;
    /* Vertical anamorphic iris squeeze (>1 narrows hexagonal iris into a horizontal optical slot). */
    float iris_squeeze_y = 1.0F;
    float open = 1.0F;

    if (f->left == EYE_HEART || f->right == EYE_HEART) {
        cmode = AP_CORE_HEART;
        r_ap_base = 29.5F + 2.0F * cwave;
        blade_rot = -0.20F + 0.08F * wave;
        wing_rake = -4.0F;
    } else if (f->left == EYE_STAR || f->right == EYE_STAR) {
        cmode = AP_CORE_STAR;
        r_ap_base = 30.5F + 2.0F * wave;
        blade_rot = AP_TAU * t * 0.1666667F; /* Seamless 6-fold period */
        wing_rake = -6.0F;
    } else if (f->left == EYE_SPIRAL || f->right == EYE_SPIRAL) {
        cmode = AP_CORE_SPIRAL;
        r_ap_base = 28.0F;
        blade_rot = AP_TAU * t * 0.3333333F;
    } else if (f->left == EYE_CROSS || f->right == EYE_CROSS) {
        cmode = AP_CORE_CROSS;
        r_ap_base = 26.0F;
        light = f->animation == ANIM_STILL ? 0.75F : 0.92F;
    } else if (f->left == EYE_SLANT || f->right == EYE_SLANT) {
        cmode = AP_CORE_TARGET;
        r_ap_base = 11.5F + 1.5F * cwave;
        blade_rot = 0.44F + 0.06F * sinf(AP_TAU * t * 2.0F);
        wing_rake = -14.0F; /* Fierce V-raked outer attitude wings */
        iris_squeeze_y = 1.22F;
    } else if (f->left == EYE_RING && f->right == EYE_RING) {
        cmode = AP_CORE_RING;
        r_ap_base = 32.5F + 2.5F * cwave;
        blade_rot = -0.26F + 0.10F * wave;
    } else if (f->left == EYE_RING || f->right == EYE_RING) {
        cmode = AP_CORE_RING;
        if (f->animation == ANIM_ATTEND) {
            r_ap_base = 27.5F + 2.5F * wave;
            blade_rot = 0.22F * wave;
        } else {
            r_ap_base = 25.5F + 4.5F * wave;
            blade_rot = 0.28F * wave;
            wing_roll = 0.22F;
        }
    } else if (f->left == EYE_CHEER || f->right == EYE_CHEER) {
        cmode = AP_CORE_CHEER;
        r_ap_base = 26.5F + 1.5F * cwave;
        blade_rot = -0.12F + 0.06F * wave;
        wing_rake = -7.0F;
    } else if (f->left == EYE_SAD || f->right == EYE_SAD) {
        cmode = AP_CORE_SAD;
        r_ap_base = 17.5F;
        light = 0.86F;
        pan_y += 5.0F;
        wing_rake = 12.0F; /* Drooped outer wings */
    } else if (f->left == EYE_FLAT && f->right == EYE_FLAT) {
        const bool deep_sleep = (f->accent == ACCENT_SLEEP || f->color == AINEKIO_COLOR_INDIGO);
        r_ap_base = deep_sleep ? 15.0F : 17.5F;
        iris_squeeze_y = deep_sleep ? 2.35F : 1.80F; /* Sleek horizontal anamorphic iris slot */
        light = deep_sleep ? 0.72F : 0.85F;
        pan_y += 4.0F;
        wing_rake = deep_sleep ? 9.0F : 4.0F;
    } else if (f->left == EYE_FLAT || f->right == EYE_FLAT) {
        wing_roll = (f->left == EYE_FLAT) ? -0.24F : 0.24F;
        r_ap_base = 21.0F;
        iris_squeeze_y = 1.25F;
    } else if (f->left == EYE_CHEVRON || f->right == EYE_CHEVRON) {
        cmode = AP_CORE_TARGET;
        r_ap_base = 18.0F;
        blade_rot = 0.30F;
        wing_rake = -8.0F;
    }

    if (f->animation == ANIM_BOB) {
        pan_y += 4.0F * wave;
    } else if (f->animation == ANIM_SWAY) {
        pan_x += 22.0F * wave;
        wing_roll += 0.16F * wave;
    } else if (f->animation == ANIM_LOOK) {
        pan_x += ((f->gaze_x != 0.0F) ? 9.0F : 24.0F) * wave;
        blade_rot += 0.18F * wave;
    } else if (f->animation == ANIM_TILT) {
        pan_x += 14.0F * wave;
        wing_roll = 0.28F * wave;
    } else if (f->animation == ANIM_BREATHE || f->animation == ANIM_PULSE) {
        light *= 0.90F + 0.10F * cwave;
        r_ap_base += 1.6F * cwave;
        if (f->animation == ANIM_BREATHE && t > 0.89F && t < 0.96F) {
            open = fabsf((t - 0.925F) / 0.035F);
        }
    }

    if (f->animation == ANIM_BLINK) {
        open = fabsf(2.0F * t - 1.0F);
    } else if (f->animation == ANIM_WINK && t > 0.28F && t < 0.62F) {
        open = 0.16F + 0.84F * fabsf((t - 0.45F) / 0.17F);
    } else if (f->animation == ANIM_THINK) {
        pan_x += 20.0F * sinf(AP_TAU * t);
        pan_y -= 4.5F * (0.5F + 0.5F * sinf(2.0F * AP_TAU * t));
        blade_rot = AP_TAU * t * 0.3333333F;
        wing_roll = 0.20F * sinf(AP_TAU * t);
        open = blink_curve(t, 0.84F, 0.89F);
    } else if (f->animation == ANIM_INQUIRE) {
        const float lean = t < 0.22F ? ease(t / 0.22F) :
                           t < 0.50F ? 1.0F :
                           t < 0.76F ? 1.0F - ease((t - 0.50F) / 0.26F) : 0.0F;
        const float side = (f->left == EYE_FLAT) ? -1.0F : 1.0F;
        pan_x += 20.0F * side * lean;
        pan_y -= 4.0F * lean;
        r_ap_base += 4.5F * lean;
        blade_rot -= 0.24F * lean;
        wing_roll = 0.24F * side * lean;
        open = blink_curve(t, 0.84F, 0.90F);
    } else if (f->animation == ANIM_ATTEND) {
        pan_y -= 2.5F * (1.0F - cwave);
        light *= 0.90F + 0.10F * cwave;
    }

    const float talk_phase = (float)(elapsed_ms % 1500U) * 0.024F;
    const float talk_pulse = speaking ? (0.5F + 0.5F * fabsf(sinf(talk_phase))) : 0.0F;
    if (speaking) {
        pulse = 0.55F + 0.45F * talk_pulse;
        r_ap_base += 2.6F * talk_pulse;
        blade_rot -= 0.08F * talk_pulse;
    }

    if (pan_x > 34.0F) pan_x = 34.0F;
    if (pan_x < -34.0F) pan_x = -34.0F;
    if (pan_y > 10.0F) pan_y = 10.0F;
    if (pan_y < -10.0F) pan_y = -10.0F;

    /* Mechanical 6-blade iris closure: twisting blades constrict r_ap smoothly on blink! */
    const float r_housing = 58.0F;
    const float r_chamber = 50.0F;
    const float r_ap = fmaxf(2.2F, fminf(r_chamber - 6.0F, r_ap_base * (0.08F + 0.92F * open)));
    blade_rot += (1.0F - open) * 0.52F;

    float cos_k[6], sin_k[6];
    for (int k = 0; k < 6; ++k) {
        const float a = blade_rot + (float)k * (AP_TAU / 6.0F);
        cos_k[k] = cosf(a);
        sin_k[k] = sinf(a);
    }

    const float ox = 160.0F + pan_x;
    const float oy = 85.0F + pan_y;
    const float halo_w = 8.5F + 3.0F * pulse;
    const float halo_inv = 1.0F / halo_w;
    const float halo_str = 0.24F + 0.11F * pulse;
    const float max_outer = r_housing + (speaking ? 15.0F : 7.0F) + halo_w;
    const float max_outer2 = max_outer * max_outer;
    const float seam_u_min = -r_ap * AP_TAN30;

    for (int y = 3; y <= AINEKIO_FACE_HEIGHT - 4; ++y) {
        const float fy = (float)y;
        const float dy = fy - oy;
        const float dy_iris = dy * iris_squeeze_y;
        const float dy2 = dy * dy;
        const float scan = (y & 1) ? 0.91F : 1.0F;
        const float y_env = clamp01(fminf((fy - 2.0F) / 9.0F, ((float)(AINEKIO_FACE_HEIGHT - 3) - fy) / 9.0F));
        uint16_t *row = &pixels[y * AINEKIO_FACE_WIDTH];

        for (int x = 3; x <= AINEKIO_FACE_WIDTH - 4; ++x) {
            const float fx = (float)x;
            const float dx = fx - ox;
            const float d2 = dx * dx + dy2;
            if (d2 > max_outer2) continue;

            const float xy_env = y_env * clamp01(fminf((fx - 2.0F) / 9.0F,
                                                       ((float)(AINEKIO_FACE_WIDTH - 3) - fx) / 9.0F));
            const float d = sqrtf(d2);
            const float ang = atan2f(dy, dx);
            float rr = 0.0F, gg = 0.0F, bb = 0.0F;

            /* 1. 6-Blade Tangential Mechanical Iris Diaphragm inside circular r_chamber. */
            if (d <= r_chamber + 2.0F) {
                const float in_chamber = 1.0F - smoothstep(r_chamber - 1.8F, r_chamber + 0.6F, d);
                float max_blade_proj = -1e6F;
                float min_seam_d = 1e6F;
                int active_blade = 0;

                for (int k = 0; k < 6; ++k) {
                    const float proj = dx * cos_k[k] + dy_iris * sin_k[k];
                    const float tang = -dx * sin_k[k] + dy_iris * cos_k[k];
                    if (proj > max_blade_proj) {
                        max_blade_proj = proj;
                        active_blade = k;
                    }
                    const float u_clamped = tang < seam_u_min ? seam_u_min : tang;
                    const float du = tang - u_clamped;
                    const float dn = (proj - r_ap) / iris_squeeze_y;
                    const float seam_d = sqrtf(dn * dn + du * du) - 0.95F;
                    if (seam_d < min_seam_d) min_seam_d = seam_d;
                }

                /* Hexagonal opening signed distance (scaled back to screen pixels vertically). */
                const float hex_sd = (max_blade_proj - r_ap) / iris_squeeze_y;

                if (hex_sd >= -0.5F) {
                    /* Closed blade plate region: subtle machined alternating blade sheen + tangential seams. */
                    const float plate = ((active_blade & 1) ? 0.13F : 0.08F) * in_chamber * light;
                    add_soft(&rr, &gg, &bb, col, plate);
                }

                /* Tangential blade seams appear only outside/along the hexagonal opening (hex_sd >= -1.8F). */
                if (hex_sd >= -1.8F && min_seam_d < halo_w * 0.75F) {
                    const float seam_vis = smoothstep(-1.8F, 0.2F, hex_sd);
                    add_glow(&rr, &gg, &bb, col, min_seam_d, halo_inv * 1.35F, halo_str * 0.95F,
                             light * 0.92F * in_chamber * seam_vis);
                }

                /* Bold glowing hexagonal aperture rim! */
                const float hex_rim = fabsf(hex_sd) - 1.45F;
                if (hex_rim < halo_w * 0.85F) {
                    add_glow(&rr, &gg, &bb, col, hex_rim, halo_inv * 1.15F, halo_str * 1.15F,
                             light * in_chamber);
                }

                /* 2. Central Optical Filament inside open hexagonal chamber. */
                if (hex_sd < 1.0F && open > 0.22F) {
                    const float in_hex = 1.0F - smoothstep(-1.5F, 0.8F, hex_sd);
                    if (cmode == AP_CORE_HEX) {
                        const float inner_r = r_ap * 0.46F;
                        if (inner_r > 4.5F) {
                            const float inner_hex = fabsf((max_blade_proj - inner_r) / iris_squeeze_y) - 0.85F;
                            add_glow(&rr, &gg, &bb, acc_col, inner_hex, halo_inv * 1.6F, 0.20F,
                                     light * 0.72F * in_hex);
                        }
                        add_glow(&rr, &gg, &bb, col, d - 2.3F, halo_inv * 1.5F, 0.28F, light * 0.95F * in_hex);
                    } else if (cmode == AP_CORE_CHEER) {
                        /* Warm upward crescent optical arch inside open hexagonal lens (^). */
                        const float arch_r = r_ap * 0.56F;
                        const float da = sqrtf(dx * dx + (dy + 4.5F) * (dy + 4.5F));
                        if (dy + 4.5F <= 1.5F) {
                            const float arc_d = fabsf(da - arch_r) - 1.45F;
                            add_glow(&rr, &gg, &bb, col, arc_d, halo_inv * 1.35F, 0.30F, light * in_hex);
                        }
                    } else if (cmode == AP_CORE_SAD) {
                        /* Gentle downward-drooped meniscus arc + soft lower pip. */
                        const float arch_r = r_ap * 0.58F;
                        const float da = sqrtf(dx * dx + (dy + 5.5F) * (dy + 5.5F));
                        if (dy + 5.5F >= 0.0F) {
                            const float arc_d = fabsf(da - arch_r) - 1.25F;
                            add_glow(&rr, &gg, &bb, acc_col, arc_d, halo_inv * 1.4F, 0.24F, light * 0.85F * in_hex);
                        }
                        add_glow(&rr, &gg, &bb, col, sqrtf(dx * dx + (dy - 2.0F) * (dy - 2.0F)) - 2.0F,
                                 halo_inv * 1.5F, 0.26F, light * 0.90F * in_hex);
                    } else if (cmode == AP_CORE_RING) {
                        const float pulse_r = 5.0F + (r_ap - 7.0F) * (f->animation == ANIM_ATTEND ? t : (0.5F + 0.5F * wave));
                        add_glow(&rr, &gg, &bb, acc_col, fabsf(d - pulse_r) - 1.0F, halo_inv * 1.4F, 0.26F,
                                 light * 0.85F * in_hex);
                        add_glow(&rr, &gg, &bb, col, d - 2.2F, halo_inv * 1.5F, 0.28F, light * in_hex);
                    } else if (cmode == AP_CORE_TARGET) {
                        const float ch = fminf(fabsf(dx), fabsf(dy)) - 0.85F;
                        if (d > 3.2F && d < r_ap - 1.5F) {
                            add_glow(&rr, &gg, &bb, col, ch, halo_inv * 1.8F, 0.22F, light * 0.85F * in_hex);
                        }
                        add_glow(&rr, &gg, &bb, col, d - 2.0F, halo_inv * 1.6F, 0.30F, light * in_hex);
                    } else if (cmode == AP_CORE_HEART) {
                        const float hd = sd_heart_ap(dx, dy, r_ap * 0.76F);
                        add_glow(&rr, &gg, &bb, col, fabsf(hd) - 1.5F, halo_inv * 1.3F, 0.32F, light * in_hex);
                        if (hd < 0.0F) add_soft(&rr, &gg, &bb, col, 0.28F * light * in_hex);
                    } else if (cmode == AP_CORE_STAR) {
                        const float sd = sd_star5_ap(dx, dy, r_ap * 0.82F, -blade_rot * 1.2F);
                        add_glow(&rr, &gg, &bb, col, fabsf(sd) - 1.4F, halo_inv * 1.3F, 0.30F, light * in_hex);
                        if (sd < 0.0F) add_soft(&rr, &gg, &bb, col, 0.32F * light * in_hex);
                    } else if (cmode == AP_CORE_CROSS) {
                        const float d1 = fabsf(dx - dy) * 0.70710678F;
                        const float d2c = fabsf(dx + dy) * 0.70710678F;
                        const float xd = fmaxf(fminf(d1, d2c) - 1.8F, d - r_ap * 0.72F);
                        add_glow(&rr, &gg, &bb, col, xd, halo_inv * 1.4F, 0.28F, light * in_hex);
                    } else if (cmode == AP_CORE_SPIRAL) {
                        const float sp = fmodf(d * 0.42F - ang * 3.0F - AP_TAU * t * 2.0F + 64.0F * AP_PI, AP_TAU);
                        const float sp_d = fabsf(sp - AP_PI) * 1.9F - 1.2F;
                        add_glow(&rr, &gg, &bb, col, sp_d, halo_inv * 1.5F, 0.26F, light * in_hex);
                    }
                }
            }

            /* 3. Machined Outer Lens Barrel & 12 Vernier Degree Ticks. */
            const float chamber_rim = fabsf(d - r_chamber) - 1.15F;
            if (chamber_rim < halo_w * 0.75F) {
                add_glow(&rr, &gg, &bb, col, chamber_rim, halo_inv * 1.3F, halo_str * 0.85F, light * 0.82F * xy_env);
            }
            const float housing_rim = fabsf(d - r_housing) - 1.65F;
            if (housing_rim < halo_w) {
                add_glow(&rr, &gg, &bb, col, housing_rim, halo_inv, halo_str, light * xy_env);
            }
            if (d >= r_chamber + 1.5F && d <= r_housing - 1.5F) {
                const float step12 = AP_TAU / 12.0F;
                const float rel = fmodf(ang + blade_rot * 0.5F + AP_TAU * 4.0F + step12 * 0.5F, step12) - step12 * 0.5F;
                const float tick_d = fmaxf(fabsf(rel) * d - 0.9F, fmaxf((r_chamber + 2.5F) - d, d - (r_housing - 2.5F)));
                if (tick_d < 3.5F) {
                    add_glow(&rr, &gg, &bb, acc_col, tick_d, 0.32F, 0.20F, light * 0.78F * xy_env);
                }
            }

            /* 4. Radial 12-Sector Harmonic Voice Ring outside barrel when speaking. */
            if (speaking && d >= r_housing + 2.0F) {
                const float mod = 4.5F * talk_pulse * (0.55F + 0.45F * fabsf(cosf(6.0F * ang + talk_phase)));
                const float vr = r_housing + 6.5F + mod;
                const float vd = fabsf(d - vr) - 1.25F;
                if (vd < halo_w * 0.85F) {
                    add_glow(&rr, &gg, &bb, acc_col, vd, halo_inv * 1.2F, 0.26F,
                             light * (0.55F + 0.45F * talk_pulse) * xy_env);
                }
            }

            if (rr > 0.002F || gg > 0.002F || bb > 0.002F) {
                row[x] = pack_rgb565(rr * scan, gg * scan, bb * scan);
            }
        }
    }

    /* 5. Expressive Gimbal Attitude Horizon Wings on Left & Right Flanks. */
    const float roll_off = 22.0F * sinf(wing_roll);
    const float roll_slope = 14.0F * sinf(wing_roll);
    const float wing_in_l = 85.0F + pan_y * 0.35F - roll_off;
    const float wing_out_l = wing_in_l - roll_slope + wing_rake;
    const float wing_in_r = 85.0F + pan_y * 0.35F + roll_off;
    const float wing_out_r = wing_in_r + roll_slope + wing_rake;
    const float lx_in = fmaxf(38.0F, ox - r_housing - 14.0F);
    const float rx_in = fminf(282.0F, ox + r_housing + 14.0F);
    if (lx_in > 26.0F) {
        blend_seg_565(pixels, col, 20.0F, wing_out_l, lx_in, wing_in_l, 1.40F, 5.5F, light * 0.76F);
        blend_seg_565(pixels, acc_col, 24.0F, wing_out_l - 14.0F, 36.0F, wing_out_l - 14.0F,
                      1.0F, 4.5F, light * 0.48F);
        blend_seg_565(pixels, acc_col, 24.0F, wing_out_l + 14.0F, 36.0F, wing_out_l + 14.0F,
                      1.0F, 4.5F, light * 0.48F);
    }
    if (rx_in < 294.0F) {
        blend_seg_565(pixels, col, rx_in, wing_in_r, 300.0F, wing_out_r, 1.40F, 5.5F, light * 0.76F);
        blend_seg_565(pixels, acc_col, 284.0F, wing_out_r - 14.0F, 296.0F, wing_out_r - 14.0F,
                      1.0F, 4.5F, light * 0.48F);
        blend_seg_565(pixels, acc_col, 284.0F, wing_out_r + 14.0F, 296.0F, wing_out_r + 14.0F,
                      1.0F, 4.5F, light * 0.48F);
    }

    /* 6. Clean Geometric Flank Accents. */
    const float open_x = (pan_x > 10.0F) ? 50.0F : 262.0F;
    switch (f->accent) {
    case ACCENT_TEAR: {
        const ap_rgb_t tc = unpack_hex(ainekio_face_resolve_color(AINEKIO_COLOR_CYAN, true, theme));
        const float tx = ox + 44.0F, ty = oy + 34.0F + 24.0F * t;
        blend_seg_565(pixels, tc, tx, ty - 5.0F, tx, ty + 1.0F, 2.2F, 5.5F, 0.95F);
        break;
    }
    case ACCENT_SWEAT: {
        const ap_rgb_t sc = unpack_hex(ainekio_face_resolve_color(AINEKIO_COLOR_BLUE, true, theme));
        blend_seg_565(pixels, sc, ox + 56.0F, oy - 38.0F + 12.0F * t, ox + 56.0F, oy - 34.0F + 12.0F * t,
                      2.4F, 5.0F, 0.92F);
        break;
    }
    case ACCENT_SLEEP: {
        const float zx = 250.0F, zy = 34.0F - 3.5F * wave;
        blend_seg_565(pixels, acc_col, zx, zy, zx + 12.0F, zy, 1.3F, 5.0F, 0.88F);
        blend_seg_565(pixels, acc_col, zx + 12.0F, zy, zx, zy + 11.0F, 1.3F, 5.0F, 0.88F);
        blend_seg_565(pixels, acc_col, zx, zy + 11.0F, zx + 12.0F, zy + 11.0F, 1.3F, 5.0F, 0.88F);
        const float z2y = 22.0F - 2.5F * sinf(AP_TAU * t + AP_PI * 0.5F);
        blend_seg_565(pixels, acc_col, zx + 18.0F, z2y, zx + 26.0F, z2y, 1.0F, 4.0F, 0.62F);
        blend_seg_565(pixels, acc_col, zx + 26.0F, z2y, zx + 18.0F, z2y + 7.0F, 1.0F, 4.0F, 0.62F);
        blend_seg_565(pixels, acc_col, zx + 18.0F, z2y + 7.0F, zx + 26.0F, z2y + 7.0F, 1.0F, 4.0F, 0.62F);
        break;
    }
    case ACCENT_QUESTION: {
        const float qy = f->animation == ANIM_INQUIRE ? -2.5F * wave : 0.0F;
        blend_seg_565(pixels, acc_col, open_x - 5.0F, 30.0F + qy, open_x + 5.0F, 30.0F + qy, 1.4F, 5.0F, 0.95F);
        blend_seg_565(pixels, acc_col, open_x + 5.0F, 30.0F + qy, open_x + 5.0F, 38.0F + qy, 1.4F, 5.0F, 0.95F);
        blend_seg_565(pixels, acc_col, open_x + 5.0F, 38.0F + qy, open_x, 43.0F + qy, 1.4F, 5.0F, 0.95F);
        blend_seg_565(pixels, acc_col, open_x, 43.0F + qy, open_x, 47.0F + qy, 1.4F, 5.0F, 0.95F);
        blend_seg_565(pixels, acc_col, open_x, 53.0F + qy, open_x, 53.0F + qy, 1.8F, 5.0F, 0.95F);
        break;
    }
    case ACCENT_ELLIPSIS: {
        const float ex0 = (pan_x > 10.0F) ? 34.0F : 248.0F;
        const float cycles = f->animation == ANIM_THINK ? 4.0F : (f->animation == ANIM_ATTEND ? 2.0F : 1.0F);
        for (int i = 0; i < 3; ++i) {
            const float ep = 0.5F + 0.5F * cosf(AP_TAU * (t * cycles - (float)i / 3.0F));
            blend_seg_565(pixels, acc_col, ex0 + (float)i * 13.0F, 136.0F - 2.5F * ep,
                          ex0 + (float)i * 13.0F, 136.0F - 2.5F * ep, 1.8F + ep, 5.0F, 0.35F + 0.65F * ep);
        }
        break;
    }
    case ACCENT_SPEED:
        for (int i = 0; i < 2; ++i) {
            const float sy = 56.0F + (float)i * 58.0F;
            const float off = 6.0F * wave;
            blend_seg_565(pixels, acc_col, 22.0F, sy, 48.0F + off, sy, 1.3F, 5.0F, 0.85F);
            blend_seg_565(pixels, acc_col, 272.0F - off, sy, 298.0F, sy, 1.3F, 5.0F, 0.85F);
        }
        break;
    case ACCENT_BUBBLES:
        for (int i = 0; i < 3; ++i) {
            const float by = 134.0F - fmodf(t + (float)i * 0.33F, 1.0F) * 86.0F;
            const float bx = open_x - 10.0F + (float)i * 11.0F;
            const float r = 2.5F + (float)i;
            blend_seg_565(pixels, acc_col, bx - r, by, bx, by - r, 1.0F, 4.0F, 0.82F);
            blend_seg_565(pixels, acc_col, bx, by - r, bx + r, by, 1.0F, 4.0F, 0.82F);
            blend_seg_565(pixels, acc_col, bx + r, by, bx, by + r, 1.0F, 4.0F, 0.82F);
            blend_seg_565(pixels, acc_col, bx, by + r, bx - r, by, 1.0F, 4.0F, 0.82F);
        }
        break;
    case ACCENT_NOTES: {
        const float nx = open_x - 8.0F + 2.5F * cwave;
        const float ny = 44.0F + 3.0F * wave;
        blend_seg_565(pixels, acc_col, nx, ny, nx, ny - 17.0F, 1.2F, 4.5F, 0.92F);
        blend_seg_565(pixels, acc_col, nx, ny - 17.0F, nx + 15.0F, ny - 21.0F, 1.3F, 4.5F, 0.92F);
        blend_seg_565(pixels, acc_col, nx + 15.0F, ny - 21.0F, nx + 15.0F, ny - 4.0F, 1.2F, 4.5F, 0.92F);
        blend_seg_565(pixels, acc_col, nx - 1.5F, ny, nx, ny, 2.6F, 5.0F, 0.95F);
        blend_seg_565(pixels, acc_col, nx + 13.5F, ny - 4.0F, nx + 15.0F, ny - 4.0F, 2.6F, 5.0F, 0.95F);
        break;
    }
    case ACCENT_BLUSH: {
        const ap_rgb_t bc = unpack_hex(ainekio_face_resolve_color(AINEKIO_COLOR_PINK, true, theme));
        for (int i = 0; i < 3; ++i) {
            blend_seg_565(pixels, bc, ox - 86.0F + (float)i * 8.0F, 126.0F,
                          ox - 90.0F + (float)i * 8.0F, 135.0F, 1.2F, 5.0F, 0.85F);
            blend_seg_565(pixels, bc, ox + 70.0F + (float)i * 8.0F, 126.0F,
                          ox + 66.0F + (float)i * 8.0F, 135.0F, 1.2F, 5.0F, 0.85F);
        }
        break;
    }
    default:
        break;
    }
}
