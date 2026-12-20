#include "ainekio/face.h"

#include <stddef.h>
#include <stdint.h>

/* Standalone WebAssembly bridge for Body Control Cockpit live 320x170 previews.
 * Uses fixed static buffers (zero heap allocations, zero syscalls) and runs the
 * exact same C procedural renderers compiled into ESP32-P4 firmware. */
static uint16_t g_rgb565[AINEKIO_FACE_WIDTH * AINEKIO_FACE_HEIGHT];
static uint8_t g_rgba[AINEKIO_FACE_WIDTH * AINEKIO_FACE_HEIGHT * 4];

int face_preview_width(void)
{
    return AINEKIO_FACE_WIDTH;
}

int face_preview_height(void)
{
    return AINEKIO_FACE_HEIGHT;
}

int face_preview_count(void)
{
    return (int)ainekio_face_count();
}

int face_preview_style_count(void)
{
    return (int)ainekio_face_style_count();
}

uint8_t *face_preview_rgba_ptr(void)
{
    return g_rgba;
}

const char *face_preview_name_ptr(int index)
{
    if (index < 0 || (size_t)index >= ainekio_face_count()) return "";
    const char *name = ainekio_face_name((size_t)index);
    return name ? name : "";
}

uint32_t face_preview_period_ms(int index)
{
    if (index < 0 || (size_t)index >= ainekio_face_count()) return 2400U;
    return ainekio_face_period_ms((size_t)index);
}

const char *face_preview_style_key_ptr(int style)
{
    if (style < 0 || style >= (int)AINEKIO_FACE_STYLE_COUNT) return "";
    return ainekio_face_style_name((ainekio_face_style_t)style);
}

const char *face_preview_style_label_ptr(int style)
{
    if (style < 0 || style >= (int)AINEKIO_FACE_STYLE_COUNT) return "";
    return ainekio_face_style_label((ainekio_face_style_t)style);
}

int face_preview_render(int face_index, uint32_t elapsed_ms, int talking,
                        int style, int hue_deg, int tint_all)
{
    if (face_index < 0 || (size_t)face_index >= ainekio_face_count()) return 0;
    if (style < 0 || style >= (int)AINEKIO_FACE_STYLE_COUNT) style = 0;
    if (hue_deg < -1 || hue_deg > 359) hue_deg = AINEKIO_FACE_HUE_AUTO;

    const ainekio_face_theme_t theme = {
        .style = (ainekio_face_style_t)style,
        .hue_deg = (int16_t)hue_deg,
        .tint_all = tint_all != 0,
    };
    ainekio_face_render_themed((size_t)face_index, (uint64_t)elapsed_ms,
                               talking != 0, &theme, g_rgb565);

    for (size_t i = 0; i < (size_t)(AINEKIO_FACE_WIDTH * AINEKIO_FACE_HEIGHT); ++i) {
        const uint16_t p = g_rgb565[i];
        const unsigned r5 = (p >> 11U) & 31U;
        const unsigned g6 = (p >> 5U) & 63U;
        const unsigned b5 = p & 31U;
        g_rgba[i * 4U + 0U] = (uint8_t)((r5 << 3U) | (r5 >> 2U));
        g_rgba[i * 4U + 1U] = (uint8_t)((g6 << 2U) | (g6 >> 4U));
        g_rgba[i * 4U + 2U] = (uint8_t)((b5 << 3U) | (b5 >> 2U));
        g_rgba[i * 4U + 3U] = 255U;
    }
    return 1;
}
