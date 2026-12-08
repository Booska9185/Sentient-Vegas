#pragma once
// Minimal JSON value, parser and string escaping for the Sentient daemon protocol.

#include <map>
#include <memory>
#include <string>
#include <vector>

namespace fnvai {

struct JsonValue {
    enum class Type { Null, Bool, Number, String, Array, Object };
    Type type = Type::Null;
    bool boolean = false;
    double number = 0.0;
    std::string text;
    std::vector<JsonValue> items;
    std::map<std::string, JsonValue> fields;

    const JsonValue& operator[](const std::string& key) const;
    const JsonValue& operator[](size_t index) const;
    bool IsNull() const { return type == Type::Null; }
    bool Truthy() const;
    std::string Str(const std::string& fallback = "") const;
    double Num(double fallback = 0.0) const;
    size_t Size() const { return type == Type::Array ? items.size() : fields.size(); }
};

bool ParseJson(const std::string& input, JsonValue& out);
std::string JsonEscape(const std::string& text);
std::string JsonStr(const std::string& text);  // quoted and escaped

}  // namespace fnvai
