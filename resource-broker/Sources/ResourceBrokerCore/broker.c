#include "resource_broker.h"

#include <errno.h>
#include <fcntl.h>
#include <launch.h>
#include <math.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#define RB_MAXIMUM_LISTENERS 8
#define RB_PROFILE_RUNS 5
#define RB_STATE_FIELDS 12

typedef struct client client;
typedef struct request request;

struct client {
    rb_broker *broker;
    rb_connection *connection;
    dispatch_source_t source;
    int request_id;
    client *next;
};

struct request {
    int id;
    int sequence;
    char *name;
    char *directory;
    char *key;
    char *weight_label;
    char *root;
    rb_kind kind;
    int slots;
    double weight;
    double memory;
    int priority;
    rb_strv command;
    pid_t client_pid;
    double queued_at;
    client *client;
    pid_t command_pid;
    dispatch_source_t command_source;
    bool granted;
    double granted_at;
    double started_wall;
    int slot;
    char *token;
    rb_wait_reason wait;
    rb_wait_kind reported;
    rb_usage_tracker usage;
    double cores;
    double peak_cores;
    double footprint;
    double peak_footprint;
    request *next;
};

typedef struct token {
    char *path;
    int fd;
    int users;
    struct token *next;
} token;

typedef struct profile {
    char *key;
    double peaks[RB_PROFILE_RUNS];
    int count;
    struct profile *next;
} profile;

struct rb_broker {
    dispatch_queue_t queue;
    char *socket_path;
    char *state_path;
    char *profiles_path;
    rb_broker_options options;
    rb_host *host;
    dispatch_source_t listeners[RB_MAXIMUM_LISTENERS];
    size_t listener_count;
    dispatch_semaphore_t listeners_closed;
    client *clients;
    request *requests;
    token *tokens;
    rb_strv awaited;
    profile *profiles;
    int next_id;
    dispatch_source_t timer;
    double idle_since;
    bool stopped;
    atomic_int references;
};

static void schedule(rb_broker *broker);
static void release_request(rb_broker *broker, request *request);

rb_broker_options rb_default_broker_options(void) {
    return (rb_broker_options){.policy = rb_default_policy(), .sample_interval = 1};
}

static void broker_log(rb_broker *broker, const char *line) {
    if (!broker->options.quiet) fprintf(stderr, "resource-broker: %s\n", line);
}

static void retain_broker(rb_broker *broker) {
    atomic_fetch_add(&broker->references, 1);
}

static void release_broker(rb_broker *broker) {
    if (atomic_fetch_sub(&broker->references, 1) != 1) return;
    free(broker->socket_path);
    free(broker->state_path);
    free(broker->profiles_path);
    rb_strv_free(&broker->awaited);
    for (profile *entry = broker->profiles, *next; entry; entry = next) {
        next = entry->next;
        free(entry->key);
        free(entry);
    }
    dispatch_release(broker->listeners_closed);
    dispatch_release(broker->queue);
    free(broker);
}

rb_broker *rb_broker_create(const char *socket_path, const rb_broker_options *options) {
    rb_broker *broker = calloc(1, sizeof(rb_broker));
    if (broker == NULL) abort();
    broker->queue = dispatch_queue_create("resource-broker", DISPATCH_QUEUE_SERIAL);
    broker->socket_path = rb_strdup(socket_path);
    broker->state_path = rb_format("%s.state", socket_path);
    broker->profiles_path = rb_format("%s.profiles", socket_path);
    broker->options = options ? *options : rb_default_broker_options();
    if (broker->options.sample_interval <= 0) broker->options.sample_interval = 1;
    broker->host = rb_host_create(broker->queue, broker->options.capacity);
    broker->listeners_closed = dispatch_semaphore_create(0);
    broker->next_id = 1;
    broker->idle_since = rb_monotonic();
    atomic_init(&broker->references, 1);
    return broker;
}

dispatch_queue_t rb_broker_queue(rb_broker *broker) {
    return broker->queue;
}

#pragma mark Requests

static request *find_request(rb_broker *broker, int id) {
    for (request *entry = broker->requests; entry; entry = entry->next) {
        if (entry->id == id) return entry;
    }
    return NULL;
}

static char *token_path(const request *request, int slot) {
    if (request->directory[0] == '\0') return NULL;
    if (slot < 0) return rb_lock_path(request->directory, request->name);
    char *name = rb_slot_name(request->name, slot);
    char *path = rb_lock_path(request->directory, name);
    free(name);
    return path;
}

static double expected_memory(rb_broker *broker, const char *key, double weight) {
    if (weight <= 0) return 0;
    for (profile *entry = broker->profiles; entry; entry = entry->next) {
        if (strcmp(entry->key, key) != 0 || entry->count == 0) continue;
        double peak = 0;
        for (int index = 0; index < entry->count; index++) peak = fmax(peak, entry->peaks[index]);
        return peak;
    }
    return rb_weight_memory(weight, rb_host_capacity(broker->host));
}

static request *new_request(rb_broker *broker, const char *name, const char *directory, rb_kind kind, int slots,
                            const char *weight_label, double weight, int priority, const char *root,
                            const char *command, pid_t client_pid) {
    request *entry = calloc(1, sizeof(request));
    if (entry == NULL) abort();
    entry->id = broker->next_id;
    entry->sequence = broker->next_id;
    broker->next_id++;
    entry->name = rb_strdup(name);
    entry->directory = rb_strdup(directory);
    entry->key = directory[0] ? rb_format("%s/%s", directory, name) : rb_strdup(name);
    entry->kind = kind;
    entry->slots = slots;
    entry->weight_label = rb_strdup(weight_label);
    entry->weight = weight;
    entry->memory = expected_memory(broker, entry->key, weight);
    entry->priority = priority;
    entry->root = rb_strdup(root);
    if (command) rb_netstring_decode(command, strlen(command), &entry->command);
    entry->client_pid = client_pid;
    entry->queued_at = rb_monotonic();
    entry->slot = -1;
    entry->cores = -1;
    entry->peak_cores = -1;
    entry->footprint = -1;
    entry->next = broker->requests;
    broker->requests = entry;
    return entry;
}

static void free_request(request *entry) {
    if (entry->command_source) {
        dispatch_source_cancel(entry->command_source);
        dispatch_release(entry->command_source);
    }
    free(entry->name);
    free(entry->directory);
    free(entry->key);
    free(entry->weight_label);
    free(entry->root);
    free(entry->token);
    rb_strv_free(&entry->command);
    rb_usage_tracker_free(&entry->usage);
    free(entry);
}

static void unlink_request(rb_broker *broker, request *target) {
    for (request **cursor = &broker->requests; *cursor; cursor = &(*cursor)->next) {
        if (*cursor == target) {
            *cursor = target->next;
            return;
        }
    }
}

static int compare_sequence(const void *left, const void *right) {
    int a = (*(request *const *)left)->sequence;
    int b = (*(request *const *)right)->sequence;
    return (a > b) - (a < b);
}

/// Requests matching `granted`, in arrival order; the caller frees the array.
static size_t sorted_requests(rb_broker *broker, bool granted, request ***out) {
    size_t count = 0;
    for (request *entry = broker->requests; entry; entry = entry->next) count += entry->granted == granted;
    *out = malloc((count + 1) * sizeof(request *));
    if (*out == NULL) abort();
    size_t index = 0;
    for (request *entry = broker->requests; entry; entry = entry->next) {
        if (entry->granted == granted) (*out)[index++] = entry;
    }
    qsort(*out, count, sizeof(request *), compare_sequence);
    return count;
}

#pragma mark Profiles

static void save_profiles(rb_broker *broker) {
    rb_strv entries = {0};
    for (profile *entry = broker->profiles; entry; entry = entry->next) {
        rb_strv fields = {0};
        rb_strv_push(&fields, entry->key);
        for (int index = 0; index < entry->count; index++) {
            char number[64];
            snprintf(number, sizeof(number), "%.0f", entry->peaks[index]);
            rb_strv_push(&fields, number);
        }
        char *encoded = rb_netstring_list(&fields);
        rb_strv_push(&entries, encoded);
        free(encoded);
        rb_strv_free(&fields);
    }
    char *text = rb_netstring_list(&entries);
    rb_write_file(broker->profiles_path, text, strlen(text));
    free(text);
    rb_strv_free(&entries);
}

static profile *profile_for(rb_broker *broker, const char *key) {
    for (profile *entry = broker->profiles; entry; entry = entry->next) {
        if (strcmp(entry->key, key) == 0) return entry;
    }
    profile *entry = calloc(1, sizeof(profile));
    if (entry == NULL) abort();
    entry->key = rb_strdup(key);
    entry->next = broker->profiles;
    broker->profiles = entry;
    return entry;
}

static void record_peak(profile *entry, double peak) {
    if (entry->count == RB_PROFILE_RUNS) {
        memmove(entry->peaks, entry->peaks + 1, (RB_PROFILE_RUNS - 1) * sizeof(double));
        entry->count--;
    }
    entry->peaks[entry->count++] = peak;
}

static void load_profiles(rb_broker *broker) {
    size_t length = 0;
    char *text = rb_read_file(broker->profiles_path, &length);
    if (text == NULL) return;
    rb_strv entries = {0};
    if (rb_netstring_decode(text, length, &entries)) {
        for (size_t index = 0; index < entries.count; index++) {
            rb_strv fields = {0};
            if (rb_netstring_decode(entries.items[index], strlen(entries.items[index]), &fields) && fields.count >= 2) {
                profile *entry = profile_for(broker, fields.items[0]);
                for (size_t field = 1; field < fields.count; field++) {
                    double peak = 0;
                    if (rb_parse_double(fields.items[field], &peak) && peak > 0) record_peak(entry, peak);
                }
            }
            rb_strv_free(&fields);
        }
    }
    rb_strv_free(&entries);
    free(text);
}

#pragma mark Lock files

static token *find_token(rb_broker *broker, const char *path) {
    for (token *entry = broker->tokens; entry; entry = entry->next) {
        if (strcmp(entry->path, path) == 0) return entry;
    }
    return NULL;
}

static token *add_token(rb_broker *broker, const char *path, int fd, int users) {
    token *entry = calloc(1, sizeof(token));
    if (entry == NULL) abort();
    entry->path = rb_strdup(path);
    entry->fd = fd;
    entry->users = users;
    entry->next = broker->tokens;
    broker->tokens = entry;
    return entry;
}

static void remove_token(rb_broker *broker, token *target) {
    for (token **cursor = &broker->tokens; *cursor; cursor = &(*cursor)->next) {
        if (*cursor == target) {
            *cursor = target->next;
            close(target->fd);
            free(target->path);
            free(target);
            return;
        }
    }
}

/// 0 when acquired, 1 when someone outside the broker holds it, -1 with errno set when the file can't be locked.
static int acquire_token(rb_broker *broker, const char *path) {
    token *existing = find_token(broker, path);
    if (existing) {
        existing->users++;
        return 0;
    }
    int fd = rb_lock_open(path, false);
    if (fd < 0) return -1;
    if (!rb_try_lock(fd)) {
        int error = errno;
        close(fd);
        errno = error;
        return error == EWOULDBLOCK ? 1 : -1;
    }
    add_token(broker, path, fd, 1);
    return 0;
}

static void release_token(rb_broker *broker, const char *path) {
    token *entry = find_token(broker, path);
    if (entry && --entry->users <= 0) remove_token(broker, entry);
}

static bool is_externally_held(rb_broker *broker, const request *request, int slot) {
    char *path = token_path(request, slot);
    if (path == NULL) return false;
    token *entry = find_token(broker, path);
    bool held = entry ? entry->users > 0 && request->kind != RB_SHARED : rb_lock_is_held(path);
    free(path);
    return held;
}

static void token_arrived(rb_broker *broker, const char *path, int fd) {
    for (size_t index = 0; index < broker->awaited.count; index++) {
        if (strcmp(broker->awaited.items[index], path) == 0) {
            free(broker->awaited.items[index]);
            broker->awaited.items[index] = broker->awaited.items[--broker->awaited.count];
            broker->awaited.items[broker->awaited.count] = NULL;
            break;
        }
    }
    if (find_token(broker, path)) {
        close(fd);
        return;
    }
    add_token(broker, path, fd, 0);
    schedule(broker);
    token *entry = find_token(broker, path);
    if (entry && entry->users == 0) remove_token(broker, entry);
}

/// Joins the kernel's queue for a lock file held outside the broker, as file-lock clients do, instead of polling it.
static void await_token(rb_broker *broker, const char *path) {
    if (find_token(broker, path) || rb_strv_contains(&broker->awaited, path)) return;
    int fd = rb_lock_open(path, false);
    if (fd < 0) return;
    rb_strv_push(&broker->awaited, path);
    char *copy = rb_strdup(path);
    retain_broker(broker);
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
        bool locked = rb_lock(fd);
        dispatch_async(broker->queue, ^{
            if (broker->stopped || !locked) {
                close(fd);
            } else {
                token_arrived(broker, copy, fd);
            }
            free(copy);
            release_broker(broker);
        });
    });
}

#pragma mark State

/// Records live grants so a replacement broker knows them before it admits anything.
static void persist(rb_broker *broker) {
    request **granted = NULL;
    size_t count = sorted_requests(broker, true, &granted);
    if (count == 0) {
        unlink(broker->state_path);
        free(granted);
        return;
    }
    rb_strv entries = {0};
    for (size_t index = 0; index < count; index++) {
        request *entry = granted[index];
        rb_strv fields = {0};
        rb_strv_push(&fields, entry->kind == RB_EXCLUSIVE ? "lock" : entry->kind == RB_SLOTS ? "slot" : "share");
        char number[64];
        snprintf(number, sizeof(number), "%d", entry->kind == RB_SLOTS ? entry->slots : 1);
        rb_strv_push(&fields, number);
        rb_strv_push(&fields, entry->name);
        rb_strv_push(&fields, entry->directory);
        if (entry->slot >= 0) {
            snprintf(number, sizeof(number), "%d", entry->slot);
            rb_strv_push(&fields, number);
        } else {
            rb_strv_push(&fields, "");
        }
        rb_strv_push(&fields, entry->weight_label);
        snprintf(number, sizeof(number), "%d", entry->priority);
        rb_strv_push(&fields, number);
        rb_strv_push(&fields, entry->root);
        char *command = rb_netstring_list(&entry->command);
        rb_strv_push(&fields, command);
        free(command);
        snprintf(number, sizeof(number), "%d", entry->client_pid);
        rb_strv_push(&fields, number);
        if (entry->command_pid > 0) {
            snprintf(number, sizeof(number), "%d", entry->command_pid);
            rb_strv_push(&fields, number);
        } else {
            rb_strv_push(&fields, "");
        }
        snprintf(number, sizeof(number), "%.17g", entry->started_wall > 0 ? entry->started_wall : rb_wall());
        rb_strv_push(&fields, number);
        char *encoded = rb_netstring_list(&fields);
        rb_strv_push(&entries, encoded);
        free(encoded);
        rb_strv_free(&fields);
    }
    char *text = rb_netstring_list(&entries);
    rb_write_file(broker->state_path, text, strlen(text));
    free(text);
    rb_strv_free(&entries);
    free(granted);
}

static void write_holder(const request *entry) {
    if (entry->kind == RB_SHARED || entry->token == NULL || entry->command_pid <= 0) return;
    rb_holder holder = {.pid = entry->client_pid, .group = entry->command_pid, .root = entry->root,
                        .command = entry->command, .started_at = entry->started_wall > 0 ? entry->started_wall : rb_wall()};
    rb_holder_write(&holder, entry->token);
}

static void track(rb_broker *broker, request *entry, pid_t pid) {
    entry->command_pid = pid;
    entry->started_wall = rb_wall();
    if (entry->command_source) {
        dispatch_source_cancel(entry->command_source);
        dispatch_release(entry->command_source);
    }
    dispatch_source_t source = dispatch_source_create(DISPATCH_SOURCE_TYPE_PROC, (uintptr_t)pid, DISPATCH_PROC_EXIT,
                                                      broker->queue);
    int id = entry->id;
    dispatch_source_set_event_handler(source, ^{
        dispatch_source_cancel(source);
        request *current = find_request(broker, id);
        if (current && current->client == NULL && !rb_command_is_running(current->command_pid)) {
            release_request(broker, current);
            schedule(broker);
        }
    });
    dispatch_activate(source);
    entry->command_source = source;
    write_holder(entry);
    persist(broker);
}

#pragma mark Granting

static void send_message(client *target, rb_message *message) {
    if (target) rb_send(target->connection, message);
    rb_message_free(message);
}

static bool grant(rb_broker *broker, request *entry, int slot, bool force) {
    char *path = token_path(entry, slot);
    if (path) {
        int result = acquire_token(broker, path);
        if (result == 0) {
            free(entry->token);
            entry->token = path;
            path = NULL;
        } else if (result == 1 && !force) {
            entry->wait = (rb_wait_reason){.kind = RB_WAIT_EXTERNALLY_HELD};
            free(path);
            return false;
        } else if (result < 0 && !force) {
            rb_message *error = rb_message_new("error");
            rb_message_setf(error, "text", "cannot lock %s: %s", path, strerror(errno));
            send_message(entry->client, error);
            free(path);
            release_request(broker, entry);
            return false;
        }
        free(path);
    }
    entry->slot = slot;
    entry->granted = true;
    entry->granted_at = rb_monotonic();
    entry->wait = (rb_wait_reason){.kind = RB_WAIT_NONE};
    rb_message *reply = rb_message_new("granted");
    if (slot >= 0) rb_message_setf(reply, "slot", "%d", slot);
    char weight[32];
    rb_tenths(entry->weight, weight);
    rb_message_set(reply, "weight", weight);
    send_message(entry->client, reply);
    persist(broker);
    return true;
}

static void release_request(rb_broker *broker, request *entry) {
    unlink_request(broker, entry);
    if (entry->token) release_token(broker, entry->token);
    if (broker->requests == NULL) broker->idle_since = rb_monotonic();
    if (entry->granted) {
        if (entry->weight > 0 && entry->peak_footprint > 0) {
            record_peak(profile_for(broker, entry->key), entry->peak_footprint);
            save_profiles(broker);
        }
        persist(broker);
    }
    for (client *cursor = broker->clients; cursor; cursor = cursor->next) {
        if (cursor->request_id == entry->id) cursor->request_id = 0;
    }
    free_request(entry);
}

#pragma mark Waiting messages

static char *describe(const request *entry) {
    char *command = rb_strv_join(&entry->command, " ");
    rb_utf8_truncate(command, 120);
    double started = entry->started_wall > 0 ? entry->started_wall : rb_wall();
    char *text = rb_format("%lds by %s: %s", (long)(rb_wall() - started), entry->root, command);
    free(command);
    return text;
}

static void running_summary(rb_broker *broker, rb_buf *buffer) {
    request **granted = NULL;
    size_t count = sorted_requests(broker, true, &granted);
    for (size_t index = 0; index < count; index++) {
        if (granted[index]->weight <= 0) continue;
        char weight[32];
        rb_tenths(granted[index]->weight, weight);
        char *description = describe(granted[index]);
        rb_buf_printf(buffer, "\n  %s (%s cores) for %s", granted[index]->name, weight, description);
        free(description);
    }
    free(granted);
}

static char *waiting_text(rb_broker *broker, const request *entry) {
    rb_buf buffer = {0};
    request **granted = NULL;
    size_t count = sorted_requests(broker, true, &granted);
    char weight[32];
    switch (entry->wait.kind) {
    case RB_WAIT_NAME_HELD:
        rb_buf_printf(&buffer, "Waiting for shared lock: %s", entry->name);
        for (size_t index = 0; index < count; index++) {
            if (strcmp(granted[index]->key, entry->key) != 0) continue;
            char *description = describe(granted[index]);
            rb_buf_printf(&buffer, " (held for %s)", description);
            free(description);
            break;
        }
        break;
    case RB_WAIT_SLOTS_FULL:
        rb_buf_printf(&buffer, "Waiting for one of %d shared slots: %s", entry->slots, entry->name);
        for (size_t index = 0; index < count; index++) {
            if (strcmp(granted[index]->key, entry->key) != 0) continue;
            char *description = describe(granted[index]);
            rb_buf_printf(&buffer, "\n  %s-%d (held for %s)", entry->name, granted[index]->slot < 0 ? 0 : granted[index]->slot,
                          description);
            free(description);
        }
        break;
    case RB_WAIT_BUDGET:
        rb_tenths(entry->weight, weight);
        rb_buf_printf(&buffer, "Waiting for host capacity for %s (%s, %s cores): %s", entry->name, entry->weight_label,
                      weight, entry->wait.text);
        running_summary(broker, &buffer);
        break;
    case RB_WAIT_BEHIND: {
        const request *ahead = find_request(broker, entry->wait.behind);
        if (ahead) {
            rb_buf_printf(&buffer, "Waiting for host capacity for %s: queued behind %s from %s", entry->name, ahead->name,
                          ahead->root);
        } else {
            rb_buf_printf(&buffer, "Waiting for host capacity for %s: queued behind an earlier request", entry->name);
        }
        running_summary(broker, &buffer);
        break;
    }
    case RB_WAIT_EXTERNALLY_HELD: {
        rb_buf_printf(&buffer, "Waiting for shared lock: %s, held outside the broker", entry->name);
        char *path = token_path(entry, -1);
        rb_holder holder;
        if (path && rb_holder_read(path, &holder)) {
            char *summary = rb_holder_summary(&holder);
            rb_buf_printf(&buffer, " (held for %s)", summary);
            free(summary);
            rb_holder_free(&holder);
        }
        free(path);
        break;
    }
    case RB_WAIT_NONE:
        rb_buf_printf(&buffer, "Waiting for %s", entry->name);
        break;
    }
    free(granted);
    return rb_buf_take(&buffer);
}

static void report_waiting(rb_broker *broker, request *entry) {
    if (entry->wait.kind == RB_WAIT_NONE || entry->client == NULL || entry->reported == entry->wait.kind) return;
    entry->reported = entry->wait.kind;
    rb_message *message = rb_message_new("queued");
    char *text = waiting_text(broker, entry);
    rb_message_set(message, "text", text);
    free(text);
    send_message(entry->client, message);
}

#pragma mark Scheduling

static rb_host_state host_state(rb_broker *broker) {
    if (broker->options.ignore_host_signals) return rb_host_state_make(rb_host_capacity(broker->host));
    return rb_host_state_now(broker->host);
}

static rb_demand demand_of(const request *entry) {
    return (rb_demand){.id = entry->id, .key = entry->key, .kind = entry->kind, .slots = entry->slots,
                       .weight = entry->weight, .memory = entry->memory, .priority = entry->priority,
                       .sequence = entry->sequence, .queued_at = entry->queued_at};
}

static bool held_outside(void *context, const rb_demand *demand, int slot) {
    rb_broker *broker = context;
    const request *entry = find_request(broker, demand->id);
    return entry == NULL || is_externally_held(broker, entry, slot);
}

static void schedule(rb_broker *broker) {
    request **queued = NULL;
    size_t queued_count = sorted_requests(broker, false, &queued);
    if (queued_count == 0) {
        free(queued);
        return;
    }
    request **granted = NULL;
    size_t granted_count = sorted_requests(broker, true, &granted);
    rb_demand *demands = malloc(queued_count * sizeof(rb_demand));
    rb_grant *grants = malloc((granted_count + 1) * sizeof(rb_grant));
    rb_outcome *outcomes = malloc(queued_count * sizeof(rb_outcome));
    int *ids = malloc(queued_count * sizeof(int));
    if (demands == NULL || grants == NULL || outcomes == NULL || ids == NULL) abort();
    for (size_t index = 0; index < queued_count; index++) {
        queued[index]->memory = expected_memory(broker, queued[index]->key, queued[index]->weight);
        demands[index] = demand_of(queued[index]);
        ids[index] = queued[index]->id;
    }
    for (size_t index = 0; index < granted_count; index++) {
        const request *entry = granted[index];
        grants[index] = (rb_grant){.id = entry->id, .key = entry->key, .kind = entry->kind, .weight = entry->weight,
                                   .memory = entry->memory, .slot = entry->slot, .granted_at = entry->granted_at,
                                   .peak_cores = entry->peak_cores, .footprint = entry->footprint};
    }
    rb_host_state state = host_state(broker);
    rb_admissions(&broker->options.policy, demands, queued_count, grants, granted_count, &state, rb_monotonic(),
                  held_outside, broker, outcomes);
    for (size_t index = 0; index < queued_count; index++) queued[index]->wait = outcomes[index].wait;
    for (size_t index = 0; index < queued_count; index++) {
        request *entry = find_request(broker, ids[index]);
        if (entry && outcomes[index].admitted) grant(broker, entry, outcomes[index].slot, false);
    }
    for (size_t index = 0; index < queued_count; index++) {
        request *entry = find_request(broker, ids[index]);
        if (entry == NULL || entry->granted) continue;
        if (entry->wait.kind == RB_WAIT_EXTERNALLY_HELD) {
            char *path = token_path(entry, -1);
            if (path) await_token(broker, path);
            free(path);
        }
        report_waiting(broker, entry);
    }
    free(ids);
    free(outcomes);
    free(grants);
    free(demands);
    free(granted);
    free(queued);
}

#pragma mark Recovery

/// Takes over the grants a previous broker recorded whose commands still run; their clients reclaim them.
static void recover(rb_broker *broker) {
    size_t length = 0;
    char *text = rb_read_file(broker->state_path, &length);
    if (text == NULL) return;
    rb_strv entries = {0};
    rb_netstring_decode(text, length, &entries);
    free(text);
    for (size_t index = 0; index < entries.count; index++) {
        rb_strv fields = {0};
        rb_netstring_decode(entries.items[index], strlen(entries.items[index]), &fields);
        long command_pid = 0;
        if (fields.count != RB_STATE_FIELDS || !rb_parse_int(fields.items[10], &command_pid) ||
            !rb_command_is_running((pid_t)command_pid)) {
            rb_strv_free(&fields);
            continue;
        }
        rb_kind kind = strcmp(fields.items[0], "lock") == 0 ? RB_EXCLUSIVE
                       : strcmp(fields.items[0], "slot") == 0 ? RB_SLOTS
                                                              : RB_SHARED;
        long slots = 1, slot = -1, priority = 0, client_pid = 0;
        rb_parse_int(fields.items[1], &slots);
        if (!rb_parse_int(fields.items[4], &slot)) slot = -1;
        rb_parse_int(fields.items[6], &priority);
        rb_parse_int(fields.items[9], &client_pid);
        double weight = 0;
        if (!rb_weight_cores(fields.items[5], rb_host_capacity(broker->host), &weight)) weight = 0;
        request *entry = new_request(broker, fields.items[2], fields.items[3], kind, (int)slots, fields.items[5], weight,
                                     (int)priority, fields.items[7], fields.items[8], (pid_t)client_pid);
        grant(broker, entry, (int)slot, true);
        entry->granted_at = rb_monotonic() - broker->options.policy.ramp_seconds;
        track(broker, entry, (pid_t)command_pid);
        double started = 0;
        if (rb_parse_double(fields.items[11], &started)) entry->started_wall = started;
        char *line = rb_format("recovered %s held by %s for pid %ld", entry->name, entry->root, command_pid);
        broker_log(broker, line);
        free(line);
        rb_strv_free(&fields);
    }
    rb_strv_free(&entries);
    persist(broker);
}

#pragma mark Protocol

static void send_error(client *target, const char *text) {
    rb_message *message = rb_message_new("error");
    rb_message_set(message, "text", text);
    send_message(target, message);
}

static void hold(rb_broker *broker, client *target, const rb_message *message) {
    const char *name = rb_message_get(message, "name");
    if (target->request_id != 0 || name == NULL || *name == '\0') {
        send_error(target, "a connection holds one resource");
        return;
    }
    const char *kind_name = rb_message_get(message, "kind");
    rb_kind kind;
    long slots = 1;
    if (kind_name && strcmp(kind_name, "lock") == 0) {
        kind = RB_EXCLUSIVE;
    } else if (kind_name && strcmp(kind_name, "slot") == 0) {
        const char *count = rb_message_get(message, "slots");
        if (!rb_parse_int(count, &slots) || slots < 1) {
            char *text = rb_format("%s needs at least one slot, not %s", name, count ? count : "");
            send_error(target, text);
            free(text);
            return;
        }
        kind = RB_SLOTS;
    } else if (kind_name && strcmp(kind_name, "share") == 0) {
        kind = RB_SHARED;
    } else {
        char *text = rb_format("unknown kind %s", kind_name ? kind_name : "");
        send_error(target, text);
        free(text);
        return;
    }
    const char *label = rb_message_get(message, "weight");
    if (label == NULL) label = "light";
    double weight = 0;
    if (!rb_weight_cores(label, rb_host_capacity(broker->host), &weight)) {
        char *text = rb_format("unknown weight %s", label);
        send_error(target, text);
        free(text);
        return;
    }
    const char *directory = rb_message_get(message, "dir");
    const char *priority = rb_message_get(message, "priority");
    const char *root = rb_message_get(message, "root");
    const char *reclaim = rb_message_get(message, "reclaim");
    long pid = 0;
    bool has_pid = rb_parse_int(rb_message_get(message, "pid"), &pid) && pid > 0;
    if (reclaim && strcmp(reclaim, "1") == 0 && has_pid) {
        for (request *entry = broker->requests; entry; entry = entry->next) {
            if (entry->client == NULL && entry->granted && entry->command_pid == (pid_t)pid) {
                entry->client = target;
                target->request_id = entry->id;
                send_message(target, rb_message_new("granted"));
                return;
            }
        }
    }
    request *entry = new_request(broker, name, directory ? directory : "", kind, (int)slots, label, weight,
                                 priority && strcmp(priority, "high") == 0 ? 1 : 0, root ? root : "",
                                 rb_message_get(message, "command"), rb_peer_pid(target->connection->fd));
    entry->client = target;
    target->request_id = entry->id;
    if (reclaim && strcmp(reclaim, "1") == 0) {
        long slot = -1;
        if (!rb_parse_int(rb_message_get(message, "slot"), &slot)) slot = -1;
        grant(broker, entry, (int)slot, true);
        if (has_pid) track(broker, entry, (pid_t)pid);
        return;
    }
    schedule(broker);
    entry = find_request(broker, target->request_id);
    if (entry && !entry->granted) report_waiting(broker, entry);
}

static void started(rb_broker *broker, client *target, const rb_message *message) {
    request *entry = find_request(broker, target->request_id);
    long pid = 0;
    if (entry == NULL || !rb_parse_int(rb_message_get(message, "pid"), &pid) || pid <= 0) return;
    track(broker, entry, (pid_t)pid);
    send_message(target, rb_message_new("tracking"));
}

static void list_holders(rb_broker *broker, client *target, const rb_message *message) {
    rb_strv names = {0};
    const char *encoded = rb_message_get(message, "names");
    if (encoded) rb_netstring_decode(encoded, strlen(encoded), &names);
    request **granted = NULL;
    size_t count = sorted_requests(broker, true, &granted);
    rb_strv entries = {0};
    for (size_t index = 0; index < count; index++) {
        request *entry = granted[index];
        if (!rb_strv_contains(&names, entry->name)) continue;
        rb_strv fields = {0};
        char number[32];
        rb_strv_push(&fields, entry->name);
        rb_strv_push(&fields, entry->root);
        snprintf(number, sizeof(number), "%d", entry->client_pid);
        rb_strv_push(&fields, number);
        snprintf(number, sizeof(number), "%d", entry->command_pid);
        rb_strv_push(&fields, number);
        char *command = rb_strv_join(&entry->command, " ");
        rb_strv_push(&fields, command);
        free(command);
        rb_strv_push(&fields, entry->client ? "1" : "0");
        rb_strv_push(&fields, entry->token ? entry->token : "");
        char *line = rb_netstring_list(&fields);
        rb_strv_push(&entries, line);
        free(line);
        rb_strv_free(&fields);
    }
    rb_message *reply = rb_message_new("holders");
    char *list = rb_netstring_list(&entries);
    rb_message_set(reply, "holders", list);
    free(list);
    send_message(target, reply);
    rb_strv_free(&entries);
    rb_strv_free(&names);
    free(granted);
}

static const char *pressure_name(rb_pressure pressure) {
    switch (pressure) {
    case RB_PRESSURE_CRITICAL: return "critical";
    case RB_PRESSURE_WARNING: return "warning";
    case RB_PRESSURE_NORMAL: return "normal";
    }
    return "normal";
}

static const char *thermal_name(rb_thermal thermal) {
    static const char *names[] = {"nominal", "moderate", "heavy", "trapping", "sleeping"};
    return names[thermal <= RB_THERMAL_SLEEPING ? thermal : RB_THERMAL_SLEEPING];
}

static char *status_text(rb_broker *broker) {
    rb_host_state state = host_state(broker);
    size_t level_count = 0;
    const rb_level *levels = rb_host_levels(broker->host, &level_count);
    rb_buf buffer = {0};
    char a[32], b[32], c[32];
    rb_buf_printf(&buffer, "resource-broker release %d, pid %d\n", RB_RELEASE, getpid());
    rb_tenths(state.capacity, a);
    rb_tenths(state.capacity * broker->options.policy.base_share, b);
    rb_tenths(state.capacity * broker->options.policy.burst_share, c);
    rb_buf_printf(&buffer, "capacity %s cores (", a);
    for (size_t index = 0; index < level_count; index++) {
        rb_tenths(levels[index].weight, a);
        rb_buf_printf(&buffer, "%s%d %s x %s", index ? " + " : "", levels[index].cores, levels[index].name, a);
    }
    rb_buf_printf(&buffer, "), base %s, burst %s\n", b, c);
    if (state.idle_cores >= 0) {
        rb_tenths(state.idle_cores, a);
        rb_buf_printf(&buffer, "idle %s cores (", a);
        for (size_t index = 0; index < level_count; index++) {
            rb_tenths(levels[index].idle < 0 ? 0 : levels[index].idle, a);
            rb_buf_printf(&buffer, "%s%s of %d %s", index ? ", " : "", a, levels[index].cores, levels[index].name);
        }
        rb_buf_puts(&buffer, ")");
    } else {
        rb_buf_puts(&buffer, "idle ? cores");
    }
    if (state.available_memory >= 0) {
        rb_tenths(state.available_memory / 1073741824.0, a);
        rb_buf_printf(&buffer, ", memory %s GiB available", a);
    } else {
        rb_buf_puts(&buffer, ", memory ? GiB available");
    }
    rb_buf_printf(&buffer, ", pressure %s, thermal %s%s\n", pressure_name(state.pressure), thermal_name(state.thermal),
                  state.swapping ? ", swapping" : "");
    request **granted = NULL;
    size_t granted_count = sorted_requests(broker, true, &granted);
    double committed = 0;
    for (size_t index = 0; index < granted_count; index++) committed += granted[index]->weight;
    rb_tenths(committed, a);
    rb_buf_printf(&buffer, "holders (%s cores committed):\n", a);
    if (granted_count == 0) rb_buf_puts(&buffer, "  none\n");
    for (size_t index = 0; index < granted_count; index++) {
        request *entry = granted[index];
        rb_tenths(entry->weight, a);
        rb_buf_printf(&buffer, "  %s", entry->name);
        if (entry->slot >= 0) rb_buf_printf(&buffer, "-%d", entry->slot);
        rb_buf_printf(&buffer, " %s %s cores", entry->weight_label, a);
        if (entry->client == NULL) rb_buf_puts(&buffer, ", owner gone");
        if (entry->cores >= 0 && entry->footprint >= 0) {
            rb_tenths(entry->cores, a);
            rb_tenths(entry->footprint / 1073741824.0, b);
            rb_buf_printf(&buffer, ", using %s cores and %s GiB", a, b);
        }
        if (entry->weight > 0) {
            rb_tenths(entry->memory / 1073741824.0, c);
            rb_buf_printf(&buffer, ", expects %s GiB", c);
        }
        char *description = describe(entry);
        rb_buf_printf(&buffer, ", %s\n", description);
        free(description);
    }
    request **queued = NULL;
    size_t queued_count = sorted_requests(broker, false, &queued);
    rb_buf_puts(&buffer, "queue:");
    if (queued_count == 0) rb_buf_puts(&buffer, "\n  none");
    rb_demand *demands = malloc((queued_count + 1) * sizeof(rb_demand));
    size_t *order = malloc((queued_count + 1) * sizeof(size_t));
    if (demands == NULL || order == NULL) abort();
    for (size_t index = 0; index < queued_count; index++) demands[index] = demand_of(queued[index]);
    rb_order(demands, queued_count, order);
    for (size_t position = 0; position < queued_count; position++) {
        request *entry = queued[order[position]];
        char *reason = entry->wait.kind == RB_WAIT_NONE ? rb_strdup("waiting") : waiting_text(broker, entry);
        char *newline = strchr(reason, '\n');
        if (newline) *newline = '\0';
        rb_buf_printf(&buffer, "\n  %s%lds %s: %s", entry->priority > 0 ? "[high] " : "",
                      (long)(rb_monotonic() - entry->queued_at), entry->root, reason);
        free(reason);
    }
    free(order);
    free(demands);
    free(queued);
    free(granted);
    return rb_buf_take(&buffer);
}

static const char *kind_name(rb_kind kind) {
    switch (kind) {
    case RB_EXCLUSIVE: return "lock";
    case RB_SLOTS: return "slot";
    case RB_SHARED: return "share";
    }
    return "share";
}

static const char *wait_name(rb_wait_kind kind) {
    switch (kind) {
    case RB_WAIT_NAME_HELD: return "lock";
    case RB_WAIT_SLOTS_FULL: return "slots";
    case RB_WAIT_BUDGET: return "budget";
    case RB_WAIT_BEHIND: return "behind";
    case RB_WAIT_EXTERNALLY_HELD: return "external";
    case RB_WAIT_NONE: return "none";
    }
    return "none";
}

static void json_number(rb_buf *buffer, const char *key, double value, bool known) {
    rb_buf_printf(buffer, ", \"%s\": ", key);
    if (known && isfinite(value)) {
        rb_buf_printf(buffer, "%.3f", value);
    } else {
        rb_buf_puts(buffer, "null");
    }
}

static void json_text(rb_buf *buffer, const char *key, const char *value) {
    rb_buf_printf(buffer, ", \"%s\": ", key);
    rb_json_quote(buffer, value ? value : "");
}

static void json_request(rb_buf *buffer, const request *entry) {
    rb_buf_puts(buffer, "{\"name\": ");
    rb_json_quote(buffer, entry->name);
    json_text(buffer, "kind", kind_name(entry->kind));
    if (entry->kind == RB_SLOTS) rb_buf_printf(buffer, ", \"slots\": %d", entry->slots);
    json_text(buffer, "weight", entry->weight_label);
    json_number(buffer, "weightCores", entry->weight, true);
    json_text(buffer, "priority", entry->priority > 0 ? "high" : "normal");
    json_text(buffer, "root", entry->root);
    char *command = rb_strv_join(&entry->command, " ");
    rb_utf8_truncate(command, 300);
    json_text(buffer, "command", command);
    free(command);
}

/// The same state as status_text, for programs: cores in capacity units, memory in bytes, durations in seconds.
static char *status_json(rb_broker *broker) {
    rb_host_state state = host_state(broker);
    size_t level_count = 0;
    const rb_level *levels = rb_host_levels(broker->host, &level_count);
    rb_buf buffer = {0};
    rb_buf_printf(&buffer, "{\"release\": %d, \"pid\": %d", RB_RELEASE, getpid());
    json_number(&buffer, "capacity", state.capacity, true);
    json_number(&buffer, "base", state.capacity * broker->options.policy.base_share, true);
    json_number(&buffer, "burst", state.capacity * broker->options.policy.burst_share, true);
    json_number(&buffer, "idleCores", state.idle_cores, state.idle_cores >= 0);
    json_number(&buffer, "coreScale", rb_host_core_scale(broker->host), true);
    rb_buf_puts(&buffer, ", \"levels\": [");
    for (size_t index = 0; index < level_count; index++) {
        rb_buf_puts(&buffer, index ? ", {\"name\": " : "{\"name\": ");
        rb_json_quote(&buffer, levels[index].name);
        rb_buf_printf(&buffer, ", \"cores\": %d", levels[index].cores);
        json_number(&buffer, "weight", levels[index].weight, true);
        json_number(&buffer, "idle", levels[index].idle, levels[index].idle >= 0);
        rb_buf_puts(&buffer, "}");
    }
    rb_buf_puts(&buffer, "]");
    json_number(&buffer, "availableMemory", state.available_memory, state.available_memory >= 0);
    double physical = (double)rb_sysctl_long("hw.memsize", -1);
    json_number(&buffer, "physicalMemory", physical, physical > 0);
    json_text(&buffer, "pressure", pressure_name(state.pressure));
    json_text(&buffer, "thermal", thermal_name(state.thermal));
    rb_buf_printf(&buffer, ", \"swapping\": %s", state.swapping ? "true" : "false");
    request **granted = NULL;
    size_t granted_count = sorted_requests(broker, true, &granted);
    double committed = 0;
    for (size_t index = 0; index < granted_count; index++) committed += granted[index]->weight;
    json_number(&buffer, "committed", committed, true);
    rb_buf_puts(&buffer, ", \"holders\": [");
    for (size_t index = 0; index < granted_count; index++) {
        request *entry = granted[index];
        if (index) rb_buf_puts(&buffer, ", ");
        json_request(&buffer, entry);
        if (entry->slot >= 0) rb_buf_printf(&buffer, ", \"slot\": %d", entry->slot);
        rb_buf_printf(&buffer, ", \"ownerGone\": %s", entry->client == NULL ? "true" : "false");
        bool measured = entry->cores >= 0 && entry->footprint >= 0;
        json_number(&buffer, "usingCores", entry->cores, measured);
        json_number(&buffer, "footprint", entry->footprint, measured);
        json_number(&buffer, "expectedMemory", entry->memory, entry->weight > 0);
        double started = entry->started_wall > 0 ? entry->started_wall : rb_wall();
        json_number(&buffer, "runningSeconds", rb_wall() - started, true);
        rb_buf_puts(&buffer, "}");
    }
    rb_buf_puts(&buffer, "], \"queue\": [");
    request **queued = NULL;
    size_t queued_count = sorted_requests(broker, false, &queued);
    rb_demand *demands = malloc((queued_count + 1) * sizeof(rb_demand));
    size_t *order = malloc((queued_count + 1) * sizeof(size_t));
    if (demands == NULL || order == NULL) abort();
    for (size_t index = 0; index < queued_count; index++) demands[index] = demand_of(queued[index]);
    rb_order(demands, queued_count, order);
    for (size_t position = 0; position < queued_count; position++) {
        request *entry = queued[order[position]];
        if (position) rb_buf_puts(&buffer, ", ");
        json_request(&buffer, entry);
        json_number(&buffer, "waitedSeconds", rb_monotonic() - entry->queued_at, true);
        json_text(&buffer, "wait", wait_name(entry->wait.kind));
        char *reason = entry->wait.kind == RB_WAIT_NONE ? rb_strdup("waiting") : waiting_text(broker, entry);
        char *newline = strchr(reason, '\n');
        if (newline) *newline = '\0';
        json_text(&buffer, "reason", reason);
        free(reason);
        rb_buf_puts(&buffer, "}");
    }
    rb_buf_puts(&buffer, "]}");
    free(order);
    free(demands);
    free(queued);
    free(granted);
    return rb_buf_take(&buffer);
}

static void handle(rb_broker *broker, client *target, const rb_message *message) {
    const char *type = rb_message_type(message);
    if (strcmp(type, "hold") == 0) {
        hold(broker, target, message);
    } else if (strcmp(type, "started") == 0) {
        started(broker, target, message);
    } else if (strcmp(type, "release") == 0) {
        request *entry = find_request(broker, target->request_id);
        if (entry) release_request(broker, entry);
        target->request_id = 0;
        schedule(broker);
    } else if (strcmp(type, "holders") == 0) {
        list_holders(broker, target, message);
    } else if (strcmp(type, "status") == 0) {
        rb_message *reply = rb_message_new("status");
        // Only start a window: the timer samples while anything runs or anyone stays connected, and a sample now
        // would measure idle time over a few microseconds. Both forms then come from the same sample.
        if (broker->requests == NULL && !rb_host_has_idle_sample(broker->host)) rb_host_sample(broker->host, rb_monotonic());
        char *text = status_text(broker);
        rb_message_set(reply, "text", text);
        free(text);
        char *json = status_json(broker);
        rb_message_set(reply, "json", json);
        free(json);
        send_message(target, reply);
    } else if (strcmp(type, "ping") == 0) {
        rb_message *reply = rb_message_new("pong");
        rb_message_setf(reply, "release", "%d", RB_RELEASE);
        send_message(target, reply);
    } else {
        char *text = rb_format("unknown request %s", type);
        send_error(target, text);
        free(text);
    }
}

#pragma mark Connections

static void remove_client(rb_broker *broker, client *target) {
    for (client **cursor = &broker->clients; *cursor; cursor = &(*cursor)->next) {
        if (*cursor == target) {
            *cursor = target->next;
            break;
        }
    }
    dispatch_source_cancel(target->source);
    dispatch_release(target->source);
    free(target);
}

static void disconnect(rb_broker *broker, client *target) {
    request *entry = find_request(broker, target->request_id);
    remove_client(broker, target);
    if (entry) {
        entry->client = NULL;
        if (!entry->granted || !rb_command_is_running(entry->command_pid)) release_request(broker, entry);
    }
    schedule(broker);
}

static void read_client(rb_broker *broker, client *target) {
    bool open = rb_fill(target->connection);
    rb_message *message;
    while ((message = rb_reader_next(&target->connection->reader)) != NULL) {
        handle(broker, target, message);
        rb_message_free(message);
    }
    if (!open || target->connection->reader.corrupt) disconnect(broker, target);
}

static void accept_clients(rb_broker *broker, int listener) {
    while (true) {
        int fd = accept(listener, NULL, NULL);
        if (fd < 0) return;
        fcntl(fd, F_SETFL, fcntl(fd, F_GETFL) | O_NONBLOCK);
        client *target = calloc(1, sizeof(client));
        if (target == NULL) abort();
        target->broker = broker;
        target->connection = rb_connection_wrap(fd);
        target->source = dispatch_source_create(DISPATCH_SOURCE_TYPE_READ, (uintptr_t)fd, 0, broker->queue);
        rb_connection *connection = target->connection;
        dispatch_source_set_event_handler(target->source, ^{
            read_client(broker, target);
        });
        dispatch_source_set_cancel_handler(target->source, ^{
            rb_connection_close(connection);
        });
        target->next = broker->clients;
        broker->clients = target;
        dispatch_activate(target->source);
    }
}

static int bind_socket(rb_broker *broker, char **error) {
    struct sockaddr_un address;
    if (!rb_unix_address(broker->socket_path, &address)) {
        *error = rb_format("socket path is too long: %s", broker->socket_path);
        return -1;
    }
    rb_connection *probe = rb_connect(broker->socket_path);
    if (probe) {
        rb_connection_close(probe);
        *error = rb_format("another broker already listens on %s", broker->socket_path);
        return -1;
    }
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) {
        *error = rb_format("socket: %s", strerror(errno));
        return -1;
    }
    unlink(broker->socket_path);
    mode_t previous = umask(0077);
    int bound = bind(fd, (struct sockaddr *)&address, sizeof(address));
    umask(previous);
    if (bound != 0 || listen(fd, 128) != 0) {
        *error = rb_format("bind %s: %s", broker->socket_path, strerror(errno));
        close(fd);
        return -1;
    }
    return fd;
}

static void tick(rb_broker *broker) {
    if (broker->requests == NULL) {
        // A connected observer, such as the menu bar, polls status: keep a measurement window for it.
        if (broker->clients) {
            rb_host_sample(broker->host, rb_monotonic());
        } else {
            rb_host_reset(broker->host);
        }
        double limit = broker->options.idle_exit_seconds;
        if (limit > 0 && broker->clients == NULL && rb_monotonic() - broker->idle_since > limit) {
            char *line = rb_format("idle for %.0fs, exiting", limit);
            broker_log(broker, line);
            free(line);
            exit(0);
        }
        return;
    }
    rb_host_sample(broker->host, rb_monotonic());
    for (request *entry = broker->requests; entry; entry = entry->next) {
        if (!entry->granted || entry->command_pid <= 0) continue;
        double cores = -1, footprint = -1;
        if (rb_group_usage(entry->command_pid, &entry->usage, &cores, &footprint)) {
            entry->cores = cores;
            entry->footprint = footprint;
            if (cores >= 0) entry->peak_cores = fmax(entry->peak_cores, cores * rb_host_core_scale(broker->host));
            entry->peak_footprint = fmax(entry->peak_footprint, footprint);
        }
    }
    request *entry = broker->requests;
    while (entry) {
        request *next = entry->next;
        if (entry->client == NULL && entry->granted && !rb_command_is_running(entry->command_pid)) {
            release_request(broker, entry);
        }
        entry = next;
    }
    schedule(broker);
}

static void start_timer(rb_broker *broker) {
    broker->timer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, broker->queue);
    uint64_t interval = (uint64_t)(broker->options.sample_interval * NSEC_PER_SEC);
    dispatch_source_set_timer(broker->timer, dispatch_time(DISPATCH_TIME_NOW, 0), interval, 100 * NSEC_PER_MSEC);
    dispatch_source_set_event_handler(broker->timer, ^{
        tick(broker);
    });
    dispatch_activate(broker->timer);
}

char *rb_broker_start(rb_broker *broker, bool launchd) {
    int *fds = NULL;
    size_t count = 0;
    if (launchd) {
        int result = launch_activate_socket("Listeners", &fds, &count);
        if (result != 0) return rb_format("launchd has no Listeners socket: %s", strerror(result));
    } else {
        char *error = NULL;
        int fd = bind_socket(broker, &error);
        if (fd < 0) return error;
        fds = malloc(sizeof(int));
        if (fds == NULL) abort();
        fds[0] = fd;
        count = 1;
    }
    if (count > RB_MAXIMUM_LISTENERS) count = RB_MAXIMUM_LISTENERS;
    dispatch_sync(broker->queue, ^{
        for (size_t index = 0; index < count; index++) {
            int fd = fds[index];
            fcntl(fd, F_SETFL, fcntl(fd, F_GETFL) | O_NONBLOCK);
            fcntl(fd, F_SETFD, FD_CLOEXEC);
            dispatch_source_t source = dispatch_source_create(DISPATCH_SOURCE_TYPE_READ, (uintptr_t)fd, 0, broker->queue);
            dispatch_source_set_event_handler(source, ^{
                accept_clients(broker, fd);
            });
            dispatch_semaphore_t closed = broker->listeners_closed;
            dispatch_source_set_cancel_handler(source, ^{
                close(fd);
                dispatch_semaphore_signal(closed);
            });
            dispatch_activate(source);
            broker->listeners[broker->listener_count++] = source;
        }
        load_profiles(broker);
        recover(broker);
        start_timer(broker);
    });
    free(fds);
    return NULL;
}

void rb_broker_stop(rb_broker *broker) {
    __block size_t listeners = 0;
    dispatch_sync(broker->queue, ^{
        broker->stopped = true;
        listeners = broker->listener_count;
        for (size_t index = 0; index < broker->listener_count; index++) {
            dispatch_source_cancel(broker->listeners[index]);
            dispatch_release(broker->listeners[index]);
        }
        broker->listener_count = 0;
        if (broker->timer) {
            dispatch_source_cancel(broker->timer);
            dispatch_release(broker->timer);
            broker->timer = NULL;
        }
        while (broker->clients) remove_client(broker, broker->clients);
        while (broker->requests) {
            request *entry = broker->requests;
            broker->requests = entry->next;
            free_request(entry);
        }
        while (broker->tokens) remove_token(broker, broker->tokens);
        rb_host_destroy(broker->host);
        broker->host = NULL;
    });
    for (size_t index = 0; index < listeners; index++) {
        dispatch_semaphore_wait(broker->listeners_closed, dispatch_time(DISPATCH_TIME_NOW, NSEC_PER_SEC));
    }
    release_broker(broker);
}
