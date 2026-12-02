// One match over the two-layer protocol: the Layer 1 handshake, then the game
// loop until match_end. The same code plays an uploaded (containerized) match
// and an External-API match; only how the socket was opened differs.
#pragma once

#include <string>

#include "ws_client.hpp"

namespace chipzen {

inline constexpr const char* kClientName = "chipzen-starter-cpp";
#ifdef CHIPZEN_STARTER_VERSION
inline constexpr const char* kClientVersion = CHIPZEN_STARTER_VERSION;
#else
inline constexpr const char* kClientVersion = "0.0.0";
#endif

// "chipzen-starter-cpp/0.1.0". Change it to name your own bot, e.g. "my-bot/1.0".
std::string user_agent();

struct Credential {
    std::string field;  // "token" or "ticket"
    std::string value;
};

// Play one match on an already-connected socket. Returns true when the match
// ran to match_end, false when the connection ended first.
bool play_match(WsClient& ws, const std::string& match_id, const Credential& credential);

// The match id inside a /ws/.../match/{match_id}/... URL, or "unknown".
std::string match_id_from_url(const std::string& url);

}  // namespace chipzen
