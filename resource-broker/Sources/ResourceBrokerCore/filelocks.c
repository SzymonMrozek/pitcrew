#include "resource_broker.h"

#include <ctype.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <unistd.h>

static char *trimmed(const char *text) {
    while (*text && isspace((unsigned char)*text)) text++;
    size_t length = strlen(text);
    while (length > 0 && isspace((unsigned char)text[length - 1])) length--;
    char *copy = malloc(length + 1);
    if (copy == NULL) abort();
    memcpy(copy, text, length);
    copy[length] = '\0';
    return copy;
}

static char *temporary_directory(void) {
    char buffer[PATH_MAX];
    if (confstr(_CS_DARWIN_USER_TEMP_DIR, buffer, sizeof(buffer)) == 0) return rb_strdup("/tmp");
    size_t length = strlen(buffer);
    if (length > 1 && buffer[length - 1] == '/') buffer[length - 1] = '\0';
    return rb_strdup(buffer);
}

char *rb_lock_directory(const char *directory) {
    const char *configured = rb_env("RESOURCE_BROKER_LOCK_DIR");
    if (configured) return rb_strdup(configured);
    char *common = rb_git_common_directory(directory);
    return common ? common : temporary_directory();
}

static char *resolved(char *path) {
    char *real = rb_real_path(path);
    if (real == NULL) return path;
    free(path);
    return real;
}

char *rb_git_common_directory(const char *start) {
    char *directory = rb_strdup(start);
    while (true) {
        char *candidate = rb_format("%s/.git", strcmp(directory, "/") == 0 ? "" : directory);
        struct stat info;
        if (stat(candidate, &info) == 0) {
            if (S_ISDIR(info.st_mode)) {
                free(directory);
                return candidate;
            }
            char *contents = rb_read_file(candidate, NULL);
            free(candidate);
            if (contents == NULL || !rb_has_prefix(contents, "gitdir:")) {
                free(contents);
                free(directory);
                return NULL;
            }
            char *pointer = trimmed(contents + strlen("gitdir:"));
            free(contents);
            char *git_directory = pointer[0] == '/' ? pointer : rb_format("%s/%s", directory, pointer);
            if (git_directory != pointer) free(pointer);
            free(directory);
            char *commondir_path = rb_format("%s/commondir", git_directory);
            char *common_contents = rb_read_file(commondir_path, NULL);
            free(commondir_path);
            if (common_contents) {
                char *common = trimmed(common_contents);
                free(common_contents);
                char *path = common[0] == '/' ? common : rb_format("%s/%s", git_directory, common);
                if (path != common) free(common);
                free(git_directory);
                return resolved(path);
            }
            return resolved(git_directory);
        }
        free(candidate);
        char *slash = strrchr(directory, '/');
        if (slash == NULL || strcmp(directory, "/") == 0) {
            free(directory);
            return NULL;
        }
        if (slash == directory) {
            directory[1] = '\0';
        } else {
            *slash = '\0';
        }
    }
}

char *rb_lock_path(const char *directory, const char *name) {
    return rb_format("%s/%s.flock", directory, name);
}

char *rb_slot_name(const char *name, int slot) {
    return rb_format("%s-%d", name, slot);
}

static char *holder_path(const char *lock_path) {
    size_t length = strlen(lock_path);
    size_t suffix = strlen(".flock");
    if (length >= suffix && strcmp(lock_path + length - suffix, ".flock") == 0) length -= suffix;
    return rb_format("%.*s.holder", (int)length, lock_path);
}

int rb_lock_open(const char *path, bool inheritable) {
    return open(path, O_WRONLY | O_CREAT | O_APPEND | (inheritable ? 0 : O_CLOEXEC), 0644);
}

bool rb_try_lock(int fd) {
    return flock(fd, LOCK_EX | LOCK_NB) == 0;
}

bool rb_lock(int fd) {
    while (flock(fd, LOCK_EX) != 0) {
        if (errno != EINTR) return false;
    }
    return true;
}

bool rb_lock_is_held(const char *path) {
    int fd = rb_lock_open(path, false);
    if (fd < 0) return false;
    bool held = !rb_try_lock(fd);
    close(fd);
    return held;
}

typedef struct {
    long number;
    char *name;
} slot_entry;

static int compare_slots(const void *left, const void *right) {
    long a = ((const slot_entry *)left)->number;
    long b = ((const slot_entry *)right)->number;
    return (a > b) - (a < b);
}

void rb_slot_names(const char *directory, const char *name, rb_strv *names) {
    DIR *handle = opendir(directory);
    if (handle == NULL) return;
    size_t count = 0;
    size_t capacity = 8;
    slot_entry *entries = malloc(capacity * sizeof(slot_entry));
    if (entries == NULL) abort();
    size_t prefix = strlen(name);
    struct dirent *entry;
    while ((entry = readdir(handle)) != NULL) {
        const char *file = entry->d_name;
        if (strncmp(file, name, prefix) != 0 || file[prefix] != '-' || !rb_has_suffix(file, ".flock")) continue;
        const char *digits = file + prefix + 1;
        size_t digit_count = strlen(digits) - strlen(".flock");
        if (digit_count == 0) continue;
        bool numeric = true;
        for (size_t index = 0; index < digit_count; index++) numeric = numeric && isdigit((unsigned char)digits[index]);
        if (!numeric) continue;
        if (count == capacity) {
            capacity *= 2;
            entries = realloc(entries, capacity * sizeof(slot_entry));
            if (entries == NULL) abort();
        }
        entries[count].number = strtol(digits, NULL, 10);
        entries[count].name = rb_format("%.*s", (int)(prefix + 1 + digit_count), file);
        count++;
    }
    closedir(handle);
    qsort(entries, count, sizeof(slot_entry), compare_slots);
    for (size_t index = 0; index < count; index++) {
        rb_strv_push(names, entries[index].name);
        free(entries[index].name);
    }
    free(entries);
}

char *rb_read_file(const char *path, size_t *length) {
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) return NULL;
    rb_buf buffer = {0};
    char chunk[4096];
    while (true) {
        ssize_t count = read(fd, chunk, sizeof(chunk));
        if (count < 0 && errno == EINTR) continue;
        if (count <= 0) break;
        rb_buf_append(&buffer, chunk, (size_t)count);
    }
    close(fd);
    if (length) *length = buffer.length;
    return rb_buf_take(&buffer);
}

bool rb_write_file(const char *path, const char *contents, size_t length) {
    char *temporary = rb_format("%s.%d.tmp", path, getpid());
    int fd = open(temporary, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
    if (fd < 0) {
        free(temporary);
        return false;
    }
    size_t offset = 0;
    bool written = true;
    while (offset < length) {
        ssize_t count = write(fd, contents + offset, length - offset);
        if (count < 0 && errno == EINTR) continue;
        if (count <= 0) {
            written = false;
            break;
        }
        offset += (size_t)count;
    }
    close(fd);
    written = written && rename(temporary, path) == 0;
    if (!written) unlink(temporary);
    free(temporary);
    return written;
}

static void json_quote(rb_buf *buffer, const char *text) {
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

char *rb_holder_json(const rb_holder *holder) {
    rb_buf buffer = {0};
    rb_buf_printf(&buffer, "{\"pid\": %d, \"group\": %d, \"root\": ", holder->pid, holder->group);
    json_quote(&buffer, holder->root ? holder->root : "");
    rb_buf_puts(&buffer, ", \"command\": [");
    for (size_t index = 0; index < holder->command.count; index++) {
        if (index > 0) rb_buf_puts(&buffer, ", ");
        json_quote(&buffer, holder->command.items[index]);
    }
    rb_buf_printf(&buffer, "], \"startedAt\": %.17g}", holder->started_at);
    return rb_buf_take(&buffer);
}

typedef struct {
    const char *text;
    size_t index;
} json_parser;

static void skip_space(json_parser *parser) {
    while (isspace((unsigned char)parser->text[parser->index])) parser->index++;
}

static bool expect(json_parser *parser, char character) {
    skip_space(parser);
    if (parser->text[parser->index] != character) return false;
    parser->index++;
    return true;
}

static void append_utf8(rb_buf *buffer, unsigned long code) {
    unsigned char bytes[4];
    size_t count;
    if (code < 0x80) {
        bytes[0] = (unsigned char)code;
        count = 1;
    } else if (code < 0x800) {
        bytes[0] = (unsigned char)(0xC0 | (code >> 6));
        bytes[1] = (unsigned char)(0x80 | (code & 0x3F));
        count = 2;
    } else if (code < 0x10000) {
        bytes[0] = (unsigned char)(0xE0 | (code >> 12));
        bytes[1] = (unsigned char)(0x80 | ((code >> 6) & 0x3F));
        bytes[2] = (unsigned char)(0x80 | (code & 0x3F));
        count = 3;
    } else {
        bytes[0] = (unsigned char)(0xF0 | (code >> 18));
        bytes[1] = (unsigned char)(0x80 | ((code >> 12) & 0x3F));
        bytes[2] = (unsigned char)(0x80 | ((code >> 6) & 0x3F));
        bytes[3] = (unsigned char)(0x80 | (code & 0x3F));
        count = 4;
    }
    rb_buf_append(buffer, bytes, count);
}

static bool hex4(const char *text, unsigned long *code) {
    *code = 0;
    for (int index = 0; index < 4; index++) {
        char character = text[index];
        int digit = isdigit((unsigned char)character) ? character - '0'
                    : (character >= 'a' && character <= 'f') ? character - 'a' + 10
                    : (character >= 'A' && character <= 'F') ? character - 'A' + 10
                                                             : -1;
        if (digit < 0) return false;
        *code = *code * 16 + (unsigned long)digit;
    }
    return true;
}

static char *json_string(json_parser *parser) {
    if (!expect(parser, '"')) return NULL;
    rb_buf buffer = {0};
    while (parser->text[parser->index]) {
        char character = parser->text[parser->index++];
        if (character == '"') return rb_buf_take(&buffer);
        if (character != '\\') {
            rb_buf_append(&buffer, &character, 1);
            continue;
        }
        char escape = parser->text[parser->index++];
        unsigned long code = 0;
        switch (escape) {
        case 'n': rb_buf_puts(&buffer, "\n"); break;
        case 'r': rb_buf_puts(&buffer, "\r"); break;
        case 't': rb_buf_puts(&buffer, "\t"); break;
        case 'b': rb_buf_puts(&buffer, "\b"); break;
        case 'f': rb_buf_puts(&buffer, "\f"); break;
        case 'u':
            if (!hex4(parser->text + parser->index, &code)) {
                rb_buf_free(&buffer);
                return NULL;
            }
            parser->index += 4;
            if (code >= 0xD800 && code < 0xDC00 && parser->text[parser->index] == '\\' &&
                parser->text[parser->index + 1] == 'u') {
                unsigned long low = 0;
                if (hex4(parser->text + parser->index + 2, &low) && low >= 0xDC00 && low < 0xE000) {
                    code = 0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00);
                    parser->index += 6;
                }
            }
            append_utf8(&buffer, code);
            break;
        case '\0':
            rb_buf_free(&buffer);
            return NULL;
        default: rb_buf_append(&buffer, &escape, 1);
        }
    }
    rb_buf_free(&buffer);
    return NULL;
}

static bool json_number(json_parser *parser, double *value) {
    skip_space(parser);
    const char *start = parser->text + parser->index;
    char *end = NULL;
    *value = strtod(start, &end);
    if (end == start) return false;
    parser->index += (size_t)(end - start);
    return true;
}

static bool json_skip_value(json_parser *parser) {
    skip_space(parser);
    char character = parser->text[parser->index];
    if (character == '"') {
        char *text = json_string(parser);
        free(text);
        return text != NULL;
    }
    if (character == '[' || character == '{') {
        char close = character == '[' ? ']' : '}';
        parser->index++;
        if (expect(parser, close)) return true;
        while (true) {
            if (close == '}') {
                char *key = json_string(parser);
                if (key == NULL) return false;
                free(key);
                if (!expect(parser, ':')) return false;
            }
            if (!json_skip_value(parser)) return false;
            if (expect(parser, ',')) continue;
            return expect(parser, close);
        }
    }
    double number;
    if (json_number(parser, &number)) return true;
    for (const char *word = "true\0false\0null\0"; *word; word += strlen(word) + 1) {
        if (strncmp(parser->text + parser->index, word, strlen(word)) == 0) {
            parser->index += strlen(word);
            return true;
        }
    }
    return false;
}

bool rb_holder_parse(const char *json, rb_holder *holder) {
    *holder = (rb_holder){0};
    json_parser parser = {.text = json};
    bool has_pid = false, has_group = false, has_root = false, has_command = false, has_started = false;
    if (!expect(&parser, '{')) return false;
    bool valid = true;
    if (!expect(&parser, '}')) {
        while (valid) {
            char *key = json_string(&parser);
            if (key == NULL || !expect(&parser, ':')) {
                free(key);
                valid = false;
                break;
            }
            double number = 0;
            if (strcmp(key, "pid") == 0 && json_number(&parser, &number)) {
                holder->pid = (pid_t)number;
                has_pid = true;
            } else if (strcmp(key, "group") == 0 && json_number(&parser, &number)) {
                holder->group = (pid_t)number;
                has_group = true;
            } else if (strcmp(key, "startedAt") == 0 && json_number(&parser, &number)) {
                holder->started_at = number;
                has_started = true;
            } else if (strcmp(key, "root") == 0) {
                free(holder->root);
                holder->root = json_string(&parser);
                has_root = holder->root != NULL;
                valid = has_root;
            } else if (strcmp(key, "command") == 0) {
                valid = expect(&parser, '[');
                if (valid && !expect(&parser, ']')) {
                    while (valid) {
                        char *item = json_string(&parser);
                        if (item) {
                            rb_strv_push(&holder->command, item);
                            free(item);
                        } else {
                            valid = json_skip_value(&parser);
                        }
                        if (expect(&parser, ',')) continue;
                        valid = valid && expect(&parser, ']');
                        break;
                    }
                }
                has_command = valid;
            } else {
                valid = json_skip_value(&parser);
            }
            free(key);
            if (!valid) break;
            if (expect(&parser, ',')) continue;
            valid = expect(&parser, '}');
            break;
        }
    }
    skip_space(&parser);
    valid = valid && parser.text[parser.index] == '\0';
    if (!(valid && has_pid && has_group && has_root && has_command && has_started)) {
        rb_holder_free(holder);
        return false;
    }
    return true;
}

bool rb_holder_read(const char *lock_path, rb_holder *holder) {
    char *path = holder_path(lock_path);
    char *contents = rb_read_file(path, NULL);
    free(path);
    if (contents == NULL) return false;
    bool parsed = rb_holder_parse(contents, holder);
    free(contents);
    return parsed;
}

void rb_holder_write(const rb_holder *holder, const char *lock_path) {
    char *path = holder_path(lock_path);
    char *json = rb_holder_json(holder);
    rb_write_file(path, json, strlen(json));
    free(json);
    free(path);
}

void rb_holder_free(rb_holder *holder) {
    free(holder->root);
    rb_strv_free(&holder->command);
    *holder = (rb_holder){0};
}

char *rb_holder_summary(const rb_holder *holder) {
    char *command = rb_strv_join(&holder->command, " ");
    char *summary = rb_format("%lds by %s: %.120s", (long)(rb_wall() - holder->started_at), holder->root, command);
    free(command);
    return summary;
}
