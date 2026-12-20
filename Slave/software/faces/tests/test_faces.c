#include "ainekio/face.h"
#include <assert.h>
#include <inttypes.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

enum { FACE_PIXELS = AINEKIO_FACE_WIDTH * AINEKIO_FACE_HEIGHT };

static uint16_t guarded[FACE_PIXELS + 2];
static uint16_t reference[FACE_PIXELS];
static uint16_t themed_buf[FACE_PIXELS];
static uint16_t style_defaults[AINEKIO_FACE_STYLE_COUNT][FACE_PIXELS];

static uint64_t fnv1a_pixels(uint64_t h, const uint16_t *px, size_t count)
{
    for (size_t i = 0; i < count; ++i) {
        h ^= (uint64_t)(px[i] & 0xFFU);
        h *= UINT64_C(1099511628211);
        h ^= (uint64_t)((px[i] >> 8) & 0xFFU);
        h *= UINT64_C(1099511628211);
    }
    return h;
}

static void assert_clean_border_and_guards(const uint16_t *g, unsigned min_lit, unsigned max_lit)
{
    assert(g[0] == 0xa55aU && g[FACE_PIXELS + 1] == 0xa55aU);
    const uint16_t *px = g + 1;
    unsigned lit = 0;
    for (unsigned j = 0; j < FACE_PIXELS; ++j) lit += (px[j] != 0U);
    assert(lit >= min_lit && lit <= max_lit);
    for (unsigned x = 0; x < AINEKIO_FACE_WIDTH; ++x) {
        assert(!px[x]);
        assert(!px[(AINEKIO_FACE_HEIGHT - 1) * AINEKIO_FACE_WIDTH + x]);
    }
    for (unsigned y = 0; y < AINEKIO_FACE_HEIGHT; ++y) {
        assert(!px[y * AINEKIO_FACE_WIDTH]);
        assert(!px[y * AINEKIO_FACE_WIDTH + AINEKIO_FACE_WIDTH - 1]);
    }
}

int main(void)
{
    /* 0. Style catalog & lookup helpers contract. */
    assert(ainekio_face_style_count() == 5U);
    const char *expected_styles[5] = {"visor", "cyclops", "retro_oled", "mecha_slit", "aperture"};
    for (unsigned s = 0; s < 5U; ++s) {
        const ainekio_face_style_t st = (ainekio_face_style_t)s;
        assert(ainekio_face_style_name(st) && !strcmp(ainekio_face_style_name(st), expected_styles[s]));
        assert(ainekio_face_style_label(st) && strlen(ainekio_face_style_label(st)) > 0);
        ainekio_face_style_t found = AINEKIO_FACE_STYLE_COUNT;
        assert(ainekio_face_style_find(expected_styles[s], &found) && found == st);
        const ainekio_face_theme_t def = ainekio_face_theme_default(st);
        assert(def.style == st && def.hue_deg == AINEKIO_FACE_HUE_AUTO && !def.tint_all);
    }
    ainekio_face_style_t invalid_style;
    assert(!ainekio_face_style_find(NULL, &invalid_style));
    assert(!ainekio_face_style_find("unknown_skin", &invalid_style));
    assert(!ainekio_face_style_name(AINEKIO_FACE_STYLE_COUNT));
    assert(!ainekio_face_style_label(AINEKIO_FACE_STYLE_COUNT));

    /* 1. Original V2 Visor 17ms full-sweep geometry & placement contract. */
    for (size_t i = 0; i < ainekio_face_count(); ++i) {
        size_t resolved;
        assert(ainekio_face_find(ainekio_face_name(i), &resolved) && resolved == i);
        for (unsigned t = 0; t < ainekio_face_period_ms(i); t += 17) {
            for (unsigned talking = 0; talking < 2; ++talking) {
                guarded[0] = guarded[FACE_PIXELS + 1] = 0xa55aU;
                ainekio_face_render(i, t, talking != 0, guarded + 1);
                assert_clean_border_and_guards(guarded, 101U, FACE_PIXELS / 2U);
            }
        }
    }
    size_t base;
    assert(ainekio_face_find("default", &base));
    ainekio_face_render(base, 0, false, reference);
    assert(reference[93 * 320 + 82] && reference[93 * 320 + 238]);
    assert(!reference[93 * 320 + AINEKIO_FACE_WIDTH / 2]); /* no central eye/mouth */
    unsigned left = 320, right = 0, top = 170, bottom = 0;
    for (unsigned y = 0; y < AINEKIO_FACE_HEIGHT; ++y) {
        for (unsigned x = 0; x < AINEKIO_FACE_WIDTH; ++x) {
            if (x) assert(reference[y * AINEKIO_FACE_WIDTH + x] ==
                          reference[y * AINEKIO_FACE_WIDTH + AINEKIO_FACE_WIDTH - x]);
            if (reference[y * AINEKIO_FACE_WIDTH + x]) {
                if (x < left) left = x;
                if (x > right) right = x;
                if (y < top) top = y;
                if (y > bottom) bottom = y;
            }
        }
    }
    assert(left < 12 && right > 308 && left == AINEKIO_FACE_WIDTH - right);
    assert(top == 46 && bottom == 146);
    ainekio_face_render(base, 0, false, guarded + 1);
    assert(!memcmp(reference, guarded + 1, sizeof(reference)));
    ainekio_face_render(base, 0, true, guarded + 1);
    assert(memcmp(reference, guarded + 1, sizeof(reference)));
    size_t unused;
    assert(!ainekio_face_find("missing_face", &unused));
    printf("%zu wide faces: full-panel centering, size, animated glow clearance and speech overlay passed\n",
           ainekio_face_count());

    /* 2. Bit-exact pixel regression check for visor & cyclops via ainekio_face_render_themed
     * against both legacy wrappers AND pre-refactor 64-bit FNV-1a reference digests. */
    uint64_t h_visor = UINT64_C(14695981039346656037);
    uint64_t h_cyclops = UINT64_C(14695981039346656037);
    const ainekio_face_theme_t visor_default = ainekio_face_theme_default(AINEKIO_FACE_STYLE_VISOR);
    const ainekio_face_theme_t cyclops_default = ainekio_face_theme_default(AINEKIO_FACE_STYLE_CYCLOPS);

    for (size_t i = 0; i < ainekio_face_count(); ++i) {
        const uint32_t period = ainekio_face_period_ms(i);
        for (unsigned step = 0; step < 4; ++step) {
            const uint64_t t = (uint64_t)period * step / 4U;
            for (unsigned talking = 0; talking < 2; ++talking) {
                ainekio_face_render(i, t, talking != 0, reference);
                ainekio_face_render_themed(i, t, talking != 0, &visor_default, themed_buf);
                assert(!memcmp(reference, themed_buf, sizeof(reference)));
                h_visor = fnv1a_pixels(h_visor, themed_buf, FACE_PIXELS);

                ainekio_face_cyclops_render(i, t, talking != 0, reference);
                ainekio_face_render_themed(i, t, talking != 0, &cyclops_default, themed_buf);
                assert(!memcmp(reference, themed_buf, sizeof(reference)));
                h_cyclops = fnv1a_pixels(h_cyclops, themed_buf, FACE_PIXELS);
            }
        }
    }
    assert(h_visor == UINT64_C(0x770bbcf91ffaa604));
    assert(h_cyclops == UINT64_C(0x95c071dd2526d032));
    printf("bit-exact legacy regression passed: visor=0x%016" PRIx64 " cyclops=0x%016" PRIx64 "\n",
           h_visor, h_cyclops);

    /* 3. V3 Cyclops anatomy & idle panoramic saccade checks. */
    ainekio_face_cyclops_render(base, 0, false, reference);
    assert(reference[(85 - 61) * 320 + 160] && reference[(85 + 61) * 320 + 160]);
    assert(reference[85 * 320 + (160 - 26)] && reference[85 * 320 + (160 + 26)]);
    assert(reference[85 * 320 + (160 - 85)] && reference[85 * 320 + (160 + 85)]);
    static uint16_t glance_r[FACE_PIXELS], glance_l[FACE_PIXELS];
    ainekio_face_cyclops_render(base, 3500, false, glance_r);
    ainekio_face_cyclops_render(base, 9000, false, glance_l);
    double sum_r = 0, cnt_r = 0, sum_l = 0, cnt_l = 0;
    for (unsigned y = 0; y < AINEKIO_FACE_HEIGHT; ++y) {
        for (unsigned x = 0; x < AINEKIO_FACE_WIDTH; ++x) {
            if (x == 0 || x == AINEKIO_FACE_WIDTH - 1 || y == 0 || y == AINEKIO_FACE_HEIGHT - 1) {
                assert(!glance_r[y * AINEKIO_FACE_WIDTH + x] && !glance_l[y * AINEKIO_FACE_WIDTH + x]);
            }
            if (glance_r[y * AINEKIO_FACE_WIDTH + x]) { sum_r += x; cnt_r += 1; }
            if (glance_l[y * AINEKIO_FACE_WIDTH + x]) { sum_l += x; cnt_l += 1; }
        }
    }
    assert(cnt_r > 1000 && cnt_l > 1000);
    assert(sum_r / cnt_r > 175.0 && sum_l / cnt_l < 145.0);

    /* 4. Full 5-style procedural contract: border clearance, determinism, speech delta,
     * expression distinctness, mutual skin distinctness, and hue/monochrome tinting. */
    const char *distinct_exprs[] = {
        "happy", "angry", "surprised", "love", "sleepy", "sad", "excited", "curious", "freaky", "dead"
    };
    size_t idx_angry, idx_love, idx_excited, idx_sad;
    assert(ainekio_face_find("angry", &idx_angry));
    assert(ainekio_face_find("love", &idx_love));
    assert(ainekio_face_find("excited", &idx_excited));
    assert(ainekio_face_find("sad", &idx_sad));

    for (unsigned s = 0; s < (unsigned)AINEKIO_FACE_STYLE_COUNT; ++s) {
        const ainekio_face_style_t style = (ainekio_face_style_t)s;
        const ainekio_face_theme_t theme_auto = ainekio_face_theme_default(style);
        const unsigned max_lit = (style == AINEKIO_FACE_STYLE_CYCLOPS ||
                                  style == AINEKIO_FACE_STYLE_APERTURE)
                                 ? (FACE_PIXELS * 3U / 4U) : (FACE_PIXELS / 2U);

        for (size_t i = 0; i < ainekio_face_count(); ++i) {
            const uint32_t period = ainekio_face_period_ms(i);
            for (unsigned step = 0; step < 4; ++step) {
                const uint64_t t = (uint64_t)period * step / 4U;
                for (unsigned talking = 0; talking < 2; ++talking) {
                    guarded[0] = guarded[FACE_PIXELS + 1] = 0xa55aU;
                    ainekio_face_render_themed(i, t, talking != 0, &theme_auto, guarded + 1);
                    assert_clean_border_and_guards(guarded, 100U, max_lit);
                }
            }
        }

        /* Determinism & vocal modulation on resting default expression. */
        ainekio_face_render_themed(base, 0, false, &theme_auto, style_defaults[s]);
        ainekio_face_render_themed(base, 0, false, &theme_auto, themed_buf);
        assert(!memcmp(style_defaults[s], themed_buf, sizeof(themed_buf)));
        ainekio_face_render_themed(base, 120, true, &theme_auto, themed_buf);
        assert(memcmp(style_defaults[s], themed_buf, sizeof(themed_buf)));

        /* Expression distinctness across every style. */
        for (size_t k = 0; k < sizeof(distinct_exprs) / sizeof(distinct_exprs[0]); ++k) {
            size_t idx;
            assert(ainekio_face_find(distinct_exprs[k], &idx));
            ainekio_face_render_themed(idx, 250, false, &theme_auto, themed_buf);
            assert(memcmp(style_defaults[s], themed_buf, sizeof(themed_buf)));
        }

        /* Hue tinting contract:
         * - Identity tint (hue_deg=38, tint_all=false) tints CYAN/BLUE faces (default, sad)
         *   while preserving semantic emotion colors (RED angry, PINK love, GOLD excited).
         * - Monochrome tint (hue_deg=38, tint_all=true) tints every expression & accent to warm amber. */
        const ainekio_face_theme_t theme_id_amber = {
            .style = style, .hue_deg = 38, .tint_all = false
        };
        const ainekio_face_theme_t theme_mono_amber = {
            .style = style, .hue_deg = 38, .tint_all = true
        };

        ainekio_face_render_themed(base, 0, false, &theme_id_amber, themed_buf);
        assert(memcmp(style_defaults[s], themed_buf, sizeof(themed_buf)));

        ainekio_face_render_themed(idx_sad, 200, false, &theme_auto, reference);
        ainekio_face_render_themed(idx_sad, 200, false, &theme_id_amber, themed_buf);
        assert(memcmp(reference, themed_buf, sizeof(themed_buf)));

        const size_t semantic_faces[3] = {idx_angry, idx_love, idx_excited};
        for (size_t k = 0; k < 3; ++k) {
            ainekio_face_render_themed(semantic_faces[k], 200, false, &theme_auto, reference);
            ainekio_face_render_themed(semantic_faces[k], 200, false, &theme_id_amber, themed_buf);
            assert(!memcmp(reference, themed_buf, sizeof(themed_buf)));

            /* Monochrome tint_all=true must override semantic colors into warm amber (R >= B). */
            ainekio_face_render_themed(semantic_faces[k], 200, false, &theme_mono_amber, themed_buf);
            assert(memcmp(reference, themed_buf, sizeof(themed_buf)));
            unsigned warm_pixels = 0;
            for (unsigned p = 0; p < FACE_PIXELS; ++p) {
                const uint16_t px = themed_buf[p];
                if (!px) continue;
                const unsigned r5 = (px >> 11) & 31U;
                const unsigned b5 = px & 31U;
                assert(r5 >= b5);
                if (r5 > b5 + 4U) ++warm_pixels;
            }
            assert(warm_pixels > 50U);
        }

        /* Mutual distinctness against all previously verified styles. */
        for (unsigned prev = 0; prev < s; ++prev) {
            assert(memcmp(style_defaults[s], style_defaults[prev], sizeof(themed_buf)));
        }
        printf("style[%u]=%s: 59 expressions, 1px border, speech overlay, and hue/monochrome tinting passed\n",
               s, ainekio_face_style_name(style));
    }

    return 0;
}
