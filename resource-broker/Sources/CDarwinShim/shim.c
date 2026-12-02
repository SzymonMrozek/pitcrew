#include "CDarwinShim.h"

#include <launch.h>
#include <libkern/OSThermalNotification.h>
#include <mach-o/dyld.h>
#include <notify.h>

int shim_launch_activate_socket(const char *name, int **fds, size_t *count) {
    return launch_activate_socket(name, fds, count);
}

int shim_thermal_register(void) {
    int token = 0;
    return notify_register_check(kOSThermalNotificationPressureLevelName, &token) == NOTIFY_STATUS_OK ? token : 0;
}

int64_t shim_thermal_level(int token) {
    uint64_t level = 0;
    return notify_get_state(token, &level) == NOTIFY_STATUS_OK ? (int64_t)level : -1;
}

void shim_notify_cancel(int token) {
    notify_cancel(token);
}

int shim_executable_path(char *buffer, uint32_t *size) {
    return _NSGetExecutablePath(buffer, size);
}
