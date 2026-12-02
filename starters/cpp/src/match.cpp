// The match loop. Protocol references:
//   Layer 1 (transport): docs/protocol/TRANSPORT-PROTOCOL.md
//   Layer 2 (poker):     docs/protocol/POKER-GAME-STATE-PROTOCOL.md
#include "match.hpp"

#include <iostream>
#include <sstream>
#include <vector>

#include <nlohmann/json.hpp>

#include "strategy.hpp"

namespace chipzen {

using nlohmann::json;

namespace {

// One log line to stderr, tagged with the match. Built first and written in a
// single call so lines from concurrent matches do not interleave.
void log(const std::string& match_id, const std::string& text) {
    std::ostringstream line;
    line << "[bot " << match_id.substr(0, 8) << "] " << text << "\n";
    std::cerr << line.str() << std::flush;
}

std::string str_or(const json& obj, const char* key, const char* fallback = "?") {
    auto it = obj.find(key);
    return (it != obj.end() && it->is_string()) ? it->get<std::string>() : fallback;
}

json turn_action(const std::string& match_id, const std::string& request_id, const Decision& d) {
    json params = json::object();
    if (d.action == "raise") params["amount"] = d.amount;
    // Exactly these five fields: the server rejects unknown fields in bot messages.
    return {{"type", "turn_action"},
            {"match_id", match_id},
            {"request_id", request_id},  // MUST echo the turn_request's request_id
            {"action", d.action},
            {"params", params}};
}

// After action_rejected: retry with check if it is legal, else fold. The
// server's auto-action policy guarantees one of the two is legal.
Decision safe_retry(const std::vector<std::string>& valid) {
    for (const auto& a : valid) {
        if (a == "check") return {"check"};
    }
    return {"fold"};
}

std::vector<std::string> string_list(const json& msg, const char* key) {
    std::vector<std::string> out;
    auto it = msg.find(key);
    if (it != msg.end() && it->is_array()) {
        for (const auto& v : *it) {
            if (v.is_string()) out.push_back(v.get<std::string>());
        }
    }
    return out;
}

}  // namespace

std::string user_agent() { return std::string{kClientName} + "/" + kClientVersion; }

std::string match_id_from_url(const std::string& url) {
    std::string path = url.substr(0, url.find('?'));
    std::vector<std::string> parts;
    std::stringstream ss(path);
    for (std::string part; std::getline(ss, part, '/');) parts.push_back(part);
    for (std::size_t i = 0; i + 1 < parts.size(); ++i) {
        if (parts[i] == "match" && !parts[i + 1].empty()) return parts[i + 1];
    }
    return "unknown";
}

bool play_match(WsClient& ws, const std::string& match_id, const Credential& credential) {
    // --- Layer 1 handshake ----------------------------------------------------
    // 1. authenticate must be the first frame, within 5 s of connecting.
    ws.send(json{{"type", "authenticate"}, {"match_id", match_id}, {credential.field, credential.value}}
                .dump());

    // 2. The server answers with hello (or closes with 4001 on a bad credential).
    auto first = ws.recv();
    if (!first) return false;
    const json server_hello = json::parse(*first, nullptr, /*allow_exceptions=*/false);
    if (str_or(server_hello, "type", "") != "hello") {
        log(match_id, "expected hello, got: " + first->substr(0, 200));
        return false;
    }
    log(match_id, "server hello: version " + str_or(server_hello, "selected_version") + ", game " +
                      str_or(server_hello, "game_type"));

    // 3. Our hello, within 5 s. No supported_games: absent means poker only.
    ws.send(json{{"type", "hello"},
                 {"match_id", match_id},
                 {"supported_versions", json::array({"1.0"})},
                 {"client_name", kClientName},
                 {"client_version", kClientVersion}}
                .dump());

    // --- Game loop --------------------------------------------------------------
    std::vector<std::string> last_valid_actions;
    while (auto text = ws.recv()) {
        const json msg = json::parse(*text, nullptr, /*allow_exceptions=*/false);
        if (!msg.is_object()) continue;  // malformed: skip it
        const std::string type = str_or(msg, "type", "");

        if (type == "turn_request") {
            // Our turn: decide and answer, echoing request_id.
            const TurnState state = TurnState::from_turn_request(msg);
            last_valid_actions = state.valid_actions;
            const Decision d = decide(state);
            std::string line = state.phase + " " + hand_key(state.hole_cards) + ": " + d.action;
            if (d.action == "raise") line += " to " + std::to_string(d.amount);
            log(match_id, line);
            ws.send(turn_action(match_id, str_or(msg, "request_id", ""), d).dump());
        } else if (type == "action_rejected") {
            // The turn is still open: retry with the SAME request_id.
            auto valid = string_list(msg, "valid_actions");
            if (valid.empty()) valid = last_valid_actions;
            const Decision d = safe_retry(valid);
            log(match_id, "action rejected (" + str_or(msg, "message") + "), retrying " + d.action);
            ws.send(turn_action(match_id, str_or(msg, "request_id", ""), d).dump());
        } else if (type == "ping") {
            ws.send(json{{"type", "pong"}, {"match_id", match_id}}.dump());
        } else if (type == "match_start") {
            const json cfg = msg.value("game_config", json::object());
            log(match_id, "match start: blinds " + cfg.value("small_blind", json(0)).dump() + "/" +
                              cfg.value("big_blind", json(0)).dump() + ", stack " +
                              cfg.value("starting_stack", json(0)).dump());
        } else if (type == "round_result") {
            const json result = msg.value("result", json::object());
            log(match_id, "hand " + result.value("hand_number", json(0)).dump() + " over, winners " +
                              result.value("winner_seats", json::array()).dump());
        } else if (type == "error") {
            log(match_id, "error [" + str_or(msg, "code") + "]: " + str_or(msg, "message", ""));
        } else if (type == "match_end") {
            log(match_id, "match end: " + str_or(msg, "reason"));
            ws.close();
            return true;
        }
        // round_start, turn_result, phase_change and any type this starter does
        // not know: nothing to do. Ignoring unknown types is required for
        // forward compatibility.
    }
    return false;
}

}  // namespace chipzen
