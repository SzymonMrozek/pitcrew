#include "resource_broker.h"

#include <errno.h>
#include <math.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

static void *checked(void *pointer) {
    if (pointer == NULL) {
        fputs("resource-broker: out of memory\n", stderr);
        abort();
    }
    return pointer;
}

void rb_strv_push_bytes(rb_strv *list, const char *bytes, size_t length) {
    if (list->count + 1 >= list->capacity) {
        list->capacity = list->capacity ? list->capacity * 2 : 8;
        list->items = checked(realloc(list->items, list->capacity * sizeof(char *)));
    }
    char *copy = checked(malloc(length + 1));
    memcpy(copy, bytes, length);
    copy[length] = '\0';
    list->items[list->count++] = copy;
    list->items[list->count] = NULL;
}

void rb_strv_push(rb_strv *list, const char *item) {
    rb_strv_push_bytes(list, item, strlen(item));
}

void rb_strv_free(rb_strv *list) {
    for (size_t index = 0; index < list->count; index++) free(list->items[index]);
    free(list->items);
    *list = (rb_strv){0};
}

bool rb_strv_contains(const rb_strv *list, const char *item) {
    for (size_t index = 0; index < list->count; index++) {
        if (strcmp(list->items[index], item) == 0) return true;
    }
    return false;
}

char *rb_strv_join(const rb_strv *list, const char *separator) {
    rb_buf buffer = {0};
    for (size_t index = 0; index < list->count; index++) {
        if (index > 0) rb_buf_puts(&buffer, separator);
        rb_buf_puts(&buffer, list->items[index]);
    }
    return rb_buf_take(&buffer);
}

void rb_buf_append(rb_buf *buffer, const void *bytes, size_t length) {
    if (buffer->length + length + 1 > buffer->capacity) {
        size_t capacity = buffer->capacity ? buffer->capacity : 64;
        while (capacity < buffer->length + length + 1) capacity *= 2;
        buffer->data = checked(realloc(buffer->data, capacity));
        buffer->capacity = capacity;
    }
    if (length > 0) memcpy(buffer->data + buffer->length, bytes, length);
    buffer->length += length;
    buffer->data[buffer->length] = '\0';
}

void rb_buf_puts(rb_buf *buffer, const char *text) {
    rb_buf_append(buffer, text, strlen(text));
}

void rb_buf_printf(rb_buf *buffer, const char *format, ...) {
    va_list arguments;
    va_start(arguments, format);
    char *text = NULL;
    if (vasprintf(&text, format, arguments) < 0) text = NULL;
    va_end(arguments);
    rb_buf_puts(buffer, checked(text));
    free(text);
}

char *rb_buf_take(rb_buf *buffer) {
    if (buffer->data == NULL) return rb_strdup("");
    char *data = buffer->data;
    *buffer = (rb_buf){0};
    return data;
}

void rb_buf_consume(rb_buf *buffer, size_t length) {
    if (length >= buffer->length) {
        buffer->length = 0;
    } else {
        memmove(buffer->data, buffer->data + length, buffer->length - length);
        buffer->length -= length;
    }
    if (buffer->data) buffer->data[buffer->length] = '\0';
}

void rb_buf_free(rb_buf *buffer) {
    free(buffer->data);
    *buffer = (rb_buf){0};
}

char *rb_strdup(const char *text) {
    return checked(strdup(text ? text : ""));
}

char *rb_format(const char *format, ...) {
    va_list arguments;
    va_start(arguments, format);
    char *text = NULL;
    if (vasprintf(&text, format, arguments) < 0) text = NULL;
    va_end(arguments);
    return checked(text);
}

bool rb_has_prefix(const char *text, const char *prefix) {
    return strncmp(text, prefix, strlen(prefix)) == 0;
}

bool rb_has_suffix(const char *text, const char *suffix) {
    size_t length = strlen(text);
    size_t suffix_length = strlen(suffix);
    return length >= suffix_length && strcmp(text + length - suffix_length, suffix) == 0;
}

void rb_json_quote(rb_buf *buffer, const char *text) {
    rb_buf_puts(buffer, "\"");
    for (const unsigned char *cursor = (const unsigned char *)text; *cursor; cursor++) {
        switch (*cursor) {
        case '"': rb_buf_puts(buffer, "\\\""); break;
        case '\\': rb_buf_puts(buffer, "\\\\"); break;
        case '\n': rb_buf_puts(buffer, "\\n"); break;
        case '\r': rb_buf_puts(buffer, "\\r"); break;
        case '\t': rb_buf_puts(buffer, "\\t"); break;
        default:
            if (*cursor < 0x20) {
                rb_buf_printf(buffer, "\\u%04x", *cursor);
            } else {
                rb_buf_append(buffer, cursor, 1);
            }
        }
    }
    rb_buf_puts(buffer, "\"");
}

void rb_utf8_truncate(char *text, size_t limit) {
    if (strlen(text) <= limit) return;
    while (limit > 0 && ((unsigned char)text[limit] & 0xC0) == 0x80) limit--;
    text[limit] = '\0';
}

void rb_tenths(double value, char out[32]) {
    long tenths = lround(value * 10);
    snprintf(out, 32, "%s%ld.%ld", tenths < 0 ? "-" : "", labs(tenths) / 10, labs(tenths) % 10);
}

bool rb_parse_int(const char *text, long *out) {
    if (text == NULL || *text == '\0') return false;
    char *end = NULL;
    errno = 0;
    long value = strtol(text, &end, 10);
    if (errno != 0 || *end != '\0') return false;
    *out = value;
    return true;
}

bool rb_parse_double(const char *text, double *out) {
    if (text == NULL || *text == '\0') return false;
    char *end = NULL;
    errno = 0;
    double value = strtod(text, &end);
    if (errno != 0 || *end != '\0' || !isfinite(value)) return false;
    *out = value;
    return true;
}

double rb_monotonic(void) {
    return (double)clock_gettime_nsec_np(CLOCK_UPTIME_RAW) / 1e9;
}

double rb_wall(void) {
    struct timespec now;
    clock_gettime(CLOCK_REALTIME, &now);
    return (double)now.tv_sec + (double)now.tv_nsec / 1e9;
}

const char *rb_env(const char *name) {
    const char *value = getenv(name);
    return value && *value ? value : NULL;
}
