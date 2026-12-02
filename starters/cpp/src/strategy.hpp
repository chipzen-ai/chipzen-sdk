// Chipzen starter bot: your strategy lives here (and in strategy.cpp).
//
// Replace decide() with your own. The rest of the starter (main.cpp,
// match.cpp, external.cpp, ws_client.cpp) handles the connection and the
// protocol and can stay as it is.
#pragma once

#include <cstdint>
#include <string>
#include <vector>

#include <nlohmann/json.hpp>

namespace chipzen {

// The fields of a turn_request this strategy reads. The full state has more
// (action_history, opponent_stacks, dealer_seat, ...): see
// docs/protocol/POKER-GAME-STATE-PROTOCOL.md section 5 and add what you need
// in TurnState::from_json.
struct TurnState {
    std::string phase;                    // "preflop", "flop", "turn", "river"
    std::vector<std::string> hole_cards;  // e.g. {"Ah", "Kd"}
    std::vector<std::string> board;       // 0, 3, 4 or 5 cards
    std::int64_t pot = 0;
    std::int64_t to_call = 0;    // 0 means checking is free
    std::int64_t min_raise = 0;  // raise-TO bounds, both 0 when raising is not legal
    std::int64_t max_raise = 0;
    std::int64_t your_stack = 0;
    std::vector<std::string> valid_actions;  // from the turn_request envelope

    // Build from a turn_request frame. Missing fields keep their defaults, so
    // a sparse or newer state never throws.
    static TurnState from_turn_request(const nlohmann::json& msg);

    bool can(const std::string& action) const;
};

// What to send back. `action` is one of the strings in valid_actions; for a
// "raise", `amount` is the TOTAL bet (raise-to), within [min_raise, max_raise].
// There is no "all_in" on the wire: going all-in is a raise to max_raise.
struct Decision {
    std::string action;
    std::int64_t amount = 0;  // used only for "raise"
};

// Tight-aggressive preflop, check-call postflop. The same strategy as the
// other Chipzen poker starters.
Decision decide(const TurnState& state);

// "AKo", "QJs", "77": the usual shorthand for two hole cards.
std::string hand_key(const std::vector<std::string>& cards);

}  // namespace chipzen
