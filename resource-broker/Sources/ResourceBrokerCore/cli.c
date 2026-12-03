#include "resource_broker.h"

#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static const char *usage =
    "usage:\n"
    "  resource-broker lock  [--weight W] [--priority P] <name> [--] <command...>\n"
    "  resource-broker slot  [--weight W] [--priority P] <name> <count> [--] <command...>\n"
    "  resource-broker share [--weight W] [--priority P] <name> [--] <command...>\n"
    "  resource-broker stop <name...>\n"
    "  resource-broker status [--json]\n"
    "  resource-broker round-trips [count]\n"
    "  resource-broker serve [--socket PATH] [--launchd] [--idle-exit SECONDS] [--capacity CORES] [--ignore-host-signals]\n"
    "  resource-broker install | uninstall | version\n"
    "\n"
    "W is heavy, medium, light or a number of cores; P is normal or high.\n";

static int print_usage(int status) {
    fputs(usage, status == 0 ? stdout : stderr);
    return status;
}

static int hold(rb_hold_kind kind, int argc, char *const argv[]) {
    rb_hold_request request = {
        .kind = kind,
        .slots = 1,
        .weight = kind == RB_HOLD_SHARE ? "medium" : "light",
        .priority = rb_env("RESOURCE_BROKER_PRIORITY") ? rb_env("RESOURCE_BROKER_PRIORITY") : "normal",
    };
    int index = 0;
    while (index < argc && rb_has_prefix(argv[index], "--") && strcmp(argv[index], "--") != 0) {
        if (index + 1 >= argc) return print_usage(2);
        if (strcmp(argv[index], "--weight") == 0) {
            request.weight = argv[index + 1];
        } else if (strcmp(argv[index], "--priority") == 0) {
            request.priority = argv[index + 1];
        } else {
            return print_usage(2);
        }
        index += 2;
    }
    if (index >= argc) return print_usage(2);
    request.name = argv[index++];
    if (kind == RB_HOLD_SLOT) {
        long count = 0;
        if (index >= argc || !rb_parse_int(argv[index], &count)) return print_usage(2);
        request.slots = (int)count;
        index++;
    }
    if (index < argc && strcmp(argv[index], "--") == 0) index++;
    request.command = argv + index;
    request.command_count = (size_t)(argc - index);
    return rb_client_run(&request);
}

static int serve(int argc, char *const argv[]) {
    rb_broker_options options = rb_default_broker_options();
    char *socket = rb_default_socket_path();
    bool launchd = false;
    for (int index = 0; index < argc; index++) {
        const char *option = argv[index];
        const char *value = index + 1 < argc ? argv[index + 1] : NULL;
        if (strcmp(option, "--launchd") == 0) {
            launchd = true;
        } else if (strcmp(option, "--ignore-host-signals") == 0) {
            options.ignore_host_signals = true;
        } else if (strcmp(option, "--socket") == 0 && value) {
            free(socket);
            socket = rb_strdup(value);
            index++;
        } else if (strcmp(option, "--idle-exit") == 0 && value) {
            if (!rb_parse_double(value, &options.idle_exit_seconds)) options.idle_exit_seconds = 0;
            index++;
        } else if (strcmp(option, "--capacity") == 0 && value) {
            if (!rb_parse_double(value, &options.capacity)) options.capacity = 0;
            index++;
        } else {
            fprintf(stderr, "error: unknown option %s\n", option);
            free(socket);
            return 2;
        }
    }
    signal(SIGPIPE, SIG_IGN);
    rb_broker *broker = rb_broker_create(socket, &options);
    char *error = rb_broker_start(broker, launchd);
    if (error) {
        fprintf(stderr, "error: %s\n", error);
        free(error);
        free(socket);
        return 1;
    }
    int handled[] = {SIGINT, SIGTERM};
    for (int index = 0; index < 2; index++) {
        signal(handled[index], SIG_IGN);
        dispatch_source_t source =
            dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, (uintptr_t)handled[index], 0, rb_broker_queue(broker));
        dispatch_source_set_event_handler(source, ^{
            if (!launchd) unlink(socket);
            exit(0);
        });
        dispatch_activate(source);
    }
    dispatch_main();
}

int rb_cli_main(int argc, char *const argv[]) {
    if (argc < 1) return print_usage(2);
    const char *command = argv[0];
    if (strcmp(command, "lock") == 0) return hold(RB_HOLD_LOCK, argc - 1, argv + 1);
    if (strcmp(command, "slot") == 0) return hold(RB_HOLD_SLOT, argc - 1, argv + 1);
    if (strcmp(command, "share") == 0) return hold(RB_HOLD_SHARE, argc - 1, argv + 1);
    if (strcmp(command, "stop") == 0) {
        rb_strv names = {0};
        for (int index = 1; index < argc; index++) rb_strv_push(&names, argv[index]);
        int status = rb_client_stop(&names);
        rb_strv_free(&names);
        return status;
    }
    if (strcmp(command, "status") == 0) {
        if (argc == 1) return rb_client_status(false);
        if (argc == 2 && strcmp(argv[1], "--json") == 0) return rb_client_status(true);
        return print_usage(2);
    }
    if (strcmp(command, "ping") == 0) return rb_client_ping();
    if (strcmp(command, "round-trips") == 0) {
        long count = 1000;
        if (argc > 1 && !rb_parse_int(argv[1], &count)) count = 1000;
        return rb_client_round_trips((int)count);
    }
    if (strcmp(command, "serve") == 0) return serve(argc - 1, argv + 1);
    if (strcmp(command, "install") == 0) return rb_install();
    if (strcmp(command, "uninstall") == 0) return rb_uninstall();
    if (strcmp(command, "version") == 0 || strcmp(command, "--version") == 0) {
        printf("%d\n", RB_RELEASE);
        return 0;
    }
    if (strcmp(command, "help") == 0 || strcmp(command, "--help") == 0 || strcmp(command, "-h") == 0) return print_usage(0);
    fprintf(stderr, "error: Unknown command: %s\n", command);
    return print_usage(2);
}
