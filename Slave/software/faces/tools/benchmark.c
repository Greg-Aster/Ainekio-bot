#define _POSIX_C_SOURCE 200809L
#include "ainekio/face.h"
#include <inttypes.h>
#include <stdio.h>
#include <string.h>
#include <time.h>

/* Compare the same sampled workload across all procedural renderer skins.
 * Desktop elapsed time is not a P4 measurement; this executable never runs on the robot. */
static uint16_t pixels[AINEKIO_FACE_WIDTH * AINEKIO_FACE_HEIGHT];

static uint64_t nanoseconds(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * UINT64_C(1000000000) + (uint64_t)ts.tv_nsec;
}

int main(int argc, char **argv)
{
    const bool verbose = (argc > 1 && !strcmp(argv[1], "--all"));
    if (verbose) {
        puts("style,face,frames,nanoseconds,us_per_frame,checksum");
    } else {
        puts("style,faces,frames_per_face,total_ms,mean_us_per_frame,default_us_per_frame,max_us_per_frame,max_face,checksum");
    }

    for (size_t s = 0; s < ainekio_face_style_count(); ++s) {
        const ainekio_face_style_t style = (ainekio_face_style_t)s;
        const ainekio_face_theme_t theme = ainekio_face_theme_default(style);
        const char *style_name = ainekio_face_style_name(style);
        uint64_t total_ns = 0;
        uint64_t default_ns = 0;
        uint64_t max_ns = 0;
        const char *max_face = "default";
        uint64_t style_checksum = 0;

        for (size_t face = 0; face < ainekio_face_count(); ++face) {
            uint64_t elapsed[3];
            uint64_t checksum = 0;
            const uint32_t period = ainekio_face_period_ms(face);
            for (unsigned repeat = 0; repeat < 3; ++repeat) {
                const uint64_t start = nanoseconds();
                for (unsigned frame = 0; frame < 64; ++frame) {
                    ainekio_face_render_themed(face, (uint64_t)period * frame / 64U,
                                               (frame % 2U) != 0U, &theme, pixels);
                    checksum += pixels[(frame * 839U) % (AINEKIO_FACE_WIDTH * AINEKIO_FACE_HEIGHT)];
                }
                elapsed[repeat] = nanoseconds() - start;
            }
            /* Median of three complete passes reduces scheduler noise. */
            if (elapsed[0] > elapsed[1]) { uint64_t t = elapsed[0]; elapsed[0] = elapsed[1]; elapsed[1] = t; }
            if (elapsed[1] > elapsed[2]) { uint64_t t = elapsed[1]; elapsed[1] = elapsed[2]; elapsed[2] = t; }
            if (elapsed[0] > elapsed[1]) elapsed[1] = elapsed[0];

            const uint64_t med_ns = elapsed[1];
            total_ns += med_ns;
            style_checksum ^= checksum + (uint64_t)face * UINT64_C(2654435761);
            if (face == 0) default_ns = med_ns;
            if (med_ns > max_ns) {
                max_ns = med_ns;
                max_face = ainekio_face_name(face);
            }
            if (verbose) {
                printf("%s,%s,64,%" PRIu64 ",%.2f,%" PRIu64 "\n",
                       style_name, ainekio_face_name(face), med_ns,
                       (double)med_ns / 64000.0, checksum);
            }
        }
        if (!verbose) {
            const double total_frames = (double)(ainekio_face_count() * 64U);
            printf("%s,%zu,64,%.3f,%.2f,%.2f,%.2f,%s,%" PRIu64 "\n",
                   style_name, ainekio_face_count(),
                   (double)total_ns / 1e6,
                   (double)total_ns / (total_frames * 1000.0),
                   (double)default_ns / 64000.0,
                   (double)max_ns / 64000.0,
                   max_face, style_checksum);
        }
    }
    return 0;
}
