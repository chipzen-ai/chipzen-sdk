// Unit test for the strategy: plain asserts, no framework. Run with
// `ctest --test-dir build` after building. Change these when you change
// decide().
#include <cstdlib>
#include <iostream>
#include <string>

#include <nlohmann/json.hpp>

#include "strategy.hpp"

namespace {

int failures = 0;

void check(bool ok, const std::string& what) {
    if (!ok) {
        std::cerr << "FAIL: " << what << "\n";
        ++failures;
    }
}

chipzen::TurnState turn(const nlohmann::json& state, const nlohmann::json& valid) {
    return chipzen::TurnState::from_turn_request({{"valid_actions", valid}, {"state", state}});
}

}  // namespace

int main() {
    using chipzen::decide;
    using chipzen::hand_key;
    using nlohmann::json;

    check(hand_key({"Ah", "Kd"}) == "AKo", "AhKd is AKo");
    check(hand_key({"Kd", "Ad"}) == "AKs", "KdAd is AKs, high card first");
    check(hand_key({"7c", "7h"}) == "77", "pairs have no suffix");
    check(hand_key({"Ah"}).empty(), "one card has no key");

    // Preflop, strong hand, raise offered: min-raise.
    auto d = decide(turn({{"phase", "preflop"}, {"your_hole_cards", {"Ah", "Kd"}}, {"to_call", 5},
                          {"min_raise", 20}, {"max_raise", 995}},
                         {"fold", "call", "raise"}));
    check(d.action == "raise" && d.amount == 20, "AKo raises to min_raise");

    // Short stack: min_raise above max_raise means the raise is the all-in.
    d = decide(turn({{"phase", "preflop"}, {"your_hole_cards", {"Qs", "Qd"}}, {"to_call", 10},
                     {"min_raise", 40}, {"max_raise", 25}},
                    {"fold", "call", "raise"}));
    check(d.action == "raise" && d.amount == 25, "short-stack raise is clamped to max_raise");

    // Preflop, weak hand facing a bet: call.
    d = decide(turn({{"phase", "preflop"}, {"your_hole_cards", {"7h", "2c"}}, {"to_call", 5},
                     {"min_raise", 20}, {"max_raise", 995}},
                    {"fold", "call", "raise"}));
    check(d.action == "call", "72o calls preflop");

    // Two aces are never folded preflop, whatever the price or the table.
    const json aces = {{"phase", "preflop"}, {"your_hole_cards", {"Ah", "As"}}};
    const struct {
        const char* what;
        json fields;
        json valid;
    } spots[] = {
        {"heads-up small blind",
         {{"pot", 15}, {"to_call", 5}, {"min_raise", 20}, {"max_raise", 1000}},
         {"fold", "call", "raise"}},
        {"heads-up big blind facing a raise",
         {{"pot", 40}, {"to_call", 20}, {"min_raise", 50}, {"max_raise", 1000}},
         {"fold", "call", "raise"}},
        {"heads-up big blind facing an all-in",
         {{"pot", 1010}, {"to_call", 990}, {"min_raise", 1990}, {"max_raise", 1000}},
         {"fold", "call"}},
        {"six seats, first to act",
         {{"pot", 15}, {"to_call", 10}, {"min_raise", 20}, {"max_raise", 1000},
          {"opponent_stacks", {1000, 1000, 1000, 1000, 1000}}},
         {"fold", "call", "raise"}},
    };
    for (const auto& spot : spots) {
        json state = aces;
        state.update(spot.fields);
        check(decide(turn(state, spot.valid)).action != "fold",
              std::string("aces are not folded: ") + spot.what);
    }

    // Postflop: check when free.
    d = decide(turn({{"phase", "flop"}, {"pot", 40}, {"to_call", 0}}, {"check", "raise"}));
    check(d.action == "check", "postflop checks when free");

    // Postflop: call up to half the pot, fold to more.
    d = decide(turn({{"phase", "turn"}, {"pot", 100}, {"to_call", 50}}, {"fold", "call", "raise"}));
    check(d.action == "call", "calls half the pot");
    d = decide(turn({{"phase", "river"}, {"pot", 100}, {"to_call", 80}}, {"fold", "call", "raise"}));
    check(d.action == "fold", "folds to a big bet");

    // A sparse state never throws, and the answer is still legal.
    d = decide(turn(json::object(), {"check", "fold"}));
    check(d.action == "check", "empty state: check");

    if (failures == 0) std::cout << "strategy_test: all checks passed\n";
    return failures == 0 ? EXIT_SUCCESS : EXIT_FAILURE;
}
