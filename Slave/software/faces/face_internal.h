#pragma once
#include "ainekio/face.h"

/* Single authoritative expression recipe catalog expanded once in face.c
 * from faces.def and shared across all procedural face renderers. */

enum ainekio_eye_kind {
    EYE_DOT = 0,
    EYE_CHEER,
    EYE_SAD,
    EYE_SLANT,
    EYE_RING,
    EYE_FLAT,
    EYE_HEART,
    EYE_STAR,
    EYE_CHEVRON,
    EYE_CROSS,
    EYE_SPIRAL
};

enum ainekio_anim_kind {
    ANIM_STILL = 0,
    ANIM_BREATHE,
    ANIM_BLINK,
    ANIM_BOB,
    ANIM_SPEAK,
    ANIM_PULSE,
    ANIM_TILT,
    ANIM_LOOK,
    ANIM_SWAY,
    ANIM_WINK,
    ANIM_THINK,
    ANIM_INQUIRE,
    ANIM_ATTEND
};

enum ainekio_accent_kind {
    ACCENT_NONE = 0,
    ACCENT_SMILE,
    ACCENT_TEAR,
    ACCENT_FROWN,
    ACCENT_OOH,
    ACCENT_SLEEP,
    ACCENT_QUESTION,
    ACCENT_ELLIPSIS,
    ACCENT_FLAT_MOUTH,
    ACCENT_SPEED,
    ACCENT_BUBBLES,
    ACCENT_NOTES,
    ACCENT_BLUSH,
    ACCENT_SWEAT,
    ACCENT_ZIGZAG
};

enum ainekio_face_color {
    AINEKIO_COLOR_CYAN   = 0x20cfffU,
    AINEKIO_COLOR_BLUE   = 0x469affU,
    AINEKIO_COLOR_RED    = 0xff475dU,
    AINEKIO_COLOR_GOLD   = 0xffcd48U,
    AINEKIO_COLOR_INDIGO = 0x8286ffU,
    AINEKIO_COLOR_PINK   = 0xff70bfU,
    AINEKIO_COLOR_VIOLET = 0xc88bffU,
    AINEKIO_COLOR_TEAL   = 0x33efcbU
};

typedef struct {
    const char *name;
    enum ainekio_eye_kind left, right;
    uint32_t color;
    enum ainekio_anim_kind animation;
    enum ainekio_accent_kind accent;
    float gaze_x, gaze_y;
    uint32_t period_ms;
} ainekio_face_recipe_t;

const ainekio_face_recipe_t *ainekio_face_recipe(size_t index);

/* Resolve a 24-bit 0xRRGGBB color through the active theme.
 * Returns authored_hex bit-identically when theme == NULL or theme->hue_deg < 0. */
uint32_t ainekio_face_resolve_color(uint32_t authored_hex, bool is_accent,
                                    const ainekio_face_theme_t *theme);

void ainekio_face_visor_render_themed(size_t index, uint64_t elapsed_ms, bool talking,
                                      const ainekio_face_theme_t *theme,
                                      uint16_t pixels[AINEKIO_FACE_WIDTH * AINEKIO_FACE_HEIGHT]);
void ainekio_face_cyclops_render_themed(size_t index, uint64_t elapsed_ms, bool talking,
                                        const ainekio_face_theme_t *theme,
                                        uint16_t pixels[AINEKIO_FACE_WIDTH * AINEKIO_FACE_HEIGHT]);
void ainekio_face_retro_oled_render_themed(size_t index, uint64_t elapsed_ms, bool talking,
                                           const ainekio_face_theme_t *theme,
                                           uint16_t pixels[AINEKIO_FACE_WIDTH * AINEKIO_FACE_HEIGHT]);
void ainekio_face_mecha_slit_render_themed(size_t index, uint64_t elapsed_ms, bool talking,
                                           const ainekio_face_theme_t *theme,
                                           uint16_t pixels[AINEKIO_FACE_WIDTH * AINEKIO_FACE_HEIGHT]);
void ainekio_face_aperture_render_themed(size_t index, uint64_t elapsed_ms, bool talking,
                                         const ainekio_face_theme_t *theme,
                                         uint16_t pixels[AINEKIO_FACE_WIDTH * AINEKIO_FACE_HEIGHT]);
