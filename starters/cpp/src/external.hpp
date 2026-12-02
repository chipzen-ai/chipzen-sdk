// Remote play over the External-API (docs/EXTERNAL-API-BOT-PROTOCOL.md):
// your bot runs on your machine, holds a lobby connection, and plays each
// match the platform pairs it into.
#pragma once

#include <string>

namespace chipzen {

struct ExternalOptions {
    std::string bot_id;   // your external_api bot's UUID
    std::string token;    // its cz_extbot_ token
    std::string env = "prod";  // prod | staging | local (ignored when url is set)
    std::string url;      // explicit lobby URL, overrides env
    int max_matches = 0;  // stop after this many matches; 0 = run until stopped
};

// Lobby URL for an environment: prod -> wss://chipzen.ai/ws/external/bot/{id}.
// Throws std::invalid_argument for an unknown environment name.
std::string lobby_url(const std::string& env, const std::string& bot_id);

// Run the lobby loop. Returns the process exit code.
int run_external(const ExternalOptions& options);

}  // namespace chipzen
