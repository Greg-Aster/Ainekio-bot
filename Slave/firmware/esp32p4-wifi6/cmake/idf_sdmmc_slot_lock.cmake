# ESP-IDF 5.5.4's esp_driver_sdmmc serializes sdmmc_host_do_transaction() with
# s_request_mutex, but sdmmc_host_init_slot(), sdmmc_host_set_card_clk(),
# sdmmc_host_set_bus_width(), sdmmc_host_set_bus_ddr_mode(),
# sdmmc_host_set_cclk_always_on(), sdmmc_host_set_input_delay(), and
# sdmmc_host_deinit_slot() mutate the shared SDMMC clock divider, CIU command
# register, timeout register, and active_slot_num without taking that mutex.
# On dual-slot ESP32-P4 boards (Slot 0 microSD + Slot 1 ESP-Hosted Wi-Fi),
# probing Slot 0 at 400 kHz while Slot 1 runs at 40 MHz corrupts an active
# Slot 1 transfer (0x109 CRC) and triggers an ESP-Hosted host reset loop.
#
# Compile project-local copies of sdmmc_transaction.c and sdmmc_host.c in
# ${CMAKE_BINARY_DIR}/ainekio-idf without altering the host ESP-IDF SDK.

function(ainekio_sdmmc_replace var_name old_text new_text label)
    set(input "${${var_name}}")
    string(FIND "${input}" "${old_text}" pos)
    if(pos EQUAL -1)
        message(FATAL_ERROR "idf_sdmmc_slot_lock: expected pattern not found for ${label}")
    endif()
    string(REPLACE "${old_text}" "${new_text}" output "${input}")
    set(${var_name} "${output}" PARENT_SCOPE)
endfunction()

idf_component_get_property(sdmmc_lib esp_driver_sdmmc COMPONENT_LIB)
idf_component_get_property(sdmmc_dir esp_driver_sdmmc COMPONENT_DIR)
set(sdmmc_fixed_dir "${CMAKE_BINARY_DIR}/ainekio-idf/sdmmc")
file(MAKE_DIRECTORY "${sdmmc_fixed_dir}")

# Copy private header so build-local sources resolve "sdmmc_internal.h".
configure_file("${sdmmc_dir}/src/sdmmc_internal.h"
               "${sdmmc_fixed_dir}/sdmmc_internal.h" COPYONLY)

# --- 1. sdmmc_transaction.c: recursive bus mutex + lock/unlock helpers ---
set(sdmmc_tx_source "${sdmmc_dir}/src/sdmmc_transaction.c")
file(READ "${sdmmc_tx_source}" sdmmc_tx_contents)

ainekio_sdmmc_replace(sdmmc_tx_contents
    "    s_request_mutex = xSemaphoreCreateMutex();"
    "    s_request_mutex = xSemaphoreCreateRecursiveMutex();"
    "sdmmc_transaction.c create recursive mutex")

ainekio_sdmmc_replace(sdmmc_tx_contents
    "void sdmmc_host_transaction_handler_deinit(void)"
    "void sdmmc_host_lock_bus(void)
{
    if (s_request_mutex) {
        xSemaphoreTakeRecursive(s_request_mutex, portMAX_DELAY);
    }
}

void sdmmc_host_unlock_bus(void)
{
    if (s_request_mutex) {
        xSemaphoreGiveRecursive(s_request_mutex);
    }
}

void sdmmc_host_transaction_handler_deinit(void)"
    "sdmmc_transaction.c bus lock helpers")

ainekio_sdmmc_replace(sdmmc_tx_contents
    "    xSemaphoreTake(s_request_mutex, portMAX_DELAY);"
    "    xSemaphoreTakeRecursive(s_request_mutex, portMAX_DELAY);"
    "sdmmc_transaction.c take recursive mutex")

ainekio_sdmmc_replace(sdmmc_tx_contents
    "    xSemaphoreGive(s_request_mutex);"
    "    xSemaphoreGiveRecursive(s_request_mutex);"
    "sdmmc_transaction.c give recursive mutex")

set(sdmmc_tx_fixed "${sdmmc_fixed_dir}/sdmmc_transaction.c")
file(CONFIGURE OUTPUT "${sdmmc_tx_fixed}" CONTENT "${sdmmc_tx_contents}" @ONLY)

# --- 2. sdmmc_host.c: guard shared host register mutations and track active_slot_num ---
set(sdmmc_host_source "${sdmmc_dir}/src/sdmmc_host.c")
file(READ "${sdmmc_host_source}" sdmmc_host_contents)

ainekio_sdmmc_replace(sdmmc_host_contents
    "static void sdmmc_isr(void *arg);"
    "extern void sdmmc_host_lock_bus(void);
extern void sdmmc_host_unlock_bus(void);
static void sdmmc_isr(void *arg);"
    "sdmmc_host.c lock externs")

# Track active_slot_num whenever a slot programs the shared clock divider.
ainekio_sdmmc_replace(sdmmc_host_contents
    "esp_err_t sdmmc_host_set_card_clk(int slot, uint32_t freq_khz)\n{"
    "static esp_err_t sdmmc_host_set_card_clk_unlocked(int slot, uint32_t freq_khz)\n{"
    "sdmmc_host.c set_card_clk_unlocked decl")

ainekio_sdmmc_replace(sdmmc_host_contents [=[
    // save host_div value
    s_host_ctx.slot_ctx[slot].slot_host_div = host_div;
#endif
    return ESP_OK;
}

esp_err_t sdmmc_host_get_real_freq(int slot, int *real_freq_khz)]=] [=[
    // save host_div value
    s_host_ctx.slot_ctx[slot].slot_host_div = host_div;
    s_host_ctx.active_slot_num = slot;
#endif
    return ESP_OK;
}

esp_err_t sdmmc_host_set_card_clk(int slot, uint32_t freq_khz)
{
    sdmmc_host_lock_bus();
    esp_err_t ret = sdmmc_host_set_card_clk_unlocked(slot, freq_khz);
    sdmmc_host_unlock_bus();
    return ret;
}

esp_err_t sdmmc_host_get_real_freq(int slot, int *real_freq_khz)]=]
    "sdmmc_host.c set_card_clk wrapper and active_slot_num")

ainekio_sdmmc_replace(sdmmc_host_contents
    "esp_err_t sdmmc_host_set_input_delay(int slot, sdmmc_delay_phase_t delay_phase)\n{"
    "static esp_err_t sdmmc_host_set_input_delay_unlocked(int slot, sdmmc_delay_phase_t delay_phase)\n{"
    "sdmmc_host.c set_input_delay_unlocked decl")

ainekio_sdmmc_replace(sdmmc_host_contents [=[
    // save the current phase delay setting
    s_host_ctx.slot_ctx[slot].slot_ll_delay_phase = phase;
#endif
#endif

    return ESP_OK;
}

esp_err_t sdmmc_host_start_command(int slot, sdmmc_hw_cmd_t cmd, uint32_t arg)]=] [=[
    // save the current phase delay setting
    s_host_ctx.slot_ctx[slot].slot_ll_delay_phase = phase;
#endif
#endif

    return ESP_OK;
}

esp_err_t sdmmc_host_set_input_delay(int slot, sdmmc_delay_phase_t delay_phase)
{
    sdmmc_host_lock_bus();
    esp_err_t ret = sdmmc_host_set_input_delay_unlocked(slot, delay_phase);
    sdmmc_host_unlock_bus();
    return ret;
}

esp_err_t sdmmc_host_start_command(int slot, sdmmc_hw_cmd_t cmd, uint32_t arg)]=]
    "sdmmc_host.c set_input_delay wrapper")

ainekio_sdmmc_replace(sdmmc_host_contents
    "esp_err_t sdmmc_host_init_slot(int slot, const sdmmc_slot_config_t *slot_config)\n{"
    "static esp_err_t sdmmc_host_init_slot_unlocked(int slot, const sdmmc_slot_config_t *slot_config)\n{"
    "sdmmc_host.c init_slot_unlocked decl")

ainekio_sdmmc_replace(sdmmc_host_contents [=[
    // By default, set probing frequency (400kHz) and 1-bit bus
    esp_err_t ret = sdmmc_host_set_card_clk(slot, 400);]=] [=[
    const bool slot_was_initialized = sdmmc_host_slot_initialized(slot);
    // By default, set probing frequency (400kHz) and 1-bit bus
    esp_err_t ret = sdmmc_host_set_card_clk(slot, 400);]=]
    "sdmmc_host.c capture slot_was_initialized")

ainekio_sdmmc_replace(sdmmc_host_contents [=[
    if (s_host_ctx.num_of_init_slots < SOC_SDMMC_NUM_SLOTS && s_host_ctx.active_slot_num != slot) {
        s_host_ctx.num_of_init_slots += 1;
    }
    s_host_ctx.active_slot_num = slot;
#endif
    return ESP_OK;
}]=] [=[
    if (s_host_ctx.num_of_init_slots < SOC_SDMMC_NUM_SLOTS && !slot_was_initialized) {
        s_host_ctx.num_of_init_slots += 1;
    }
    s_host_ctx.active_slot_num = slot;
#endif
    return ESP_OK;
}

esp_err_t sdmmc_host_init_slot(int slot, const sdmmc_slot_config_t *slot_config)
{
    sdmmc_host_lock_bus();
    esp_err_t ret = sdmmc_host_init_slot_unlocked(slot, slot_config);
    sdmmc_host_unlock_bus();
    return ret;
}]=]
    "sdmmc_host.c init_slot wrapper")

ainekio_sdmmc_replace(sdmmc_host_contents [=[
esp_err_t sdmmc_host_deinit_slot(int slot)
{
    if (!(slot == 0 || slot == 1)) {
        return ESP_ERR_INVALID_ARG;
    }
    if (!s_host_ctx.intr_handle) {
        return ESP_ERR_INVALID_STATE;
    }
    sdmmc_host_deinit_slot_internal(slot);
    int num_of_init_slots = sdmmc_host_decrease_init_slot_num();
    if (num_of_init_slots != 0) {
        ESP_LOGD(TAG, "SDMMC host not deinitialized yet, number of initialized slots: %d",
                 num_of_init_slots);
        return ESP_OK;
    }
    sdmmc_host_deinit_internal();

    return ESP_OK;
}]=] [=[
esp_err_t sdmmc_host_deinit_slot(int slot)
{
    if (!(slot == 0 || slot == 1)) {
        return ESP_ERR_INVALID_ARG;
    }
    if (!s_host_ctx.intr_handle) {
        return ESP_ERR_INVALID_STATE;
    }
    sdmmc_host_lock_bus();
    sdmmc_host_deinit_slot_internal(slot);
#if SOC_SDMMC_NUM_SLOTS >= 2
    if (s_host_ctx.active_slot_num == slot) {
        s_host_ctx.active_slot_num = -1;
    }
#endif
    int num_of_init_slots = sdmmc_host_decrease_init_slot_num();
    if (num_of_init_slots != 0) {
        ESP_LOGD(TAG, "SDMMC host not deinitialized yet, number of initialized slots: %d",
                 num_of_init_slots);
        sdmmc_host_unlock_bus();
        return ESP_OK;
    }
    sdmmc_host_unlock_bus();
    sdmmc_host_deinit_internal();

    return ESP_OK;
}]=]
    "sdmmc_host.c deinit_slot lock")

ainekio_sdmmc_replace(sdmmc_host_contents
    "esp_err_t sdmmc_host_set_bus_width(int slot, size_t width)\n{"
    "static esp_err_t sdmmc_host_set_bus_width_unlocked(int slot, size_t width)\n{"
    "sdmmc_host.c set_bus_width_unlocked decl")

ainekio_sdmmc_replace(sdmmc_host_contents [=[
    ESP_LOGD(TAG, "slot=%d width=%d", slot, width);
    return ESP_OK;
}

size_t sdmmc_host_get_slot_width(int slot)]=] [=[
    ESP_LOGD(TAG, "slot=%d width=%d", slot, width);
    return ESP_OK;
}

esp_err_t sdmmc_host_set_bus_width(int slot, size_t width)
{
    sdmmc_host_lock_bus();
    esp_err_t ret = sdmmc_host_set_bus_width_unlocked(slot, width);
    sdmmc_host_unlock_bus();
    return ret;
}

size_t sdmmc_host_get_slot_width(int slot)]=]
    "sdmmc_host.c set_bus_width wrapper")

ainekio_sdmmc_replace(sdmmc_host_contents
    "esp_err_t sdmmc_host_set_bus_ddr_mode(int slot, bool ddr_enabled)\n{"
    "static esp_err_t sdmmc_host_set_bus_ddr_mode_unlocked(int slot, bool ddr_enabled)\n{"
    "sdmmc_host.c set_bus_ddr_mode_unlocked decl")

ainekio_sdmmc_replace(sdmmc_host_contents [=[
    sdmmc_ll_enable_ddr_mode(s_host_ctx.hal.dev, slot, ddr_enabled);
    ESP_LOGD(TAG, "slot=%d ddr=%d", slot, ddr_enabled ? 1 : 0);
    return ESP_OK;
}

esp_err_t sdmmc_host_set_cclk_always_on(int slot, bool cclk_always_on)]=] [=[
    sdmmc_ll_enable_ddr_mode(s_host_ctx.hal.dev, slot, ddr_enabled);
    ESP_LOGD(TAG, "slot=%d ddr=%d", slot, ddr_enabled ? 1 : 0);
    return ESP_OK;
}

esp_err_t sdmmc_host_set_bus_ddr_mode(int slot, bool ddr_enabled)
{
    sdmmc_host_lock_bus();
    esp_err_t ret = sdmmc_host_set_bus_ddr_mode_unlocked(slot, ddr_enabled);
    sdmmc_host_unlock_bus();
    return ret;
}

esp_err_t sdmmc_host_set_cclk_always_on(int slot, bool cclk_always_on)]=]
    "sdmmc_host.c set_bus_ddr_mode wrapper")

ainekio_sdmmc_replace(sdmmc_host_contents
    "esp_err_t sdmmc_host_set_cclk_always_on(int slot, bool cclk_always_on)\n{"
    "static esp_err_t sdmmc_host_set_cclk_always_on_unlocked(int slot, bool cclk_always_on)\n{"
    "sdmmc_host.c set_cclk_always_on_unlocked decl")

ainekio_sdmmc_replace(sdmmc_host_contents [=[
    sdmmc_host_clock_update_command(slot, false);
    return ESP_OK;
}]=] [=[
    sdmmc_host_clock_update_command(slot, false);
    return ESP_OK;
}

esp_err_t sdmmc_host_set_cclk_always_on(int slot, bool cclk_always_on)
{
    sdmmc_host_lock_bus();
    esp_err_t ret = sdmmc_host_set_cclk_always_on_unlocked(slot, cclk_always_on);
    sdmmc_host_unlock_bus();
    return ret;
}]=]
    "sdmmc_host.c set_cclk_always_on wrapper")

set(sdmmc_host_fixed "${sdmmc_fixed_dir}/sdmmc_host.c")
file(CONFIGURE OUTPUT "${sdmmc_host_fixed}" CONTENT "${sdmmc_host_contents}" @ONLY)

get_target_property(sdmmc_sources ${sdmmc_lib} SOURCES)
list(FILTER sdmmc_sources EXCLUDE REGEX "(^|/)src/sdmmc_(host|transaction)\\.c$")
set_property(TARGET ${sdmmc_lib} PROPERTY SOURCES "${sdmmc_sources}")
target_sources(${sdmmc_lib} PRIVATE "${sdmmc_tx_fixed}" "${sdmmc_host_fixed}")
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${sdmmc_tx_source}" "${sdmmc_host_source}")
