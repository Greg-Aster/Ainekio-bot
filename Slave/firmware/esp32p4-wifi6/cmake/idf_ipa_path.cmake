# espressif__esp_ipa's esp_ipa_config.py splits its -i argument on whitespace
# (input.split()), which breaks whenever the project directory path contains
# spaces. Generate a build-local esp_video_ipa_config.c using a patched
# build-local copy of esp_ipa_config.py without modifying managed_components.
idf_component_get_property(ipa_lib espressif__esp_ipa COMPONENT_LIB)
idf_component_get_property(ipa_dir espressif__esp_ipa COMPONENT_DIR)
idf_build_get_property(ipa_python PYTHON)
idf_build_get_property(ipa_json_paths ESP_IPA_JSON_CONFIG_FILE_PATH)

set(ipa_script_source "${ipa_dir}/tools/config/esp_ipa_config.py")
file(READ "${ipa_script_source}" ipa_script_contents)
string(REPLACE
    "sys.path.append(os.path.dirname(os.path.abspath(__file__)) + '/isp')"
    "sys.path.append(r'${ipa_dir}/tools/config/isp')"
    ipa_script_contents "${ipa_script_contents}")
string(REPLACE
    "files = input.split()"
    "files = [p for p in input.split(';') if p]"
    ipa_script_contents "${ipa_script_contents}")

set(ipa_fixed_dir "${CMAKE_BINARY_DIR}/ainekio-idf")
file(MAKE_DIRECTORY "${ipa_fixed_dir}")
set(ipa_script_fixed "${ipa_fixed_dir}/esp_ipa_config.py")
file(CONFIGURE OUTPUT "${ipa_script_fixed}" CONTENT "${ipa_script_contents}" @ONLY)

set(ipa_config_fixed "${ipa_fixed_dir}/esp_video_ipa_config.c")
set(ipa_abs_paths "")
set(ipa_cmd_args "")
if(ipa_json_paths)
    foreach(file_path IN LISTS ipa_json_paths)
        get_filename_component(file_abs_path "${file_path}" ABSOLUTE BASE_DIR "${CMAKE_SOURCE_DIR}")
        list(APPEND ipa_abs_paths "${file_abs_path}")
    endforeach()
    list(JOIN ipa_abs_paths ";" ipa_json_arg)
    set(ipa_cmd_args -i "${ipa_json_arg}")
endif()

execute_process(
    COMMAND "${ipa_python}" -B "${ipa_script_fixed}" ${ipa_cmd_args}
            -o "${ipa_config_fixed}" -v "${CONFIG_ESP_IPA_CONFIG_PARAM_VERSION}"
    RESULT_VARIABLE ipa_gen_result
)
if(NOT ipa_gen_result EQUAL 0)
    message(FATAL_ERROR "idf_ipa_path: failed to generate ${ipa_config_fixed} (exit ${ipa_gen_result})")
endif()

get_target_property(ipa_sources ${ipa_lib} SOURCES)
list(FILTER ipa_sources EXCLUDE REGEX "(^|/)esp_video_ipa_config\\.c$")
set_property(TARGET ${ipa_lib} PROPERTY SOURCES "${ipa_sources}")
target_sources(${ipa_lib} PRIVATE "${ipa_config_fixed}")
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${ipa_script_source}" ${ipa_abs_paths})
