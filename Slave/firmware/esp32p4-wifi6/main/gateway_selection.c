#include "gateway_selection.h"
#include <string.h>

static bool has_discovery_slot(const ainekio_p4_robot_settings_t *settings, int network)
{
    if (network < 0 || network >= (int)AINEKIO_NETWORK_SLOTS || !settings->networks[network].ssid[0])
        return false;
    for (unsigned i = 0; i < AINEKIO_NETWORK_SLOTS; ++i)
        if (!strcmp(settings->networks[i].ssid, settings->networks[network].ssid) &&
            !settings->networks[i].endpoint[0]) return true;
    return false;
}

static void enter_slot(ainekio_p4_gateway_selection_t *s,
                       const ainekio_p4_robot_settings_t *settings, int slot)
{
    s->profile = slot;
    s->count = s->cursor = 0;
    if (slot >= 0 && !settings->networks[slot].endpoint[0]) {
        s->discovery_slot = slot;
        s->needs_discovery = true;
    } else {
        s->discovery_slot = -1;
        s->needs_discovery = false;
    }
}

void ainekio_p4_gateway_select_network(ainekio_p4_gateway_selection_t *s,
                                     const ainekio_p4_robot_settings_t *settings, int network)
{
    *s = (ainekio_p4_gateway_selection_t){.network = network, .profile = -1, .discovery_slot = -1};
    const int first = ainekio_p4_gateway_next(settings, network, -1);
    if (first >= 0) enter_slot(s, settings, first);
}

void ainekio_p4_gateway_authenticated(ainekio_p4_gateway_selection_t *s)
{
    s->failed_cycles = 0;
}

const char *ainekio_p4_gateway_endpoint(const ainekio_p4_gateway_selection_t *s,
                                      const ainekio_p4_robot_settings_t *settings)
{
    if (s->profile >= 0) return settings->networks[s->profile].endpoint;
    return s->cursor < s->count ? s->discovered[s->cursor] : "";
}

void ainekio_p4_gateway_failed(ainekio_p4_gateway_selection_t *s,
                              const ainekio_p4_robot_settings_t *settings)
{
    const int first = ainekio_p4_gateway_next(settings, s->network, -1);
    if (s->profile < 0) {
        if (++s->cursor < s->count) return;
        if (s->discovery_slot >= 0) {
            const int next = ainekio_p4_gateway_next(settings, s->network, s->discovery_slot);
            if (next == first) ++s->failed_cycles;
            enter_slot(s, settings, next);
        } else {
            ++s->failed_cycles;
            if (first >= 0) enter_slot(s, settings, first);
        }
        return;
    }
    const int next = ainekio_p4_gateway_next(settings, s->network, s->profile);
    if (next == first && !has_discovery_slot(settings, s->network)) {
        if (ainekio_p4_gateway_discovery_allowed(settings, s->network)) {
            s->profile = first;
            s->discovery_slot = -1;
            s->count = s->cursor = 0;
            s->needs_discovery = true;
        } else {
            ++s->failed_cycles;
            enter_slot(s, settings, first);
        }
        return;
    }
    if (next == first) ++s->failed_cycles;
    enter_slot(s, settings, next);
}

void ainekio_p4_gateway_discovered(ainekio_p4_gateway_selection_t *s,
                                  const ainekio_p4_robot_settings_t *settings, size_t count)
{
    s->needs_discovery = false;
    s->count = s->cursor = 0;
    for (size_t i=0; i<count && i<AINEKIO_DISCOVERY_MAX_RESULTS; ++i) {
        bool configured = false;
        for (unsigned j=0; j<AINEKIO_NETWORK_SLOTS; ++j)
            if (!strcmp(settings->networks[j].ssid, settings->networks[s->network].ssid) &&
                !strcmp(settings->networks[j].endpoint, s->discovered[i])) configured = true;
        if (!configured) {
            if (s->count != i) strcpy(s->discovered[s->count], s->discovered[i]);
            ++s->count;
        }
    }
    if (s->count) {
        s->profile = -1;
        return;
    }
    if (s->discovery_slot >= 0) {
        const int first = ainekio_p4_gateway_next(settings, s->network, -1);
        const int next = ainekio_p4_gateway_next(settings, s->network, s->discovery_slot);
        if (next == first) ++s->failed_cycles;
        enter_slot(s, settings, next);
    } else {
        ++s->failed_cycles;
    }
}

bool ainekio_p4_gateway_connect_expired(uint64_t started_us, uint64_t now_us, bool authenticated)
{
    return !authenticated && now_us - started_us >= AINEKIO_GATEWAY_CONNECT_TIMEOUT_US;
}
