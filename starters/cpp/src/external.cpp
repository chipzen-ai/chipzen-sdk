// External-API remote play.
//
//   lobby WS  /ws/external/bot/{bot_id}       token in the authenticate frame
//     -> "matched" (match_id + gateway_ws_url)
//     -> match WS  /ws/external/match/{mid}/{pid}
//                  token in the Sec-WebSocket-Protocol header
//     -> the same two-layer handshake + game loop as an uploaded bot
//
// The lobby stays open across matches and must answer the server's ping
// (every 15 s, within 5 s) even while a match is being played, so each match
// runs on its own thread with its own socket. Only the main thread touches
// the lobby socket.
#include "external.hpp"

#include <algorithm>
#include <atomic>
#include <chrono>
#include <iostream>
#include <mutex>
#include <set>
#include <stdexcept>
#include <thread>
#include <vector>

#include <nlohmann/json.hpp>

#include "match.hpp"
#include "ws_client.hpp"

namespace chipzen {

using nlohmann::json;

namespace {

// Marks the token in Sec-WebSocket-Protocol on the match gateway.
constexpr const char* kBotTokenSubprotocol = "chipzen-bot-token";

void log(const std::string& text) { std::cerr << "[lobby] " + text + "\n" << std::flush; }

// "wss://chipzen.ai" from "wss://chipzen.ai/ws/external/bot/...".
std::string origin_of(const std::string& url) {
    const auto scheme_end = url.find("://");
    const auto path_start = url.find('/', scheme_end == std::string::npos ? 0 : scheme_end + 3);
    return url.substr(0, path_start);
}

// The gateway URL is a path on the lobby's origin (an absolute URL is used as is).
std::string resolve_gateway(const std::string& lobby, const std::string& gateway) {
    if (gateway.rfind("ws://", 0) == 0 || gateway.rfind("wss://", 0) == 0) return gateway;
    return origin_of(lobby) + gateway;
}

// Shared between the lobby loop and the match threads.
struct MatchBook {
    std::mutex mutex;
    std::set<std::string> active;  // match ids being played right now
    int started = 0;
    std::atomic<int> finished{0};
};

void play_external_match(const std::string& url, const std::string& match_id, const std::string& token,
                         MatchBook& book) {
    try {
        WsClient ws;
        ws.connect(url, {user_agent(), std::string{kBotTokenSubprotocol} + ", " + token});
        if (!play_match(ws, match_id, {"token", token})) {
            log("match " + match_id + " ended without match_end (close code " +
                std::to_string(ws.close_code()) + ")");
        }
    } catch (const std::exception& e) {
        // A refused dial is an HTTP 403 on the handshake (EXTERNAL-API-BOT-PROTOCOL.md section 8.2).
        log("match " + match_id + " failed: " + e.what());
    }
    {
        std::lock_guard lock(book.mutex);
        book.active.erase(match_id);
    }
    ++book.finished;
}

}  // namespace

std::string lobby_url(const std::string& env, const std::string& bot_id) {
    if (env == "prod") return "wss://chipzen.ai/ws/external/bot/" + bot_id;
    if (env == "staging") return "wss://staging.chipzen.ai/ws/external/bot/" + bot_id;
    if (env == "local") return "ws://localhost:8001/ws/external/bot/" + bot_id;
    throw std::invalid_argument("unknown environment '" + env + "' (use prod, staging or local)");
}

int run_external(const ExternalOptions& options) {
    const std::string url = options.url.empty() ? lobby_url(options.env, options.bot_id) : options.url;
    MatchBook book;
    std::vector<std::thread> matches;  // joined at exit
    auto done = [&] { return options.max_matches > 0 && book.finished >= options.max_matches; };
    int exit_code = 0;
    int backoff_s = 1;

    while (!done()) {
        WsClient lobby;
        try {
            log("connecting to " + url);
            lobby.connect(url, {user_agent(), ""});
            lobby.send(json{{"type", "authenticate"}, {"token", options.token}}.dump());

            while (auto text = lobby.recv()) {
                const json msg = json::parse(*text, nullptr, /*allow_exceptions=*/false);
                const std::string type = msg.is_object() ? msg.value("type", "") : "";

                if (type == "hello") {
                    log("online, waiting for matches");
                    backoff_s = 1;
                    // Optional: say which client this is.
                    lobby.send(json{{"type", "hello"},
                                    {"client_name", kClientName},
                                    {"client_version", kClientVersion},
                                    {"capabilities", json::array()}}
                                   .dump());
                } else if (type == "ping") {
                    lobby.send(json{{"type", "pong"}}.dump());
                } else if (type == "matched") {
                    const std::string match_id = msg.value("match_id", "");
                    const std::string gateway = resolve_gateway(url, msg.value("gateway_ws_url", ""));
                    std::lock_guard lock(book.mutex);
                    if (book.active.count(match_id)) {
                        // Re-sent after a lobby reconnect while we are still playing it.
                    } else if (options.max_matches > 0 && book.started >= options.max_matches) {
                        log("matched " + match_id + " ignored: --max-matches reached");
                    } else {
                        log("matched " + match_id + (msg.value("resume", false) ? " (resume)" : ""));
                        book.active.insert(match_id);
                        ++book.started;
                        matches.emplace_back(play_external_match, gateway, match_id, options.token,
                                             std::ref(book));
                    }
                }
                // Anything else (evict, lobby_state, ...) is ignored: required
                // for forward compatibility.

                // Checked on every frame; the server pings every 15 s, so the
                // bot exits at most that long after its last match.
                if (done()) {
                    lobby.close();
                    break;
                }
            }
        } catch (const std::exception& e) {
            log(std::string{"lobby error: "} + e.what());
        }
        if (done()) break;

        const int code = lobby.close_code();
        if (code == 4001 || code == 4002) {
            // Bad or revoked token, or a token for another bot: retrying will not help.
            log("lobby refused the token (close code " + std::to_string(code) + "), stopping");
            exit_code = 1;
            break;
        }
        log("lobby disconnected, reconnecting in " + std::to_string(backoff_s) + " s");
        std::this_thread::sleep_for(std::chrono::seconds(backoff_s));
        backoff_s = std::min(backoff_s * 2, 30);
    }

    for (auto& t : matches) t.join();
    log("played " + std::to_string(book.finished.load()) + " match(es)");
    return exit_code;
}

}  // namespace chipzen
