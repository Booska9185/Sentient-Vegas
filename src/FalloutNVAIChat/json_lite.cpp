#include "json_lite.h"

#include <cstdio>
#include <cstdlib>

namespace fnvai {

namespace {

const JsonValue kNull{};

struct Parser {
    const std::string& s;
    size_t i = 0;

    void Skip() {
        while (i < s.size() && (s[i] == ' ' || s[i] == '\n' || s[i] == '\r' || s[i] == '\t')) ++i;
    }

    static void AppendUtf8(std::string& out, unsigned cp) {
        if (cp < 0x80) {
            out += static_cast<char>(cp);
        } else if (cp < 0x800) {
            out += static_cast<char>(0xC0 | (cp >> 6));
            out += static_cast<char>(0x80 | (cp & 0x3F));
        } else {
            out += static_cast<char>(0xE0 | (cp >> 12));
            out += static_cast<char>(0x80 | ((cp >> 6) & 0x3F));
            out += static_cast<char>(0x80 | (cp & 0x3F));
        }
    }

    bool String(std::string& out) {
        if (i >= s.size() || s[i] != '"') return false;
        ++i;
        while (i < s.size()) {
            char c = s[i++];
            if (c == '"') return true;
            if (c != '\\') { out += c; continue; }
            if (i >= s.size()) return false;
            char e = s[i++];
            switch (e) {
                case 'n': out += '\n'; break;
                case 't': out += '\t'; break;
                case 'r': out += '\r'; break;
                case 'b': out += '\b'; break;
                case 'f': out += '\f'; break;
                case 'u': {
                    if (i + 4 > s.size()) return false;
                    unsigned cp = static_cast<unsigned>(std::strtoul(s.substr(i, 4).c_str(), nullptr, 16));
                    i += 4;
                    AppendUtf8(out, cp);
                    break;
                }
                default: out += e; break;
            }
        }
        return false;
    }

    bool Value(JsonValue& v, int depth) {
        if (depth > 64) return false;
        Skip();
        if (i >= s.size()) return false;
        char c = s[i];
        if (c == '{') {
            v.type = JsonValue::Type::Object;
            ++i;
            Skip();
            if (i < s.size() && s[i] == '}') { ++i; return true; }
            while (i < s.size()) {
                Skip();
                std::string key;
                if (!String(key)) return false;
                Skip();
                if (i >= s.size() || s[i] != ':') return false;
                ++i;
                if (!Value(v.fields[key], depth + 1)) return false;
                Skip();
                if (i < s.size() && s[i] == ',') { ++i; continue; }
                if (i < s.size() && s[i] == '}') { ++i; return true; }
                return false;
            }
            return false;
        }
        if (c == '[') {
            v.type = JsonValue::Type::Array;
            ++i;
            Skip();
            if (i < s.size() && s[i] == ']') { ++i; return true; }
            while (i < s.size()) {
                v.items.emplace_back();
                if (!Value(v.items.back(), depth + 1)) return false;
                Skip();
                if (i < s.size() && s[i] == ',') { ++i; continue; }
                if (i < s.size() && s[i] == ']') { ++i; return true; }
                return false;
            }
            return false;
        }
        if (c == '"') {
            v.type = JsonValue::Type::String;
            return String(v.text);
        }
        if (s.compare(i, 4, "true") == 0) { v.type = JsonValue::Type::Bool; v.boolean = true; i += 4; return true; }
        if (s.compare(i, 5, "false") == 0) { v.type = JsonValue::Type::Bool; v.boolean = false; i += 5; return true; }
        if (s.compare(i, 4, "null") == 0) { v.type = JsonValue::Type::Null; i += 4; return true; }
        char* end = nullptr;
        double d = std::strtod(s.c_str() + i, &end);
        if (end == s.c_str() + i) return false;
        v.type = JsonValue::Type::Number;
        v.number = d;
        i = static_cast<size_t>(end - s.c_str());
        return true;
    }
};

}  // namespace

const JsonValue& JsonValue::operator[](const std::string& key) const {
    if (type != Type::Object) return kNull;
    auto it = fields.find(key);
    return it == fields.end() ? kNull : it->second;
}

const JsonValue& JsonValue::operator[](size_t index) const {
    if (type != Type::Array || index >= items.size()) return kNull;
    return items[index];
}

bool JsonValue::Truthy() const {
    switch (type) {
        case Type::Bool: return boolean;
        case Type::Number: return number != 0.0;
        case Type::String: return !text.empty() && text != "false" && text != "0";
        case Type::Array:
        case Type::Object: return Size() > 0;
        default: return false;
    }
}

std::string JsonValue::Str(const std::string& fallback) const {
    if (type == Type::String) return text;
    if (type == Type::Number) {
        char buf[64];
        std::snprintf(buf, sizeof(buf), "%g", number);
        return buf;
    }
    if (type == Type::Bool) return boolean ? "true" : "false";
    return fallback;
}

double JsonValue::Num(double fallback) const {
    if (type == Type::Number) return number;
    if (type == Type::String && !text.empty()) return std::strtod(text.c_str(), nullptr);
    if (type == Type::Bool) return boolean ? 1.0 : 0.0;
    return fallback;
}

bool ParseJson(const std::string& input, JsonValue& out) {
    Parser p{input};
    out = JsonValue{};
    return p.Value(out, 0);
}

std::string JsonEscape(const std::string& text) {
    std::string out;
    out.reserve(text.size() + 8);
    for (unsigned char c : text) {
        switch (c) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default:
                if (c < 0x20) {
                    char buf[8];
                    std::snprintf(buf, sizeof(buf), "\\u%04x", c);
                    out += buf;
                } else {
                    out += static_cast<char>(c);
                }
        }
    }
    return out;
}

std::string JsonStr(const std::string& text) { return "\"" + JsonEscape(text) + "\""; }

}  // namespace fnvai
