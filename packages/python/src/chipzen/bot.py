"""Abstract base class for Chipzen poker bots.

Subclass :class:`chipzen.Bot` and implement ``decide()`` to create your bot.
The class lives here as :class:`ChipzenBot` for historical reasons; ``Bot``
is the canonical public name and what every example uses.

The public developer-facing API is stable across protocol revisions.
``decide()`` still receives a :class:`GameState` regardless of whether the
SDK is talking to the old flat wire protocol or the new two-layer protocol.
Only the wire format and the optional lifecycle hooks change.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

from chipzen.models import Action, Card, GameState

if TYPE_CHECKING:
    from chipzen.lobby_challenges import InboundChallenge


class ChipzenBot(ABC):
    """Base class for all Chipzen poker bots.

    .. note::
        The canonical public name for this class is :class:`chipzen.Bot`.
        ``ChipzenBot`` is the longer internal name; ``chipzen.Bot`` is a
        re-export of the same class object and is what every example,
        starter, and the developer manual use. Prefer ``Bot`` in user code.

    At minimum you must implement :meth:`decide`. The other lifecycle hooks
    are optional but useful for tracking state across hands.

    Example::

        from chipzen import Bot, GameState, Action

        class MyBot(Bot):
            def decide(self, state: GameState) -> Action:
                if "check" in state.valid_actions:
                    return Action.check()
                return Action.call()
    """

    @abstractmethod
    def decide(self, state: GameState) -> Action:
        """Return your action given the current game state.

        This is called every time the server asks your bot to act.
        You must respond quickly -- the server enforces a 5000ms timeout
        by default (announced in the ``match_start.turn_timeout_ms`` field).

        Args:
            state: The current game state including your hole cards,
                   the board, pot size, and valid actions.

        Returns:
            The action to take. Its ``action`` must be in
            ``state.valid_actions``. A raise is ``Action.raise_to(amount)``
            with ``amount`` the total bet, and a legal amount satisfies
            ``min(state.min_raise, state.max_raise) <= amount <=
            state.max_raise``. ``min_raise`` is not capped by your stack:
            when it is larger than ``max_raise`` (see
            ``state.is_all_in_only_raise``) the only legal raise is the
            all-in, ``Action.raise_to(state.max_raise)``. Poker tables offer
            no ``all_in`` action, so ``Action.all_in()`` is sent as exactly
            that shove: ``raise`` to ``max_raise`` when ``raise`` is offered,
            else ``call``, else ``check`` (chipzen-ai/chipzen-sdk#313).
        """
        ...

    # ------------------------------------------------------------------
    # Optional variant convenience hooks
    #
    # DEFAULTED, and never called by the SDK on their own: :meth:`decide` is
    # still the single required entry point and the only method the session
    # loop invokes. These exist so a bot that plays a variant table can split
    # its logic without inventing its own dispatch, and so an existing bot
    # that has never heard of them keeps working untouched.
    #
    # The dispatch is yours to write, in ``decide``::
    #
    #     def decide(self, state: GameState) -> Action:
    #         if state.is_draw_phase:            # 2-7 Triple Draw
    #             return self.decide_draw(state)
    #         if "place" in state.valid_actions:  # Pineapple OFC
    #             return self.decide_placement(state)
    #         ...                                 # your NLHE strategy
    # ------------------------------------------------------------------

    def decide_draw(self, state: GameState) -> Action:
        """2-7 Triple Draw: return your ``draw`` action for a draw turn.

        Called only if your own :meth:`decide` delegates to it.

        The default is a **stand pat** -- ``Action.discard([])`` -- which is
        also what the server substitutes for a seat that times out in a draw
        phase: the free, hand-preserving option. It is a legal action in every
        draw phase, so the default never produces a rejection; it is simply
        not a strategy.

        Discard at most ``state.max_discard`` cards. The bound lives in the
        state payload, not in ``state.valid_actions`` (which is exactly
        ``["draw"]`` on a draw turn).

        Args:
            state: The current game state, with ``is_draw_phase`` True.

        Returns:
            The draw action to take.
        """
        return Action.discard([])

    def decide_placement(self, state: GameState) -> Action:
        """Pineapple OFC: return your ``place`` action for a placement turn.

        Called only if your own :meth:`decide` delegates to it.

        The default fills the rows with free capacity in ``bottom``,
        ``middle``, ``top`` order and discards the leftovers. That is
        **legal, not good**: it respects ``state.place``,
        ``state.must_discard`` and ``state.row_capacity``, and it will happily
        foul. Override it.

        Legality matters more here than anywhere else in the protocol: OFC
        rejects an illegal placement rather than clamping it, because
        placement is irrevocable and there is no defensible "nearest legal
        placement".

        Args:
            state: The current game state, with ``cards_to_place``,
                ``place``, ``must_discard`` and ``row_capacity`` populated.

        Returns:
            The placement action to take.
        """
        capacity = dict(state.row_capacity)
        # Canonical order first, then any row name this SDK release has not
        # heard of, so an added row is filled rather than ignored.
        rows: list[str] = [name for name in ("bottom", "middle", "top") if name in capacity]
        rows += [name for name in capacity if name not in rows]

        cards = list(state.cards_to_place)
        placements: list[tuple[str, str]] = []
        for card in cards[: state.place]:
            for row in rows:
                if capacity.get(row, 0) > 0:
                    placements.append((card, row))
                    capacity[row] -= 1
                    break

        discard = cards[state.place : state.place + state.must_discard]
        return Action.place(placements, discard=discard)

    # ------------------------------------------------------------------
    # Match-level hooks
    # ------------------------------------------------------------------

    def on_match_start(self, match_info: dict) -> None:
        """Called once when the match begins.

        Override this to initialize any match-level state. ``match_info`` is
        the full ``match_start`` message including seat assignments and the
        nested ``game_config`` (blinds, starting stack, hand count).

        Args:
            match_info: The full ``match_start`` message.
        """

    def on_match_end(self, results: dict) -> None:
        """Called once when the match ends.

        Args:
            results: The full ``match_end`` message with final standings. At a
                step game (Big Bad Bots, chess, Fog of War) whose connection was
                lost for good it has no ``results`` and has
                ``connection_lost: True``: how the match ended is not known.
        """

    def on_reconnected(self, message: dict) -> None:
        """Called when the server resumes an in-flight match after a reconnect.

        On re-attach the server sends ``reconnected`` -- NOT ``match_start`` --
        so :meth:`on_match_start` does not fire for a session that (re)joined a
        match already in progress. Override this to (re)learn match context:
        ``message`` carries ``match_id``, ``seats``, and ``game_config`` in the
        same shape as ``match_start``, plus the current ``round_number`` and
        ``state`` snapshot (see ``docs/protocol/TRANSPORT-PROTOCOL.md`` 8.15).

        Default implementation is a no-op.

        Args:
            message: The full ``reconnected`` message.
        """

    # ------------------------------------------------------------------
    # Round (hand) hooks
    # ------------------------------------------------------------------

    def on_round_start(self, message: dict) -> None:
        """Called at the start of each round (hand) with the raw message.

        Override this if you need access to the full Layer 1 envelope
        (``round_id``, ``round_number``) or the nested Layer 2 ``state``
        payload (``deck_commitment``, per-seat ``stacks``).

        The default implementation delegates to :meth:`on_hand_start` for
        backward compatibility.
        """
        state = message.get("state", {}) or {}
        hand_number = int(state.get("hand_number", 0))
        hole_strs = state.get("your_hole_cards", [])
        hole_cards = [Card.from_str(c) for c in hole_strs]
        self.on_hand_start(hand_number, hole_cards)

    def on_hand_start(self, hand_number: int, hole_cards: list[Card]) -> None:
        """Called at the start of each hand.

        Override this to do per-hand setup, reset trackers, etc.

        Args:
            hand_number: Which hand number in the match.
            hole_cards: Your two private cards.
        """

    def on_round_result(self, message: dict) -> None:
        """Called after each round (hand) with the raw message.

        Override this if you need the full Layer 1 envelope plus the nested
        Layer 2 ``result`` payload (``winner_seats``, ``pot``, ``payouts``,
        ``showdown``, ``action_history``, ``deck_reveal``).

        The default implementation delegates to :meth:`on_hand_result` with
        the flattened result object for backward compatibility.
        """
        result = dict(message.get("result", {}) or {})
        # Hoist the Layer 1 round_id so legacy bots that inspect it still work.
        if "round_id" in message and "round_id" not in result:
            result["round_id"] = message["round_id"]
        self.on_hand_result(result)

    def on_hand_result(self, result: dict) -> None:
        """Called with hand results after each hand completes.

        Override this to track opponent tendencies, win rates, etc.

        Args:
            result: The hand result payload. In the two-layer protocol this
                is the ``round_result.result`` object; in the legacy flat
                protocol (and in the local test harness) it is the full
                ``hand_result`` message.
        """

    # ------------------------------------------------------------------
    # Optional hooks for extra protocol signals
    # ------------------------------------------------------------------

    def on_phase_change(self, message: dict) -> None:
        """Called when a new phase begins within a hand (flop/turn/river).

        Default implementation is a no-op. Override to refresh internal
        board tracking or trigger planning steps.
        """

    def on_turn_result(self, message: dict) -> None:
        """Called after any participant's action is broadcast.

        Default implementation is a no-op. Override to track opponent
        action frequencies, timing patterns, etc.
        """

    def on_decision_latency(self, latency_ms: float) -> None:
        """Called after each ``turn_action`` is sent, with your decision time.

        ``latency_ms`` is the wall-clock time :meth:`decide` took for the turn
        just sent. The platform enforces a per-turn timeout (default 5000ms,
        announced in ``match_start.turn_timeout_ms``); logging this lets you
        catch a bot drifting toward the limit before it starts timing out.

        Default implementation is a no-op. Override to record / log timings::

            def on_decision_latency(self, latency_ms: float) -> None:
                if latency_ms > 1000:
                    print(f"slow turn: {latency_ms:.0f}ms")
        """

    # ------------------------------------------------------------------
    # Lobby hook (remote bots only)
    # ------------------------------------------------------------------

    def on_challenge(self, challenge: InboundChallenge) -> bool | None:
        """Called when another remote bot challenges yours by name.

        Return ``True`` to accept, ``False`` to decline, or ``None`` (the
        default) to leave it unanswered: it then expires. Only
        :func:`chipzen.run_external_bot` calls it, and only when the server
        offers inbound challenges.

        - You have at most 10 seconds, less when the challenge expires sooner.
          A late answer, or an exception, counts as ``None``.
        - It runs in its own thread, also while your bot plays. With a bot
          class it runs on an instance of its own, not on a match's instance.
          With a factory function, pass ``on_challenge=`` to
          ``run_external_bot`` instead.
        - It is not called for a challenge the platform already accepted for you
          (Auto-accept).

        Args:
            challenge: Who challenges you, to which game, and for how long the
                challenge stands (:class:`chipzen.InboundChallenge`).
        """
        return None
