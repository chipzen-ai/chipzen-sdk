// Raises strong hands and calls with the rest preflop, check-call postflop.
//
//   Preflop:  raise a strong hand (pairs 77+, big broadways, suited aces);
//             otherwise call if there is something to call, whatever it
//             costs, else check.
//   Postflop: check when it is free, call up to half the pot, else fold.
//
// It is a starting point, not a strong bot: it never bluffs, ignores the
// board and sizes every raise at the minimum.
#include "strategy.hpp"

#include <algorithm>
#include <array>
#include <string_view>

namespace chipzen {

namespace {

// Strong preflop hands: pairs 77+, broadways, suited aces.
constexpr std::array<std::string_view, 19> kStrongHands = {
    "AA", "KK", "QQ", "JJ", "TT", "99", "88", "77", "AKs", "AKo",
    "AQs", "AQo", "AJs", "ATs", "KQs", "KQo", "KJs", "QJs", "JTs",
};

constexpr std::string_view kRankOrder = "23456789TJQKA";

std::int64_t int_or(const nlohmann::json& obj, const char* key, std::int64_t fallback) {
    auto it = obj.find(key);
    return (it != obj.end() && it->is_number_integer()) ? it->get<std::int64_t>() : fallback;
}

std::vector<std::string> strings_or_empty(const nlohmann::json& obj, const char* key) {
    std::vector<std::string> out;
    auto it = obj.find(key);
    if (it == obj.end() || !it->is_array()) return out;
    for (const auto& item : *it) {
        if (item.is_string()) out.push_back(item.get<std::string>());
    }
    return out;
}

}  // namespace

TurnState TurnState::from_turn_request(const nlohmann::json& msg) {
    TurnState s;
    s.valid_actions = strings_or_empty(msg, "valid_actions");
    auto it = msg.find("state");
    if (it == msg.end() || !it->is_object()) return s;
    const auto& st = *it;
    s.phase = st.value("phase", std::string{"preflop"});
    s.hole_cards = strings_or_empty(st, "your_hole_cards");
    s.board = strings_or_empty(st, "board");
    s.pot = int_or(st, "pot", 0);
    s.to_call = int_or(st, "to_call", 0);
    s.min_raise = int_or(st, "min_raise", 0);
    s.max_raise = int_or(st, "max_raise", 0);
    s.your_stack = int_or(st, "your_stack", 0);
    return s;
}

bool TurnState::can(const std::string& action) const {
    return std::find(valid_actions.begin(), valid_actions.end(), action) != valid_actions.end();
}

std::string hand_key(const std::vector<std::string>& cards) {
    if (cards.size() != 2 || cards[0].size() != 2 || cards[1].size() != 2) return {};
    char r0 = cards[0][0], s0 = cards[0][1];
    char r1 = cards[1][0], s1 = cards[1][1];
    if (kRankOrder.find(r0) < kRankOrder.find(r1)) {
        std::swap(r0, r1);
        std::swap(s0, s1);
    }
    std::string key{r0, r1};
    if (r0 != r1) key += (s0 == s1) ? 's' : 'o';
    return key;
}

Decision decide(const TurnState& state) {
    // Seat-count note: opponent_stacks in the full state lists every other
    // seat, so nothing here assumes heads-up. If you add opponent logic,
    // iterate over all of them.
    if (state.phase == "preflop") {
        const std::string key = hand_key(state.hole_cards);
        const bool strong =
            std::find(kStrongHands.begin(), kStrongHands.end(), key) != kStrongHands.end();
        if (strong && state.can("raise") && state.min_raise > 0) {
            // A min-raise. min_raise is not capped by your stack, so a short
            // stack can see min_raise > max_raise; the legal range is then
            // just the all-in (POKER-GAME-STATE-PROTOCOL.md section 5.4).
            // To size bigger, clamp your own total into the same range.
            return {"raise", std::min(state.min_raise, state.max_raise)};
        }
        if (state.to_call > 0 && state.can("call")) return {"call"};
        if (state.can("check")) return {"check"};
        return {"fold"};
    }

    // Postflop: check when free, call small, fold large.
    if (state.can("check")) return {"check"};
    if (state.can("call") && state.to_call <= state.pot / 2) return {"call"};
    if (state.can("fold")) return {"fold"};
    return {"check"};
}

}  // namespace chipzen
