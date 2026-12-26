#include "ainekio/control_codec.h"

#include <errno.h>
#include <limits.h>
#include <math.h>
#include <stdlib.h>
#include <string.h>

#include "ainekio/assets.h"

#define JSON_MAX_TOKENS 640U
#define JSON_MAX_DEPTH 8U
#define JSON_STRING_BUFFER 192U

typedef enum {
    JSON_TOKEN_OBJECT = 0,
    JSON_TOKEN_ARRAY,
    JSON_TOKEN_STRING,
    JSON_TOKEN_PRIMITIVE,
} json_token_type_t;

typedef struct {
    uint8_t type;
    uint16_t start;
    uint16_t end;
    int16_t parent;
    uint16_t children;
} json_token_t;

typedef struct {
    const char *json;
    size_t length;
    size_t cursor;
    json_token_t tokens[JSON_MAX_TOKENS];
    uint16_t count;
    bool token_overflow;
} json_parser_t;

static void skip_space(json_parser_t *parser)
{
    while (parser->cursor < parser->length) {
        const char value = parser->json[parser->cursor];
        if (value != ' ' && value != '\t' && value != '\r' && value != '\n') {
            break;
        }
        ++parser->cursor;
    }
}

static int allocate_token(
    json_parser_t *parser,
    json_token_type_t type,
    int parent,
    size_t start
)
{
    if (parser->count >= JSON_MAX_TOKENS || start > UINT16_MAX) {
        parser->token_overflow = true;
        return -1;
    }
    const int index = (int)parser->count++;
    parser->tokens[index] = (json_token_t){
        .type = (uint8_t)type,
        .start = (uint16_t)start,
        .parent = (int16_t)parent,
    };
    return index;
}

static bool hex_digit(char value)
{
    return (value >= '0' && value <= '9') || (value >= 'a' && value <= 'f') ||
           (value >= 'A' && value <= 'F');
}

static int parse_value(json_parser_t *parser, int parent, unsigned int depth);

static int parse_string(json_parser_t *parser, int parent)
{
    if (parser->cursor >= parser->length || parser->json[parser->cursor] != '"') {
        return -1;
    }
    ++parser->cursor;
    const size_t start = parser->cursor;
    const int token_index = allocate_token(parser, JSON_TOKEN_STRING, parent, start);
    if (token_index < 0) {
        return -1;
    }
    while (parser->cursor < parser->length) {
        const unsigned char value = (unsigned char)parser->json[parser->cursor++];
        if (value == '"') {
            parser->tokens[token_index].end = (uint16_t)(parser->cursor - 1U);
            return token_index;
        }
        if (value < 0x20U) {
            return -1;
        }
        if (value != '\\') {
            continue;
        }
        if (parser->cursor >= parser->length) {
            return -1;
        }
        const char escape = parser->json[parser->cursor++];
        if (strchr("\"\\/bfnrt", escape) != NULL) {
            continue;
        }
        if (escape != 'u' || parser->length - parser->cursor < 4U) {
            return -1;
        }
        for (size_t index = 0U; index < 4U; ++index) {
            if (!hex_digit(parser->json[parser->cursor + index])) {
                return -1;
            }
        }
        parser->cursor += 4U;
    }
    return -1;
}

static bool primitive_delimiter(char value)
{
    return value == ' ' || value == '\t' || value == '\r' || value == '\n' ||
           value == ',' || value == ']' || value == '}';
}

static bool number_syntax(const char *value, size_t length)
{
    size_t cursor = 0U;
    if (cursor < length && value[cursor] == '-') {
        ++cursor;
    }
    if (cursor >= length) {
        return false;
    }
    if (value[cursor] == '0') {
        ++cursor;
    } else if (value[cursor] >= '1' && value[cursor] <= '9') {
        do {
            ++cursor;
        } while (cursor < length && value[cursor] >= '0' && value[cursor] <= '9');
    } else {
        return false;
    }
    if (cursor < length && value[cursor] == '.') {
        ++cursor;
        const size_t fraction_start = cursor;
        while (cursor < length && value[cursor] >= '0' && value[cursor] <= '9') {
            ++cursor;
        }
        if (cursor == fraction_start) {
            return false;
        }
    }
    if (cursor < length && (value[cursor] == 'e' || value[cursor] == 'E')) {
        ++cursor;
        if (cursor < length && (value[cursor] == '+' || value[cursor] == '-')) {
            ++cursor;
        }
        const size_t exponent_start = cursor;
        while (cursor < length && value[cursor] >= '0' && value[cursor] <= '9') {
            ++cursor;
        }
        if (cursor == exponent_start) {
            return false;
        }
    }
    return cursor == length;
}

static int parse_primitive(json_parser_t *parser, int parent)
{
    const size_t start = parser->cursor;
    while (parser->cursor < parser->length &&
           !primitive_delimiter(parser->json[parser->cursor])) {
        const unsigned char value = (unsigned char)parser->json[parser->cursor];
        if (value < 0x20U || value == ':' || value == '[' || value == '{' ||
            value == '"' || value == '\\') {
            return -1;
        }
        ++parser->cursor;
    }
    const size_t length = parser->cursor - start;
    if (length == 0U ||
        !(number_syntax(parser->json + start, length) ||
          (length == 4U && memcmp(parser->json + start, "true", 4U) == 0) ||
          (length == 5U && memcmp(parser->json + start, "false", 5U) == 0) ||
          (length == 4U && memcmp(parser->json + start, "null", 4U) == 0))) {
        return -1;
    }
    const int token_index = allocate_token(parser, JSON_TOKEN_PRIMITIVE, parent, start);
    if (token_index < 0 || parser->cursor > UINT16_MAX) {
        return -1;
    }
    parser->tokens[token_index].end = (uint16_t)parser->cursor;
    return token_index;
}

static int parse_object(json_parser_t *parser, int parent, unsigned int depth)
{
    const int object_index =
        allocate_token(parser, JSON_TOKEN_OBJECT, parent, parser->cursor);
    if (object_index < 0) {
        return -1;
    }
    ++parser->cursor;
    skip_space(parser);
    if (parser->cursor < parser->length && parser->json[parser->cursor] == '}') {
        parser->tokens[object_index].end = (uint16_t)++parser->cursor;
        return object_index;
    }
    while (parser->cursor < parser->length) {
        if (parse_string(parser, object_index) < 0) {
            return -1;
        }
        ++parser->tokens[object_index].children;
        skip_space(parser);
        if (parser->cursor >= parser->length || parser->json[parser->cursor++] != ':') {
            return -1;
        }
        skip_space(parser);
        if (parse_value(parser, object_index, depth + 1U) < 0) {
            return -1;
        }
        ++parser->tokens[object_index].children;
        skip_space(parser);
        if (parser->cursor >= parser->length) {
            return -1;
        }
        const char separator = parser->json[parser->cursor++];
        if (separator == '}') {
            parser->tokens[object_index].end = (uint16_t)parser->cursor;
            return object_index;
        }
        if (separator != ',') {
            return -1;
        }
        skip_space(parser);
    }
    return -1;
}

static int parse_array(json_parser_t *parser, int parent, unsigned int depth)
{
    const int array_index = allocate_token(parser, JSON_TOKEN_ARRAY, parent, parser->cursor);
    if (array_index < 0) {
        return -1;
    }
    ++parser->cursor;
    skip_space(parser);
    if (parser->cursor < parser->length && parser->json[parser->cursor] == ']') {
        parser->tokens[array_index].end = (uint16_t)++parser->cursor;
        return array_index;
    }
    while (parser->cursor < parser->length) {
        if (parse_value(parser, array_index, depth + 1U) < 0) {
            return -1;
        }
        ++parser->tokens[array_index].children;
        skip_space(parser);
        if (parser->cursor >= parser->length) {
            return -1;
        }
        const char separator = parser->json[parser->cursor++];
        if (separator == ']') {
            parser->tokens[array_index].end = (uint16_t)parser->cursor;
            return array_index;
        }
        if (separator != ',') {
            return -1;
        }
        skip_space(parser);
    }
    return -1;
}

static int parse_value(json_parser_t *parser, int parent, unsigned int depth)
{
    if (depth > JSON_MAX_DEPTH) {
        return -1;
    }
    skip_space(parser);
    if (parser->cursor >= parser->length) {
        return -1;
    }
    const char value = parser->json[parser->cursor];
    if (value == '{') {
        return parse_object(parser, parent, depth);
    }
    if (value == '[') {
        return parse_array(parser, parent, depth);
    }
    if (value == '"') {
        return parse_string(parser, parent);
    }
    return parse_primitive(parser, parent);
}

static unsigned int hex_value(char value)
{
    if (value >= '0' && value <= '9') {
        return (unsigned int)(value - '0');
    }
    if (value >= 'a' && value <= 'f') {
        return (unsigned int)(value - 'a' + 10);
    }
    return (unsigned int)(value - 'A' + 10);
}

static bool append_utf8(unsigned int codepoint, char *output, size_t capacity, size_t *length)
{
    /* Native protocol fields are C strings: an embedded NUL cannot be
     * represented without silently changing the requested value. */
    if (codepoint == 0U || codepoint > 0x10FFFFU || (codepoint >= 0xD800U && codepoint <= 0xDFFFU)) {
        return false;
    }
    if (codepoint <= 0x7FU) {
        if (*length + 1U >= capacity) {
            return false;
        }
        output[(*length)++] = (char)codepoint;
    } else if (codepoint <= 0x7FFU) {
        if (*length + 2U >= capacity) {
            return false;
        }
        output[(*length)++] = (char)(0xC0U | (codepoint >> 6U));
        output[(*length)++] = (char)(0x80U | (codepoint & 0x3FU));
    } else if (codepoint <= 0xFFFFU) {
        if (*length + 3U >= capacity) {
            return false;
        }
        output[(*length)++] = (char)(0xE0U | (codepoint >> 12U));
        output[(*length)++] = (char)(0x80U | ((codepoint >> 6U) & 0x3FU));
        output[(*length)++] = (char)(0x80U | (codepoint & 0x3FU));
    } else {
        if (*length + 4U >= capacity) return false;
        output[(*length)++] = (char)(0xF0U | (codepoint >> 18U));
        output[(*length)++] = (char)(0x80U | ((codepoint >> 12U) & 0x3FU));
        output[(*length)++] = (char)(0x80U | ((codepoint >> 6U) & 0x3FU));
        output[(*length)++] = (char)(0x80U | (codepoint & 0x3FU));
    }
    return true;
}

static bool token_string_copy(
    const json_parser_t *parser,
    int token_index,
    char *output,
    size_t capacity,
    size_t *decoded_length
)
{
    if (token_index < 0 || (uint16_t)token_index >= parser->count || capacity == 0U ||
        parser->tokens[token_index].type != JSON_TOKEN_STRING) {
        return false;
    }
    const json_token_t *token = &parser->tokens[token_index];
    size_t output_length = 0U;
    for (size_t cursor = token->start; cursor < token->end; ++cursor) {
        unsigned char value = (unsigned char)parser->json[cursor];
        if (value != '\\') {
            if (output_length + 1U >= capacity) {
                return false;
            }
            output[output_length++] = (char)value;
            continue;
        }
        if (++cursor >= token->end) {
            return false;
        }
        const char escape = parser->json[cursor];
        if (escape == 'u') {
            if (token->end - cursor < 5U) {
                return false;
            }
            unsigned int codepoint = 0U;
            for (size_t index = 1U; index <= 4U; ++index) {
                codepoint = (codepoint << 4U) | hex_value(parser->json[cursor + index]);
            }
            cursor += 4U;
            if (codepoint >= 0xD800U && codepoint <= 0xDBFFU) {
                if (token->end - cursor < 7U || parser->json[cursor + 1U] != '\\' ||
                    parser->json[cursor + 2U] != 'u') return false;
                unsigned int low = 0U;
                for (size_t index = 3U; index <= 6U; ++index)
                    low = (low << 4U) | hex_value(parser->json[cursor + index]);
                if (low < 0xDC00U || low > 0xDFFFU) return false;
                codepoint = 0x10000U + ((codepoint - 0xD800U) << 10U) + low - 0xDC00U;
                cursor += 6U;
            }
            if (!append_utf8(codepoint, output, capacity, &output_length)) {
                return false;
            }
            continue;
        }
        const char decoded = escape == 'b'   ? '\b'
                             : escape == 'f' ? '\f'
                             : escape == 'n' ? '\n'
                             : escape == 'r' ? '\r'
                             : escape == 't' ? '\t'
                                             : escape;
        if (output_length + 1U >= capacity) {
            return false;
        }
        output[output_length++] = decoded;
    }
    output[output_length] = '\0';
    if (decoded_length != NULL) {
        *decoded_length = output_length;
    }
    return true;
}

static bool token_string_equal(
    const json_parser_t *parser,
    int token_index,
    const char *expected
)
{
    char value[JSON_STRING_BUFFER];
    return token_string_copy(parser, token_index, value, sizeof(value), NULL) &&
           strcmp(value, expected) == 0;
}

static bool object_keys_unique(const json_parser_t *parser)
{
    for (uint16_t object = 0U; object < parser->count; ++object) {
        if (parser->tokens[object].type != JSON_TOKEN_OBJECT) {
            continue;
        }
        int keys[JSON_MAX_TOKENS / 2U];
        size_t key_count = 0U;
        bool expecting_key = true;
        for (uint16_t index = object + 1U; index < parser->count; ++index) {
            if (parser->tokens[index].parent != (int16_t)object) {
                continue;
            }
            if (expecting_key) {
                if (parser->tokens[index].type != JSON_TOKEN_STRING) {
                    return false;
                }
                keys[key_count++] = (int)index;
            }
            expecting_key = !expecting_key;
        }
        if (!expecting_key) {
            return false;
        }
        for (size_t left = 0U; left < key_count; ++left) {
            char key[JSON_STRING_BUFFER];
            if (!token_string_copy(parser, keys[left], key, sizeof(key), NULL)) {
                return false;
            }
            for (size_t right = left + 1U; right < key_count; ++right) {
                if (token_string_equal(parser, keys[right], key)) {
                    return false;
                }
            }
        }
    }
    return true;
}

static int object_get(const json_parser_t *parser, int object, const char *name)
{
    bool expecting_key = true;
    bool matched = false;
    for (uint16_t index = (uint16_t)object + 1U; index < parser->count; ++index) {
        if (parser->tokens[index].parent != object) {
            continue;
        }
        if (expecting_key) {
            matched = token_string_equal(parser, index, name);
        } else if (matched) {
            return (int)index;
        }
        expecting_key = !expecting_key;
    }
    return -1;
}

static int array_get(const json_parser_t *parser, int array, size_t wanted)
{
    size_t current = 0U;
    for (uint16_t index = (uint16_t)array + 1U; index < parser->count; ++index) {
        if (parser->tokens[index].parent == array) {
            if (current == wanted) {
                return (int)index;
            }
            ++current;
        }
    }
    return -1;
}

static bool token_integer(const json_parser_t *parser, int token_index, int64_t *value)
{
    if (token_index < 0 || parser->tokens[token_index].type != JSON_TOKEN_PRIMITIVE) {
        return false;
    }
    const json_token_t *token = &parser->tokens[token_index];
    const size_t length = token->end - token->start;
    if (length == 0U || length >= 32U) {
        return false;
    }
    for (size_t index = token->start; index < token->end; ++index) {
        if (parser->json[index] == '.' || parser->json[index] == 'e' ||
            parser->json[index] == 'E') {
            return false;
        }
    }
    char buffer[32];
    memcpy(buffer, parser->json + token->start, length);
    buffer[length] = '\0';
    char *end = NULL;
    errno = 0;
    const long long parsed = strtoll(buffer, &end, 10);
    if (errno != 0 || end == NULL || *end != '\0') {
        return false;
    }
    *value = (int64_t)parsed;
    return true;
}

static bool token_number(const json_parser_t *parser, int token_index, float *value)
{
    if (token_index < 0 || parser->tokens[token_index].type != JSON_TOKEN_PRIMITIVE) {
        return false;
    }
    const json_token_t *token = &parser->tokens[token_index];
    const size_t length = token->end - token->start;
    if (length == 0U || length >= 64U ||
        !number_syntax(parser->json + token->start, length)) {
        return false;
    }
    char buffer[64];
    memcpy(buffer, parser->json + token->start, length);
    buffer[length] = '\0';
    char *end = NULL;
    errno = 0;
    const float parsed = strtof(buffer, &end);
    if (errno != 0 || end == NULL || *end != '\0' || !isfinite(parsed)) {
        return false;
    }
    *value = parsed;
    return true;
}

static bool token_boolean(const json_parser_t *parser, int token_index, bool *value)
{
    if (token_index < 0 || parser->tokens[token_index].type != JSON_TOKEN_PRIMITIVE) {
        return false;
    }
    const json_token_t *token = &parser->tokens[token_index];
    const size_t length = token->end - token->start;
    if (length == 4U && memcmp(parser->json + token->start, "true", 4U) == 0) {
        *value = true;
        return true;
    }
    if (length == 5U && memcmp(parser->json + token->start, "false", 5U) == 0) {
        *value = false;
        return true;
    }
    return false;
}

static ainekio_decode_result_t required_token(
    const json_parser_t *parser,
    int object,
    const char *name,
    int *token
)
{
    *token = object_get(parser, object, name);
    return *token < 0 ? AINEKIO_DECODE_MISSING : AINEKIO_DECODE_OK;
}

static ainekio_decode_result_t required_string(
    const json_parser_t *parser,
    int object,
    const char *name,
    char *output,
    size_t capacity,
    size_t minimum,
    size_t maximum
)
{
    int token = -1;
    if (required_token(parser, object, name, &token) != AINEKIO_DECODE_OK) {
        return AINEKIO_DECODE_MISSING;
    }
    size_t length = 0U;
    if (!token_string_copy(parser, token, output, capacity, &length)) {
        return AINEKIO_DECODE_TYPE;
    }
    return length >= minimum && length <= maximum ? AINEKIO_DECODE_OK
                                                   : AINEKIO_DECODE_RANGE;
}

static ainekio_decode_result_t required_integer(
    const json_parser_t *parser,
    int object,
    const char *name,
    int64_t minimum,
    int64_t maximum,
    int64_t *output
)
{
    int token = -1;
    if (required_token(parser, object, name, &token) != AINEKIO_DECODE_OK) {
        return AINEKIO_DECODE_MISSING;
    }
    if (!token_integer(parser, token, output)) {
        return AINEKIO_DECODE_TYPE;
    }
    return *output >= minimum && *output <= maximum ? AINEKIO_DECODE_OK
                                                     : AINEKIO_DECODE_RANGE;
}

static ainekio_decode_result_t required_number(
    const json_parser_t *parser,
    int object,
    const char *name,
    float *output
)
{
    int token = -1;
    if (required_token(parser, object, name, &token) != AINEKIO_DECODE_OK) {
        return AINEKIO_DECODE_MISSING;
    }
    return token_number(parser, token, output) ? AINEKIO_DECODE_OK : AINEKIO_DECODE_TYPE;
}

static ainekio_decode_result_t required_numbers(const json_parser_t *parser,int object,
    const char *name,float *out,unsigned count)
{
    int array=-1;
    ainekio_decode_result_t result=required_token(parser,object,name,&array);
    if(result!=AINEKIO_DECODE_OK)return result;
    if(parser->tokens[array].type!=JSON_TOKEN_ARRAY || parser->tokens[array].children!=count)
        return AINEKIO_DECODE_RANGE;
    for(unsigned i=0;i<count;i++)
        if(!token_number(parser,array_get(parser,array,i),&out[i]))return AINEKIO_DECODE_TYPE;
    return AINEKIO_DECODE_OK;
}

static ainekio_decode_result_t required_int16_array(const json_parser_t *parser,
    int object, const char *name, int16_t *out, unsigned count, int64_t lo, int64_t hi)
{
    int array = -1;
    ainekio_decode_result_t result = required_token(parser, object, name, &array);
    if (result != AINEKIO_DECODE_OK) return result;
    if (parser->tokens[array].type != JSON_TOKEN_ARRAY) return AINEKIO_DECODE_TYPE;
    if (parser->tokens[array].children != count) return AINEKIO_DECODE_RANGE;
    for (unsigned i = 0; i < count; ++i) {
        int64_t v = 0;
        if (!token_integer(parser, array_get(parser, array, (uint16_t)i), &v))
            return AINEKIO_DECODE_TYPE;
        if (v < lo || v > hi) return AINEKIO_DECODE_RANGE;
        out[i] = (int16_t)v;
    }
    return AINEKIO_DECODE_OK;
}

static ainekio_decode_result_t required_boolean(
    const json_parser_t *parser,
    int object,
    const char *name,
    bool *output
)
{
    int token = -1;
    if (required_token(parser, object, name, &token) != AINEKIO_DECODE_OK) {
        return AINEKIO_DECODE_MISSING;
    }
    return token_boolean(parser, token, output) ? AINEKIO_DECODE_OK : AINEKIO_DECODE_TYPE;
}

static ainekio_decode_result_t optional_boolean(
    const json_parser_t *parser,
    int object,
    const char *name,
    bool default_value,
    bool *output
)
{
    const int token = object_get(parser, object, name);
    if (token < 0) {
        *output = default_value;
        return AINEKIO_DECODE_OK;
    }
    return token_boolean(parser, token, output) ? AINEKIO_DECODE_OK
                                                : AINEKIO_DECODE_TYPE;
}

static bool string_in(const char *value, const char *const *allowed, size_t count)
{
    for (size_t index = 0U; index < count; ++index) {
        if (strcmp(value, allowed[index]) == 0) {
            return true;
        }
    }
    return false;
}

static ainekio_decode_result_t sequence(
    const json_parser_t *parser,
    int root,
    ainekio_control_message_t *message
)
{
    int64_t value = 0;
    const ainekio_decode_result_t result = required_integer(
        parser,
        root,
        "seq",
        1,
        AINEKIO_MAX_SEQUENCE,
        &value
    );
    if (result == AINEKIO_DECODE_OK) {
        message->has_sequence = true;
        message->sequence = (uint32_t)value;
        message->command.sequence = (uint32_t)value;
        if (object_get(parser, root, "epoch") >= 0) {
            int64_t epoch = 0;
            const ainekio_decode_result_t r = required_integer(parser, root, "epoch", 0, UINT32_MAX, &epoch);
            if (r != AINEKIO_DECODE_OK) return r;
            message->has_epoch = true;
            message->epoch = (uint32_t)epoch;
        }
        if (object_get(parser, root, "deadline_ms") >= 0) {
            int64_t deadline = 0;
            const ainekio_decode_result_t r = required_integer(parser, root, "deadline_ms", 0, INT64_C(9007199254740991), &deadline);
            if (r != AINEKIO_DECODE_OK) return r;
            message->has_deadline = true;
            message->deadline_ms = (uint64_t)deadline;
        }
    }
    return result;
}

static ainekio_decode_result_t no_sequence(const json_parser_t *parser, int root)
{
    return object_get(parser, root, "seq") < 0 ? AINEKIO_DECODE_OK
                                                : AINEKIO_DECODE_VALUE;
}

static ainekio_decode_result_t asset_string(
    const json_parser_t *parser,
    int root,
    const char *field,
    char output[AINEKIO_ASSET_NAME_MAX + 1U]
)
{
    const ainekio_decode_result_t result = required_string(
        parser,
        root,
        field,
        output,
        AINEKIO_ASSET_NAME_MAX + 1U,
        1U,
        AINEKIO_ASSET_NAME_MAX
    );
    return result == AINEKIO_DECODE_OK && !ainekio_asset_name_valid(output)
               ? AINEKIO_DECODE_VALUE
               : result;
}

static ainekio_decode_result_t decode_intent(
    const json_parser_t *parser,
    int root,
    ainekio_control_message_t *message
)
{
    char name[16];
    ainekio_decode_result_t result = sequence(parser, root, message);
    if (result != AINEKIO_DECODE_OK) {
        return result;
    }
    result = required_string(parser, root, "name", name, sizeof(name), 1U, 15U);
    if (result != AINEKIO_DECODE_OK) {
        return result;
    }
    message->has_command = true;
    message->command.kind = AINEKIO_COMMAND_INTENT;
    ainekio_intent_t *intent = &message->command.data.intent;
    if (object_get(parser, root, "playback_rate") >= 0) {
        if (strcmp(name, "sit") && strcmp(name, "stand") && strcmp(name, "emote"))
            return AINEKIO_DECODE_VALUE;
        float rate;
        result = required_number(parser, root, "playback_rate", &rate);
        if (result != AINEKIO_DECODE_OK) return result;
        if (rate <= 0.F) return AINEKIO_DECODE_RANGE;
        intent->playback_rate = rate;
    }
    if (strcmp(name, "sit") == 0) {
        intent->kind = AINEKIO_INTENT_SIT;
    } else if (strcmp(name, "stand") == 0) {
        intent->kind = AINEKIO_INTENT_STAND;
    } else if (strcmp(name, "neutral") == 0) {
        intent->kind = AINEKIO_INTENT_NEUTRAL;
    } else if (strcmp(name, "look") == 0) {
        int64_t yaw = 0;
        int64_t pitch = 0;
        int64_t duration = 400;
        intent->kind = AINEKIO_INTENT_LOOK;
        result = required_integer(parser, root, "yaw", -90, 90, &yaw);
        if (result == AINEKIO_DECODE_OK) {
            result = required_integer(parser, root, "pitch", -45, 45, &pitch);
        }
        const int duration_token = object_get(parser, root, "ms");
        if (result == AINEKIO_DECODE_OK && duration_token >= 0) {
            if (!token_integer(parser, duration_token, &duration)) {
                result = AINEKIO_DECODE_TYPE;
            } else if (duration < 100 || duration > 5000) {
                result = AINEKIO_DECODE_RANGE;
            }
        }
        intent->data.look.yaw = (int16_t)yaw;
        intent->data.look.pitch = (int16_t)pitch;
        intent->data.look.duration_ms = (uint16_t)duration;
        return result;
    } else if (strcmp(name, "walk") == 0) {
        static const char *const directions[] = {"fwd", "back", "turn_l", "turn_r", "side_l", "side_r"};
        char direction[8];
        int64_t steps = 0;
        intent->kind = AINEKIO_INTENT_WALK;
        result = required_string(parser, root, "dir", direction, sizeof(direction), 1U, 7U);
        if (result == AINEKIO_DECODE_OK &&
            !string_in(direction, directions, sizeof(directions) / sizeof(directions[0]))) {
            result = AINEKIO_DECODE_VALUE;
        }
        if (result == AINEKIO_DECODE_OK) {
            result = required_integer(parser, root, "steps", 0, 10, &steps);
        }
        if (result != AINEKIO_DECODE_OK) return result;
        for (uint8_t index = 0U; index < 6U; ++index) {
            if (strcmp(direction, directions[index]) == 0) {
                intent->data.walk.direction = (ainekio_walk_direction_t)index;
            }
        }
        intent->data.walk.steps = (uint8_t)steps;
        if (object_get(parser, root, "gait") >= 0) {
            char gait[8];
            result = required_string(parser, root, "gait", gait, sizeof(gait), 1U, 7U);
            if (result != AINEKIO_DECODE_OK) return result;
            if (strcmp(gait, "walk") != 0 && strcmp(gait, "crawl") != 0 && strcmp(gait, "run") != 0 && strcmp(gait, "crab") != 0) return AINEKIO_DECODE_VALUE;
            intent->data.walk.gait = strcmp(gait, "crab") == 0 ? AINEKIO_GAIT_CRAB : strcmp(gait, "run") == 0 ? AINEKIO_GAIT_RUN :
                strcmp(gait, "crawl") == 0 ? AINEKIO_GAIT_CRAWL : AINEKIO_GAIT_WALK;
        }
        if (intent->data.walk.direction >= AINEKIO_WALK_SIDE_LEFT && intent->data.walk.gait != AINEKIO_GAIT_CRAB) return AINEKIO_DECODE_VALUE;
        const bool auto_speed = object_get(parser, root, "speed") >= 0;
        const bool stride = object_get(parser, root, "stride") >= 0;
        const bool rate = object_get(parser, root, "rate") >= 0;
        const bool update = object_get(parser, root, "update") >= 0;
        if (object_get(parser, root, "speed_percent") >= 0 || object_get(parser, root, "stride_percent") >= 0 ||
            object_get(parser, root, "motion_rate") >= 0) return AINEKIO_DECODE_VALUE;
        if ((auto_speed && (stride || rate)) || stride != rate ||
            (update && !auto_speed && !stride)) return AINEKIO_DECODE_VALUE;
        if (auto_speed) {
            intent->data.walk.controls = 1;
            result = required_number(parser, root, "speed", &intent->data.walk.speed_percent);
            if (result == AINEKIO_DECODE_OK && (intent->data.walk.speed_percent < 0 || intent->data.walk.speed_percent > ((intent->data.walk.gait == AINEKIO_GAIT_CRAWL || intent->data.walk.gait == AINEKIO_GAIT_CRAB) ? 100 : 200))) result = AINEKIO_DECODE_RANGE;
        } else if (stride) {
            intent->data.walk.controls = 2;
            result = required_number(parser, root, "stride", &intent->data.walk.stride_percent);
            if (result == AINEKIO_DECODE_OK) result = required_number(parser, root, "rate", &intent->data.walk.motion_rate);
            if (result == AINEKIO_DECODE_OK && (intent->data.walk.stride_percent < 1 || intent->data.walk.stride_percent > 100 ||
                intent->data.walk.motion_rate < .25F || intent->data.walk.motion_rate > 3)) result = AINEKIO_DECODE_RANGE;
        }
        if (result == AINEKIO_DECODE_OK && (object_get(parser, root, "forward") >= 0 || object_get(parser, root, "turn") >= 0 || object_get(parser, root, "lateral") >= 0)) {
            intent->data.walk.steering = true;
            result = required_number(parser, root, "forward", &intent->data.walk.forward);
            if (result == AINEKIO_DECODE_OK) result = required_number(parser, root, "turn", &intent->data.walk.turn);
            if (result == AINEKIO_DECODE_OK && object_get(parser, root, "lateral") >= 0)
                result = required_number(parser, root, "lateral", &intent->data.walk.lateral);
            if (result == AINEKIO_DECODE_OK && fabsf(intent->data.walk.lateral) > 100.F) result = AINEKIO_DECODE_RANGE;
            if (result == AINEKIO_DECODE_OK && (fabsf(intent->data.walk.forward) > 100.F || fabsf(intent->data.walk.turn) > 100.F)) result = AINEKIO_DECODE_RANGE;
        }
        if (result == AINEKIO_DECODE_OK && update) {
            int64_t seq = 0;
            result = required_integer(parser, root, "update", 1, AINEKIO_MAX_SEQUENCE, &seq);
            intent->data.walk.update_sequence = (uint32_t)seq;
        }
        if(result==AINEKIO_DECODE_OK && object_get(parser,root,"source")>=0) {
            char source[8];
            result=required_string(parser,root,"source",source,sizeof source,4U,6U);
            if(result!=AINEKIO_DECODE_OK)return result;
            if(strcmp(source,"native") && strcmp(source,"host"))return AINEKIO_DECODE_VALUE;
            intent->data.walk.host_nominal=!strcmp(source,"host");
        }
        if(result==AINEKIO_DECODE_OK && intent->data.walk.host_nominal) {
            if(intent->data.walk.steps)return AINEKIO_DECODE_VALUE;
            if(update && (object_get(parser,root,"geometry")>=0 || object_get(parser,root,"reference_cd")>=0))
                return AINEKIO_DECODE_VALUE;
            result=required_numbers(parser,root,"twist",intent->data.walk.twist,3);
            if(!update && result==AINEKIO_DECODE_OK)
                result=required_string(parser,root,"geometry",intent->data.walk.geometry,
                    sizeof intent->data.walk.geometry,1U,AINEKIO_WALK_GEOMETRY_BYTES-1U);
            if(!update && result==AINEKIO_DECODE_OK)
                result=required_numbers(parser,root,"reference_cd",intent->data.walk.reference_cd,12);
        } else if(object_get(parser,root,"twist")>=0 || object_get(parser,root,"reference_cd")>=0 ||
                  object_get(parser,root,"geometry")>=0)return AINEKIO_DECODE_VALUE;
        return result;
    } else if (strcmp(name, "emote") == 0) {
        intent->kind = AINEKIO_INTENT_EMOTE;
        return asset_string(parser, root, "asset", intent->data.asset);
    } else if (strcmp(name, "face") == 0) {
        intent->kind = AINEKIO_INTENT_FACE;
        ainekio_face_selection_t *face = &intent->data.face;
        const bool has_expr = object_get(parser, root, "expr") >= 0;
        const bool has_token = object_get(parser, root, "token") >= 0;
        const bool has_if_token = object_get(parser, root, "if_token") >= 0;
        const bool has_timeout = object_get(parser, root, "timeout_ms") >= 0;
        const bool has_background = object_get(parser, root, "background") >= 0;
        const bool has_style = object_get(parser, root, "style") >= 0;
        const int hue_tok = object_get(parser, root, "hue_deg");
        const bool has_hue = hue_tok >= 0;
        const bool has_tint_all = object_get(parser, root, "tint_all") >= 0;
        const bool has_save = object_get(parser, root, "save") >= 0;
        const bool has_theme = has_style || has_hue || has_tint_all;

        ainekio_decode_result_t result = optional_boolean(parser, root, "release", false, &face->release);
        if (result != AINEKIO_DECODE_OK) return result;
        if (face->release && (has_theme || has_save)) return AINEKIO_DECODE_VALUE;
        if (!face->release && !has_expr) {
            if (!has_theme || has_token || has_if_token || has_timeout || has_background)
                return AINEKIO_DECODE_MISSING;
        }
        if (has_save && !has_theme) return AINEKIO_DECODE_VALUE;

        result = optional_boolean(parser, root, "background", false, &face->background);
        if (result == AINEKIO_DECODE_OK && has_expr)
            result = asset_string(parser, root, "expr", face->expression);
        if (result == AINEKIO_DECODE_OK && (face->release || has_token))
            result = asset_string(parser, root, "token", face->token);
        if (result == AINEKIO_DECODE_OK && has_if_token)
            result = asset_string(parser, root, "if_token", face->if_token);
        if (result == AINEKIO_DECODE_OK && has_timeout) {
            int64_t timeout = 0;
            result = required_integer(parser, root, "timeout_ms", 0, UINT32_MAX, &timeout);
            face->timeout_ms = (uint32_t)timeout;
        }
        if (result == AINEKIO_DECODE_OK && has_style) {
            static const char *const style_names[AINEKIO_PROTOCOL_FACE_STYLE_COUNT] = {
                "visor", "cyclops", "retro_oled", "mecha_slit", "aperture"
            };
            char style_str[16];
            result = required_string(parser, root, "style", style_str, sizeof(style_str), 1U, 15U);
            if (result == AINEKIO_DECODE_OK) {
                unsigned s = 0;
                while (s < AINEKIO_PROTOCOL_FACE_STYLE_COUNT && strcmp(style_str, style_names[s]) != 0) ++s;
                if (s == AINEKIO_PROTOCOL_FACE_STYLE_COUNT) result = AINEKIO_DECODE_VALUE;
                else {
                    face->has_style = true;
                    face->style = (uint8_t)s;
                }
            }
        }
        if (result == AINEKIO_DECODE_OK && has_hue) {
            if (parser->tokens[hue_tok].type == JSON_TOKEN_STRING) {
                if (!token_string_equal(parser, hue_tok, "auto")) result = AINEKIO_DECODE_VALUE;
                else {
                    face->has_hue_deg = true;
                    face->hue_deg = -1;
                }
            } else {
                int64_t hue = -1;
                result = required_integer(parser, root, "hue_deg", -1, 359, &hue);
                if (result == AINEKIO_DECODE_OK) {
                    face->has_hue_deg = true;
                    face->hue_deg = (int16_t)hue;
                }
            }
        }
        if (result == AINEKIO_DECODE_OK && has_tint_all) {
            result = required_boolean(parser, root, "tint_all", &face->tint_all);
            if (result == AINEKIO_DECODE_OK) face->has_tint_all = true;
        }
        if (result == AINEKIO_DECODE_OK && has_theme) {
            result = optional_boolean(parser, root, "save", true, &face->save_theme);
        }
        return result;
    } else if (strcmp(name, "say") == 0) {
        intent->kind = AINEKIO_INTENT_SAY;
        return asset_string(parser, root, "asset", intent->data.asset);
    } else {
        return AINEKIO_DECODE_UNKNOWN;
    }
    return AINEKIO_DECODE_OK;
}

static ainekio_decode_result_t decode_simple_command(
    const json_parser_t *parser,
    int root,
    ainekio_control_message_t *message,
    ainekio_command_kind_t kind
)
{
    const ainekio_decode_result_t result = sequence(parser, root, message);
    if (result == AINEKIO_DECODE_OK) {
        message->has_command = true;
        message->command.kind = kind;
    }
    return result;
}

static ainekio_decode_result_t decode_stop(
    const json_parser_t *parser,
    int root,
    ainekio_control_message_t *message
)
{
    ainekio_decode_result_t result =
        decode_simple_command(parser, root, message, AINEKIO_COMMAND_STOP);
    if (result == AINEKIO_DECODE_OK) {
        result = optional_boolean(
            parser,
            root,
            "detach",
            false,
            &message->command.data.stop.detach
        );
    }
    return result;
}

static ainekio_decode_result_t decode_motion_plan(
    const json_parser_t *parser,
    int root,
    ainekio_control_message_t *message
)
{
    ainekio_decode_result_t result =
        decode_simple_command(parser, root, message, AINEKIO_COMMAND_MOTION_PLAN);
    int64_t joint_map = 0;
    if (result == AINEKIO_DECODE_OK) {
        result = required_integer(
            parser,
            root,
            "map",
            AINEKIO_JOINT_MAP_VERSION,
            AINEKIO_V2_JOINT_MAP_VERSION,
            &joint_map
        );
    }
    if(result!=AINEKIO_DECODE_OK)return result;
    ainekio_motion_plan_t *plan=&message->command.data.motion_plan;
    plan->joint_map_version=(uint8_t)joint_map;
    const bool v2=joint_map==AINEKIO_V2_JOINT_MAP_VERSION;
    const int control=object_get(parser,root,"control");
    if(control>=0) {
        char mode[16];
        result=required_string(parser,root,"control",mode,sizeof(mode),7U,10U);
        if(result!=AINEKIO_DECODE_OK)return result;
        if(!strcmp(mode,"trajectory")) {
            if(!v2)return AINEKIO_DECODE_VALUE;
            result=required_string(parser,root,"trajectory",plan->trajectory_token,
                sizeof(plan->trajectory_token),1U,AINEKIO_ASSET_NAME_MAX);
            if(result!=AINEKIO_DECODE_OK)return result;
            char end[8];result=required_string(parser,root,"end",end,sizeof(end),4U,4U);
            if(result!=AINEKIO_DECODE_OK)return result;
            if(strcmp(end,"hold"))return AINEKIO_DECODE_VALUE;
            plan->end=AINEKIO_MOTION_PLAN_END_HOLD;
            return AINEKIO_DECODE_OK;
        }
        if(strcmp(mode,"targets"))return AINEKIO_DECODE_VALUE;
        plan->target_control=true;
    }
    int frames=-1;
    result=required_token(parser,root,"frames",&frames);
    if(result!=AINEKIO_DECODE_OK)return result;
    if(parser->tokens[frames].type!=JSON_TOKEN_ARRAY || parser->tokens[frames].children<1U ||
       parser->tokens[frames].children>AINEKIO_MOTION_PLAN_MAX_FRAMES)return AINEKIO_DECODE_RANGE;
    plan->frame_count=(uint8_t)parser->tokens[frames].children;
    const unsigned joints = v2 ? AINEKIO_MOTION_PLAN_JOINT_CAPACITY : AINEKIO_SERVO_COUNT;
    uint64_t total_duration_ms = 0U;
    for (uint8_t frame_index = 0U; frame_index < plan->frame_count; ++frame_index) {
        const int frame = array_get(parser, frames, frame_index);
        if (frame < 0 || parser->tokens[frame].type != JSON_TOKEN_ARRAY ||
            parser->tokens[frame].children != 2U) {
            return AINEKIO_DECODE_TYPE;
        }
        int64_t duration_ms = 0;
        if (!token_integer(parser, array_get(parser, frame, 0U), &duration_ms)) {
            return AINEKIO_DECODE_TYPE;
        }
        const bool signed_targets = v2 || plan->target_control;
        if (duration_ms < (signed_targets ? 1 : AINEKIO_MOTION_PLAN_MIN_FRAME_MS) ||
            duration_ms > (signed_targets ? UINT32_MAX : AINEKIO_MOTION_PLAN_MAX_FRAME_MS)) {
            return AINEKIO_DECODE_RANGE;
        }
        total_duration_ms += (uint32_t)duration_ms;
        if (!signed_targets && total_duration_ms > AINEKIO_MOTION_PLAN_MAX_TOTAL_MS) {
            return AINEKIO_DECODE_RANGE;
        }

        const int targets = array_get(parser, frame, 1U);
        if (targets < 0 || parser->tokens[targets].type != JSON_TOKEN_ARRAY ||
            parser->tokens[targets].children != joints) {
            return AINEKIO_DECODE_RANGE;
        }
        ainekio_motion_plan_frame_t *output_frame = &plan->frames[frame_index];
        if (plan->target_control) output_frame->speed_cd_s = (uint32_t)duration_ms;
        else output_frame->duration_ms = (uint32_t)duration_ms;
        for (uint8_t joint_id = 0U; joint_id < joints; ++joint_id) {
            int64_t centidegrees = 0;
            if (!token_integer(parser, array_get(parser, targets, joint_id), &centidegrees)) {
                return AINEKIO_DECODE_TYPE;
            }
            if (centidegrees < (signed_targets ? INT32_MIN : 0) ||
                centidegrees > (signed_targets ? INT32_MAX : AINEKIO_MOTION_PLAN_MAX_CENTIDEGREES)) {
                return AINEKIO_DECODE_RANGE;
            }
            output_frame->targets[joint_id] = (int32_t)centidegrees;
        }
    }
    plan->total_duration_ms = plan->target_control ? 0U : total_duration_ms;

    char end[8];
    result = required_string(parser, root, "end", end, sizeof(end), 4U, 7U);
    if (result != AINEKIO_DECODE_OK) {
        return result;
    }
    if (strcmp(end, "hold") == 0) {
        plan->end = AINEKIO_MOTION_PLAN_END_HOLD;
    } else if (strcmp(end, "stand") == 0) {
        plan->end = AINEKIO_MOTION_PLAN_END_STAND;
    } else if (strcmp(end, "neutral") == 0) {
        plan->end = AINEKIO_MOTION_PLAN_END_NEUTRAL;
    } else {
        return AINEKIO_DECODE_VALUE;
    }
    return AINEKIO_DECODE_OK;
}

static ainekio_decode_result_t decode_tts(
    const json_parser_t *parser,
    int root,
    ainekio_control_message_t *message
)
{
    char operation[8];
    ainekio_decode_result_t result =
        decode_simple_command(parser, root, message, AINEKIO_COMMAND_TTS);
    if (result == AINEKIO_DECODE_OK) {
        result = required_string(parser, root, "op", operation, sizeof(operation), 1U, 7U);
    }
    if (result != AINEKIO_DECODE_OK) {
        return result;
    }
    if (strcmp(operation, "start") == 0) {
        message->command.data.tts_operation = AINEKIO_TTS_START;
    } else if (strcmp(operation, "end") == 0) {
        message->command.data.tts_operation = AINEKIO_TTS_END;
    } else if (strcmp(operation, "cancel") == 0) {
        message->command.data.tts_operation = AINEKIO_TTS_CANCEL;
    } else {
        return AINEKIO_DECODE_VALUE;
    }
    return AINEKIO_DECODE_OK;
}

static ainekio_decode_result_t decode_camera(
    const json_parser_t *parser,
    int root,
    ainekio_control_message_t *message
)
{
    char resolution[8];
    int64_t fps = 0;
    ainekio_decode_result_t result =
        decode_simple_command(parser, root, message, AINEKIO_COMMAND_CAMERA);
    if (result == AINEKIO_DECODE_OK) {
        result = required_boolean(parser, root, "on", &message->command.data.camera.enabled);
    }
    if (result == AINEKIO_DECODE_OK) {
        result = required_integer(parser, root, "fps", 0, 15, &fps);
    }
    if (result == AINEKIO_DECODE_OK) {
        result = required_string(parser, root, "res", resolution, sizeof(resolution), 3U, 4U);
    }
    if (result != AINEKIO_DECODE_OK) {
        return result;
    }
    if (strcmp(resolution, "QVGA") == 0) {
        message->command.data.camera.resolution = AINEKIO_CAMERA_QVGA;
    } else if (strcmp(resolution, "VGA") == 0) {
        message->command.data.camera.resolution = AINEKIO_CAMERA_VGA;
    } else if (strcmp(resolution, "XGA") == 0) {
        message->command.data.camera.resolution = AINEKIO_CAMERA_XGA;
    } else if (strcmp(resolution, "960P") == 0) {
        message->command.data.camera.resolution = AINEKIO_CAMERA_960P;
    } else if (strcmp(resolution, "FHD") == 0) {
        message->command.data.camera.resolution = AINEKIO_CAMERA_FHD;
    } else {
        return AINEKIO_DECODE_VALUE;
    }
    message->command.data.camera.fps = (uint8_t)fps;
    if (object_get(parser, root, "max_exposure_us") >= 0) {
        int64_t ceiling;
        result = required_integer(parser, root, "max_exposure_us", 0, UINT32_MAX, &ceiling);
        if (result != AINEKIO_DECODE_OK) return result;
        message->command.data.camera.has_max_exposure_us = true;
        message->command.data.camera.max_exposure_us = (uint32_t)ceiling;
    }
    if (object_get(parser, root, "exposure_us") >= 0 || object_get(parser, root, "gain_x16") >= 0 ||
        object_get(parser, root, "jpeg_quality") >= 0) {
        int64_t exposure, gain, quality;
        result = required_integer(parser, root, "exposure_us", 0, 1000000, &exposure);
        if (result == AINEKIO_DECODE_OK) result = required_integer(parser, root, "gain_x16", 0, 1023, &gain);
        if (result == AINEKIO_DECODE_OK) result = required_integer(parser, root, "jpeg_quality", 1, 100, &quality);
        if (result != AINEKIO_DECODE_OK) return result;
        if ((exposure && exposure < 100) || (gain && gain < 16)) return AINEKIO_DECODE_VALUE;
        message->command.data.camera.has_controls = true;
        message->command.data.camera.controls = (ainekio_camera_controls_t){(uint32_t)exposure, (uint16_t)gain, (uint8_t)quality};
    }
    if (object_get(parser, root, "snapshot_res") >= 0) {
        result = required_string(parser, root, "snapshot_res", resolution, sizeof(resolution), 3U, 4U);
        if (result != AINEKIO_DECODE_OK) return result;
        if (strcmp(resolution, "QVGA") == 0) {
            message->command.data.camera.snapshot_resolution = AINEKIO_CAMERA_QVGA;
        } else if (strcmp(resolution, "VGA") == 0) {
            message->command.data.camera.snapshot_resolution = AINEKIO_CAMERA_VGA;
        } else if (strcmp(resolution, "XGA") == 0) {
            message->command.data.camera.snapshot_resolution = AINEKIO_CAMERA_XGA;
        } else if (strcmp(resolution, "960P") == 0) {
            message->command.data.camera.snapshot_resolution = AINEKIO_CAMERA_960P;
        } else if (strcmp(resolution, "FHD") == 0) {
            message->command.data.camera.snapshot_resolution = AINEKIO_CAMERA_FHD;
        } else if (strcmp(resolution, "AUTO") == 0) {
            message->command.data.camera.snapshot_resolution = AINEKIO_CAMERA_AUTO;
        } else {
            return AINEKIO_DECODE_VALUE;
        }
        message->command.data.camera.has_snapshot_resolution = true;
    }
    return AINEKIO_DECODE_OK;
}

static ainekio_decode_result_t decode_microphone(
    const json_parser_t *parser,
    int root,
    ainekio_control_message_t *message
)
{
    char gate[8];
    ainekio_decode_result_t result =
        decode_simple_command(parser, root, message, AINEKIO_COMMAND_MICROPHONE);
    if (result == AINEKIO_DECODE_OK) {
        result = required_boolean(parser, root, "on", &message->command.data.microphone.enabled);
    }
    if (result == AINEKIO_DECODE_OK) {
        result = required_string(parser, root, "gate", gate, sizeof(gate), 3U, 4U);
    }
    if (result != AINEKIO_DECODE_OK) {
        return result;
    }
    if (strcmp(gate, "open") == 0) {
        message->command.data.microphone.gate = AINEKIO_MIC_GATE_OPEN;
    } else if (strcmp(gate, "vad") == 0) {
        message->command.data.microphone.gate = AINEKIO_MIC_GATE_VAD;
    } else if (strcmp(gate, "wake") == 0) {
        message->command.data.microphone.gate = AINEKIO_MIC_GATE_WAKE;
    } else {
        return AINEKIO_DECODE_VALUE;
    }
    if (object_get(parser, root, "gain_db") >= 0) {
        int64_t gain;
        result = required_integer(parser, root, "gain_db", 0, 42, &gain);
        if (result != AINEKIO_DECODE_OK) return result;
        if (gain % 6 != 0) return AINEKIO_DECODE_RANGE;
        message->command.data.microphone.has_gain_db = true;
        message->command.data.microphone.gain_db = (uint8_t)gain;
    }
    ainekio_speech_settings_t *speech = &message->command.data.microphone.speech;
    if (object_get(parser, root, "vad_mode") >= 0) {
        int64_t mode;
        result = required_integer(parser, root, "vad_mode", 0, 4, &mode);
        if (result != AINEKIO_DECODE_OK) return result;
        speech->has_vad_mode = true; speech->vad_mode = (uint8_t)mode;
    }
    const char *fields[] = {"silence_ms", "max_recording_ms"};
    for (unsigned i=0; i<2; ++i) if (object_get(parser, root, fields[i]) >= 0) {
        int64_t duration;
        result = required_integer(parser, root, fields[i], 20, 15000, &duration);
        if (result != AINEKIO_DECODE_OK) return result;
        if (duration % 20) return AINEKIO_DECODE_RANGE;
        if (i==0) { speech->has_silence_ms=true; speech->silence_ms=(uint16_t)duration; }
        else { speech->has_max_recording_ms=true; speech->max_recording_ms=(uint16_t)duration; }
    }
    return AINEKIO_DECODE_OK;
}

static ainekio_decode_result_t decode_wake_config(
    const json_parser_t *parser,
    int root,
    ainekio_control_message_t *message
)
{
    ainekio_decode_result_t result =
        decode_simple_command(parser, root, message, AINEKIO_COMMAND_WAKE_CONFIG);
    if (result == AINEKIO_DECODE_OK) {
        result = required_boolean(parser, root, "enabled", &message->command.data.wake.enabled);
    }
    if (result == AINEKIO_DECODE_OK) {
        result = asset_string(parser, root, "model", message->command.data.wake.model);
    }
    if (result == AINEKIO_DECODE_OK && object_get(parser, root, "threshold") >= 0) {
        result = required_number(parser, root, "threshold", &message->command.data.wake.threshold);
        if (result != AINEKIO_DECODE_OK) return result;
        if (message->command.data.wake.threshold < 0.F || message->command.data.wake.threshold > 1.F)
            return AINEKIO_DECODE_RANGE;
        message->command.data.wake.has_threshold = true;
    }
    return result;
}

static ainekio_decode_result_t decode_profile(
    const json_parser_t *parser,
    int root,
    ainekio_control_message_t *message
)
{
    char profile[8];
    ainekio_decode_result_t result =
        decode_simple_command(parser, root, message, AINEKIO_COMMAND_PROFILE);
    if (result == AINEKIO_DECODE_OK) {
        result = required_string(parser, root, "name", profile, sizeof(profile), 4U, 6U);
    }
    if (result != AINEKIO_DECODE_OK) {
        return result;
    }
    if (strcmp(profile, "home") == 0) {
        message->command.data.profile = AINEKIO_PROFILE_HOME;
    } else if (strcmp(profile, "tether") == 0) {
        message->command.data.profile = AINEKIO_PROFILE_TETHER;
    } else {
        return AINEKIO_DECODE_VALUE;
    }
    return AINEKIO_DECODE_OK;
}

static ainekio_decode_result_t decode_state(
    const json_parser_t *parser,
    int root,
    ainekio_control_message_t *message
)
{
    char state[8];
    ainekio_decode_result_t result =
        decode_simple_command(parser, root, message, AINEKIO_COMMAND_STATE);
    if (result == AINEKIO_DECODE_OK) {
        result = required_string(parser, root, "name", state, sizeof(state), 4U, 5U);
    }
    if (result != AINEKIO_DECODE_OK) {
        return result;
    }
    if (strcmp(state, "idle") == 0) {
        message->command.data.state.request = AINEKIO_STATE_REQUEST_IDLE;
    } else if (strcmp(state, "doze") == 0) {
        message->command.data.state.request = AINEKIO_STATE_REQUEST_DOZE;
    } else if (strcmp(state, "sleep") == 0) {
        int64_t sleep_seconds = 0;
        result = required_integer(parser, root, "sleep_s", 60, 86400, &sleep_seconds);
        message->command.data.state.request = AINEKIO_STATE_REQUEST_SLEEP;
        message->command.data.state.sleep_seconds = (uint32_t)sleep_seconds;
    } else {
        result = AINEKIO_DECODE_VALUE;
    }
    return result;
}

static ainekio_decode_result_t decode_mode(
    const json_parser_t *parser,
    int root,
    ainekio_control_message_t *message
)
{
    char mode[10];
    ainekio_decode_result_t result =
        decode_simple_command(parser, root, message, AINEKIO_COMMAND_MODE);
    if (result == AINEKIO_DECODE_OK) {
        result = required_string(parser, root, "name", mode, sizeof(mode), 6U, 9U);
    }
    if (result != AINEKIO_DECODE_OK) {
        return result;
    }
    if (strcmp(mode, "calibrate") == 0) {
        message->command.data.mode = AINEKIO_MODE_CALIBRATE;
    } else if (strcmp(mode, "normal") == 0) {
        message->command.data.mode = AINEKIO_MODE_NORMAL;
    } else {
        return AINEKIO_DECODE_VALUE;
    }
    return AINEKIO_DECODE_OK;
}

static ainekio_decode_result_t decode_servo(
    const json_parser_t *parser,
    int root,
    ainekio_control_message_t *message
)
{
    int64_t id = 0;
    int64_t duration = 0;
    ainekio_decode_result_t result =
        decode_simple_command(parser, root, message, AINEKIO_COMMAND_SERVO);
    if (result == AINEKIO_DECODE_OK) {
        result = required_integer(parser, root, "id", 0, 7, &id);
    }
    if (result == AINEKIO_DECODE_OK) {
        result = required_number(parser, root, "deg", &message->command.data.servo.degrees);
    }
    if (result == AINEKIO_DECODE_OK) {
        result = required_integer(parser, root, "ms", 0, 5000, &duration);
    }
    message->command.data.servo.id = (uint8_t)id;
    message->command.data.servo.duration_ms = (uint16_t)duration;
    return result;
}

static ainekio_decode_result_t decode_limits(
    const json_parser_t *parser,
    int root,
    ainekio_control_message_t *message
)
{
    int64_t id = 0;
    ainekio_decode_result_t result =
        decode_simple_command(parser, root, message, AINEKIO_COMMAND_LIMITS);
    if (result == AINEKIO_DECODE_OK) {
        result = required_integer(parser, root, "id", 0, 7, &id);
    }
    if (result == AINEKIO_DECODE_OK) {
        result = required_number(parser, root, "min", &message->command.data.limits.minimum);
    }
    if (result == AINEKIO_DECODE_OK) {
        result = required_number(parser, root, "max", &message->command.data.limits.maximum);
    }
    if (result == AINEKIO_DECODE_OK) {
        result = required_boolean(parser, root, "invert", &message->command.data.limits.invert);
    }
    if (result == AINEKIO_DECODE_OK) {
        result = required_number(parser, root, "center", &message->command.data.limits.center);
    }
    message->command.data.limits.id = (uint8_t)id;
    if (result == AINEKIO_DECODE_OK &&
        (message->command.data.limits.minimum > message->command.data.limits.maximum ||
         message->command.data.limits.center < message->command.data.limits.minimum ||
         message->command.data.limits.center > message->command.data.limits.maximum)) {
        result = AINEKIO_DECODE_RANGE;
    }
    return result;
}

static ainekio_decode_result_t decode_pose(
    const json_parser_t *parser,
    int root,
    ainekio_control_message_t *message
)
{
    ainekio_decode_result_t result =
        decode_simple_command(parser, root, message, AINEKIO_COMMAND_POSE_SAVE);
    if (result == AINEKIO_DECODE_OK) {
        result = asset_string(parser, root, "name", message->command.data.pose.name);
    }
    int servos = -1;
    if (result == AINEKIO_DECODE_OK) {
        result = required_token(parser, root, "servos", &servos);
    }
    if (result != AINEKIO_DECODE_OK) {
        return result;
    }
    if (parser->tokens[servos].type != JSON_TOKEN_ARRAY ||
        parser->tokens[servos].children < 1U ||
        parser->tokens[servos].children > AINEKIO_SERVO_COUNT) {
        return AINEKIO_DECODE_TYPE;
    }
    uint8_t seen = 0U;
    message->command.data.pose.count = (uint8_t)parser->tokens[servos].children;
    for (uint8_t index = 0U; index < message->command.data.pose.count; ++index) {
        const int pair = array_get(parser, servos, index);
        if (pair < 0 || parser->tokens[pair].type != JSON_TOKEN_ARRAY ||
            parser->tokens[pair].children != 2U) {
            return AINEKIO_DECODE_TYPE;
        }
        int64_t id = 0;
        float degrees = 0.0F;
        if (!token_integer(parser, array_get(parser, pair, 0U), &id)) {
            return AINEKIO_DECODE_TYPE;
        }
        if (id < 0 || id >= AINEKIO_SERVO_COUNT) {
            return AINEKIO_DECODE_RANGE;
        }
        if (!token_number(parser, array_get(parser, pair, 1U), &degrees)) {
            return AINEKIO_DECODE_TYPE;
        }
        if ((seen & (uint8_t)(1U << id)) != 0U) {
            return AINEKIO_DECODE_VALUE;
        }
        seen |= (uint8_t)(1U << id);
        message->command.data.pose.targets[index] = (ainekio_servo_target_t){
            .id = (uint8_t)id,
            .degrees = degrees,
        };
    }
    return AINEKIO_DECODE_OK;
}

static ainekio_decode_result_t validate_string_enum(
    const json_parser_t *parser,
    int root,
    const char *field,
    const char *const *allowed,
    size_t count
)
{
    char value[JSON_STRING_BUFFER];
    const ainekio_decode_result_t result = required_string(
        parser,
        root,
        field,
        value,
        sizeof(value),
        1U,
        sizeof(value) - 1U
    );
    return result == AINEKIO_DECODE_OK && !string_in(value, allowed, count)
               ? AINEKIO_DECODE_VALUE
               : result;
}

static ainekio_decode_result_t validate_outbound(
    const json_parser_t *parser,
    int root,
    ainekio_control_message_t *message
)
{
    int64_t integer = 0;
    float number = 0.0F;
    bool boolean = false;
    char string[JSON_STRING_BUFFER];
    ainekio_decode_result_t result = AINEKIO_DECODE_OK;
    if (message->kind == AINEKIO_MESSAGE_HELLO) {
        result = no_sequence(parser, root);
        if (result == AINEKIO_DECODE_OK) {
            result = required_integer(parser, root, "ver", 1, 1, &integer);
        }
        if (result == AINEKIO_DECODE_OK) {
            result = required_string(parser, root, "fw", string, sizeof(string), 1U, 32U);
        }
        if (result == AINEKIO_DECODE_OK) {
            result = required_string(parser, root, "id", string, sizeof(string), 1U, 64U);
        }
        if (result == AINEKIO_DECODE_OK) {
            result = required_string(parser, root, "auth", string, sizeof(string), 1U, 128U);
        }
        const int features = object_get(parser, root, "features");
        if (result == AINEKIO_DECODE_OK && features >= 0) {
            if (parser->tokens[features].type != JSON_TOKEN_ARRAY ||
                parser->tokens[features].children > 16U) {
                return AINEKIO_DECODE_RANGE;
            }
            for (uint16_t index = 0U; index < parser->tokens[features].children; ++index) {
                const int feature = array_get(parser, features, index);
                size_t feature_length = 0U;
                char feature_name[33];
                if (!token_string_copy(
                        parser,
                        feature,
                        feature_name,
                        sizeof(feature_name),
                        &feature_length
                    ) ||
                    feature_length < 1U || feature_length > 32U) {
                    return AINEKIO_DECODE_TYPE;
                }
                for (size_t character = 0U; character < feature_length; ++character) {
                    const char value = feature_name[character];
                    if (!((value >= 'a' && value <= 'z') ||
                          (value >= '0' && value <= '9') || value == '_')) {
                        return AINEKIO_DECODE_VALUE;
                    }
                }
                for (uint16_t previous = 0U; previous < index; ++previous) {
                    if (token_string_equal(
                            parser,
                            array_get(parser, features, previous),
                            feature_name
                        )) {
                        return AINEKIO_DECODE_VALUE;
                    }
                }
            }
        }
    } else if (message->kind == AINEKIO_MESSAGE_ACK ||
               message->kind == AINEKIO_MESSAGE_DONE) {
        result = sequence(parser, root, message);
        const int sleep_token = object_get(parser, root, "sleep_s");
        if (result == AINEKIO_DECODE_OK && message->kind == AINEKIO_MESSAGE_ACK &&
            sleep_token >= 0 &&
            (!token_integer(parser, sleep_token, &integer) || integer < 60 || integer > 86400)) {
            result = AINEKIO_DECODE_RANGE;
        }
    } else if (message->kind == AINEKIO_MESSAGE_NAK) {
        static const char *const codes[] = {
            "stale", "mode", "unsafe", "limit", "unknown", "busy",
            "profile", "malformed", "asset_missing",
        };
        result = validate_string_enum(parser, root, "code", codes, sizeof(codes) / sizeof(codes[0]));
        const int code_token = object_get(parser, root, "code");
        const bool malformed = code_token >= 0 && token_string_equal(parser, code_token, "malformed");
        if (result == AINEKIO_DECODE_OK && object_get(parser, root, "seq") >= 0) {
            result = sequence(parser, root, message);
        } else if (result == AINEKIO_DECODE_OK && !malformed) {
            result = AINEKIO_DECODE_MISSING;
        }
        const int msg_token = object_get(parser, root, "msg");
        size_t length = 0U;
        if (result == AINEKIO_DECODE_OK && msg_token >= 0 &&
            (!token_string_copy(parser, msg_token, string, sizeof(string), &length) ||
             length < 1U || length > 160U)) {
            result = AINEKIO_DECODE_RANGE;
        }
    } else if (message->kind == AINEKIO_MESSAGE_CANCELLED) {
        static const char *const codes[] = {"stop", "disconnect", "reconnect", "overflow"};
        result = sequence(parser, root, message);
        if (result == AINEKIO_DECODE_OK) {
            result = validate_string_enum(parser, root, "code", codes, sizeof(codes) / sizeof(codes[0]));
        }
    } else if (message->kind == AINEKIO_MESSAGE_STATUS) {
        static const char *const states[] = {"active", "idle", "dozing", "deep-sleep", "failsafe"};
        result = required_number(parser, root, "vbat", &number);
        if (result == AINEKIO_DECODE_OK) result = required_integer(parser, root, "rssi", -127, 0, &integer);
        if (result == AINEKIO_DECODE_OK) result = validate_string_enum(parser, root, "state", states, 5U);
        if (result == AINEKIO_DECODE_OK) result = required_integer(parser, root, "uptime", 0, INT64_MAX, &integer);
        if (result == AINEKIO_DECODE_OK) result = required_integer(parser, root, "heap", 0, INT64_MAX, &integer);
        if (result == AINEKIO_DECODE_OK) result = required_boolean(parser, root, "sd", &boolean);
        if (result == AINEKIO_DECODE_OK) result = required_integer(parser, root, "cam_drops", 0, INT64_MAX, &integer);
        if (result == AINEKIO_DECODE_OK) result = required_integer(parser, root, "spk_underruns", 0, INT64_MAX, &integer);
        if (result == AINEKIO_DECODE_OK) result = required_integer(parser, root, "mic_drops", 0, INT64_MAX, &integer);
    } else if (message->kind == AINEKIO_MESSAGE_EVENT) {
        static const char *const events[] = {
            "vad_open", "vad_close", "wake_word", "battery_warn", "battery_cutoff",
            "brownout_recovered", "boot", "sd_fail", "sd_corrupt", "littlefs_fail",
            "asset_missing", "tts_orphan", "tts_overflow", "imu", "wake",
        };
        result = validate_string_enum(parser, root, "name", events, sizeof(events) / sizeof(events[0]));
    } else if (message->kind == AINEKIO_MESSAGE_CAMERA_META) {
        static const char *const resolutions[] = {"QVGA", "VGA", "XGA", "960P", "FHD"};
        result = validate_string_enum(parser, root, "res", resolutions, 5U);
        if (result == AINEKIO_DECODE_OK) result = required_integer(parser, root, "fps", 0, 15, &integer);
        if (result == AINEKIO_DECODE_OK) result = required_integer(parser, root, "counter_base", 0, UINT32_MAX, &integer);
        if (result == AINEKIO_DECODE_OK && object_get(parser, root, "frame_completed_us") >= 0) {
            result = required_integer(parser, root, "frame_completed_us", 1, INT64_MAX, &integer);
        }
        if (result == AINEKIO_DECODE_OK && object_get(parser, root, "boot_id") >= 0) {
            result = required_integer(parser, root, "boot_id", 0, UINT32_MAX, &integer);
        }
    }
    return result;
}

static ainekio_decode_result_t decode_control(
    const char *json,
    size_t length,
    ainekio_control_message_t *message,
    bool body_extensions,
    bool walk_controls
)
{
    if (json == NULL || message == NULL) {
        return AINEKIO_DECODE_TYPE;
    }
    if (length == 0U || length > (body_extensions ? AINEKIO_BODY_CONTROL_MAX_BYTES : AINEKIO_CONTROL_MAX_BYTES) || length > UINT16_MAX) {
        return AINEKIO_DECODE_OVERSIZE;
    }
    json_parser_t parser = {.json = json, .length = length};
    skip_space(&parser);
    const int root = parse_value(&parser, -1, 0U);
    skip_space(&parser);
    if (root < 0 || parser.cursor != parser.length) {
        return parser.token_overflow ? AINEKIO_DECODE_TOKENS : AINEKIO_DECODE_JSON;
    }
    if (parser.tokens[root].type != JSON_TOKEN_OBJECT) {
        return AINEKIO_DECODE_TYPE;
    }
    if (!object_keys_unique(&parser)) {
        return AINEKIO_DECODE_JSON;
    }
    memset(message, 0, sizeof(*message));
    if (body_extensions && object_get(&parser, root, "external_speech") >= 0) {
        const ainekio_decode_result_t audio_result = required_boolean(&parser, root,
            "external_speech", &message->external_speech);
        if (audio_result != AINEKIO_DECODE_OK) return audio_result;
        message->has_external_speech = true;
        if (object_get(&parser, root, "external_speech_ms") >= 0) {
            int64_t duration = 0;
            const ainekio_decode_result_t duration_result = required_integer(
                &parser, root, "external_speech_ms", 0, INT32_MAX, &duration);
            if (duration_result != AINEKIO_DECODE_OK) return duration_result;
            message->external_speech_ms = (uint32_t)duration;
        }
    }
    char type[24];
    ainekio_decode_result_t result =
        required_string(&parser, root, "t", type, sizeof(type), 1U, 23U);
    if (result != AINEKIO_DECODE_OK) {
        return result;
    }
    static const char *const types[] = {
        "hello", "err", "welcome", "intent", "stop", "motion_plan", "tts", "cam", "snap",
        "mic", "wake", "profile", "state", "ping", "mode", "servo", "limits",
        "pose_save", "cal_save", "ack", "nak", "done", "cancelled", "status",
        "event", "cam_meta", "pong", "calibration", "storage", "motion_speed", "robot_settings", "speaker", "balance", "walk_target", "pose_program",
    };
    size_t kind = sizeof(types) / sizeof(types[0]);
    for (size_t index = 0U; index < sizeof(types) / sizeof(types[0]); ++index) {
        if (strcmp(type, types[index]) == 0) {
            kind = index;
            break;
        }
    }
    if (kind == sizeof(types) / sizeof(types[0])) {
        return AINEKIO_DECODE_VALUE;
    }
    message->kind = (ainekio_message_kind_t)kind;
    if (message->kind != AINEKIO_MESSAGE_INTENT && object_get(&parser, root, "playback_rate") >= 0)
        return AINEKIO_DECODE_VALUE;
    if ((message->kind == AINEKIO_MESSAGE_BODY_CALIBRATION || message->kind == AINEKIO_MESSAGE_STORAGE ||
         message->kind == AINEKIO_MESSAGE_MOTION_SPEED || message->kind == AINEKIO_MESSAGE_ROBOT_SETTINGS ||
         message->kind == AINEKIO_MESSAGE_SPEAKER || message->kind == AINEKIO_MESSAGE_BALANCE ||
         message->kind == AINEKIO_MESSAGE_WALK_TARGET || message->kind == AINEKIO_MESSAGE_POSE_PROGRAM) &&
        !body_extensions) return AINEKIO_DECODE_VALUE;
    switch (message->kind) {
    case AINEKIO_MESSAGE_POSE_PROGRAM: {
        result = decode_simple_command(&parser, root, message, AINEKIO_COMMAND_POSE_PROGRAM);
        if (result != AINEKIO_DECODE_OK) return result;
        int segs_tok = -1;
        result = required_token(&parser, root, "segments", &segs_tok);
        if (result != AINEKIO_DECODE_OK) return result;
        if (parser.tokens[segs_tok].type != JSON_TOKEN_ARRAY) return AINEKIO_DECODE_TYPE;
        const uint16_t seg_count = parser.tokens[segs_tok].children;
        if (seg_count < 1U || seg_count > AINEKIO_POSE_PROGRAM_MAX_SEGMENTS)
            return AINEKIO_DECODE_RANGE;
        ainekio_pose_program_t *prog = &message->command.data.pose_program;
        prog->segment_count = (uint8_t)seg_count;
        prog->knot_count = 0U;

        for (uint16_t s = 0U; s < seg_count; ++s) {
            const int seg_obj = array_get(&parser, segs_tok, s);
            if (seg_obj < 0 || parser.tokens[seg_obj].type != JSON_TOKEN_OBJECT)
                return AINEKIO_DECODE_TYPE;
            char kind_str[12];
            result = required_string(&parser, seg_obj, "k", kind_str, sizeof(kind_str), 3U, 8U);
            if (result != AINEKIO_DECODE_OK) return result;
            ainekio_pose_segment_t *seg = &prog->segments[s];

            if (strcmp(kind_str, "pose") == 0) {
                seg->kind = AINEKIO_POSE_SEGMENT_POSE;
                int64_t sup = 0, spd = 0, dur = 0;
                bool is_stand = false, from_nonstand = false;
                result = required_int16_array(&parser, seg_obj, "q_cd", seg->target_cd,
                    AINEKIO_BODY_JOINT_COUNT, -32000, 32000);
                if (result == AINEKIO_DECODE_OK) result = required_integer(&parser, seg_obj, "sup", 1, 15, &sup);
                if (result == AINEKIO_DECODE_OK) result = required_integer(&parser, seg_obj, "spd", 10, 100, &spd);
                if (result == AINEKIO_DECODE_OK) result = required_integer(&parser, seg_obj, "dur_ms", 20, 30000, &dur);
                if (result == AINEKIO_DECODE_OK) result = optional_boolean(&parser, seg_obj, "stand", false, &is_stand);
                if (result == AINEKIO_DECODE_OK) result = optional_boolean(&parser, seg_obj, "from_nonstand", false, &from_nonstand);
                if (result != AINEKIO_DECODE_OK) return result;
                seg->support_mask = (uint8_t)sup;
                seg->speed_pct = (uint8_t)spd;
                seg->duration_ms = (uint32_t)dur;
                seg->flags = (uint8_t)((is_stand ? AINEKIO_POSE_FLAG_STAND : 0U) |
                                       (from_nonstand ? AINEKIO_POSE_FLAG_FROM_NONSTANDING : 0U));
            } else if (strcmp(kind_str, "spline") == 0) {
                seg->kind = AINEKIO_POSE_SEGMENT_SPLINE;
                int64_t spd = 0, dur = 0;
                bool settle = true, is_stand = false;
                result = required_integer(&parser, seg_obj, "spd", 10, 100, &spd);
                if (result == AINEKIO_DECODE_OK) result = required_integer(&parser, seg_obj, "dur_ms", 20, 30000, &dur);
                if (result == AINEKIO_DECODE_OK) result = optional_boolean(&parser, seg_obj, "settle", true, &settle);
                if (result == AINEKIO_DECODE_OK) result = optional_boolean(&parser, seg_obj, "stand", false, &is_stand);
                if (result != AINEKIO_DECODE_OK) return result;

                int t_arr = -1, sup_arr = -1, q_arr = -1, m_arr = -1;
                if (required_token(&parser, seg_obj, "t_ms", &t_arr) != AINEKIO_DECODE_OK ||
                    required_token(&parser, seg_obj, "sup", &sup_arr) != AINEKIO_DECODE_OK ||
                    required_token(&parser, seg_obj, "q_cd", &q_arr) != AINEKIO_DECODE_OK ||
                    required_token(&parser, seg_obj, "m_dps_x10", &m_arr) != AINEKIO_DECODE_OK)
                    return AINEKIO_DECODE_MISSING;
                if (parser.tokens[t_arr].type != JSON_TOKEN_ARRAY ||
                    parser.tokens[sup_arr].type != JSON_TOKEN_ARRAY ||
                    parser.tokens[q_arr].type != JSON_TOKEN_ARRAY ||
                    parser.tokens[m_arr].type != JSON_TOKEN_ARRAY)
                    return AINEKIO_DECODE_TYPE;

                const uint16_t k_cnt = parser.tokens[t_arr].children;
                if (k_cnt < 2U || (unsigned)prog->knot_count + (unsigned)k_cnt > AINEKIO_POSE_PROGRAM_MAX_KNOTS)
                    return AINEKIO_DECODE_RANGE;
                if (parser.tokens[sup_arr].children != k_cnt ||
                    parser.tokens[q_arr].children != k_cnt * AINEKIO_BODY_JOINT_COUNT ||
                    parser.tokens[m_arr].children != k_cnt * AINEKIO_BODY_JOINT_COUNT)
                    return AINEKIO_DECODE_RANGE;

                seg->knot_offset = prog->knot_count;
                seg->knot_count = (uint8_t)k_cnt;
                int64_t prev_t = -1;
                for (uint16_t k = 0U; k < k_cnt; ++k) {
                    int64_t tk = 0, sk = 0;
                    if (!token_integer(&parser, array_get(&parser, t_arr, k), &tk) ||
                        !token_integer(&parser, array_get(&parser, sup_arr, k), &sk))
                        return AINEKIO_DECODE_TYPE;
                    if (tk < 0 || tk > 30000 || sk < 1 || sk > 15) return AINEKIO_DECODE_RANGE;
                    if ((k == 0U && tk != 0) || (k > 0U && tk <= prev_t)) return AINEKIO_DECODE_VALUE;
                    prev_t = tk;
                    ainekio_pose_knot_t *dst_k = &prog->knots[prog->knot_count + k];
                    dst_k->t_ms = (uint16_t)tk;
                    dst_k->support_mask = (uint8_t)sk;
                    for (uint16_t j = 0U; j < AINEKIO_BODY_JOINT_COUNT; ++j) {
                        int64_t qv = 0, mv = 0;
                        const uint16_t flat_idx = (uint16_t)(k * AINEKIO_BODY_JOINT_COUNT + j);
                        if (!token_integer(&parser, array_get(&parser, q_arr, flat_idx), &qv) ||
                            !token_integer(&parser, array_get(&parser, m_arr, flat_idx), &mv))
                            return AINEKIO_DECODE_TYPE;
                        if (qv < -32000 || qv > 32000 || mv < -32000 || mv > 32000)
                            return AINEKIO_DECODE_RANGE;
                        dst_k->q_cd[j] = (int16_t)qv;
                        dst_k->m_dps_x10[j] = (int16_t)mv;
                    }
                }
                if (prev_t != dur) return AINEKIO_DECODE_VALUE;
                prog->knot_count = (uint8_t)(prog->knot_count + k_cnt);
                seg->support_mask = prog->knots[prog->knot_count - 1U].support_mask;
                seg->speed_pct = (uint8_t)spd;
                seg->duration_ms = (uint32_t)dur;
                seg->flags = (uint8_t)((settle ? AINEKIO_POSE_FLAG_SETTLE : 0U) |
                                       (is_stand ? AINEKIO_POSE_FLAG_STAND : 0U));
            } else if (strcmp(kind_str, "osc") == 0) {
                seg->kind = AINEKIO_POSE_SEGMENT_OSC;
                int64_t mask = 0, hz = 0, cyc = 0, sup = 0, spd = 0, dur = 0;
                result = required_int16_array(&parser, seg_obj, "base_cd", seg->base_cd,
                    AINEKIO_BODY_JOINT_COUNT, -32000, 32000);
                if (result == AINEKIO_DECODE_OK)
                    result = required_int16_array(&parser, seg_obj, "end_cd", seg->target_cd,
                        AINEKIO_BODY_JOINT_COUNT, -32000, 32000);
                if (result == AINEKIO_DECODE_OK)
                    result = required_int16_array(&parser, seg_obj, "amp_cd", seg->amp_cd,
                        AINEKIO_BODY_JOINT_COUNT, -32000, 32000);
                if (result == AINEKIO_DECODE_OK) result = required_integer(&parser, seg_obj, "mask", 1, 4095, &mask);
                if (result == AINEKIO_DECODE_OK) result = required_integer(&parser, seg_obj, "hz_milli", 100, 6000, &hz);
                if (result == AINEKIO_DECODE_OK) result = required_integer(&parser, seg_obj, "cycles_x100", 10, 5000, &cyc);
                if (result == AINEKIO_DECODE_OK) result = required_integer(&parser, seg_obj, "sup", 1, 15, &sup);
                if (result == AINEKIO_DECODE_OK) result = required_integer(&parser, seg_obj, "spd", 10, 100, &spd);
                if (result == AINEKIO_DECODE_OK) result = required_integer(&parser, seg_obj, "dur_ms", 20, 30000, &dur);
                if (result != AINEKIO_DECODE_OK) return result;
                seg->osc_mask = (uint16_t)mask;
                seg->hz_milli = (uint16_t)hz;
                seg->cycles_x100 = (uint16_t)cyc;
                seg->support_mask = (uint8_t)sup;
                seg->speed_pct = (uint8_t)spd;
                seg->duration_ms = (uint32_t)dur;
            } else if (strcmp(kind_str, "hold") == 0) {
                seg->kind = AINEKIO_POSE_SEGMENT_HOLD;
                int64_t dur = 0;
                result = required_integer(&parser, seg_obj, "dur_ms", 20, 30000, &dur);
                if (result != AINEKIO_DECODE_OK) return result;
                seg->duration_ms = (uint32_t)dur;
                seg->speed_pct = 50U;
                seg->support_mask = 0xFU;
            } else {
                return AINEKIO_DECODE_VALUE;
            }
        }
        return AINEKIO_DECODE_OK;
    }
    case AINEKIO_MESSAGE_WALK_TARGET: {
        result=decode_simple_command(&parser,root,message,AINEKIO_COMMAND_WALK_TARGET);
        ainekio_walk_target_t *target=&message->command.data.walk_target;
        int64_t walk=0,sample=0;
        if(result==AINEKIO_DECODE_OK)result=required_integer(&parser,root,"walk",1,AINEKIO_MAX_SEQUENCE,&walk);
        if(result==AINEKIO_DECODE_OK)result=required_integer(&parser,root,"sample",1,UINT32_MAX,&sample);
        if(result==AINEKIO_DECODE_OK)result=required_string(&parser,root,"geometry",target->geometry,
            sizeof target->geometry,1U,AINEKIO_WALK_GEOMETRY_BYTES-1U);
        if(result==AINEKIO_DECODE_OK)result=required_numbers(&parser,root,"feet_mm",&target->feet_mm[0][0],12);
        target->walk_sequence=(uint32_t)walk;target->sample=(uint32_t)sample;
        return result;
    }
    case AINEKIO_MESSAGE_BALANCE: {
        result = decode_simple_command(&parser, root, message, AINEKIO_COMMAND_BALANCE);
        char op[16];
        if (result == AINEKIO_DECODE_OK) result = required_string(&parser, root, "op", op, sizeof(op), 3U, 14U);
        if (result != AINEKIO_DECODE_OK) return result;
        const char *keys[]={"strength", "damping", "roll_deg", "pitch_deg"};
        unsigned fields=0;
        for(unsigned i=0;i<4;i++) fields+=object_get(&parser,root,keys[i])>=0;
        if (!strcmp(op,"calibrate_gyro")) message->command.data.balance.calibrate_gyro=true;
        if (!strcmp(op, "get") || message->command.data.balance.calibrate_gyro)
            return fields==0 && object_get(&parser, root, "enabled") < 0 ? AINEKIO_DECODE_OK : AINEKIO_DECODE_VALUE;
        if (!strcmp(op,"walking")) {
            if(fields)return AINEKIO_DECODE_VALUE;
            message->command.data.balance.walking_feedback=true;
            return required_boolean(&parser,root,"enabled",&message->command.data.balance.enabled);
        }
        if (strcmp(op, "save")) return AINEKIO_DECODE_VALUE;
        message->command.data.balance.save = true;
        result=required_boolean(&parser, root, "enabled", &message->command.data.balance.enabled);
        if(result!=AINEKIO_DECODE_OK || fields==0)return result;
        if(fields!=4)return AINEKIO_DECODE_MISSING;
        float *values[]={&message->command.data.balance.strength,&message->command.data.balance.damping,
            &message->command.data.balance.roll_deg,&message->command.data.balance.pitch_deg};
        for(unsigned i=0;i<4;i++) {
            result=required_number(&parser,root,keys[i],values[i]);
            if(result!=AINEKIO_DECODE_OK)return result;
            if(i<2 && *values[i]<0.F)return AINEKIO_DECODE_RANGE;
        }
        message->command.data.balance.has_tuning=true;
        return AINEKIO_DECODE_OK;
    }
    case AINEKIO_MESSAGE_SPEAKER: {
        result = decode_simple_command(&parser, root, message, AINEKIO_COMMAND_SPEAKER);
        int64_t volume;
        if (result == AINEKIO_DECODE_OK)
            result = required_integer(&parser, root, "volume_percent", 0, 100, &volume);
        if (result == AINEKIO_DECODE_OK) message->command.data.speaker_volume_percent = (uint8_t)volume;
        return result;
    }
    case AINEKIO_MESSAGE_ROBOT_SETTINGS: {
        result = decode_simple_command(&parser, root, message, AINEKIO_COMMAND_ROBOT_SETTINGS);
        char op[9];
        if (result == AINEKIO_DECODE_OK) result = required_string(&parser, root, "op", op, sizeof(op), 3U, 8U);
        if (result != AINEKIO_DECODE_OK) return result;
        const char *operations[] = {"get", "network", "remove", "security", "apply"};
        unsigned selected = 0;
        while (selected < 5 && strcmp(op, operations[selected])) ++selected;
        if (selected == 5) return AINEKIO_DECODE_VALUE;
        ainekio_robot_settings_command_t *s = &message->command.data.robot_settings;
        s->operation = (ainekio_robot_settings_operation_t)selected;
        int64_t number;
        if (selected != AINEKIO_SETTINGS_GET) {
            result = required_integer(&parser, root, "revision", 0, UINT32_MAX, &number);
            if (result != AINEKIO_DECODE_OK) return result;
            s->revision = (uint32_t)number;
        }
        if (selected == AINEKIO_SETTINGS_NETWORK || selected == AINEKIO_SETTINGS_REMOVE) {
            result = required_integer(&parser, root, "index", 0, AINEKIO_NETWORK_SLOTS - 1, &number);
            if (result != AINEKIO_DECODE_OK) return result;
            s->index = (uint8_t)number;
        }
        if (selected == AINEKIO_SETTINGS_NETWORK) {
            result = required_string(&parser, root, "ssid", s->ssid, sizeof(s->ssid), 1, 32);
            if (result == AINEKIO_DECODE_OK) result = required_string(&parser, root, "endpoint", s->endpoint, sizeof(s->endpoint), 0, 255);
            if (result != AINEKIO_DECODE_OK) return result;
            s->has_wifi_password = object_get(&parser, root, "wifi_password") >= 0;
            if (s->has_wifi_password) result = required_string(&parser, root, "wifi_password", s->wifi_password, sizeof(s->wifi_password), 0, 64);
        }
        if (selected == AINEKIO_SETTINGS_SECURITY) {
            s->has_robot_token = object_get(&parser, root, "robot_token") >= 0;
            s->has_setup_password = object_get(&parser, root, "setup_password") >= 0;
            if (!s->has_robot_token && !s->has_setup_password) return AINEKIO_DECODE_MISSING;
            if (s->has_robot_token) result = required_string(&parser, root, "robot_token", s->robot_token, sizeof(s->robot_token), 1, 128);
            if (result == AINEKIO_DECODE_OK && s->has_setup_password) result = required_string(&parser, root, "setup_password", s->setup_password, sizeof(s->setup_password), 0, 63);
        }
        return result;
    }
    case AINEKIO_MESSAGE_MOTION_SPEED: {
        result = decode_simple_command(&parser, root, message, AINEKIO_COMMAND_MOTION_SPEED);
        char op[8];
        if (result == AINEKIO_DECODE_OK) result = required_string(&parser, root, "op", op, sizeof(op), 3U, 4U);
        if (result != AINEKIO_DECODE_OK) return result;
        if (!strcmp(op, "get")) return object_get(&parser, root, "rate") < 0 && object_get(&parser, root, "joint_speed_limit_deg_s") < 0 ? AINEKIO_DECODE_OK : AINEKIO_DECODE_VALUE;
        if (strcmp(op, "save")) return AINEKIO_DECODE_VALUE;
        const bool has_limit = object_get(&parser, root, "joint_speed_limit_deg_s") >= 0;
        if (has_limit && object_get(&parser, root, "rate") >= 0) return AINEKIO_DECODE_VALUE;
        float rate;
        result = required_number(&parser, root, has_limit ? "joint_speed_limit_deg_s" : "rate", &rate);
        if (result != AINEKIO_DECODE_OK) return result;
        if (rate <= 0.F) return AINEKIO_DECODE_RANGE;
        message->command.data.motion_speed.save = true;
        message->command.data.motion_speed.has_joint_speed_limit = has_limit;
        if (has_limit) message->command.data.motion_speed.joint_speed_limit_deg_s = rate;
        else message->command.data.motion_speed.rate = rate;
        return AINEKIO_DECODE_OK;
    }
    case AINEKIO_MESSAGE_STORAGE: {
        result = decode_simple_command(&parser, root, message, AINEKIO_COMMAND_STORAGE);
        char operation[8];
        if (result == AINEKIO_DECODE_OK)
            result = required_string(&parser, root, "op", operation, sizeof(operation), 3U, 5U);
        if (result != AINEKIO_DECODE_OK) return result;
        if (strcmp(operation, "get") == 0) message->command.data.storage_operation = AINEKIO_STORAGE_GET;
        else if (strcmp(operation, "retry") == 0) message->command.data.storage_operation = AINEKIO_STORAGE_RETRY;
        else if (strcmp(operation, "clear") == 0) message->command.data.storage_operation = AINEKIO_STORAGE_CLEAR;
        else return AINEKIO_DECODE_VALUE;
        return AINEKIO_DECODE_OK;
    }
    case AINEKIO_MESSAGE_BODY_CALIBRATION: {
        result = decode_simple_command(&parser, root, message, AINEKIO_COMMAND_BODY_CALIBRATION);
        char op[8];
        if (result == AINEKIO_DECODE_OK) result = required_string(&parser, root, "op", op, sizeof(op), 3U, 4U);
        if (result != AINEKIO_DECODE_OK) return result;
        static const char *const operations[] = {"get", "set", "move", "home", "save"};
        unsigned selected = 0;
        while (selected < 5 && strcmp(op, operations[selected]) != 0) ++selected;
        if (selected == 5) return AINEKIO_DECODE_VALUE;
        message->command.data.calibration.operation = (ainekio_calibration_operation_t)selected;
        message->command.data.calibration.id = -1;
        const bool has_home_cd = object_get(&parser, root, "home_cd") >= 0;
        const bool has_scale = object_get(&parser, root, "us_per_degree") >= 0;
        if (has_home_cd != has_scale) return AINEKIO_DECODE_MISSING;
        if (has_home_cd && selected != AINEKIO_CALIBRATION_SET) return AINEKIO_DECODE_VALUE;
        int64_t id = -1, channel = -1, home = 0, pulse = 0;
        const bool needs_id = selected == AINEKIO_CALIBRATION_SET || selected == AINEKIO_CALIBRATION_MOVE;
        if (needs_id || object_get(&parser, root, "id") >= 0) {
            if (!needs_id && selected != AINEKIO_CALIBRATION_HOME) return AINEKIO_DECODE_VALUE;
            result = required_integer(&parser, root, "id", 0, AINEKIO_BODY_JOINT_COUNT - 1, &id);
            if (result != AINEKIO_DECODE_OK) return result;
            message->command.data.calibration.id = (int8_t)id;
        }
        if (selected == AINEKIO_CALIBRATION_MOVE) {
            result = required_integer(&parser, root, "pulse_us", 1, UINT16_MAX, &pulse);
            message->command.data.calibration.pulse_us = (uint16_t)pulse;
        } else if (selected == AINEKIO_CALIBRATION_SET) {
            result = required_integer(&parser, root, "channel", -1, AINEKIO_BODY_JOINT_COUNT - 1, &channel);
            if (result == AINEKIO_DECODE_OK) result = required_integer(&parser, root, "home_us", 1, UINT16_MAX, &home);
            if (result == AINEKIO_DECODE_OK) result = required_boolean(&parser, root, "invert", &message->command.data.calibration.invert);
            if (result != AINEKIO_DECODE_OK) return result;
            message->command.data.calibration.channel = (int8_t)channel;
            message->command.data.calibration.home_us = (uint16_t)home;
            if (has_home_cd) {
                int64_t home_cd;
                float scale;
                result = required_integer(&parser, root, "home_cd", -36000, 36000, &home_cd);
                if (result == AINEKIO_DECODE_OK) result = required_number(&parser, root, "us_per_degree", &scale);
                if (result != AINEKIO_DECODE_OK) return result;
                if (scale <= 0 || scale > 100) return AINEKIO_DECODE_RANGE;
                message->command.data.calibration.has_mapping = true;
                message->command.data.calibration.home_cd = (int32_t)home_cd;
                message->command.data.calibration.us_per_degree = scale;
            }
        }
        return result;
    }
    case AINEKIO_MESSAGE_ERROR: {
        static const char *const codes[] = {"auth", "ver"};
        result = no_sequence(&parser, root);
        if (result == AINEKIO_DECODE_OK) {
            result = validate_string_enum(&parser, root, "code", codes, 2U);
        }
        const int code = object_get(&parser, root, "code");
        if (result == AINEKIO_DECODE_OK) {
            message->data.session_error = token_string_equal(&parser, code, "auth")
                                              ? AINEKIO_SESSION_ERROR_AUTH
                                              : AINEKIO_SESSION_ERROR_VERSION;
        }
        return result;
    }
    case AINEKIO_MESSAGE_WELCOME: {
        int64_t version = 0;
        int64_t epoch = 0;
        char profile[8];
        result = no_sequence(&parser, root);
        if (result == AINEKIO_DECODE_OK) result = required_integer(&parser, root, "ver", 1, 1, &version);
        if (result == AINEKIO_DECODE_OK) result = required_integer(&parser, root, "epoch", 0, UINT32_MAX, &epoch);
        if (result == AINEKIO_DECODE_OK) result = required_string(&parser, root, "profile", profile, sizeof(profile), 4U, 6U);
        if (result == AINEKIO_DECODE_OK) result = optional_boolean(&parser, root, "command_deadline_v1", false, &message->data.welcome.deadline_supported);
        if (result == AINEKIO_DECODE_OK && strcmp(profile, "home") != 0 && strcmp(profile, "tether") != 0) result = AINEKIO_DECODE_VALUE;
        if (result == AINEKIO_DECODE_OK) {
            message->data.welcome.epoch = (uint32_t)epoch;
            message->data.welcome.profile = strcmp(profile, "home") == 0 ? AINEKIO_PROFILE_HOME : AINEKIO_PROFILE_TETHER;
        }
        return result;
    }
    case AINEKIO_MESSAGE_INTENT:
        result = decode_intent(&parser, root, message);
        if (result == AINEKIO_DECODE_OK && !body_extensions && message->command.data.intent.playback_rate)
            return AINEKIO_DECODE_VALUE;
        if (result == AINEKIO_DECODE_OK && !body_extensions &&
            message->command.data.intent.kind == AINEKIO_INTENT_FACE &&
            (message->command.data.intent.data.face.has_style ||
             message->command.data.intent.data.face.has_hue_deg ||
             message->command.data.intent.data.face.has_tint_all))
            return AINEKIO_DECODE_VALUE;
        if (result == AINEKIO_DECODE_OK && !walk_controls && message->command.data.intent.kind == AINEKIO_INTENT_WALK &&
            (message->command.data.intent.data.walk.host_nominal || message->command.data.intent.data.walk.controls || message->command.data.intent.data.walk.steering || message->command.data.intent.data.walk.update_sequence ||
             message->command.data.intent.data.walk.steps == 0 || object_get(&parser, root, "gait") >= 0)) return AINEKIO_DECODE_VALUE;
        return result;
    case AINEKIO_MESSAGE_STOP:
        return decode_stop(&parser, root, message);
    case AINEKIO_MESSAGE_MOTION_PLAN:
        return decode_motion_plan(&parser, root, message);
    case AINEKIO_MESSAGE_TTS:
        return decode_tts(&parser, root, message);
    case AINEKIO_MESSAGE_CAMERA:
        return decode_camera(&parser, root, message);
    case AINEKIO_MESSAGE_SNAPSHOT:
        return decode_simple_command(&parser, root, message, AINEKIO_COMMAND_SNAPSHOT);
    case AINEKIO_MESSAGE_MICROPHONE:
        return decode_microphone(&parser, root, message);
    case AINEKIO_MESSAGE_WAKE_CONFIG:
        return decode_wake_config(&parser, root, message);
    case AINEKIO_MESSAGE_PROFILE:
        return decode_profile(&parser, root, message);
    case AINEKIO_MESSAGE_STATE:
        return decode_state(&parser, root, message);
    case AINEKIO_MESSAGE_PING:
    case AINEKIO_MESSAGE_PONG:
        return no_sequence(&parser, root);
    case AINEKIO_MESSAGE_MODE:
        return decode_mode(&parser, root, message);
    case AINEKIO_MESSAGE_SERVO:
        return decode_servo(&parser, root, message);
    case AINEKIO_MESSAGE_LIMITS:
        return decode_limits(&parser, root, message);
    case AINEKIO_MESSAGE_POSE_SAVE:
        return decode_pose(&parser, root, message);
    case AINEKIO_MESSAGE_CALIBRATION_SAVE:
        return decode_simple_command(&parser, root, message, AINEKIO_COMMAND_CALIBRATION_SAVE);
    default:
        return validate_outbound(&parser, root, message);
    }
}

ainekio_decode_result_t ainekio_control_decode(const char *json, size_t length,
    ainekio_control_message_t *message)
{
    return decode_control(json, length, message, false, false);
}

ainekio_decode_result_t ainekio_control_decode_for_body(const char *json, size_t length,
    ainekio_control_message_t *message)
{
    return decode_control(json, length, message, true, true);
}

const char *ainekio_decode_result_name(ainekio_decode_result_t result)
{
    static const char *const names[] = {
        "ok", "oversize", "json", "tokens", "type", "missing", "range", "value",
        "unknown",
    };
    return (unsigned int)result < sizeof(names) / sizeof(names[0]) ? names[result]
                                                                   : "unknown";
}

ainekio_decode_result_t ainekio_control_decode_with_walk_controls(const char *json, size_t length,
                                                                ainekio_control_message_t *message)
{
    return decode_control(json, length, message, true, true);
}
