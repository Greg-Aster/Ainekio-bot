set(AINEKIO_FACE_SRCS
    face.c
    face_cyclops.c
    face_retro_oled.c
    face_mecha_slit.c
    face_aperture.c
)

if(ESP_PLATFORM)
    idf_component_register(SRCS ${AINEKIO_FACE_SRCS} INCLUDE_DIRS include)
else()
    add_library(ainekio_faces STATIC ${AINEKIO_FACE_SRCS})
    target_include_directories(ainekio_faces PUBLIC include)
    target_link_libraries(ainekio_faces PUBLIC m)
    target_compile_options(ainekio_faces PRIVATE -Wall -Wextra -Werror -Wpedantic)
    add_executable(face_preview tools/preview.c)
    target_link_libraries(face_preview PRIVATE ainekio_faces)
    add_executable(face_benchmark EXCLUDE_FROM_ALL tools/benchmark.c)
    target_link_libraries(face_benchmark PRIVATE ainekio_faces)
    add_executable(test_faces tests/test_faces.c)
    target_link_libraries(test_faces PRIVATE ainekio_faces)
    add_test(NAME wide_color_faces COMMAND test_faces)
endif()
