#ifndef CDARWINSHIM_H
#define CDARWINSHIM_H

#include <stddef.h>
#include <stdint.h>

// Socket file descriptors launchd created for this job's `Sockets` entry, or -1 with errno.
int shim_launch_activate_socket(const char *name, int **fds, size_t *count);

// Registers for the thermal pressure level notification; returns a token or 0.
int shim_thermal_register(void);

// The current `OSThermalPressureLevel`, or -1.
int64_t shim_thermal_level(int token);

void shim_notify_cancel(int token);

// The running executable's path, or -1.
int shim_executable_path(char *buffer, uint32_t *size);

#endif
