/* Private compositor test device; no surface, no global input capture. */
#include <assert.h>
#include <linux/input-event-codes.h>
#include <stdio.h>
#include <string.h>
#include <time.h>
#include <wayland-client.h>
#include "virtual-pointer.h"

static struct zwlr_virtual_pointer_manager_v1 *manager;
static void global(void *data, struct wl_registry *registry, uint32_t name,
                   const char *interface, uint32_t version) {
    if (!strcmp(interface, "zwlr_virtual_pointer_manager_v1"))
        manager = wl_registry_bind(registry, name, &zwlr_virtual_pointer_manager_v1_interface, 1);
}
static void removed(void *data, struct wl_registry *registry, uint32_t name) {}
static const struct wl_registry_listener listener = {global, removed};
int main(int argc, char **argv) {
    struct wl_display *display = wl_display_connect(NULL);
    assert(display);
    struct wl_registry *registry = wl_display_get_registry(display);
    wl_registry_add_listener(registry, &listener, NULL);
    wl_display_roundtrip(display);
    assert(manager);
    struct zwlr_virtual_pointer_v1 *pointer =
        zwlr_virtual_pointer_manager_v1_create_virtual_pointer(manager, NULL);
    assert(pointer);
    wl_display_roundtrip(display);
    puts("ready"); fflush(stdout);
    if (argc == 2 && !strcmp(argv[1], "--stdin")) {
        char line[128];
        while (fgets(line, sizeof(line), stdin)) {
            unsigned x, y, width, height, pressed;
            struct timespec when;
            clock_gettime(CLOCK_MONOTONIC, &when);
            uint32_t ms = (uint32_t)(when.tv_sec * 1000 + when.tv_nsec / 1000000);
            if (sscanf(line, "move %u %u %u %u", &x, &y, &width, &height) == 4)
                zwlr_virtual_pointer_v1_motion_absolute(pointer, ms, x, y, width, height);
            else if (sscanf(line, "left %u", &pressed) == 1 && pressed <= 1)
                zwlr_virtual_pointer_v1_button(pointer, ms, BTN_LEFT, pressed);
            else
                return 1;
            zwlr_virtual_pointer_v1_frame(pointer);
            wl_display_roundtrip(display);
            puts("ok"); fflush(stdout);
        }
        return 0;
    }
    while (wl_display_dispatch(display) >= 0) {}
    return 0;
}
