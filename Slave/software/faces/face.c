#include "ainekio/face.h"
#include "face_internal.h"
#include "light_mask.h"
#include <math.h>
#include <string.h>

#define DOT EYE_DOT
#define CHEER EYE_CHEER
#define SAD EYE_SAD
#define SLANT EYE_SLANT
#define RING EYE_RING
#define FLAT EYE_FLAT
#define HEART EYE_HEART
#define STAR EYE_STAR
#define CHEVRON EYE_CHEVRON
#define CROSS EYE_CROSS
#define SPIRAL EYE_SPIRAL

#define STILL ANIM_STILL
#define BREATHE ANIM_BREATHE
#define BLINK ANIM_BLINK
#define BOB ANIM_BOB
#define SPEAK ANIM_SPEAK
#define PULSE ANIM_PULSE
#define TILT ANIM_TILT
#define LOOK ANIM_LOOK
#define SWAY ANIM_SWAY
#define WINK ANIM_WINK
#define THINK ANIM_THINK
#define INQUIRE ANIM_INQUIRE
#define ATTEND ANIM_ATTEND

#define NONE ACCENT_NONE
#define SMILE ACCENT_SMILE
#define TEAR ACCENT_TEAR
#define FROWN ACCENT_FROWN
#define OOH ACCENT_OOH
#define SLEEP ACCENT_SLEEP
#define QUESTION ACCENT_QUESTION
#define ELLIPSIS ACCENT_ELLIPSIS
#define FLAT_MOUTH ACCENT_FLAT_MOUTH
#define SPEED ACCENT_SPEED
#define BUBBLES ACCENT_BUBBLES
#define NOTES ACCENT_NOTES
#define BLUSH ACCENT_BLUSH
#define SWEAT ACCENT_SWEAT
#define ZIGZAG ACCENT_ZIGZAG

#define CYAN AINEKIO_COLOR_CYAN
#define BLUE AINEKIO_COLOR_BLUE
#define RED AINEKIO_COLOR_RED
#define GOLD AINEKIO_COLOR_GOLD
#define INDIGO AINEKIO_COLOR_INDIGO
#define PINK AINEKIO_COLOR_PINK
#define VIOLET AINEKIO_COLOR_VIOLET
#define TEAL AINEKIO_COLOR_TEAL

#define FACE(n, l, r, c, a, d, x, y, p) {#n, l, r, c, a, d, (float)(x), (float)(y), (uint32_t)(p)},
static const ainekio_face_recipe_t faces[] = {
#include "faces.def"
};
#undef FACE

typedef struct {
    const char *name;
    const char *label;
} style_meta_t;

static const style_meta_t styles[AINEKIO_FACE_STYLE_COUNT] = {
    {"visor", "Visor (V2)"},
    {"cyclops", "Cyclops (V3)"},
    {"retro_oled", "Retro OLED (V1)"},
    {"mecha_slit", "Mecha Slit"},
    {"aperture", "Aperture"},
};

size_t ainekio_face_count(void) { return sizeof(faces) / sizeof(faces[0]); }
const char *ainekio_face_name(size_t i) { return i < ainekio_face_count() ? faces[i].name : NULL; }
uint32_t ainekio_face_period_ms(size_t i) { return i < ainekio_face_count() ? faces[i].period_ms : 0; }
const ainekio_face_recipe_t *ainekio_face_recipe(size_t i)
{
    return i < ainekio_face_count() ? &faces[i] : NULL;
}

bool ainekio_face_find(const char *name, size_t *index)
{
    if (!name || !index) return false;
    for (size_t i = 0; i < ainekio_face_count(); ++i)
        if (!strcmp(name, faces[i].name)) { *index = i; return true; }
    return false;
}

size_t ainekio_face_style_count(void) { return (size_t)AINEKIO_FACE_STYLE_COUNT; }

const char *ainekio_face_style_name(ainekio_face_style_t style)
{
    return (unsigned)style < (unsigned)AINEKIO_FACE_STYLE_COUNT ? styles[style].name : NULL;
}

const char *ainekio_face_style_label(ainekio_face_style_t style)
{
    return (unsigned)style < (unsigned)AINEKIO_FACE_STYLE_COUNT ? styles[style].label : NULL;
}

bool ainekio_face_style_find(const char *name, ainekio_face_style_t *style)
{
    if (!name || !style) return false;
    for (unsigned i = 0; i < (unsigned)AINEKIO_FACE_STYLE_COUNT; ++i) {
        if (!strcmp(name, styles[i].name)) {
            *style = (ainekio_face_style_t)i;
            return true;
        }
    }
    return false;
}

ainekio_face_theme_t ainekio_face_theme_default(ainekio_face_style_t style)
{
    const ainekio_face_style_t valid =
        (unsigned)style < (unsigned)AINEKIO_FACE_STYLE_COUNT ? style : AINEKIO_FACE_STYLE_VISOR;
    return (ainekio_face_theme_t){
        .style = valid,
        .hue_deg = AINEKIO_FACE_HUE_AUTO,
        .tint_all = false,
    };
}

static uint32_t hsv_to_hex(float h_deg, float s, float v)
{
    while (h_deg < 0.0F) h_deg += 360.0F;
    while (h_deg >= 360.0F) h_deg -= 360.0F;
    if (s < 0.0F) s = 0.0F;
    if (s > 1.0F) s = 1.0F;
    if (v < 0.0F) v = 0.0F;
    if (v > 1.0F) v = 1.0F;

    const float c = v * s;
    const float sector = h_deg / 60.0F;
    const float x = c * (1.0F - fabsf(fmodf(sector, 2.0F) - 1.0F));
    const float m = v - c;
    float r = 0.0F, g = 0.0F, b = 0.0F;
    if (sector < 1.0F)      { r = c; g = x; b = 0.0F; }
    else if (sector < 2.0F) { r = x; g = c; b = 0.0F; }
    else if (sector < 3.0F) { r = 0.0F; g = c; b = x; }
    else if (sector < 4.0F) { r = 0.0F; g = x; b = c; }
    else if (sector < 5.0F) { r = x; g = 0.0F; b = c; }
    else                    { r = c; g = 0.0F; b = x; }

    const uint32_t ri = (uint32_t)((r + m) * 255.0F + 0.5F);
    const uint32_t gi = (uint32_t)((g + m) * 255.0F + 0.5F);
    const uint32_t bi = (uint32_t)((b + m) * 255.0F + 0.5F);
    return ((ri > 255U ? 255U : ri) << 16) |
           ((gi > 255U ? 255U : gi) << 8) |
           (bi > 255U ? 255U : bi);
}

uint32_t ainekio_face_resolve_color(uint32_t authored_hex, bool is_accent,
                                    const ainekio_face_theme_t *theme)
{
    if (!theme || theme->hue_deg < 0) return authored_hex;

    const bool is_identity = (authored_hex == AINEKIO_COLOR_CYAN ||
                              authored_hex == AINEKIO_COLOR_TEAL ||
                              authored_hex == AINEKIO_COLOR_BLUE);
    if (!theme->tint_all && !is_identity) return authored_hex;

    const float r = (float)((authored_hex >> 16) & 255U) / 255.0F;
    const float g = (float)((authored_hex >> 8) & 255U) / 255.0F;
    const float b = (float)(authored_hex & 255U) / 255.0F;
    const float mx = fmaxf(r, fmaxf(g, b));
    const float mn = fminf(r, fminf(g, b));
    const float v = mx > 0.01F ? mx : 1.0F;
    float s = mx > 0.01F ? (mx - mn) / mx : 0.85F;

    float h = (float)(theme->hue_deg % 360);
    if (h < 0.0F) h += 360.0F;

    if (theme->tint_all) {
        /* Monochrome terminal/phosphor tint: uniform target hue across every face & accent. */
        if (s < 0.84F) s = 0.84F;
    } else {
        /* Identity family tint: preserve subtle TEAL/BLUE separation relative to base hue. */
        if (authored_hex == AINEKIO_COLOR_TEAL) {
            h -= 18.0F;
        } else if (authored_hex == AINEKIO_COLOR_BLUE) {
            h += 18.0F;
        } else if (is_accent) {
            h -= 10.0F;
        }
    }
    return hsv_to_hex(h, s, v);
}

/* White-centered lights with colored edges and a soft halo. Moving expression
 * strokes use bounded geometry; the recurring side ribbons use a baked mask.
 * Both share this shading and maximum blending so joints do not flare.
 * No blur pass, image cache or additional framebuffer is needed. */
typedef struct {
    uint16_t *pixels;
    uint32_t color;
    float light, halo_width, halo_inverse, halo_strength;
} canvas_t;
static void halo(canvas_t *c, float pulse)
{
    c->halo_width = 12 + 4 * pulse;
    c->halo_inverse = 1 / c->halo_width;
    c->halo_strength = .22F + .12F * pulse;
}
/* Geometry and color inputs here are finite. Inline clamps avoid repeated
 * libm calls in the inner pixel loop, especially on the microcontroller. */
static float unit(float value) { return value < 0 ? 0 : value > 1 ? 1 : value; }
static unsigned channel(float value) { return value > 255 ? 255 : (unsigned)value; }
static uint16_t shade(const canvas_t *c, float edge)
{
    float halo_v = unit(1.F - (edge > 0 ? edge : 0) * c->halo_inverse);
    float coverage = unit(.8F - edge);
    float core = unit(-edge - .35F) * .98F;
    float glow = (coverage + halo_v * halo_v * c->halo_strength) * c->light;
    unsigned r = channel(((c->color >> 16) & 255) * glow + 245 * core) >> 3;
    unsigned g = channel(((c->color >> 8) & 255) * glow + 245 * core) >> 2;
    unsigned b = channel((c->color & 255) * glow + 245 * core) >> 3;
    return (uint16_t)((r << 11) | (g << 5) | b);
}
static void blend(canvas_t *c, int x, int y, uint16_t color)
{
    unsigned r = (color >> 11) & 31, g = (color >> 5) & 63, b = color & 31;
    uint16_t *p = &c->pixels[y * AINEKIO_FACE_WIDTH + x];
    unsigned previous_r = (*p >> 11) & 31, previous_g = (*p >> 5) & 63, previous_b = *p & 31;
    r = r > previous_r ? r : previous_r;
    g = g > previous_g ? g : previous_g;
    b = b > previous_b ? b : previous_b;
    *p = (uint16_t)((r << 11) | (g << 5) | b);
}
static void pixel(canvas_t *c, int x, int y, float distance, float radius)
{ blend(c, x, y, shade(c, distance - radius)); }

/* The two permanent side lights used to redraw 80 overlapping line segments.
 * Their shared flash mask removes that geometry/distance work. Only this
 * 512-byte stack palette changes with the glow; no RAM image cache is needed.
 * Interpolating the mask retains smooth fractional-pixel gaze movement. */
static void side_light(canvas_t *c, float dx, float dy, bool mirror)
{
    uint16_t palette[256];
    for (unsigned i = 0; i < 256; ++i) palette[i] = shade(c, (float)i * .125F - 8);
    if (mirror) dx = -dx;
    const int ox = (int)floorf(dx), oy = (int)floorf(dy);
    const unsigned fx = (unsigned)((dx - ox) * 256), fy = (unsigned)((dy - oy) * 256);
    for (int y = 1; y < LIGHT_HEIGHT; ++y) {
        const int py = LIGHT_Y + y + oy + AINEKIO_FACE_OFFSET_Y;
        if (py < 0 || py >= AINEKIO_FACE_HEIGHT) continue;
        for (int x = 1; x < LIGHT_WIDTH; ++x) {
            const int px = mirror ? AINEKIO_FACE_WIDTH - LIGHT_X - x - ox : LIGHT_X + x + ox;
            if (px < 0 || px >= AINEKIO_FACE_WIDTH) continue;
            const unsigned i = (unsigned)(y * LIGHT_WIDTH + x);
            const unsigned bottom = light_mask[i] * (256 - fx) + light_mask[i - 1] * fx;
            const unsigned top = light_mask[i - LIGHT_WIDTH] * (256 - fx) + light_mask[i - LIGHT_WIDTH - 1] * fx;
            const unsigned index = (bottom * (256 - fy) + top * fy + 32768) >> 16;
            const uint16_t color = palette[index];
            if (color) blend(c, px, py, color);
        }
    }
}
static void line(canvas_t *c, float ax, float ay, float bx, float by, float width)
{
    /* Fit the wide layout around the panel center before rasterizing.
     * Keep strokes and dot pupils round, with glow in screen pixels. */
    const float cx = AINEKIO_FACE_WIDTH * .5F, cy = AINEKIO_FACE_HEIGHT * .5F;
    ax = cx + (ax - cx) * AINEKIO_FACE_SCALE_X; ay = cy + (ay - cy) * AINEKIO_FACE_SCALE_Y;
    bx = cx + (bx - cx) * AINEKIO_FACE_SCALE_X; by = cy + (by - cy) * AINEKIO_FACE_SCALE_Y;
    ay += AINEKIO_FACE_OFFSET_Y; by += AINEKIO_FACE_OFFSET_Y;
    width *= AINEKIO_FACE_SCALE_X;
    float radius = width * .5F, pad = radius + c->halo_width, dx = bx - ax, dy = by - ay, length = dx * dx + dy * dy;
    const float inverse_length = length > 0 ? 1 / length : 0;
    const float extent_squared = pad * pad;
    int x0 = (int)fmaxf(0, floorf(fminf(ax, bx) - pad)), x1 = (int)fminf(319, ceilf(fmaxf(ax, bx) + pad));
    int y0 = (int)fmaxf(0, floorf(fminf(ay, by) - pad)), y1 = (int)fminf(169, ceilf(fmaxf(ay, by) + pad));
    for (int y = y0; y <= y1; ++y) for (int x = x0; x <= x1; ++x) {
        float u = unit(((x - ax) * dx + (y - ay) * dy) * inverse_length);
        float px = x - ax - u * dx, py = y - ay - u * dy;
        const float distance_squared = px * px + py * py;
        if (distance_squared <= extent_squared)
            pixel(c, x, y, sqrtf(distance_squared), radius);
    }
}
static void dot(canvas_t *c, float x, float y, float radius) { line(c, x, y, x, y, 2 * radius); }
static void arc(canvas_t *c, float x, float y, float rx, float ry, float start, float end, float width)
{
    float px = x + rx * cosf(start), py = y + ry * sinf(start);
    const int steps = 20;
    for (int i = 1; i <= steps; ++i) {
        float a = start + (end - start) * i / steps, nx = x + rx * cosf(a), ny = y + ry * sinf(a);
        line(c, px, py, nx, ny, width); px = nx; py = ny;
    }
}
static void eye(canvas_t *c, enum ainekio_eye_kind type, float x, float y, float side, float open)
{
    const float pi = 3.141592654F;
    if (open < .15F) { line(c, x - 9, y, x + 9, y, 3); return; }
    switch (type) {
    case DOT: dot(c, x, y, 5.2F * open); break;
    case FLAT: line(c, x - 12, y, x + 12, y, 4); break;
    case CHEER: arc(c, x, y + 6, 15, 15 * open, pi, 2 * pi, 4); break;
    case SAD: arc(c, x, y + 14, 16, 16 * open, pi * 1.12F, pi * 1.88F, 3.8F);
        dot(c, x, y + 5, 3); break;
    case SLANT: line(c, x - 15, y - 7 * side, x + 15, y + 7 * side, 5);
        line(c, x - 10, y + 8, x + 10, y + 8, 3); break;
    case RING: arc(c, x, y, 12, 16 * open, 0, 2 * pi, 3.8F); break;
    case CHEVRON: line(c, x - 12 * side, y - 12 * open, x + 5 * side, y, 4);
        line(c, x + 5 * side, y, x - 12 * side, y + 12 * open, 4); break;
    case CROSS: line(c, x - 10, y - 11 * open, x + 10, y + 11 * open, 4);
        line(c, x + 10, y - 11 * open, x - 10, y + 11 * open, 4); break;
    case HEART: {
        float px = x, py = y - 5;
        for (int i = 1; i <= 48; ++i) {
            float t = 2 * pi * i / 48, st = sinf(t);
            float nx = x + 15 * st * st * st, ny = y - (13 * cosf(t) - 5 * cosf(2 * t) - 2 * cosf(3 * t) - cosf(4 * t)) * open;
            line(c, px, py, nx, ny, 4); px = nx; py = ny;
        }
        break;
    }
    case STAR: {
        float px = x, py = y - 18 * open;
        for (int i = 1; i <= 10; ++i) {
            float a = -pi / 2 + pi * i / 5, r = i % 2 ? 7 : 18;
            float nx = x + r * cosf(a), ny = y + r * sinf(a) * open;
            line(c, px, py, nx, ny, 3.5F); px = nx; py = ny;
        }
        break;
    }
    case SPIRAL: {
        float px = x, py = y;
        for (int i = 1; i <= 48; ++i) {
            float a = i * pi / 12, r = i * .3F;
            float nx = x + r * cosf(a), ny = y + r * sinf(a) * open;
            line(c, px, py, nx, ny, 3); px = nx; py = ny;
        }
        break;
    }
    }
}
static float ease(float t) { return t * t * (3 - 2 * t); }
static float blink(float t, float start, float end)
{
    if (t <= start || t >= end) return 1;
    return ease(fabsf(2 * (t - start) / (end - start) - 1));
}

/* Pauses between glances make thinking read as a gesture rather than a
 * perpetual eye oscillation. Matching endpoints keep the loop continuous.
 * Pure sampling also preserves seek/replay and motion cue timing. */
typedef struct { float at, x, y, tilt, right_open; } thought_key_t;
static void thought(float t, float *x, float *y, float *tilt, float *right_open)
{
    static const thought_key_t keys[] = {
        {0, 0, 0, 0, 1}, {.12F, 6, -5, -2, 1}, {.28F, 6, -5, -2, 1},
        {.42F, -12, -2, 3, 1}, {.53F, -12, -2, 3, 1},
        {.61F, -9, 0, 4, .4F}, {.68F, -9, 0, 4, .4F},
        {.78F, 0, 0, 0, 1}, {1, 0, 0, 0, 1},
    };
    for (size_t i = 1; i < sizeof(keys) / sizeof(keys[0]); ++i) {
        if (t > keys[i].at) continue;
        const thought_key_t *a = &keys[i - 1], *b = &keys[i];
        const float u = ease((t - a->at) / (b->at - a->at));
        *x += a->x + (b->x - a->x) * u; *y += a->y + (b->y - a->y) * u;
        *tilt = a->tilt + (b->tilt - a->tilt) * u;
        *right_open = a->right_open + (b->right_open - a->right_open) * u;
        return;
    }
}

void ainekio_face_visor_render_themed(size_t index, uint64_t elapsed_ms, bool talking,
                                      const ainekio_face_theme_t *theme,
                                      uint16_t pixels[AINEKIO_FACE_WIDTH * AINEKIO_FACE_HEIGHT])
{
    if (!pixels) return;
    memset(pixels, 0, AINEKIO_FACE_WIDTH * AINEKIO_FACE_HEIGHT * sizeof(*pixels));
    if (index >= ainekio_face_count()) return;
    const ainekio_face_recipe_t *f = &faces[index];
    const float pi = 3.141592654F, t = (float)(elapsed_ms % f->period_ms) / f->period_ms;
    const float wave = sinf(2 * pi * t);
    const uint32_t main_color = ainekio_face_resolve_color(f->color, false, theme);
    canvas_t c = {.pixels = pixels, .color = main_color, .light = 1};
    const float halo_cycles = f->animation == THINK ? 2 : 1;
    const float halo_phase = 2 * pi * t * halo_cycles;
    /* Still faces stay still. Other expressions inherit their own cadence;
     * Thinking gently passes the pulse from the left lights to the right. */
    halo(&c, f->animation == STILL ? .35F : .5F + .5F * cosf(halo_phase));
    float gx = f->gaze_x, gy = f->gaze_y, tilt = 0, open = 1, right_open = 1;
    if (f->animation == BOB) gy += 3 * wave;
    if (f->animation == SWAY) gx += 7 * wave;
    if (f->animation == LOOK) gx += 4 * wave;
    if (f->animation == TILT) tilt = 5 * wave;
    if (f->animation == BREATHE || f->animation == PULSE) c.light = .92F + .08F * cosf(2 * pi * t);
    if (f->animation == BLINK) open = fabsf(2 * t - 1);
    else if (f->animation == BREATHE && t > .89F && t < .96F) open = fabsf((t - .925F) / .035F);
    right_open = open;
    if (f->animation == WINK && t > .3F && t < .6F) right_open = fabsf((t - .45F) / .15F);
    if (f->animation == THINK) {
        thought(t, &gx, &gy, &tilt, &right_open);
        open = blink(t, .84F, .89F); right_open *= open;
        c.light = .94F + .06F * cosf(4 * pi * t);
    }
    if (f->animation == INQUIRE) {
        /* Look, hold the question, then settle; the ring eye opens wider. */
        const float lean = t < .22F ? ease(t / .22F) : t < .5F ? 1 :
                           t < .76F ? 1 - ease((t - .5F) / .26F) : 0;
        gx += 5 * lean; gy -= 2 * lean; tilt = 5 * lean;
        open = (1 + .12F * lean) * blink(t, .84F, .90F); right_open = blink(t, .84F, .90F);
    }
    if (f->animation == ATTEND) {
        /* An attentive pulse is distinct from the thinking gaze. This is
         * animation, not a representation of microphone signal amplitude. */
        gy -= 1.5F * (1 - cosf(2 * pi * t));
        open = 1 + .08F * wave; right_open = 1;
        c.light = .88F + .12F * cosf(2 * pi * t);
    }
    /* Swept ribbons follow the concept: short outer accent, inward lower tip. */
    canvas_t right = c;
    if (f->animation == THINK) halo(&right, .5F + .5F * cosf(halo_phase - pi / 2));
    const float side_gaze = gx * .3125F;
    side_light(&c, side_gaze, gy * .25F * AINEKIO_FACE_SCALE_Y, false);
    side_light(&right, side_gaze, gy * .25F * AINEKIO_FACE_SCALE_Y, true);
    eye(&c, f->left, 108 + gx, 83 + gy - tilt, 1, open);
    eye(&right, f->right, 212 + gx, 83 + gy + tilt, -1, right_open);
    canvas_t a = c;
    a.color = ainekio_face_resolve_color(f->color == CYAN ? TEAL : f->color, true, theme);
    /* Small symbols and speech bars keep a tighter halo for separation. */
    a.halo_width *= .75F; a.halo_inverse = 1 / a.halo_width; a.halo_strength *= .8F;
    switch (f->accent) {
    case NONE: break;
    case SMILE: arc(&a, 160, 111, 16, 10, .15F, pi - .15F, 2.5F); break;
    case FROWN: arc(&a, 160, 126, 14, 8, pi, 2 * pi, 2.5F); break;
    case FLAT_MOUTH: line(&a, 150, 120, 170, 120, 2.5F); break;
    case OOH: arc(&a, 160, 120, 6, 9, 0, 2 * pi, 2.5F); break;
    case TEAR:
        a.color = ainekio_face_resolve_color(CYAN, true, theme);
        dot(&a, 229, 103 + 15 * t, 3.5F); line(&a, 229, 99 + 15 * t, 229, 103 + 15 * t, 3); break;
    case SWEAT:
        a.color = ainekio_face_resolve_color(BLUE, true, theme);
        dot(&a, 240, 53 + 8 * t, 3); break;
    case SLEEP: {
        float y = 114 - 3 * wave;
        line(&a, 155, y, 166, y, 2); line(&a, 166, y, 155, y + 10, 2); line(&a, 155, y + 10, 166, y + 10, 2);
        /* A smaller answering Z rises and settles with the breath. */
        a.light = .45F + .25F * (1 - cosf(2 * pi * t)); y = 102 - 3 * sinf(2 * pi * t + pi / 2);
        line(&a, 178, y, 184, y, 1.5F); line(&a, 184, y, 178, y + 6, 1.5F); line(&a, 178, y + 6, 184, y + 6, 1.5F); break;
    }
    case QUESTION: {
        /* The exposed upper screen now has room above the eyes. */
        float y = f->animation == INQUIRE ? -2 * wave : 0;
        arc(&a, 161, 49 + y, 7, 6, pi, 2 * pi + .7F, 2.5F); line(&a, 166, 53 + y, 160, 59 + y, 2.5F); dot(&a, 160, 68 + y, 1.6F); break;
    }
    case ELLIPSIS:
        for (int i = 0; i < 3; ++i) {
            const float cycles = f->animation == THINK ? 4 : f->animation == ATTEND ? 2 : 1;
            const float pulse = .5F + .5F * cosf(2 * pi * (t * cycles - i / 3.F));
            a.light = .3F + .7F * pulse; dot(&a, 146 + i * 14, 122 - 2 * pulse, 2 + 1.2F * pulse);
        }
        break;
    /* Two trailing strokes above each eye communicate running. */
    case SPEED:
        for (int i = 0; i < 2; ++i) {
            line(&a, 97, 58 + i * 6, 110 + 4 * wave, 58 + i * 6, 2);
            line(&a, 210 - 4 * wave, 58 + i * 6, 223, 58 + i * 6, 2);
        }
        break;
    case BUBBLES:
        for (int i = 0; i < 3; ++i) arc(&a, 151 + i * 12, 123 - fmodf(t + i * .3F, 1) * 30, 3 + i, 3 + i, 0, 2 * pi, 1.5F);
        break;
    case NOTES: {
        float y = 2 * wave, x = 2 * cosf(2 * pi * t);
        dot(&a, 153 + x, 126 + y, 3); line(&a, 156 + x, 126 + y, 156 + x, 110 + y, 2);
        line(&a, 156 + x, 110 + y, 171 + x, 106 + y, 2); line(&a, 171 + x, 106 + y, 171 + x, 122 + y, 2);
        dot(&a, 168 + x, 122 + y, 3); break;
    }
    case BLUSH:
        a.color = ainekio_face_resolve_color(PINK, true, theme);
        for (int i = 0; i < 3; ++i) {
            line(&a, 91 + i * 6, 111, 88 + i * 6, 118, 2);
            line(&a, 219 + i * 6, 111, 216 + i * 6, 118, 2);
        }
        break;
    case ZIGZAG:
        for (int i = 0; i < 4; ++i) line(&a, 143 + i * 9, 121 + (i % 2) * 5, 152 + i * 9, 126 - (i % 2) * 5, 2.5F);
        break;
    }
    if (talking || f->animation == SPEAK) {
        canvas_t voice = c;
        voice.halo_width = 5; voice.halo_inverse = 1.F / 5; voice.halo_strength = .18F;
        for (int i = 0; i < 5; ++i) {
            float h = 2 + 6 * fabsf(sinf((float)(elapsed_ms % 1500) * .025F + i * .8F));
            line(&voice, 144 + i * 8, 128 - h, 144 + i * 8, 128 + h, 3);
        }
    }
}

void ainekio_face_render_themed(size_t index, uint64_t elapsed_ms, bool talking,
                                const ainekio_face_theme_t *theme,
                                uint16_t pixels[AINEKIO_FACE_WIDTH * AINEKIO_FACE_HEIGHT])
{
    if (!pixels) return;
    const ainekio_face_style_t style = theme ? theme->style : AINEKIO_FACE_STYLE_VISOR;
    switch (style) {
    case AINEKIO_FACE_STYLE_CYCLOPS:
        ainekio_face_cyclops_render_themed(index, elapsed_ms, talking, theme, pixels);
        break;
    case AINEKIO_FACE_STYLE_RETRO_OLED:
        ainekio_face_retro_oled_render_themed(index, elapsed_ms, talking, theme, pixels);
        break;
    case AINEKIO_FACE_STYLE_MECHA_SLIT:
        ainekio_face_mecha_slit_render_themed(index, elapsed_ms, talking, theme, pixels);
        break;
    case AINEKIO_FACE_STYLE_APERTURE:
        ainekio_face_aperture_render_themed(index, elapsed_ms, talking, theme, pixels);
        break;
    case AINEKIO_FACE_STYLE_VISOR:
    case AINEKIO_FACE_STYLE_COUNT:
    default:
        ainekio_face_visor_render_themed(index, elapsed_ms, talking, theme, pixels);
        break;
    }
}

void ainekio_face_render(size_t index, uint64_t elapsed_ms, bool talking,
                         uint16_t pixels[AINEKIO_FACE_WIDTH * AINEKIO_FACE_HEIGHT])
{
    ainekio_face_visor_render_themed(index, elapsed_ms, talking, NULL, pixels);
}
