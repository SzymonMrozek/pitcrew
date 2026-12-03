#include "resource_broker.h"

#include <libkern/OSThermalNotification.h>
#include <mach/mach_host.h>
#include <mach/processor_info.h>
#include <mach/vm_map.h>
#include <math.h>
#include <notify.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/sysctl.h>

#define RB_MAXIMUM_LEVELS 8
#define RB_SWAP_WINDOW 60.0
#define RB_SWAP_GROWTH (256.0 * 1048576.0)

struct rb_host {
    double capacity;
    double measured_capacity;
    rb_level levels[RB_MAXIMUM_LEVELS];
    size_t level_count;
    bool per_level;
    int cpu_count;
    uint64_t *last_busy;
    uint64_t *last_idle;
    bool have_ticks;
    double idle_cores;
    rb_pressure pressure;
    dispatch_source_t pressure_source;
    int thermal_token;
    struct {
        double time;
        uint64_t used;
    } swap[256];
    size_t swap_count;
};

long rb_sysctl_long(const char *name, long fallback) {
    int64_t value = 0;
    size_t size = sizeof(value);
    if (sysctlbyname(name, &value, &size, NULL, 0) != 0) return fallback;
    if (size == sizeof(int32_t)) return (long)(int32_t)value;
    return (long)value;
}

static void sysctl_string(const char *name, char *out, size_t size) {
    size_t length = size;
    if (sysctlbyname(name, out, &length, NULL, 0) != 0) snprintf(out, size, "CPU");
    out[size - 1] = '\0';
}

double rb_level_weight(const char *name) {
    return strcmp(name, "Efficiency") == 0 ? 0.5 : 1.0;
}

double rb_available_memory(const vm_statistics64_data_t *stats, double page_size) {
    return (double)((uint64_t)stats->free_count + (uint64_t)stats->inactive_count) * page_size;
}

bool rb_assign_cpus(rb_level *levels, size_t level_count, int cpu_count) {
    int total = 0;
    for (size_t index = 0; index < level_count; index++) total += levels[index].cpu_count;
    if (total != cpu_count) return false;
    int next = 0;
    for (size_t index = level_count; index > 0; index--) {
        levels[index - 1].first_cpu = next;
        next += levels[index - 1].cpu_count;
    }
    return true;
}

static processor_cpu_load_info_t cpu_load(natural_t *count, mach_msg_type_number_t *size) {
    processor_info_array_t info = NULL;
    if (host_processor_info(mach_host_self(), PROCESSOR_CPU_LOAD_INFO, count, &info, size) != KERN_SUCCESS) return NULL;
    return (processor_cpu_load_info_t)info;
}

rb_host *rb_host_create(dispatch_queue_t queue, double capacity_override) {
    rb_host *host = calloc(1, sizeof(rb_host));
    if (host == NULL) abort();
    long levels = rb_sysctl_long("hw.nperflevels", 0);
    if (levels >= 1 && levels <= RB_MAXIMUM_LEVELS) {
        host->level_count = (size_t)levels;
        for (long index = 0; index < levels; index++) {
            rb_level *level = &host->levels[index];
            char key[64];
            snprintf(key, sizeof(key), "hw.perflevel%ld.name", index);
            sysctl_string(key, level->name, sizeof(level->name));
            snprintf(key, sizeof(key), "hw.perflevel%ld.physicalcpu", index);
            level->cores = (int)rb_sysctl_long(key, 1);
            snprintf(key, sizeof(key), "hw.perflevel%ld.logicalcpu", index);
            level->cpu_count = (int)rb_sysctl_long(key, level->cores);
            level->weight = rb_level_weight(level->name);
            level->idle = -1;
        }
    } else {
        host->level_count = 1;
        snprintf(host->levels[0].name, sizeof(host->levels[0].name), "CPU");
        host->levels[0].cores = (int)rb_sysctl_long("hw.physicalcpu", 1);
        host->levels[0].cpu_count = (int)rb_sysctl_long("hw.logicalcpu", host->levels[0].cores);
        host->levels[0].weight = 1;
        host->levels[0].idle = -1;
    }
    for (size_t index = 0; index < host->level_count; index++) {
        host->measured_capacity += host->levels[index].cores * host->levels[index].weight;
    }
    host->capacity = capacity_override > 0 ? capacity_override : host->measured_capacity;
    natural_t count = 0;
    mach_msg_type_number_t size = 0;
    processor_cpu_load_info_t load = cpu_load(&count, &size);
    if (load) {
        host->cpu_count = (int)count;
        vm_deallocate(mach_task_self(), (vm_address_t)load, size * sizeof(integer_t));
    }
    host->per_level = rb_assign_cpus(host->levels, host->level_count, host->cpu_count);
    host->last_busy = calloc((size_t)host->cpu_count + 1, sizeof(uint64_t));
    host->last_idle = calloc((size_t)host->cpu_count + 1, sizeof(uint64_t));
    host->idle_cores = -1;

    long level = rb_sysctl_long("kern.memorystatus_vm_pressure_level", 1);
    host->pressure = level == 4 ? RB_PRESSURE_CRITICAL : level == 2 ? RB_PRESSURE_WARNING : RB_PRESSURE_NORMAL;
    if (queue) {
        dispatch_source_t source = dispatch_source_create(
            DISPATCH_SOURCE_TYPE_MEMORYPRESSURE, 0,
            DISPATCH_MEMORYPRESSURE_NORMAL | DISPATCH_MEMORYPRESSURE_WARN | DISPATCH_MEMORYPRESSURE_CRITICAL, queue);
        dispatch_source_set_event_handler(source, ^{
            unsigned long event = dispatch_source_get_data(source);
            host->pressure = (event & DISPATCH_MEMORYPRESSURE_CRITICAL) ? RB_PRESSURE_CRITICAL
                             : (event & DISPATCH_MEMORYPRESSURE_WARN) ? RB_PRESSURE_WARNING
                                                                      : RB_PRESSURE_NORMAL;
        });
        dispatch_activate(source);
        host->pressure_source = source;
    }
    if (notify_register_check(kOSThermalNotificationPressureLevelName, &host->thermal_token) != NOTIFY_STATUS_OK) {
        host->thermal_token = 0;
    }
    return host;
}

void rb_host_destroy(rb_host *host) {
    if (host == NULL) return;
    if (host->pressure_source) {
        dispatch_source_cancel(host->pressure_source);
        dispatch_release(host->pressure_source);
    }
    if (host->thermal_token) notify_cancel(host->thermal_token);
    free(host->last_busy);
    free(host->last_idle);
    free(host);
}

static void sample_cpu(rb_host *host) {
    natural_t count = 0;
    mach_msg_type_number_t size = 0;
    processor_cpu_load_info_t load = cpu_load(&count, &size);
    if (load == NULL) return;
    if ((int)count != host->cpu_count) {
        vm_deallocate(mach_task_self(), (vm_address_t)load, size * sizeof(integer_t));
        return;
    }
    double *fractions = calloc(count + 1, sizeof(double));
    bool complete = host->have_ticks;
    for (natural_t cpu = 0; cpu < count; cpu++) {
        unsigned int *ticks = load[cpu].cpu_ticks;
        uint64_t busy = (uint64_t)ticks[CPU_STATE_USER] + ticks[CPU_STATE_SYSTEM] + ticks[CPU_STATE_NICE];
        uint64_t idle = ticks[CPU_STATE_IDLE];
        if (host->have_ticks) {
            double busy_delta = (double)(busy - host->last_busy[cpu]);
            double idle_delta = (double)(idle - host->last_idle[cpu]);
            if (busy_delta + idle_delta > 0) {
                fractions[cpu] = idle_delta / (busy_delta + idle_delta);
            } else {
                complete = false;
            }
        }
        host->last_busy[cpu] = busy;
        host->last_idle[cpu] = idle;
    }
    vm_deallocate(mach_task_self(), (vm_address_t)load, size * sizeof(integer_t));
    host->have_ticks = true;
    if (complete) {
        double weighted = 0;
        if (host->per_level) {
            for (size_t index = 0; index < host->level_count; index++) {
                rb_level *level = &host->levels[index];
                double sum = 0;
                for (int cpu = level->first_cpu; cpu < level->first_cpu + level->cpu_count; cpu++) sum += fractions[cpu];
                level->idle = level->cpu_count > 0 ? sum / level->cpu_count * level->cores : 0;
                weighted += level->idle * level->weight;
            }
        } else {
            double sum = 0;
            for (natural_t cpu = 0; cpu < count; cpu++) sum += fractions[cpu];
            weighted = count > 0 ? sum / count * host->measured_capacity : 0;
        }
        host->idle_cores = host->measured_capacity > 0 ? weighted * host->capacity / host->measured_capacity : weighted;
    }
    free(fractions);
}

static bool swap_used(uint64_t *used) {
    struct xsw_usage usage;
    size_t size = sizeof(usage);
    if (sysctlbyname("vm.swapusage", &usage, &size, NULL, 0) != 0) return false;
    *used = usage.xsu_used;
    return true;
}

void rb_host_sample(rb_host *host, double now) {
    sample_cpu(host);
    uint64_t used = 0;
    if (swap_used(&used)) {
        size_t kept = 0;
        for (size_t index = 0; index < host->swap_count; index++) {
            if (now - host->swap[index].time <= RB_SWAP_WINDOW) host->swap[kept++] = host->swap[index];
        }
        host->swap_count = kept;
        if (host->swap_count == sizeof(host->swap) / sizeof(host->swap[0])) {
            memmove(host->swap, host->swap + 1, (host->swap_count - 1) * sizeof(host->swap[0]));
            host->swap_count--;
        }
        host->swap[host->swap_count].time = now;
        host->swap[host->swap_count].used = used;
        host->swap_count++;
    }
}

void rb_host_reset(rb_host *host) {
    host->have_ticks = false;
    host->idle_cores = -1;
    host->swap_count = 0;
    for (size_t index = 0; index < host->level_count; index++) host->levels[index].idle = -1;
}

static double available_memory(void) {
    vm_statistics64_data_t stats;
    mach_msg_type_number_t count = HOST_VM_INFO64_COUNT;
    if (host_statistics64(mach_host_self(), HOST_VM_INFO64, (host_info64_t)&stats, &count) != KERN_SUCCESS) return -1;
    return rb_available_memory(&stats, (double)vm_kernel_page_size);
}

static rb_pressure kernel_pressure(void) {
    long level = rb_sysctl_long("kern.memorystatus_vm_pressure_level", 1);
    return level == 4 ? RB_PRESSURE_CRITICAL : level == 2 ? RB_PRESSURE_WARNING : RB_PRESSURE_NORMAL;
}

static rb_thermal thermal(const rb_host *host) {
    if (host->thermal_token == 0) return RB_THERMAL_NOMINAL;
    uint64_t level = 0;
    if (notify_get_state(host->thermal_token, &level) != NOTIFY_STATUS_OK) return RB_THERMAL_NOMINAL;
    return level > RB_THERMAL_SLEEPING ? RB_THERMAL_SLEEPING : (rb_thermal)level;
}

rb_host_state rb_host_state_now(rb_host *host) {
    rb_host_state state = rb_host_state_make(host->capacity);
    state.idle_cores = host->idle_cores;
    state.available_memory = available_memory();
    rb_pressure kernel = kernel_pressure();
    state.pressure = kernel > host->pressure ? kernel : host->pressure;
    state.thermal = thermal(host);
    if (host->swap_count >= 2) {
        uint64_t first = host->swap[0].used;
        uint64_t last = host->swap[host->swap_count - 1].used;
        state.swapping = last > first && (double)(last - first) > RB_SWAP_GROWTH;
    }
    return state;
}

double rb_host_capacity(const rb_host *host) {
    return host->capacity;
}

bool rb_host_has_idle_sample(const rb_host *host) {
    return host->idle_cores >= 0;
}

double rb_host_core_scale(const rb_host *host) {
    double weight = 1;
    for (size_t index = 0; index < host->level_count; index++) weight = fmin(weight, host->levels[index].weight);
    return host->measured_capacity > 0 ? weight * host->capacity / host->measured_capacity : weight;
}

const rb_level *rb_host_levels(const rb_host *host, size_t *count) {
    *count = host->level_count;
    return host->levels;
}
