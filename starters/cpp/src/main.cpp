// Entry point for the Chipzen C++ starter bot.
//
// Two ways to play:
//
//   * Uploaded bot (default). The platform runs this binary in a container and
//     injects CHIPZEN_WS_URL + CHIPZEN_TOKEN (or CHIPZEN_TICKET). To test
//     locally, set them yourself or pass the URL as the first argument:
//         bot ws://localhost:8001/ws/match/<match_id>/bot
//
//   * Remote bot over the External-API. Runs on your machine with a
//     cz_extbot_ token; the platform matches and dispatches you:
//         bot run-external --bot-id <uuid> --token cz_extbot_... [--env prod|staging|local]
//                          [--url <lobby-url>] [--max-matches N]
//     The token and bot id can also come from CHIPZEN_EXTBOT_TOKEN and
//     CHIPZEN_BOT_ID, which keeps the token out of your shell history.
#include <cstdlib>
#include <exception>
#include <iostream>
#include <string>
#include <vector>

#include "external.hpp"
#include "match.hpp"
#include "ws_client.hpp"

namespace {

std::string env_or(const char* name, const std::string& fallback = "") {
    const char* value = std::getenv(name);
    return (value && *value) ? std::string{value} : fallback;
}

int run_uploaded(const std::vector<std::string>& args) {
    const std::string url = !args.empty() ? args[0] : env_or("CHIPZEN_WS_URL");
    if (url.empty()) {
        std::cerr << "error: CHIPZEN_WS_URL not set and no URL passed on the command line\n";
        return 1;
    }
    const std::string match_id = env_or("CHIPZEN_MATCH_ID", chipzen::match_id_from_url(url));

    // Exactly one credential. A local dev endpoint may accept an empty token.
    chipzen::Credential credential{"token", env_or("CHIPZEN_TOKEN")};
    if (credential.value.empty() && !env_or("CHIPZEN_TICKET").empty()) {
        credential = {"ticket", env_or("CHIPZEN_TICKET")};
    }

    chipzen::WsClient ws;
    std::cerr << "[bot] connecting to " << url << "\n";
    ws.connect(url, {chipzen::user_agent(), ""});
    return chipzen::play_match(ws, match_id, credential) ? 0 : 1;
}

int run_remote(const std::vector<std::string>& flags) {
    chipzen::ExternalOptions options;
    options.bot_id = env_or("CHIPZEN_BOT_ID");
    options.token = env_or("CHIPZEN_EXTBOT_TOKEN");
    options.env = env_or("CHIPZEN_ENV", "prod");
    for (std::size_t i = 0; i < flags.size(); ++i) {
        const std::string& flag = flags[i];
        const bool has_value = i + 1 < flags.size();
        if (flag == "--bot-id" && has_value) {
            options.bot_id = flags[++i];
        } else if (flag == "--token" && has_value) {
            options.token = flags[++i];
        } else if (flag == "--env" && has_value) {
            options.env = flags[++i];
        } else if (flag == "--url" && has_value) {
            options.url = flags[++i];
        } else if (flag == "--max-matches" && has_value) {
            options.max_matches = std::stoi(flags[++i]);
        } else {
            std::cerr << "error: unknown or incomplete flag " << flag << "\n";
            return 2;
        }
    }
    if (options.token.empty() || (options.bot_id.empty() && options.url.empty())) {
        std::cerr << "error: run-external needs --token (or CHIPZEN_EXTBOT_TOKEN) and "
                     "--bot-id (or CHIPZEN_BOT_ID)\n";
        return 2;
    }
    return chipzen::run_external(options);
}

}  // namespace

int main(int argc, char** argv) {
    std::vector<std::string> args(argv + 1, argv + argc);
    try {
        if (!args.empty() && args[0] == "run-external") {
            return run_remote({args.begin() + 1, args.end()});
        }
        return run_uploaded(args);
    } catch (const std::exception& e) {
        std::cerr << "error: " << e.what() << "\n";
        return 1;
    }
}
