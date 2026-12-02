#include "resource_broker.h"

#include <errno.h>
#include <libproc.h>
#include <limits.h>
#include <mach/mach_time.h>
#include <math.h>
#include <signal.h>
#include <spawn.h>
#include <stdlib.h>
#include <string.h>
#include <sys/proc_info.h>
#include <sys/resource.h>
#include <sys/sysctl.h>
#include <sys/wait.h>
#include <unistd.h>

extern char **environ;

int rb_spawn(char *const argv[], bool suspended, pid_t *pid) {
    posix_spawnattr_t attributes;
    posix_spawnattr_init(&attributes);
    sigset_t defaults;
    sigemptyset(&defaults);
    sigaddset(&defaults, SIGINT);
    sigaddset(&defaults, SIGTERM);
    sigaddset(&defaults, SIGPIPE);
    posix_spawnattr_setsigdefault(&attributes, &defaults);
    sigset_t mask;
    sigemptyset(&mask);
    posix_spawnattr_setsigmask(&attributes, &mask);
    short flags = POSIX_SPAWN_SETSID | POSIX_SPAWN_SETSIGDEF | POSIX_SPAWN_SETSIGMASK;
    if (suspended) flags |= POSIX_SPAWN_START_SUSPENDED;
    posix_spawnattr_setflags(&attributes, flags);
    int result = posix_spawnp(pid, argv[0], NULL, &attributes, argv, environ);
    posix_spawnattr_destroy(&attributes);
    return result;
}

int rb_exit_code(int status) {
    if (WIFSIGNALED(status)) return 128 + WTERMSIG(status);
    return WEXITSTATUS(status);
}

int rb_wait(pid_t pid) {
    int status = 0;
    while (waitpid(pid, &status, 0) < 0) {
        if (errno != EINTR) return 1;
    }
    return rb_exit_code(status);
}

static bool process_info(pid_t pid, struct kinfo_proc *info) {
    int mib[4] = {CTL_KERN, KERN_PROC, KERN_PROC_PID, pid};
    size_t size = sizeof(*info);
    memset(info, 0, sizeof(*info));
    return sysctl(mib, 4, info, &size, NULL, 0) == 0 && size > 0;
}

bool rb_is_running(pid_t pid) {
    struct kinfo_proc info;
    return pid > 0 && process_info(pid, &info) && info.kp_proc.p_stat != SZOMB;
}

int rb_is_stopped(pid_t pid) {
    struct kinfo_proc info;
    if (pid <= 0 || !process_info(pid, &info) || info.kp_proc.p_stat == SZOMB) return -1;
    return info.kp_proc.p_stat == SSTOP;
}

pid_t rb_parent(pid_t pid) {
    struct kinfo_proc info;
    return process_info(pid, &info) ? info.kp_eproc.e_ppid : 0;
}

static size_t list_processes(int which, int argument, struct kinfo_proc **processes) {
    int mib[4] = {CTL_KERN, KERN_PROC, which, argument};
    size_t size = 0;
    *processes = NULL;
    if (sysctl(mib, which == KERN_PROC_ALL ? 3 : 4, NULL, &size, NULL, 0) != 0 || size == 0) return 0;
    size += size / 4 + sizeof(struct kinfo_proc) * 8;
    *processes = malloc(size);
    if (*processes == NULL) abort();
    if (sysctl(mib, which == KERN_PROC_ALL ? 3 : 4, *processes, &size, NULL, 0) != 0) {
        free(*processes);
        *processes = NULL;
        return 0;
    }
    return size / sizeof(struct kinfo_proc);
}

size_t rb_group_members(pid_t group, pid_t **members) {
    *members = NULL;
    if (group <= 0) return 0;
    struct kinfo_proc *processes = NULL;
    size_t count = list_processes(KERN_PROC_PGRP, group, &processes);
    *members = malloc((count + 1) * sizeof(pid_t));
    if (*members == NULL) abort();
    size_t live = 0;
    for (size_t index = 0; index < count; index++) {
        if (processes[index].kp_proc.p_stat != SZOMB) (*members)[live++] = processes[index].kp_proc.p_pid;
    }
    free(processes);
    return live;
}

static bool contains_pid(const pid_t *pids, size_t count, pid_t pid) {
    for (size_t index = 0; index < count; index++) {
        if (pids[index] == pid) return true;
    }
    return false;
}

size_t rb_tree_members(pid_t group, pid_t **members) {
    *members = NULL;
    if (group <= 0) return 0;
    struct kinfo_proc *processes = NULL;
    size_t count = list_processes(KERN_PROC_ALL, 0, &processes);
    *members = malloc((count + 1) * sizeof(pid_t));
    if (*members == NULL) abort();
    size_t found = 0;
    for (size_t index = 0; index < count; index++) {
        if (processes[index].kp_proc.p_stat != SZOMB && processes[index].kp_eproc.e_pgid == group) {
            (*members)[found++] = processes[index].kp_proc.p_pid;
        }
    }
    bool grew = found > 0;
    while (grew) {
        grew = false;
        for (size_t index = 0; index < count; index++) {
            const struct kinfo_proc *process = &processes[index];
            if (process->kp_proc.p_stat == SZOMB || contains_pid(*members, found, process->kp_proc.p_pid)) continue;
            if (!contains_pid(*members, found, process->kp_eproc.e_ppid)) continue;
            (*members)[found++] = process->kp_proc.p_pid;
            grew = true;
        }
    }
    free(processes);
    return found;
}

bool rb_command_is_running(pid_t pid) {
    if (pid <= 0) return false;
    if (rb_is_running(pid)) return true;
    pid_t *members = NULL;
    size_t count = rb_group_members(pid, &members);
    free(members);
    return count > 0;
}

size_t rb_descendants(pid_t pid, pid_t **owned) {
    struct kinfo_proc *processes = NULL;
    size_t count = list_processes(KERN_PROC_ALL, 0, &processes);
    *owned = malloc((count + 2) * sizeof(pid_t));
    if (*owned == NULL) abort();
    size_t found = 0;
    (*owned)[found++] = pid;
    for (size_t index = 0; index < found; index++) {
        for (size_t candidate = 0; candidate < count; candidate++) {
            if (processes[candidate].kp_eproc.e_ppid == (*owned)[index] && processes[candidate].kp_proc.p_pid != pid) {
                bool known = false;
                for (size_t seen = 0; seen < found && !known; seen++) known = (*owned)[seen] == processes[candidate].kp_proc.p_pid;
                if (!known && found < count + 1) (*owned)[found++] = processes[candidate].kp_proc.p_pid;
            }
        }
    }
    free(processes);
    return found;
}

static size_t keep_running(pid_t *owned, size_t count) {
    size_t kept = 0;
    for (size_t index = 0; index < count; index++) {
        if (rb_is_running(owned[index])) owned[kept++] = owned[index];
    }
    return kept;
}

void rb_stop_survivors(pid_t *owned, size_t count, double grace) {
    double deadline = rb_monotonic() + grace;
    while (true) {
        count = keep_running(owned, count);
        if (count == 0 || rb_monotonic() >= deadline) break;
        usleep(100000);
    }
    for (size_t index = 0; index < count; index++) kill(owned[index], SIGKILL);
    double kill_deadline = rb_monotonic() + 5;
    while (count > 0 && rb_monotonic() < kill_deadline) {
        usleep(100000);
        count = keep_running(owned, count);
    }
}

char *rb_current_directory(void) {
    char buffer[PATH_MAX];
    return rb_strdup(getcwd(buffer, sizeof(buffer)) ? buffer : ".");
}

char *rb_real_path(const char *path) {
    char *resolved = realpath(path, NULL);
    if (resolved == NULL) return NULL;
    char *copy = rb_strdup(resolved);
    free(resolved);
    return copy;
}

static uint64_t ticks_to_ns(uint64_t ticks) {
    static mach_timebase_info_data_t timebase;
    if (timebase.denom == 0) mach_timebase_info(&timebase);
    return ticks * timebase.numer / timebase.denom;
}

bool rb_group_usage(pid_t group, rb_usage_tracker *tracker, double *cores, double *footprint) {
    pid_t *members = NULL;
    size_t count = rb_tree_members(group, &members);
    if (count == 0) {
        free(members);
        return false;
    }
    uint64_t now = mach_absolute_time();
    uint64_t *cpu = malloc((count + 1) * sizeof(uint64_t));
    pid_t *parents = malloc((count + 1) * sizeof(pid_t));
    if (cpu == NULL || parents == NULL) abort();
    double used_ns = 0;
    double bytes = 0;
    size_t measured = 0;
    for (size_t index = 0; index < count; index++) {
        struct rusage_info_v4 usage;
        if (proc_pid_rusage(members[index], RUSAGE_INFO_V4, (rusage_info_t *)&usage) != 0) continue;
        uint64_t total = ticks_to_ns(usage.ri_user_time + usage.ri_system_time + usage.ri_child_user_time +
                                     usage.ri_child_system_time);
        bytes += (double)usage.ri_phys_footprint;
        bool known = false;
        for (size_t previous = 0; previous < tracker->count; previous++) {
            if (tracker->pids[previous] == members[index]) {
                known = true;
                if (total >= tracker->cpu_ns[previous]) used_ns += (double)(total - tracker->cpu_ns[previous]);
                break;
            }
        }
        if (!known && tracker->sampled_at != 0 && usage.ri_proc_start_abstime > tracker->sampled_at) used_ns += (double)total;
        members[measured] = members[index];
        parents[measured] = rb_parent(members[index]);
        cpu[measured] = total;
        measured++;
    }
    for (size_t previous = 0; previous < tracker->count; previous++) {
        if (contains_pid(members, measured, tracker->pids[previous])) continue;
        if (contains_pid(members, measured, tracker->parents[previous])) used_ns -= (double)tracker->cpu_ns[previous];
    }
    used_ns = fmax(0, used_ns);
    *cores = tracker->sampled_at == 0 ? -1 : used_ns / (double)ticks_to_ns(now - tracker->sampled_at);
    *footprint = bytes;
    free(tracker->pids);
    free(tracker->parents);
    free(tracker->cpu_ns);
    tracker->pids = members;
    tracker->parents = parents;
    tracker->cpu_ns = cpu;
    tracker->count = measured;
    tracker->sampled_at = now;
    return true;
}

void rb_usage_tracker_free(rb_usage_tracker *tracker) {
    free(tracker->pids);
    free(tracker->parents);
    free(tracker->cpu_ns);
    *tracker = (rb_usage_tracker){0};
}
