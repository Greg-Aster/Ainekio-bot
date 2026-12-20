#include "ainekio/face.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static uint16_t pixels[AINEKIO_FACE_WIDTH * AINEKIO_FACE_HEIGHT];

int main(int argc, char **argv)
{
    ainekio_face_theme_t theme = ainekio_face_theme_default(AINEKIO_FACE_STYLE_VISOR);
    int arg = 1;
    while (arg < argc && argv[arg][0] == '-') {
        if (!strcmp(argv[arg], "--cyclops")) {
            theme.style = AINEKIO_FACE_STYLE_CYCLOPS;
            ++arg;
        } else if (!strcmp(argv[arg], "--style") && arg + 1 < argc) {
            if (!ainekio_face_style_find(argv[arg + 1], &theme.style)) return 1;
            arg += 2;
        } else if (!strcmp(argv[arg], "--hue") && arg + 1 < argc) {
            if (!strcmp(argv[arg + 1], "auto")) {
                theme.hue_deg = AINEKIO_FACE_HUE_AUTO;
            } else {
                char *end = NULL;
                const long h = strtol(argv[arg + 1], &end, 10);
                if (!end || *end != '\0' || h < -1 || h > 359) return 1;
                theme.hue_deg = (int16_t)h;
            }
            arg += 2;
        } else if (!strcmp(argv[arg], "--tint-all")) {
            theme.tint_all = true;
            ++arg;
        } else if (!strcmp(argv[arg], "--list")) {
            for (size_t i = 0; i < ainekio_face_count(); ++i)
                printf("%s %u\n", ainekio_face_name(i), ainekio_face_period_ms(i));
            return 0;
        } else if (!strcmp(argv[arg], "--styles")) {
            for (size_t i = 0; i < ainekio_face_style_count(); ++i) {
                const ainekio_face_style_t s = (ainekio_face_style_t)i;
                printf("%s\t%s\n", ainekio_face_style_name(s), ainekio_face_style_label(s));
            }
            return 0;
        } else {
            break;
        }
    }

    size_t index;
    if (argc <= arg || !ainekio_face_find(argv[arg], &index)) return 1;
    const uint64_t elapsed = argc > arg + 1 ? strtoull(argv[arg + 1], NULL, 10) : 0;
    const bool talking = argc > arg + 2;

    ainekio_face_render_themed(index, elapsed, talking, &theme, pixels);

    printf("P6\n%d %d\n255\n", AINEKIO_FACE_WIDTH, AINEKIO_FACE_HEIGHT);
    for (size_t i = 0; i < sizeof(pixels) / sizeof(pixels[0]); ++i) {
        const unsigned p = pixels[i];
        const unsigned char rgb[3] = {
            (unsigned char)((p >> 11) * 255U / 31U),
            (unsigned char)(((p >> 5) & 63U) * 255U / 63U),
            (unsigned char)((p & 31U) * 255U / 31U),
        };
        fwrite(rgb, 1, 3, stdout);
    }
    return ferror(stdout) ? 1 : 0;
}
