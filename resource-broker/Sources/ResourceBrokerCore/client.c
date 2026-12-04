#include "resource_broker.h"

#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

typedef struct {
    char *socket_path;
    char *root;
    char *lock_directory;
    int connect_timeout;
    double grace;
} client_context;

typedef struct {
    bool broker;
    const client_context *context;
    const rb_hold_request *request;
    rb_connection *connection;
    int slot;
    dispatch_source_t watcher;
    dispatch_queue_t queue;
    pid_t pid;
    char *path;
    int fd;
} session;

static const char *kind_names[] = {"lock", "slot", "share"};

char *rb_install_directory(void) {
    const char *home = rb_env("HOME");
    return rb_format("%s/Library/Application Support/pitcrew/resource-broker", home ? home : "/tmp");
}

char *rb_default_socket_path(void) {
    const char *configured = rb_env("RESOURCE_BROKER_SOCKET");
    if (configured) return rb_strdup(configured);
    char *directory = rb_install_directory();
    char *path = rb_format("%s/broker.sock", directory);
    free(directory);
    return path;
}

static client_context make_context(void) {
    client_context context = {0};
    context.socket_path = rb_default_socket_path();
    context.root = rb_current_directory();
    context.lock_directory = rb_lock_directory(context.root);
    long timeout = 5000;
    if (!rb_parse_int(rb_env("RESOURCE_BROKER_CONNECT_TIMEOUT_MS"), &timeout)) timeout = 5000;
    context.connect_timeout = (int)timeout;
    double grace = 15;
    if (!rb_parse_double(rb_env("RESOURCE_BROKER_STOP_GRACE_SECONDS"), &grace)) grace = 15;
    context.grace = grace;
    return context;
}

static void free_context(client_context *context) {
    free(context->socket_path);
    free(context->root);
    free(context->lock_directory);
}

static void output(const char *line) {
    fputs(line, stdout);
    fputc('\n', stdout);
    fflush(stdout);
}

static void warn(const char *line) {
    fputs(line, stderr);
    fputc('\n', stderr);
}

static rb_message *hold_message(const client_context *context, const rb_hold_request *request, bool reclaim, int slot,
                                pid_t pid) {
    rb_message *message = rb_message_new("hold");
    rb_message_set(message, "kind", kind_names[request->kind]);
    rb_message_set(message, "name", request->name);
    rb_message_setf(message, "slots", "%d", request->slots);
    rb_message_set(message, "weight", request->weight);
    rb_message_set(message, "priority", request->priority);
    rb_message_set(message, "dir", context->lock_directory);
    rb_message_set(message, "root", context->root);
    rb_strv command = {0};
    for (size_t index = 0; index < request->command_count; index++) rb_strv_push(&command, request->command[index]);
    char *encoded = rb_netstring_list(&command);
    rb_message_set(message, "command", encoded);
    free(encoded);
    rb_strv_free(&command);
    rb_message_setf(message, "release", "%d", RB_RELEASE);
    if (reclaim) {
        rb_message_set(message, "reclaim", "1");
        rb_message_setf(message, "pid", "%d", pid);
        if (slot >= 0) rb_message_setf(message, "slot", "%d", slot);
    }
    return message;
}

#pragma mark Sessions

static void watch(session *current);

/// Registers the command with a broker again, on a new connection, until it confirms the grant.
static bool reclaim_now(session *current) {
    for (int attempt = 0; attempt < 20; attempt++) {
        rb_connection *replacement = rb_connect(current->context->socket_path);
        if (replacement) {
            rb_message *message = hold_message(current->context, current->request, true, current->slot, current->pid);
            bool sent = rb_send(replacement, message);
            rb_message_free(message);
            rb_message *reply = sent ? rb_receive(replacement, current->context->connect_timeout) : NULL;
            bool granted = reply && strcmp(rb_message_type(reply), "granted") == 0;
            if (reply) rb_message_free(reply);
            if (granted) {
                current->connection = replacement;
                return true;
            }
            rb_connection_close(replacement);
        }
        usleep(250000);
    }
    return false;
}

/// The broker restarted while the command runs: register the running command again.
static void reclaim(session *current) {
    if (reclaim_now(current)) {
        watch(current);
        return;
    }
    char *line = rb_format("resource-broker: lost the broker; %s is no longer tracked", current->request->name);
    warn(line);
    free(line);
    current->connection = NULL;
}

static void watch(session *current) {
    rb_connection *connection = current->connection;
    fcntl(connection->fd, F_SETFL, fcntl(connection->fd, F_GETFL) | O_NONBLOCK);
    dispatch_source_t source = dispatch_source_create(DISPATCH_SOURCE_TYPE_READ, (uintptr_t)connection->fd, 0,
                                                      current->queue);
    dispatch_source_set_event_handler(source, ^{
        if (rb_fill(connection)) return;
        dispatch_source_cancel(source);
        if (current->watcher == source) current->watcher = NULL;
        dispatch_release(source);
        reclaim(current);
    });
    dispatch_source_set_cancel_handler(source, ^{
        rb_connection_close(connection);
    });
    current->watcher = source;
    dispatch_activate(source);
}

/// Whether a broker tracks the command, so it may run: the command never runs untracked.
static bool session_started(session *current, pid_t pid) {
    current->pid = pid;
    if (current->broker) {
        rb_message *message = rb_message_new("started");
        rb_message_setf(message, "pid", "%d", pid);
        bool sent = rb_send(current->connection, message);
        rb_message_free(message);
        bool tracking = false;
        while (sent && !tracking) {
            rb_message *reply = rb_receive(current->connection, current->context->connect_timeout);
            if (reply == NULL) break;
            tracking = strcmp(rb_message_type(reply), "tracking") == 0;
            rb_message_free(reply);
        }
        if (!tracking) {
            rb_connection_close(current->connection);
            current->connection = NULL;
            tracking = reclaim_now(current);
        }
        if (tracking) watch(current);
        return tracking;
    }
    rb_holder holder = {.pid = getpid(), .group = pid, .root = current->context->root, .started_at = rb_wall()};
    for (size_t index = 0; index < current->request->command_count; index++) {
        rb_strv_push(&holder.command, current->request->command[index]);
    }
    rb_holder_write(&holder, current->path);
    rb_strv_free(&holder.command);
    return true;
}

static void session_finished(session *current) {
    if (!current->broker) {
        close(current->fd);
        return;
    }
    dispatch_sync(current->queue, ^{
        rb_connection *connection = current->connection;
        if (connection == NULL) return;
        fcntl(connection->fd, F_SETFL, fcntl(connection->fd, F_GETFL) & ~O_NONBLOCK);
        rb_message *message = rb_message_new("release");
        rb_send(connection, message);
        rb_message_free(message);
        if (current->watcher) {
            dispatch_source_cancel(current->watcher);
            dispatch_release(current->watcher);
            current->watcher = NULL;
        } else {
            rb_connection_close(connection);
        }
        current->connection = NULL;
    });
}

#pragma mark Running the command

/// Runs the command in its own session, forwarding SIGINT and SIGTERM to it and holding the resource until everything it started is gone.
static int execute(const client_context *context, const rb_hold_request *request, session *current) {
    dispatch_queue_t signals = dispatch_queue_create("resource-broker.signals", DISPATCH_QUEUE_SERIAL);
    dispatch_group_t reaper = dispatch_group_create();
    __block pid_t child = 0;
    __block int pending = 0;
    __block bool reaping = false;
    double grace = context->grace;
    void (^forward)(int) = ^(int signal) {
        if (child <= 0) {
            pending = signal;
            return;
        }
        if (!rb_is_running(child)) return;
        pid_t *owned = NULL;
        size_t count = rb_descendants(child, &owned);
        killpg(child, signal);
        if (reaping) {
            free(owned);
            return;
        }
        reaping = true;
        dispatch_group_async(reaper, dispatch_get_global_queue(QOS_CLASS_DEFAULT, 0), ^{
            rb_stop_survivors(owned, count, grace);
            free(owned);
        });
    };
    int handled[] = {SIGINT, SIGTERM};
    dispatch_source_t sources[2];
    for (int index = 0; index < 2; index++) {
        int signal_number = handled[index];
        sources[index] = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, (uintptr_t)signal_number, 0, signals);
        dispatch_source_set_event_handler(sources[index], ^{
            forward(signal_number);
        });
        dispatch_activate(sources[index]);
        signal(signal_number, SIG_IGN);
    }
    pid_t pid = 0;
    int result = rb_spawn(request->command, true, &pid);
    int status;
    if (result != 0) {
        char *line = rb_format("error: %s: %s", request->command[0], strerror(result));
        warn(line);
        free(line);
        session_finished(current);
        status = 127;
    } else if (!session_started(current, pid)) {
        kill(pid, SIGKILL);
        rb_wait(pid);
        char *line = rb_format("error: lost the broker before it tracked %s; the command did not run",
                               request->command[0]);
        warn(line);
        free(line);
        status = 75;
    } else {
        kill(pid, SIGCONT);
        dispatch_sync(signals, ^{
            child = pid;
            if (pending) forward(pending);
        });
        status = rb_wait(pid);
        dispatch_sync(signals, ^{
        });
        dispatch_group_wait(reaper, DISPATCH_TIME_FOREVER);
        while (true) {
            pid_t *members = NULL;
            size_t count = rb_group_members(pid, &members);
            free(members);
            if (count == 0) break;
            usleep(100000);
        }
        session_finished(current);
    }
    for (int index = 0; index < 2; index++) {
        dispatch_source_cancel(sources[index]);
        dispatch_release(sources[index]);
    }
    dispatch_release(reaper);
    dispatch_release(signals);
    return status;
}

#pragma mark File-lock fallback

static int file_lock_error(const char *path, int error) {
    char *line = rb_format("error: %s: %s", path, strerror(error));
    warn(line);
    free(line);
    return 1;
}

static char *holder_suffix(const char *path) {
    rb_holder holder;
    if (!rb_holder_read(path, &holder)) return rb_strdup("");
    char *summary = rb_holder_summary(&holder);
    char *suffix = rb_format(" (held for %s)", summary);
    free(summary);
    rb_holder_free(&holder);
    return suffix;
}

static int run_with_file(const client_context *context, const rb_hold_request *request, char *path, int fd) {
    session current = {.broker = false, .context = context, .request = request, .path = path, .fd = fd, .slot = -1};
    int status = execute(context, request, &current);
    free(path);
    return status;
}

static int run_with_file_locks(const client_context *context, const rb_hold_request *request) {
    if (request->kind != RB_HOLD_SLOT) {
        char *path = rb_lock_path(context->lock_directory, request->name);
        int fd = rb_lock_open(path, true);
        if (fd < 0) {
            int status = file_lock_error(path, errno);
            free(path);
            return status;
        }
        if (!rb_try_lock(fd)) {
            if (errno != EWOULDBLOCK) {
                int status = file_lock_error(path, errno);
                free(path);
                close(fd);
                return status;
            }
            char *suffix = holder_suffix(path);
            char *line = rb_format("Waiting for shared lock: %s%s", request->name, suffix);
            output(line);
            free(line);
            free(suffix);
            if (!rb_lock(fd)) {
                int status = file_lock_error(path, errno);
                free(path);
                close(fd);
                return status;
            }
        }
        return run_with_file(context, request, path, fd);
    }
    bool announced = false;
    while (true) {
        for (int index = 0; index < request->slots; index++) {
            char *name = rb_slot_name(request->name, index);
            char *path = rb_lock_path(context->lock_directory, name);
            free(name);
            int fd = rb_lock_open(path, true);
            if (fd < 0) {
                int status = file_lock_error(path, errno);
                free(path);
                return status;
            }
            if (rb_try_lock(fd)) return run_with_file(context, request, path, fd);
            int error = errno;
            close(fd);
            if (error != EWOULDBLOCK) {
                int status = file_lock_error(path, error);
                free(path);
                return status;
            }
            free(path);
        }
        if (!announced) {
            announced = true;
            rb_buf buffer = {0};
            rb_buf_printf(&buffer, "Waiting for one of %d shared slots: %s", request->slots, request->name);
            for (int index = 0; index < request->slots; index++) {
                char *name = rb_slot_name(request->name, index);
                char *path = rb_lock_path(context->lock_directory, name);
                char *suffix = holder_suffix(path);
                rb_buf_printf(&buffer, "\n  %s%s", name, suffix);
                free(suffix);
                free(path);
                free(name);
            }
            char *text = rb_buf_take(&buffer);
            output(text);
            free(text);
        }
        sleep(1);
    }
}

#pragma mark Holding

int rb_client_run(const rb_hold_request *request) {
    if (request->command_count == 0) {
        char *line = rb_format("error: %s %s needs a command to run", kind_names[request->kind], request->name);
        warn(line);
        free(line);
        return 2;
    }
    if (request->kind == RB_HOLD_SLOT && request->slots < 1) {
        char *line = rb_format("error: %s needs at least one slot, not %d", request->name, request->slots);
        warn(line);
        free(line);
        return 1;
    }
    client_context context = make_context();
    int status = -1;
    for (int attempt = 0; attempt < 2 && status < 0; attempt++) {
        rb_connection *connection = rb_connect(context.socket_path);
        if (connection == NULL) break;
        rb_message *message = hold_message(&context, request, false, -1, 0);
        bool sent = rb_send(connection, message);
        rb_message_free(message);
        if (!sent) {
            rb_connection_close(connection);
            continue;
        }
        bool first = true;
        while (status < 0) {
            rb_message *reply = rb_receive(connection, first ? context.connect_timeout : -1);
            if (reply == NULL) {
                if (first) {
                    char *line = rb_format("resource-broker: no reply from %s; using file locks", context.socket_path);
                    warn(line);
                    free(line);
                }
                rb_connection_close(connection);
                connection = NULL;
                break;
            }
            first = false;
            const char *type = rb_message_type(reply);
            if (strcmp(type, "queued") == 0) {
                const char *text = rb_message_get(reply, "text");
                output(text ? text : request->name);
            } else if (strcmp(type, "granted") == 0) {
                long slot = -1;
                if (!rb_parse_int(rb_message_get(reply, "slot"), &slot)) slot = -1;
                session current = {.broker = true, .context = &context, .request = request, .connection = connection,
                                   .slot = (int)slot, .fd = -1};
                current.queue = dispatch_queue_create("resource-broker.session", DISPATCH_QUEUE_SERIAL);
                rb_message_free(reply);
                reply = NULL;
                status = execute(&context, request, &current);
                dispatch_release(current.queue);
                connection = NULL;
            } else if (strcmp(type, "error") == 0) {
                const char *text = rb_message_get(reply, "text");
                char *line = rb_format("error: %s", text ? text : "the broker refused the request");
                warn(line);
                free(line);
                status = 1;
                rb_connection_close(connection);
                connection = NULL;
            }
            rb_message_free(reply);
        }
    }
    if (status < 0) status = run_with_file_locks(&context, request);
    free_context(&context);
    return status;
}

#pragma mark Stopping

typedef enum { STOP_FREE, STOP_STOPPED, STOP_FOREIGN, STOP_UNKNOWN } stop_outcome;

static stop_outcome stop_broker_holder(const client_context *context, const rb_strv *entry) {
    const char *name = entry->items[0];
    const char *root = entry->items[1];
    long owner = 0, group = 0;
    rb_parse_int(entry->items[2], &owner);
    rb_parse_int(entry->items[3], &group);
    if (strcmp(root, context->root) != 0) {
        char *line = rb_format("%s is held by %s; only that worktree can stop it.", name, root);
        warn(line);
        free(line);
        return STOP_FOREIGN;
    }
    if (strcmp(entry->items[5], "1") == 0 && owner > 0 && rb_is_running((pid_t)owner)) {
        kill((pid_t)owner, SIGTERM);
        while (rb_is_running((pid_t)owner)) usleep(100000);
    } else if (group > 0) {
        pid_t *owned = NULL;
        size_t count = rb_descendants((pid_t)group, &owned);
        rb_stop_survivors(owned, count, 0);
        free(owned);
    }
    char *line = rb_format("Stopped %.120s", entry->items[4]);
    output(line);
    free(line);
    return STOP_STOPPED;
}

static stop_outcome stop_file_holder(const client_context *context, const char *name, const char *path) {
    if (!rb_lock_is_held(path)) {
        char *line = rb_format("Nothing holds %s.", name);
        output(line);
        free(line);
        return STOP_FREE;
    }
    rb_holder holder;
    if (!rb_holder_read(path, &holder)) {
        char *line = rb_format("%s is held, but its holder is unknown.", name);
        warn(line);
        free(line);
        return STOP_UNKNOWN;
    }
    stop_outcome outcome = STOP_STOPPED;
    if (strcmp(holder.root, context->root) != 0) {
        char *line = rb_format("%s is held by %s; only that worktree can stop it.", name, holder.root);
        warn(line);
        free(line);
        outcome = STOP_FOREIGN;
    } else {
        if (rb_parent(holder.group) == holder.pid) {
            kill(holder.pid, SIGTERM);
            while (rb_is_running(holder.pid)) usleep(100000);
        } else {
            pid_t *owned = NULL;
            size_t count = rb_descendants(holder.group, &owned);
            rb_stop_survivors(owned, count, 0);
            free(owned);
        }
        char *command = rb_strv_join(&holder.command, " ");
        char *line = rb_format("Stopped %.120s", command);
        output(line);
        free(line);
        free(command);
    }
    rb_holder_free(&holder);
    return outcome;
}

/// Stops this directory's runs holding any of `names`; another directory's holder is no failure once this one's run stopped.
int rb_client_stop(const rb_strv *names) {
    client_context context = make_context();
    rb_strv *entries = NULL;
    size_t entry_count = 0;
    rb_connection *connection = rb_connect(context.socket_path);
    if (connection) {
        rb_message *query = rb_message_new("holders");
        char *encoded = rb_netstring_list(names);
        rb_message_set(query, "names", encoded);
        free(encoded);
        rb_message *reply = rb_send(connection, query) ? rb_receive(connection, context.connect_timeout) : NULL;
        rb_message_free(query);
        const char *holders = reply && strcmp(rb_message_type(reply), "holders") == 0 ? rb_message_get(reply, "holders") : NULL;
        rb_strv lines = {0};
        if (holders) rb_netstring_decode(holders, strlen(holders), &lines);
        entries = calloc(lines.count + 1, sizeof(rb_strv));
        if (entries == NULL) abort();
        for (size_t index = 0; index < lines.count; index++) {
            rb_strv fields = {0};
            if (rb_netstring_decode(lines.items[index], strlen(lines.items[index]), &fields) && fields.count >= 7) {
                entries[entry_count++] = fields;
            } else {
                rb_strv_free(&fields);
            }
        }
        rb_strv_free(&lines);
        rb_message_free(reply);
        rb_connection_close(connection);
    }
    rb_strv broker_files = {0};
    for (size_t index = 0; index < entry_count; index++) {
        if (entries[index].items[6][0]) rb_strv_push(&broker_files, entries[index].items[6]);
    }
    bool stopped = false;
    bool all_free = true;
    for (size_t name_index = 0; name_index < names->count; name_index++) {
        const char *name = names->items[name_index];
        bool brokered = false;
        for (size_t index = 0; index < entry_count; index++) {
            if (strcmp(entries[index].items[0], name) != 0) continue;
            brokered = true;
            stop_outcome outcome = stop_broker_holder(&context, &entries[index]);
            stopped = stopped || outcome == STOP_STOPPED;
            all_free = all_free && outcome == STOP_FREE;
        }
        rb_strv files = {0};
        rb_slot_names(context.lock_directory, name, &files);
        if (files.count == 0) rb_strv_push(&files, name);
        rb_strv paths = {0};
        rb_strv labels = {0};
        bool any_held = false;
        for (size_t index = 0; index < files.count; index++) {
            char *path = rb_lock_path(context.lock_directory, files.items[index]);
            if (!rb_strv_contains(&broker_files, path)) {
                rb_strv_push(&paths, path);
                rb_strv_push(&labels, files.items[index]);
                any_held = any_held || rb_lock_is_held(path);
            }
            free(path);
        }
        if (!(brokered && !any_held)) {
            for (size_t index = 0; index < paths.count; index++) {
                stop_outcome outcome = stop_file_holder(&context, labels.items[index], paths.items[index]);
                stopped = stopped || outcome == STOP_STOPPED;
                all_free = all_free && outcome == STOP_FREE;
            }
        }
        rb_strv_free(&files);
        rb_strv_free(&paths);
        rb_strv_free(&labels);
    }
    for (size_t index = 0; index < entry_count; index++) rb_strv_free(&entries[index]);
    free(entries);
    rb_strv_free(&broker_files);
    free_context(&context);
    return stopped || all_free ? 0 : 1;
}

#pragma mark Status

static rb_message *ask(const client_context *context, const char *type, const char *expected) {
    rb_connection *connection = rb_connect(context->socket_path);
    if (connection == NULL) return NULL;
    rb_message *message = rb_message_new(type);
    rb_message *reply = rb_send(connection, message) ? rb_receive(connection, context->connect_timeout) : NULL;
    rb_message_free(message);
    rb_connection_close(connection);
    if (reply && strcmp(rb_message_type(reply), expected) != 0) {
        rb_message_free(reply);
        return NULL;
    }
    return reply;
}

int rb_client_status(bool json) {
    client_context context = make_context();
    rb_message *reply = ask(&context, "status", "status");
    int status = 0;
    if (reply && json && rb_message_get(reply, "json") == NULL) {
        warn("The running resource broker predates status --json. Run resource-broker/install.sh from release 3 or newer.");
        rb_message_free(reply);
        status = 1;
    } else if (reply) {
        const char *text = rb_message_get(reply, json ? "json" : "text");
        output(text ? text : "");
        rb_message_free(reply);
    } else {
        char *line = rb_format("No resource broker answers at %s; commands fall back to file locks in %s.",
                               context.socket_path, context.lock_directory);
        warn(line);
        free(line);
        status = 3;
    }
    free_context(&context);
    return status;
}

int rb_client_ping(void) {
    client_context context = make_context();
    rb_message *reply = ask(&context, "ping", "pong");
    if (reply) {
        const char *release = rb_message_get(reply, "release");
        output(release ? release : "");
        rb_message_free(reply);
    }
    free_context(&context);
    return reply ? 0 : 1;
}

static int compare_doubles(const void *left, const void *right) {
    double a = *(const double *)left;
    double b = *(const double *)right;
    return (a > b) - (a < b);
}

/// Round trips of connect, hold, grant and release against the running broker, without starting processes.
int rb_client_round_trips(int count) {
    if (count < 1) count = 1;
    client_context context = make_context();
    double *samples = malloc((size_t)count * sizeof(double));
    if (samples == NULL) abort();
    char *const command[] = {"true", NULL};
    int status = 0;
    for (int index = 0; index < count; index++) {
        double start = rb_monotonic();
        char *name = rb_format("round-trip-%d-%d", getpid(), index);
        rb_hold_request request = {.kind = RB_HOLD_LOCK, .name = name, .slots = 1, .weight = "light",
                                   .priority = "normal", .command = command, .command_count = 1};
        rb_connection *connection = rb_connect(context.socket_path);
        bool granted = false;
        if (connection) {
            rb_message *hold = hold_message(&context, &request, false, -1, 0);
            rb_message *reply = rb_send(connection, hold) ? rb_receive(connection, context.connect_timeout) : NULL;
            granted = reply && strcmp(rb_message_type(reply), "granted") == 0;
            rb_message *release = rb_message_new("release");
            granted = granted && rb_send(connection, release);
            rb_message_free(release);
            rb_message_free(reply);
            rb_message_free(hold);
            rb_connection_close(connection);
        }
        free(name);
        if (!granted) {
            char *line = rb_format("No resource broker answers at %s.", context.socket_path);
            warn(line);
            free(line);
            status = 1;
            break;
        }
        samples[index] = (rb_monotonic() - start) * 1e6;
    }
    if (status == 0) {
        qsort(samples, (size_t)count, sizeof(double), compare_doubles);
        int median = (int)(count * 0.5), p90 = (int)(count * 0.9), p99 = (int)(count * 0.99);
        if (p99 >= count) p99 = count - 1;
        if (p90 >= count) p90 = count - 1;
        if (median >= count) median = count - 1;
        char *line = rb_format("%d round trips: median %.0f µs, p90 %.0f µs, p99 %.0f µs", count, samples[median],
                               samples[p90], samples[p99]);
        output(line);
        free(line);
    }
    free(samples);
    free_context(&context);
    return status;
}
