#include "resource_broker.h"

#include <copyfile.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <mach-o/dyld.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#define RB_LABEL "io.github.szymonmrozek.pitcrew.resource-broker"
#define RB_IDLE_EXIT 600

extern char **environ;

static void xml_escape(rb_buf *buffer, const char *text) {
    for (; *text; text++) {
        switch (*text) {
        case '&': rb_buf_puts(buffer, "&amp;"); break;
        case '<': rb_buf_puts(buffer, "&lt;"); break;
        case '>': rb_buf_puts(buffer, "&gt;"); break;
        default: rb_buf_append(buffer, text, 1);
        }
    }
}

char *rb_launch_agent_plist(const char *binary, const char *socket, const char *log, int idle_exit) {
    rb_buf buffer = {0};
    rb_buf_puts(&buffer, "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n"
                         "<!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" "
                         "\"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">\n"
                         "<plist version=\"1.0\">\n<dict>\n\t<key>Label</key>\n\t<string>");
    xml_escape(&buffer, RB_LABEL);
    rb_buf_puts(&buffer, "</string>\n\t<key>ProgramArguments</key>\n\t<array>\n\t\t<string>");
    xml_escape(&buffer, binary);
    rb_buf_printf(&buffer,
                  "</string>\n\t\t<string>serve</string>\n\t\t<string>--launchd</string>\n"
                  "\t\t<string>--idle-exit</string>\n\t\t<string>%d</string>\n\t</array>\n",
                  idle_exit);
    rb_buf_puts(&buffer, "\t<key>Sockets</key>\n\t<dict>\n\t\t<key>Listeners</key>\n\t\t<dict>\n"
                         "\t\t\t<key>SockPathName</key>\n\t\t\t<string>");
    xml_escape(&buffer, socket);
    rb_buf_puts(&buffer, "</string>\n\t\t\t<key>SockPathMode</key>\n\t\t\t<integer>384</integer>\n\t\t</dict>\n\t</dict>\n"
                         "\t<key>ProcessType</key>\n\t<string>Interactive</string>\n"
                         "\t<key>StandardErrorPath</key>\n\t<string>");
    xml_escape(&buffer, log);
    rb_buf_puts(&buffer, "</string>\n</dict>\n</plist>\n");
    return rb_buf_take(&buffer);
}

static char *plist_path(void) {
    const char *home = rb_env("HOME");
    return rb_format("%s/Library/LaunchAgents/%s.plist", home ? home : "/tmp", RB_LABEL);
}

static char *binary_path(void) {
    char *directory = rb_install_directory();
    char *path = rb_format("%s/resource-broker", directory);
    free(directory);
    return path;
}

static char *domain(void) {
    return rb_format("gui/%d", getuid());
}

static int run_quietly(char *const argv[], bool quiet, int output_fd) {
    posix_spawn_file_actions_t actions;
    posix_spawn_file_actions_init(&actions);
    if (output_fd >= 0) {
        posix_spawn_file_actions_adddup2(&actions, output_fd, STDOUT_FILENO);
    } else if (quiet) {
        posix_spawn_file_actions_addopen(&actions, STDOUT_FILENO, "/dev/null", O_WRONLY, 0);
    }
    if (quiet) posix_spawn_file_actions_addopen(&actions, STDERR_FILENO, "/dev/null", O_WRONLY, 0);
    pid_t pid = 0;
    int spawned = posix_spawn(&pid, argv[0], &actions, NULL, argv, environ);
    posix_spawn_file_actions_destroy(&actions);
    return spawned == 0 ? rb_wait(pid) : -1;
}

static int launchctl(const char *first, const char *second, const char *third, bool quiet) {
    char *argv[] = {"/bin/launchctl", (char *)first, (char *)second, (char *)third, NULL};
    return run_quietly(argv, quiet, -1);
}

/// The release the installed binary reports, or -1 when there is none.
static long installed_release(const char *binary) {
    if (access(binary, X_OK) != 0) return -1;
    int pipe_fds[2];
    if (pipe(pipe_fds) != 0) return -1;
    char *argv[] = {(char *)binary, "version", NULL};
    posix_spawn_file_actions_t actions;
    posix_spawn_file_actions_init(&actions);
    posix_spawn_file_actions_adddup2(&actions, pipe_fds[1], STDOUT_FILENO);
    posix_spawn_file_actions_addclose(&actions, pipe_fds[0]);
    pid_t pid = 0;
    int spawned = posix_spawn(&pid, binary, &actions, NULL, argv, environ);
    posix_spawn_file_actions_destroy(&actions);
    close(pipe_fds[1]);
    char text[64] = {0};
    ssize_t count = spawned == 0 ? read(pipe_fds[0], text, sizeof(text) - 1) : -1;
    close(pipe_fds[0]);
    if (spawned != 0) return -1;
    rb_wait(pid);
    if (count <= 0) return -1;
    text[count] = '\0';
    char *newline = strchr(text, '\n');
    if (newline) *newline = '\0';
    long release = -1;
    return rb_parse_int(text, &release) ? release : -1;
}

static char *executable_path(void) {
    char buffer[PATH_MAX];
    uint32_t size = sizeof(buffer);
    if (_NSGetExecutablePath(buffer, &size) != 0) return NULL;
    char *real = rb_real_path(buffer);
    return real ? real : rb_strdup(buffer);
}

static bool make_directories(const char *path) {
    char *copy = rb_strdup(path);
    for (char *cursor = copy + 1; ; cursor++) {
        if (*cursor == '/' || *cursor == '\0') {
            char saved = *cursor;
            *cursor = '\0';
            if (mkdir(copy, 0700) != 0 && errno != EEXIST) {
                fprintf(stderr, "error: mkdir %s: %s\n", copy, strerror(errno));
                free(copy);
                return false;
            }
            *cursor = saved;
            if (saved == '\0') break;
        }
    }
    free(copy);
    return true;
}

static bool same_contents(const char *left, const char *right) {
    size_t left_length = 0, right_length = 0;
    char *a = rb_read_file(left, &left_length);
    char *b = rb_read_file(right, &right_length);
    bool same = a && b && left_length == right_length && memcmp(a, b, left_length) == 0;
    free(a);
    free(b);
    return same;
}

static bool copy_binary(const char *source, const char *destination) {
    char *temporary = rb_format("%s.%d.tmp", destination, getpid());
    bool copied = copyfile(source, temporary, NULL, COPYFILE_ALL) == 0 && chmod(temporary, 0755) == 0 &&
                  rename(temporary, destination) == 0;
    if (!copied) {
        fprintf(stderr, "error: copy %s: %s\n", source, strerror(errno));
        unlink(temporary);
    }
    free(temporary);
    return copied;
}

/// Copies this executable into place and (re)loads the agent when anything changed; never replaces a newer release.
int rb_install(void) {
    char *directory = rb_install_directory();
    const char *home = rb_env("HOME");
    char *agents = rb_format("%s/Library/LaunchAgents", home ? home : "/tmp");
    char *binary = binary_path();
    char *plist = plist_path();
    char *socket = rb_default_socket_path();
    char *lock_path = rb_format("%s/install.lock", directory);
    char *source = NULL;
    char *log = rb_format("%s/broker.log", directory);
    char *target = domain();
    char *service = rb_format("%s/%s", target, RB_LABEL);
    int status = 1;
    int lock = -1;
    struct sockaddr_un address;
    if (!make_directories(directory) || !make_directories(agents)) goto done;
    lock = rb_lock_open(lock_path, false);
    if (lock < 0 || !rb_lock(lock)) {
        fprintf(stderr, "error: cannot lock %s\n", lock_path);
        goto done;
    }
    source = executable_path();
    if (source == NULL) {
        fprintf(stderr, "error: cannot find this executable\n");
        goto done;
    }
    if (strcmp(source, binary) != 0) {
        long installed = installed_release(binary);
        if (installed > RB_RELEASE) {
            printf("resource-broker release %ld is installed, newer than %d; leaving it.\n", installed, RB_RELEASE);
            status = 0;
            goto done;
        }
    }
    if (!rb_unix_address(socket, &address)) {
        fprintf(stderr, "error: socket path is too long: %s\n", socket);
        goto done;
    }
    bool changed = false;
    if (strcmp(source, binary) != 0 && (!same_contents(source, binary) || access(binary, X_OK) != 0)) {
        if (!copy_binary(source, binary)) goto done;
        changed = true;
    }
    char *contents = rb_launch_agent_plist(binary, socket, log, RB_IDLE_EXIT);
    char *existing = rb_read_file(plist, NULL);
    if (existing == NULL || strcmp(existing, contents) != 0) {
        rb_write_file(plist, contents, strlen(contents));
        changed = true;
    }
    free(existing);
    free(contents);
    bool loaded = launchctl("print", service, NULL, true) == 0;
    if (changed || !loaded) {
        if (loaded) launchctl("bootout", service, NULL, true);
        unlink(socket);
        if (launchctl("bootstrap", target, plist, false) != 0) {
            fprintf(stderr, "error: launchctl bootstrap %s %s failed\n", target, plist);
            goto done;
        }
        printf("Installed resource-broker release %d as %s, listening on %s.\n", RB_RELEASE, RB_LABEL, socket);
    } else {
        printf("resource-broker release %d is up to date.\n", RB_RELEASE);
    }
    status = 0;
done:
    if (lock >= 0) close(lock);
    free(service);
    free(target);
    free(log);
    free(source);
    free(lock_path);
    free(socket);
    free(plist);
    free(binary);
    free(agents);
    free(directory);
    return status;
}

int rb_uninstall(void) {
    char *target = domain();
    char *service = rb_format("%s/%s", target, RB_LABEL);
    launchctl("bootout", service, NULL, true);
    char *plist = plist_path();
    char *binary = binary_path();
    char *socket = rb_default_socket_path();
    unlink(plist);
    unlink(binary);
    unlink(socket);
    printf("Removed %s.\n", RB_LABEL);
    free(socket);
    free(binary);
    free(plist);
    free(service);
    free(target);
    return 0;
}
