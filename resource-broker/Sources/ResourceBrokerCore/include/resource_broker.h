#ifndef RESOURCE_BROKER_H
#define RESOURCE_BROKER_H

#include <dispatch/dispatch.h>
#include <mach/mach.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <sys/socket.h>
#include <sys/types.h>
#include <sys/un.h>

#define RB_RELEASE 3

#pragma mark Strings

typedef struct {
    char **items;
    size_t count;
    size_t capacity;
} rb_strv;

void rb_strv_push(rb_strv *list, const char *item);
void rb_strv_push_bytes(rb_strv *list, const char *bytes, size_t length);
void rb_strv_free(rb_strv *list);
bool rb_strv_contains(const rb_strv *list, const char *item);
char *rb_strv_join(const rb_strv *list, const char *separator);

typedef struct {
    char *data;
    size_t length;
    size_t capacity;
} rb_buf;

void rb_buf_append(rb_buf *buffer, const void *bytes, size_t length);
void rb_buf_puts(rb_buf *buffer, const char *text);
void rb_buf_printf(rb_buf *buffer, const char *format, ...) __printflike(2, 3);
/// The contents as a NUL-terminated string the caller frees; the buffer is empty afterwards.
char *rb_buf_take(rb_buf *buffer);
void rb_buf_consume(rb_buf *buffer, size_t length);
void rb_buf_free(rb_buf *buffer);

char *rb_strdup(const char *text);
char *rb_format(const char *format, ...) __printflike(1, 2);
bool rb_has_prefix(const char *text, const char *prefix);
bool rb_has_suffix(const char *text, const char *suffix);
/// One decimal place, the way status lines print cores and GiB.
void rb_tenths(double value, char out[32]);
/// Appends `text` as a JSON string literal.
void rb_json_quote(rb_buf *buffer, const char *text);
/// Cuts `text` to at most `limit` bytes without splitting a UTF-8 character.
void rb_utf8_truncate(char *text, size_t limit);
bool rb_parse_int(const char *text, long *out);
bool rb_parse_double(const char *text, double *out);

double rb_monotonic(void);
double rb_wall(void);
/// The variable's value, or NULL when it is unset or empty.
const char *rb_env(const char *name);

#pragma mark Wire format

/// Appends `length` bytes as one netstring.
void rb_netstring_append(rb_buf *buffer, const char *bytes, size_t length);
char *rb_netstring_list(const rb_strv *items);
/// Splits a concatenation of netstrings; false on malformed input.
bool rb_netstring_decode(const char *bytes, size_t length, rb_strv *items);
/// 1 with the item's range when a netstring starts at `bytes`, 0 until enough bytes arrived, -1 when malformed.
int rb_netstring_parse(const char *bytes, size_t length, size_t *start, size_t *item_length, size_t *next);

/// One protocol message: string fields, framed as a netstring of netstrings.
typedef struct {
    rb_strv keys;
    rb_strv values;
} rb_message;

rb_message *rb_message_new(const char *type);
void rb_message_set(rb_message *message, const char *key, const char *value);
void rb_message_setf(rb_message *message, const char *key, const char *format, ...) __printflike(3, 4);
const char *rb_message_get(const rb_message *message, const char *key);
const char *rb_message_type(const rb_message *message);
char *rb_message_encode(const rb_message *message, size_t *length);
rb_message *rb_message_decode(const char *body, size_t length);
void rb_message_free(rb_message *message);

/// Accumulates bytes from a stream and yields whole messages.
typedef struct {
    rb_buf buffer;
    bool corrupt;
} rb_reader;

void rb_reader_append(rb_reader *reader, const void *bytes, size_t length);
rb_message *rb_reader_next(rb_reader *reader);
void rb_reader_free(rb_reader *reader);

/// A connected Unix stream socket with blocking writes and framed reads.
typedef struct {
    int fd;
    rb_reader reader;
} rb_connection;

bool rb_unix_address(const char *path, struct sockaddr_un *address);
rb_connection *rb_connect(const char *path);
rb_connection *rb_connection_wrap(int fd);
void rb_connection_close(rb_connection *connection);
bool rb_send(rb_connection *connection, const rb_message *message);
/// The next message; NULL on end of stream, a corrupt frame or after `timeout_ms` (-1 waits forever).
rb_message *rb_receive(rb_connection *connection, int timeout_ms);
/// Reads what is available without blocking; false on end of stream or error.
bool rb_fill(rb_connection *connection);
pid_t rb_peer_pid(int fd);

#pragma mark Admission

typedef enum { RB_EXCLUSIVE, RB_SLOTS, RB_SHARED } rb_kind;

/// What a consumer asks for: a named resource and a share of the host.
typedef struct {
    int id;
    const char *key;
    rb_kind kind;
    int slots;
    /// Cores the consumer is expected to keep busy; 0 bypasses the budget.
    double weight;
    /// Bytes the consumer is expected to need at its peak.
    double memory;
    int priority;
    int sequence;
    double queued_at;
} rb_demand;

typedef struct {
    int id;
    const char *key;
    rb_kind kind;
    double weight;
    double memory;
    /// -1 for a grant without a numbered slot.
    int slot;
    double granted_at;
    /// Highest cores the command's process group has used in one sample; -1 before the first sample.
    double peak_cores;
    /// The process group's current physical footprint; -1 before the first sample.
    double footprint;
} rb_grant;

typedef enum { RB_PRESSURE_NORMAL, RB_PRESSURE_WARNING, RB_PRESSURE_CRITICAL } rb_pressure;
typedef enum { RB_THERMAL_NOMINAL, RB_THERMAL_MODERATE, RB_THERMAL_HEAVY, RB_THERMAL_TRAPPING, RB_THERMAL_SLEEPING } rb_thermal;

/// Live host signals the scheduler admits against.
typedef struct {
    double capacity;
    /// Capacity-weighted idle cores over the last sample window; -1 before the first window completes.
    double idle_cores;
    /// Free plus inactive memory in bytes; -1 when unknown.
    double available_memory;
    rb_pressure pressure;
    rb_thermal thermal;
    bool swapping;
} rb_host_state;

rb_host_state rb_host_state_make(double capacity);

typedef struct {
    /// Budgeted work admitted on core counts alone, as a multiple of capacity.
    double base_share;
    /// The ceiling while the host measures idle cores for the next consumer.
    double burst_share;
    /// Longest a new grant counts at its full weight before its own samples take over.
    double ramp_seconds;
    /// How long a refused normal-priority waiter lets lighter ones pass it.
    double backfill_seconds;
} rb_policy;

rb_policy rb_default_policy(void);

typedef enum {
    RB_WAIT_NONE,
    RB_WAIT_NAME_HELD,
    RB_WAIT_SLOTS_FULL,
    RB_WAIT_BUDGET,
    RB_WAIT_BEHIND,
    RB_WAIT_EXTERNALLY_HELD,
} rb_wait_kind;

typedef struct {
    rb_wait_kind kind;
    /// The waiter this one waits behind, for RB_WAIT_BEHIND.
    int behind;
    /// Why the budget refused it, for RB_WAIT_BUDGET.
    char text[160];
} rb_wait_reason;

typedef struct {
    bool admitted;
    int slot;
    rb_wait_reason wait;
} rb_outcome;

/// Whether a lock file someone outside the broker holds blocks `demand`; `slot` is -1 for the name itself.
typedef bool (*rb_held_function)(void *context, const rb_demand *demand, int slot);

/// Decides every queued demand at once; `outcomes[i]` answers `queue[i]`.
void rb_admissions(const rb_policy *policy, const rb_demand *queue, size_t queue_count, const rb_grant *grants,
                   size_t grant_count, const rb_host_state *host, double now, rb_held_function held, void *context,
                   rb_outcome *outcomes);
/// False when the budget admits `demand` beside `grants`, otherwise true with the reason.
bool rb_budget_refusal(const rb_policy *policy, const rb_demand *demand, const rb_grant *grants, size_t grant_count,
                       const rb_host_state *host, double now, char *reason, size_t size);
/// Indexes of `queue` in admission order: high priority first, then arrival.
void rb_order(const rb_demand *queue, size_t count, size_t *order);
/// True while a grant may not show in the CPU samples yet.
bool rb_grant_is_ramping(const rb_policy *policy, const rb_grant *grant, double now);
/// Memory a grant may still take before it reaches its expected peak.
double rb_grant_outstanding_memory(const rb_grant *grant);

#pragma mark Weights

#define RB_HEAVY_SHARE 0.5
#define RB_MEDIUM_SHARE (1.0 / 6)
#define RB_HEAVY_MEMORY (4.0 * 1073741824.0)
#define RB_MAXIMUM_CORES 4096.0

/// Cores for heavy, medium, light or a number; false for anything else.
bool rb_weight_cores(const char *label, double capacity, double *cores);
/// The default memory expectation for a weight, before the broker has measured a run.
double rb_weight_memory(double weight, double capacity);

#pragma mark Host

typedef struct {
    char name[32];
    int cores;
    /// How much one core of this level counts toward capacity.
    double weight;
    int first_cpu;
    int cpu_count;
    /// Idle cores of this level over the last window; -1 before the first window completes.
    double idle;
} rb_level;

typedef struct rb_host rb_host;

/// Reads the host's core levels and starts watching memory pressure and thermal state on `queue`.
rb_host *rb_host_create(dispatch_queue_t queue, double capacity_override);
void rb_host_destroy(rb_host *host);
/// Takes a CPU and swap sample; call about once a second while anything waits or runs.
void rb_host_sample(rb_host *host, double now);
void rb_host_reset(rb_host *host);
rb_host_state rb_host_state_now(rb_host *host);
double rb_host_capacity(const rb_host *host);
/// Capacity units one measured core counts as at least: the lowest level weight, scaled to a capacity override.
double rb_host_core_scale(const rb_host *host);
/// True once two samples in a row have measured idle cores.
bool rb_host_has_idle_sample(const rb_host *host);
const rb_level *rb_host_levels(const rb_host *host, size_t *count);

/// A performance level labelled Efficiency counts half; every other level counts fully.
double rb_level_weight(const char *name);
/// Free pages, which already include speculative ones, plus inactive pages the kernel can reclaim.
double rb_available_memory(const vm_statistics64_data_t *stats, double page_size);
/// Splits `cpu_count` CPUs into `levels`, which the kernel numbers from the slowest level up; false when they don't add up.
bool rb_assign_cpus(rb_level *levels, size_t level_count, int cpu_count);
long rb_sysctl_long(const char *name, long fallback);

#pragma mark Processes

/// Starts `argv` in its own session with default signal handling, optionally suspended; returns 0 or an errno value.
int rb_spawn(char *const argv[], bool suspended, pid_t *pid);
/// Exit status the way a shell reports it: the code, or 128 plus the signal.
int rb_exit_code(int status);
int rb_wait(pid_t pid);
/// Alive and not a zombie waiting to be reaped.
bool rb_is_running(pid_t pid);
pid_t rb_parent(pid_t pid);
/// 1 when `pid` is stopped, 0 when it runs, -1 when it is gone.
int rb_is_stopped(pid_t pid);
/// Live members of process group `group`, zombies excluded; the caller frees the list.
size_t rb_group_members(pid_t group, pid_t **members);
/// True while the command or anything left in its process group runs.
bool rb_command_is_running(pid_t pid);
/// `pid` and every process it started, parents before children; the caller frees the list.
size_t rb_descendants(pid_t pid, pid_t **owned);
/// Waits up to `grace` seconds for `owned` to exit, then SIGKILLs the rest and waits up to 5 more seconds.
void rb_stop_survivors(pid_t *owned, size_t count, double grace);
char *rb_current_directory(void);
char *rb_real_path(const char *path);

/// CPU time per process at the previous sample, to turn cumulative times into a rate.
typedef struct {
    pid_t *pids;
    pid_t *parents;
    uint64_t *cpu_ns;
    size_t count;
    uint64_t sampled_at;
} rb_usage_tracker;

/// The live members of process group `group` and every descendant of them, whatever group it started.
size_t rb_tree_members(pid_t group, pid_t **members);
/// Measures a command's process group and its descendants (build services start their own groups): cores used since
/// the last call, including children reaped in between, and current physical footprint. Returns false when all of it
/// is gone; `cores` is -1 on the first call.
bool rb_group_usage(pid_t group, rb_usage_tracker *tracker, double *cores, double *footprint);
void rb_usage_tracker_free(rb_usage_tracker *tracker);

#pragma mark Lock files

/// RESOURCE_BROKER_LOCK_DIR, else the Git common directory above `directory`, else the user's temporary directory.
char *rb_lock_directory(const char *directory);
/// What `git rev-parse --git-common-dir` prints, without starting Git; NULL outside a repository.
char *rb_git_common_directory(const char *start);
char *rb_lock_path(const char *directory, const char *name);
char *rb_slot_name(const char *name, int slot);
/// Opens the lock file; `inheritable` keeps it open in spawned commands so it outlives this process.
int rb_lock_open(const char *path, bool inheritable);
bool rb_try_lock(int fd);
bool rb_lock(int fd);
/// True when another process holds the lock file; never takes it for longer than the probe.
bool rb_lock_is_held(const char *path);
/// Numbered slot names `<name>-<n>` with a lock file, sorted by number.
void rb_slot_names(const char *directory, const char *name, rb_strv *names);
char *rb_read_file(const char *path, size_t *length);
/// Replaces the file atomically.
bool rb_write_file(const char *path, const char *contents, size_t length);

/// The JSON a holder writes beside its lock file: pid, group, root, command and startedAt.
typedef struct {
    pid_t pid;
    pid_t group;
    char *root;
    rb_strv command;
    double started_at;
} rb_holder;

char *rb_holder_json(const rb_holder *holder);
bool rb_holder_parse(const char *json, rb_holder *holder);
bool rb_holder_read(const char *lock_path, rb_holder *holder);
void rb_holder_write(const rb_holder *holder, const char *lock_path);
void rb_holder_free(rb_holder *holder);
/// "<seconds>s by <root>: <command>" for waiting messages.
char *rb_holder_summary(const rb_holder *holder);

#pragma mark Broker

typedef struct {
    /// Exit after this many idle seconds; 0 never exits.
    double idle_exit_seconds;
    /// Overrides the measured capacity; 0 measures it.
    double capacity;
    rb_policy policy;
    double sample_interval;
    /// Admit on core counts alone, ignoring CPU, memory, pressure and thermal signals.
    bool ignore_host_signals;
    bool quiet;
} rb_broker_options;

rb_broker_options rb_default_broker_options(void);

typedef struct rb_broker rb_broker;

rb_broker *rb_broker_create(const char *socket_path, const rb_broker_options *options);
/// Listens on launchd's Listeners sockets when launchd started it, otherwise binds the socket; NULL or an error the caller frees.
char *rb_broker_start(rb_broker *broker, bool launchd);
/// Stops without releasing anything gracefully, the way a crash does, and frees the broker once nothing refers to it.
void rb_broker_stop(rb_broker *broker);
dispatch_queue_t rb_broker_queue(rb_broker *broker);

#pragma mark Client

typedef enum { RB_HOLD_LOCK, RB_HOLD_SLOT, RB_HOLD_SHARE } rb_hold_kind;

typedef struct {
    rb_hold_kind kind;
    const char *name;
    int slots;
    const char *weight;
    const char *priority;
    char *const *command;
    size_t command_count;
} rb_hold_request;

char *rb_default_socket_path(void);
char *rb_install_directory(void);
int rb_client_run(const rb_hold_request *request);
int rb_client_stop(const rb_strv *names);
/// Prints the running broker's status, as JSON when `json` is set; 3 when no broker answers, 1 when it predates JSON.
int rb_client_status(bool json);
int rb_client_ping(void);
int rb_client_round_trips(int count);

#pragma mark Installation

int rb_install(void);
int rb_uninstall(void);
char *rb_launch_agent_plist(const char *binary, const char *socket, const char *log, int idle_exit);

int rb_cli_main(int argc, char *const argv[]);

#endif
