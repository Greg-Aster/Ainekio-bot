#include "ainekio/face.h"
#include "face_internal.h"
#include <string.h>

/* V1 Retro 1-bit OLED procedural skin (128x64 dot-matrix centered at 2x integer
 * scale = 256x128 inside the 320x170 RGB565 viewport).
 *
 * Uses the exact 2.5x isotropic core-thresholding crop from derive_v1_oled.py
 * ([0..320) x [12..172) -> 128x64, threshold 145.0) over the live V2 recipe
 * geometry so every expression, blink, glance, accent and voice-bar trajectory
 * animates smoothly at 15 fps with razor-sharp 1-bit pixel edges and subtle
 * OLED sub-pixel matrix separation.
 *
 * Zero heap and < 256 B stack: packs the 128x64 1-bit bitmap into pixels[0..511]
 * (rows y=0..1, outside the y>=12 source crop and y=21..148 2x destination),
 * renders the 2x OLED matrix, draws a subtle dim OLED glass viewport frame, and
 * clears pixels[0..511] before returning. */

enum {
    OLED_W = 128,
    OLED_H = 64,
    OLED_WORDS_PER_ROW = OLED_W / 16, /* 8 uint16_t words = 128 bits */
    OLED_SCRATCH_WORDS = OLED_H * OLED_WORDS_PER_ROW, /* 512 words = rows 0..1 */
    OLED_OUT_X0 = (AINEKIO_FACE_WIDTH - OLED_W * 2) / 2,  /* 32 */
    OLED_OUT_Y0 = (AINEKIO_FACE_HEIGHT - OLED_H * 2) / 2, /* 21 */
    CORE_THRESHOLD_X100 = 14500U
};

static unsigned pixel_core_score_x100(const uint16_t *pixels, int ix, int iy)
{
    if (ix < 0) ix = 0;
    if (ix >= AINEKIO_FACE_WIDTH) ix = AINEKIO_FACE_WIDTH - 1;
    if (iy < 12) iy = 12; /* Keep reads strictly below scratch rows y=0..1 */
    if (iy >= AINEKIO_FACE_HEIGHT) iy = AINEKIO_FACE_HEIGHT - 1;

    const uint16_t p = pixels[iy * AINEKIO_FACE_WIDTH + ix];
    if (!p) return 0U;
    const unsigned r = (((unsigned)(p >> 11) & 31U) * 255U + 15U) / 31U;
    const unsigned g = (((unsigned)(p >> 5) & 63U) * 255U + 31U) / 63U;
    const unsigned b = (((unsigned)p & 31U) * 255U + 15U) / 31U;
    unsigned mx = r > g ? r : g;
    if (b > mx) mx = b;
    unsigned mn = r < g ? r : g;
    if (b < mn) mn = b;
    return mx * 65U + mn * 85U;
}

/* Fixed-point Q8 bilinear sample (qx = x * 256, qy = y * 256). */
static unsigned bilerp_score_q8(const uint16_t *pixels, int qx, int qy)
{
    if (qx < 0 || qy < (12 << 8) || qx >= ((AINEKIO_FACE_WIDTH - 1) << 8)) {
        return 0U;
    }
    if (qy >= ((AINEKIO_FACE_HEIGHT - 1) << 8)) {
        const int ix = qx >> 8;
        return pixel_core_score_x100(pixels, ix, AINEKIO_FACE_HEIGHT - 1);
    }
    const int x0 = qx >> 8;
    const int y0 = qy >> 8;
    const unsigned tx = (unsigned)(qx & 255);
    const unsigned ty = (unsigned)(qy & 255);
    const unsigned v00 = pixel_core_score_x100(pixels, x0, y0);
    const unsigned v10 = pixel_core_score_x100(pixels, x0 + 1, y0);
    const unsigned v01 = pixel_core_score_x100(pixels, x0, y0 + 1);
    const unsigned v11 = pixel_core_score_x100(pixels, x0 + 1, y0 + 1);
    if ((v00 | v10 | v01 | v11) == 0U) return 0U;
    const unsigned top = v00 * (256U - tx) + v10 * tx;
    const unsigned bot = v01 * (256U - tx) + v11 * tx;
    return (unsigned)(((uint64_t)top * (256U - ty) + (uint64_t)bot * ty + 32768ULL) >> 16);
}

static uint16_t pack_oled_565(uint32_t hex, unsigned gain_q8, unsigned white_lift_q8)
{
    unsigned r = (((hex >> 16) & 255U) * gain_q8 + 255U * white_lift_q8) >> 8;
    unsigned g = (((hex >> 8) & 255U) * gain_q8 + 255U * white_lift_q8) >> 8;
    unsigned b = ((hex & 255U) * gain_q8 + 255U * white_lift_q8) >> 8;
    if (r > 255U) r = 255U;
    if (g > 255U) g = 255U;
    if (b > 255U) b = 255U;
    return (uint16_t)(((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3));
}

void ainekio_face_retro_oled_render_themed(size_t index, uint64_t elapsed_ms, bool talking,
                                           const ainekio_face_theme_t *theme,
                                           uint16_t pixels[AINEKIO_FACE_WIDTH * AINEKIO_FACE_HEIGHT])
{
    if (!pixels) return;
    const ainekio_face_recipe_t *f = ainekio_face_recipe(index);
    if (!f) {
        memset(pixels, 0, AINEKIO_FACE_WIDTH * AINEKIO_FACE_HEIGHT * sizeof(*pixels));
        return;
    }

    /* Step 1: Render untinted high-contrast base geometry into pixels[0..54399]. */
    ainekio_face_visor_render_themed(index, elapsed_ms, talking, NULL, pixels);

    /* Step 2: Sample 128x64 1-bit core mask into scratch rows pixels[0..511].
     * Source y starts at 12.0 + 1.25 - 0.65 = 12.60 (row >= 12), so rows 0..1
     * never overlap source reads. */
    const int step_q8 = 640; /* 2.5 * 256 */
    const int half_q8 = 320; /* 1.25 * 256 */
    const int off_q8 = 166;  /* 0.65 * 256 */
    const int crop_y_q8 = 12 * 256;

    for (int oy = 0; oy < OLED_H; ++oy) {
        uint16_t *row_bits = &pixels[oy * OLED_WORDS_PER_ROW];
        for (int w = 0; w < OLED_WORDS_PER_ROW; ++w) row_bits[w] = 0U;
        const int cy_q8 = crop_y_q8 + oy * step_q8 + half_q8;
        for (int ox = 0; ox < OLED_W; ++ox) {
            const int cx_q8 = ox * step_q8 + half_q8;
            const unsigned center = bilerp_score_q8(pixels, cx_q8, cy_q8);
            unsigned score = center;
            if (score < CORE_THRESHOLD_X100) {
                unsigned near_max = bilerp_score_q8(pixels, cx_q8 - off_q8, cy_q8);
                unsigned n1 = bilerp_score_q8(pixels, cx_q8 + off_q8, cy_q8);
                unsigned n2 = bilerp_score_q8(pixels, cx_q8, cy_q8 - off_q8);
                unsigned n3 = bilerp_score_q8(pixels, cx_q8, cy_q8 + off_q8);
                if (n1 > near_max) near_max = n1;
                if (n2 > near_max) near_max = n2;
                if (n3 > near_max) near_max = n3;
                const unsigned near_scaled = (near_max * 82U) / 100U;
                if (near_scaled > score) score = near_scaled;
            }
            if (score >= CORE_THRESHOLD_X100) {
                row_bits[ox >> 4] |= (uint16_t)(1U << (ox & 15));
            }
        }
    }

    /* Step 3: Clear rows y=2..169, then paint 2x OLED matrix into y=21..148. */
    memset(pixels + OLED_SCRATCH_WORDS, 0,
           (AINEKIO_FACE_WIDTH * AINEKIO_FACE_HEIGHT - OLED_SCRATCH_WORDS) * sizeof(*pixels));

    /* Authentic single-phosphor 1-bit OLED emitter color per expression/theme. */
    const uint32_t phosphor = ainekio_face_resolve_color(f->color, false, theme);
    const uint16_t px_core = pack_oled_565(phosphor, 256U, 54U); /* Top-left bright subpixel */
    const uint16_t px_body = pack_oled_565(phosphor, 224U, 22U); /* Horizontal/vertical neighbor */
    const uint16_t px_grid = pack_oled_565(phosphor, 110U, 0U);  /* Bottom-right OLED matrix gap */
    const uint16_t px_bezel = pack_oled_565(phosphor, 38U, 4U);  /* Subtle 128x64 OLED glass bezel */
    const uint16_t px_tick = pack_oled_565(phosphor, 84U, 10U);  /* Corner registration ticks */

    for (int oy = 0; oy < OLED_H; ++oy) {
        const uint16_t *row_bits = &pixels[oy * OLED_WORDS_PER_ROW];
        const int py = OLED_OUT_Y0 + oy * 2;
        uint16_t *dst0 = &pixels[py * AINEKIO_FACE_WIDTH + OLED_OUT_X0];
        uint16_t *dst1 = dst0 + AINEKIO_FACE_WIDTH;
        for (int ox = 0; ox < OLED_W; ++ox) {
            if ((row_bits[ox >> 4] >> (ox & 15)) & 1U) {
                const int dx = ox * 2;
                dst0[dx] = px_core;
                dst0[dx + 1] = px_body;
                dst1[dx] = px_body;
                dst1[dx + 1] = px_grid;
            }
        }
    }

    /* Step 4: Clear scratch rows y=0..1 so top screen border stays 100% black. */
    memset(pixels, 0, OLED_SCRATCH_WORDS * sizeof(*pixels));

    /* Subtle chamfered 1px OLED module glass frame (x=28..291, y=17..152). */
    const int bx0 = OLED_OUT_X0 - 4;
    const int bx1 = OLED_OUT_X0 + OLED_W * 2 + 3;
    const int by0 = OLED_OUT_Y0 - 4;
    const int by1 = OLED_OUT_Y0 + OLED_H * 2 + 3;
    for (int x = bx0 + 3; x <= bx1 - 3; ++x) {
        pixels[by0 * AINEKIO_FACE_WIDTH + x] = px_bezel;
        pixels[by1 * AINEKIO_FACE_WIDTH + x] = px_bezel;
    }
    for (int y = by0 + 3; y <= by1 - 3; ++y) {
        pixels[y * AINEKIO_FACE_WIDTH + bx0] = px_bezel;
        pixels[y * AINEKIO_FACE_WIDTH + bx1] = px_bezel;
    }
    /* Chamfered corners + crisp corner alignment ticks. */
    for (int c = 0; c < 3; ++c) {
        const uint16_t col_c = (c == 1) ? px_tick : px_bezel;
        pixels[(by0 + 2 - c) * AINEKIO_FACE_WIDTH + (bx0 + c)] = col_c;
        pixels[(by0 + 2 - c) * AINEKIO_FACE_WIDTH + (bx1 - c)] = col_c;
        pixels[(by1 - 2 + c) * AINEKIO_FACE_WIDTH + (bx0 + c)] = col_c;
        pixels[(by1 - 2 + c) * AINEKIO_FACE_WIDTH + (bx1 - c)] = col_c;
    }
}
