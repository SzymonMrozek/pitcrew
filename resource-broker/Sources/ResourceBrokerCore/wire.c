#include "resource_broker.h"

#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

#define RB_MAXIMUM_FRAME (1 << 26)

void rb_netstring_append(rb_buf *buffer, const char *bytes, size_t length) {
    rb_buf_printf(buffer, "%zu:", length);
    rb_buf_append(buffer, bytes, length);
    rb_buf_append(buffer, ",", 1);
}

char *rb_netstring_list(const rb_strv *items) {
    rb_buf buffer = {0};
    for (size_t index = 0; index < items->count; index++) {
        rb_netstring_append(&buffer, items->items[index], strlen(items->items[index]));
    }
    return rb_buf_take(&buffer);
}

int rb_netstring_parse(const char *bytes, size_t length, size_t *start, size_t *item_length, size_t *next) {
    size_t value = 0;
    size_t index = 0;
    while (index < length && bytes[index] != ':') {
        if (bytes[index] < '0' || bytes[index] > '9' || value >= RB_MAXIMUM_FRAME) return -1;
        value = value * 10 + (size_t)(bytes[index] - '0');
        index++;
    }
    if (index == length) return index > 9 ? -1 : 0;
    if (index == 0) return -1;
    size_t body = index + 1;
    if (body + value >= length) return 0;
    if (bytes[body + value] != ',') return -1;
    *start = body;
    *item_length = value;
    *next = body + value + 1;
    return 1;
}

bool rb_netstring_decode(const char *bytes, size_t length, rb_strv *items) {
    size_t offset = 0;
    while (offset < length) {
        size_t start, item_length, next;
        if (rb_netstring_parse(bytes + offset, length - offset, &start, &item_length, &next) != 1) return false;
        rb_strv_push_bytes(items, bytes + offset + start, item_length);
        offset += next;
    }
    return true;
}

rb_message *rb_message_new(const char *type) {
    rb_message *message = calloc(1, sizeof(rb_message));
    if (message == NULL) abort();
    rb_message_set(message, "type", type);
    return message;
}

void rb_message_set(rb_message *message, const char *key, const char *value) {
    for (size_t index = 0; index < message->keys.count; index++) {
        if (strcmp(message->keys.items[index], key) == 0) {
            free(message->values.items[index]);
            message->values.items[index] = rb_strdup(value);
            return;
        }
    }
    rb_strv_push(&message->keys, key);
    rb_strv_push(&message->values, value);
}

void rb_message_setf(rb_message *message, const char *key, const char *format, ...) {
    va_list arguments;
    va_start(arguments, format);
    char *text = NULL;
    if (vasprintf(&text, format, arguments) < 0) abort();
    va_end(arguments);
    rb_message_set(message, key, text);
    free(text);
}

const char *rb_message_get(const rb_message *message, const char *key) {
    for (size_t index = 0; index < message->keys.count; index++) {
        if (strcmp(message->keys.items[index], key) == 0) return message->values.items[index];
    }
    return NULL;
}

const char *rb_message_type(const rb_message *message) {
    const char *type = rb_message_get(message, "type");
    return type ? type : "";
}

static int compare_keys(void *context, const void *left, const void *right) {
    const rb_message *message = context;
    return strcmp(message->keys.items[*(const size_t *)left], message->keys.items[*(const size_t *)right]);
}

char *rb_message_encode(const rb_message *message, size_t *length) {
    size_t count = message->keys.count;
    size_t *order = malloc((count ? count : 1) * sizeof(size_t));
    if (order == NULL) abort();
    for (size_t index = 0; index < count; index++) order[index] = index;
    qsort_r(order, count, sizeof(size_t), (void *)message, compare_keys);
    rb_buf body = {0};
    for (size_t index = 0; index < count; index++) {
        const char *key = message->keys.items[order[index]];
        const char *value = message->values.items[order[index]];
        rb_netstring_append(&body, key, strlen(key));
        rb_netstring_append(&body, value, strlen(value));
    }
    free(order);
    rb_buf frame = {0};
    rb_netstring_append(&frame, body.data ? body.data : "", body.length);
    rb_buf_free(&body);
    *length = frame.length;
    return rb_buf_take(&frame);
}

rb_message *rb_message_decode(const char *body, size_t length) {
    rb_strv items = {0};
    if (!rb_netstring_decode(body, length, &items) || items.count % 2 != 0) {
        rb_strv_free(&items);
        return NULL;
    }
    rb_message *message = calloc(1, sizeof(rb_message));
    if (message == NULL) abort();
    for (size_t index = 0; index < items.count; index += 2) {
        rb_message_set(message, items.items[index], items.items[index + 1]);
    }
    rb_strv_free(&items);
    return message;
}

void rb_message_free(rb_message *message) {
    if (message == NULL) return;
    rb_strv_free(&message->keys);
    rb_strv_free(&message->values);
    free(message);
}

void rb_reader_append(rb_reader *reader, const void *bytes, size_t length) {
    rb_buf_append(&reader->buffer, bytes, length);
}

rb_message *rb_reader_next(rb_reader *reader) {
    if (reader->corrupt || reader->buffer.length == 0) return NULL;
    size_t start, length, next;
    int parsed = rb_netstring_parse(reader->buffer.data, reader->buffer.length, &start, &length, &next);
    if (parsed == 0) return NULL;
    if (parsed < 0) {
        reader->corrupt = true;
        return NULL;
    }
    rb_message *message = rb_message_decode(reader->buffer.data + start, length);
    rb_buf_consume(&reader->buffer, next);
    if (message == NULL) reader->corrupt = true;
    return message;
}

void rb_reader_free(rb_reader *reader) {
    rb_buf_free(&reader->buffer);
    reader->corrupt = false;
}

bool rb_unix_address(const char *path, struct sockaddr_un *address) {
    memset(address, 0, sizeof(*address));
    size_t length = strlen(path);
    if (length >= sizeof(address->sun_path)) return false;
    address->sun_family = AF_UNIX;
    address->sun_len = sizeof(struct sockaddr_un);
    memcpy(address->sun_path, path, length + 1);
    return true;
}

rb_connection *rb_connection_wrap(int fd) {
    rb_connection *connection = calloc(1, sizeof(rb_connection));
    if (connection == NULL) abort();
    connection->fd = fd;
    fcntl(fd, F_SETFD, FD_CLOEXEC);
    int on = 1;
    setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &on, sizeof(on));
    return connection;
}

rb_connection *rb_connect(const char *path) {
    struct sockaddr_un address;
    if (!rb_unix_address(path, &address)) return NULL;
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) return NULL;
    if (connect(fd, (struct sockaddr *)&address, sizeof(address)) != 0) {
        close(fd);
        return NULL;
    }
    return rb_connection_wrap(fd);
}

void rb_connection_close(rb_connection *connection) {
    if (connection == NULL) return;
    close(connection->fd);
    rb_reader_free(&connection->reader);
    free(connection);
}

bool rb_send(rb_connection *connection, const rb_message *message) {
    size_t length = 0;
    char *bytes = rb_message_encode(message, &length);
    size_t offset = 0;
    bool sent = true;
    while (offset < length) {
        ssize_t written = write(connection->fd, bytes + offset, length - offset);
        if (written < 0) {
            if (errno == EINTR) continue;
            if (errno == EAGAIN) {
                struct pollfd poller = {.fd = connection->fd, .events = POLLOUT};
                poll(&poller, 1, 1000);
                continue;
            }
            sent = false;
            break;
        }
        offset += (size_t)written;
    }
    free(bytes);
    return sent;
}

bool rb_fill(rb_connection *connection) {
    char chunk[16 * 1024];
    while (true) {
        ssize_t count = read(connection->fd, chunk, sizeof(chunk));
        if (count > 0) {
            rb_reader_append(&connection->reader, chunk, (size_t)count);
            return true;
        }
        if (count < 0 && errno == EINTR) continue;
        if (count < 0 && errno == EAGAIN) return true;
        return false;
    }
}

rb_message *rb_receive(rb_connection *connection, int timeout_ms) {
    double deadline = timeout_ms < 0 ? 0 : rb_monotonic() + timeout_ms / 1000.0;
    while (true) {
        rb_message *message = rb_reader_next(&connection->reader);
        if (message) return message;
        if (connection->reader.corrupt) return NULL;
        int wait = -1;
        if (timeout_ms >= 0) {
            double remaining = deadline - rb_monotonic();
            wait = remaining > 0 ? (int)(remaining * 1000) : 0;
        }
        struct pollfd poller = {.fd = connection->fd, .events = POLLIN};
        int ready = poll(&poller, 1, wait);
        if (ready < 0 && errno == EINTR) continue;
        if (ready <= 0) return NULL;
        if (!rb_fill(connection)) return NULL;
    }
}

pid_t rb_peer_pid(int fd) {
    pid_t pid = 0;
    socklen_t size = sizeof(pid);
    if (getsockopt(fd, SOL_LOCAL, LOCAL_PEERPID, &pid, &size) != 0) return 0;
    return pid;
}
