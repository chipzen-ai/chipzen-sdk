"""A chess bot that plays through a UCI engine you supply.

:class:`UciBridgeBot` is a :class:`chipzen.ChessBot` that starts a UCI chess
engine (a binary you put in your bot image; none is bundled), and for each
request sends it the game so far and a time limit, then answers with the
engine's ``bestmove``. Nothing here knows the rules of chess: the platform
lists the legal moves, and the bridge only checks the engine's answer against
that list.

The mapping (game-interface spec 6.5.3):

======================  ==============================================================
Step                    UCI
======================  ==============================================================
start                   ``uci`` (wait for ``uciok``), each ``setoption``, ``isready``
new match               ``ucinewgame``, ``isready``
each request            ``position fen <start_fen> moves <moves...>``, then
                        :meth:`~UciBridgeBot.go_command`: ``go movetime <ms>``, or the
                        clocks with :attr:`~UciBridgeBot.clock_times`
answer                  ``bestmove e2e4`` becomes ``{"action": "move", "params": {"move": "e2e4"}}``
match end               ``quit``
======================  ==============================================================

**Fallback.** When the engine answers a move that is not in
``state.legal_moves``, answers ``bestmove (none)``, takes longer than its
deadline, or has died, the bridge plays :meth:`~chipzen.ChessBot.fallback_move`
(a move from the list) and logs a warning. A late ``bestmove`` is discarded
before the next search, and a dead engine is restarted at the next request.
An engine that gives no answer to its first :data:`MAX_SILENT_MOVES` moves is not
asked again in that match, and one error says what to change.

Configure it with class attributes, or the environment:

- :attr:`~UciBridgeBot.engine_path` (or ``CHIPZEN_UCI_ENGINE``): the engine
  binary, and any arguments in :attr:`~UciBridgeBot.engine_args`;
- :attr:`~UciBridgeBot.uci_options`: ``setoption`` values, e.g.
  ``{"Threads": 1, "Hash": 64}``;
- :attr:`~UciBridgeBot.clock_times`: ``True`` for an engine that reads only the
  clock (``wtime`` / ``btime``) and does not answer ``go movetime``.

Example::

    from chipzen.chess_uci import UciBridgeBot

    class MyEngine(UciBridgeBot):
        engine_path = "/bot/engine/my-engine"
        uci_options = {"Threads": 1, "Hash": 64}
"""

from __future__ import annotations

import logging
import os
import queue
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from typing import Any, ClassVar

from chipzen.chess import ChessState
from chipzen.chess_bot import ChessBot

logger = logging.getLogger("chipzen")

#: The environment variable that overrides :attr:`UciBridgeBot.engine_path`.
ENGINE_ENV = "CHIPZEN_UCI_ENGINE"

#: Longest line read from the engine. Longer lines are cut (an ``info`` line
#: can be long; a ``bestmove`` line never is).
MAX_LINE = 4096

#: After this many moves in a row without an answer, an engine that has not
#: answered once in the match is not asked again.
MAX_SILENT_MOVES = 3


class UciEngineError(RuntimeError):
    """The engine could not be started, or stopped answering the handshake."""


class UciEngine:
    """A UCI engine process: write commands, read lines with a deadline.

    A reader thread copies the engine's stdout into a queue, so every read can
    time out on any platform. Not thread-safe; one caller at a time.
    """

    def __init__(self, command: Sequence[str]) -> None:
        self.command = list(command)
        self._proc: subprocess.Popen[str] | None = None
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._eof = False

    @property
    def alive(self) -> bool:
        """Whether the engine process is running and its output is still open."""
        return self._proc is not None and not self._eof and self._proc.poll() is None

    def start(self) -> None:
        """Start the process.

        Raises:
            UciEngineError: the binary is missing or cannot be run.
        """
        try:
            self._proc = subprocess.Popen(
                self.command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except OSError as exc:
            raise UciEngineError(f"cannot start the UCI engine {self.command!r}: {exc}") from exc
        self._lines = queue.Queue()
        self._eof = False
        threading.Thread(
            target=self._read, args=(self._proc, self._lines), name="uci-reader", daemon=True
        ).start()

    @staticmethod
    def _read(proc: subprocess.Popen[str], lines: queue.Queue[str | None]) -> None:
        stdout = proc.stdout
        if stdout is None:  # pragma: no cover - always a pipe here
            lines.put(None)
            return
        try:
            for line in stdout:
                lines.put(line[:MAX_LINE].strip())
        except (OSError, ValueError):  # pragma: no cover - the pipe closed under us
            pass
        lines.put(None)
        try:
            stdout.close()
        except OSError:  # pragma: no cover
            pass

    def send(self, line: str) -> bool:
        """Write one command. ``False`` if the engine is gone."""
        if self._proc is None or self._proc.stdin is None or not self.alive:
            return False
        try:
            self._proc.stdin.write(line + "\n")
            self._proc.stdin.flush()
        except (OSError, ValueError):
            return False
        return True

    def read_until(self, prefix: str, deadline: float) -> str | None:
        """Read lines until one starts with ``prefix``; return it.

        ``None`` when ``deadline`` (a :func:`time.monotonic` value) passes or
        the engine's output ends first. Lines before it are discarded.
        """
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                line = self._lines.get(timeout=remaining)
            except queue.Empty:
                return None
            if line is None:
                self._eof = True
                self._lines.put(None)  # stay at end of output for later reads
                return None
            if line == prefix or line.startswith(prefix + " "):
                return line

    def close(self, grace_s: float = 0.5) -> None:
        """Send ``quit`` and stop the process.

        The reader thread closes the engine's stdout. Closing it here would wait
        for that thread, which reads until every process the engine started has
        ended: an engine that leaves one running would block the bot for good.
        """
        proc = self._proc
        if proc is None:
            return
        self.send("quit")
        try:
            proc.wait(timeout=grace_s)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=grace_s)
            except subprocess.TimeoutExpired:  # pragma: no cover
                pass
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except OSError:  # pragma: no cover
                pass
        self._proc = None


class UciBridgeBot(ChessBot):
    """A :class:`~chipzen.ChessBot` that plays the moves of a UCI engine you supply.

    Override :meth:`movetime_ms` or :meth:`go_command` to change how time is
    spent.
    """

    #: The engine binary. ``CHIPZEN_UCI_ENGINE`` in the environment overrides it.
    engine_path: ClassVar[str | None] = None

    #: Extra command-line arguments for the engine.
    engine_args: ClassVar[Sequence[str]] = ()

    #: ``setoption name <key> value <value>`` for each entry, sent at start-up.
    uci_options: ClassVar[Mapping[str, Any]] = {}

    #: Send the clocks (``go wtime ... btime ... winc ... binc ...``) in place of
    #: ``go movetime``, for an engine that reads only those. The engine then
    #: decides how long it thinks, and :attr:`moves_to_go` is not used.
    clock_times: ClassVar[bool] = False

    #: How long the engine may take to answer ``uci`` and ``isready`` at start-up.
    startup_timeout_ms: ClassVar[int] = 10_000

    #: Time kept back from every search, on top of :attr:`send_margin_ms`, for
    #: the engine to print ``bestmove`` and the bridge to read it.
    engine_margin_ms: ClassVar[int] = 100

    #: Shortest search ever asked for.
    min_movetime_ms: ClassVar[int] = 20

    #: The bank is spent as if this many more moves were to come, or as many as
    #: are left before the ply cap draws the game, if fewer.
    moves_to_go: ClassVar[int] = 30

    #: After asking a late engine to ``stop``, how long to wait for its ``bestmove``.
    stop_grace_ms: ClassVar[int] = 50

    def __init__(self) -> None:
        self._engine: UciEngine | None = None
        self._stale_search = False
        self._answered = False  # whether the engine answered a move in this match
        self._silent_moves = 0  # moves in a row without an answer
        # Held while the engine is in use: by the warm-up thread at match
        # start and by choose_move (which runs on a worker thread).
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    # Configuration
    # ------------------------------------------------------------------

    def engine_command(self) -> list[str]:
        """The command that starts the engine.

        Raises:
            UciEngineError: no engine is configured.
        """
        path = os.environ.get(ENGINE_ENV) or self.engine_path
        if not path:
            raise UciEngineError(
                f"no UCI engine configured: set {type(self).__name__}.engine_path or {ENGINE_ENV}"
            )
        return [path, *self.engine_args]

    def movetime_ms(self, state: ChessState) -> int:
        """How long the engine may search this move, in ms.

        The free window plus an even share of the bank, less the margins, and
        never more than the request allows. The bank is shared over
        :attr:`moves_to_go` moves, or over the moves left before the ply cap
        (``state.own_moves_left``) when that is fewer.
        """
        clock = state.clock
        moves_to_go = self.moves_to_go
        left = state.own_moves_left
        if left is not None:
            moves_to_go = min(moves_to_go, left)
        share = clock.my_bank_ms // max(moves_to_go, 1)
        spend = clock.window_ms + share - self.send_margin_ms - self.engine_margin_ms
        ceiling = state.timeout_ms - self.send_margin_ms - self.engine_margin_ms
        return max(self.min_movetime_ms, min(spend, ceiling))

    def go_command(self, state: ChessState) -> str:
        """The ``go`` command for this move: ``go movetime <movetime_ms>``.

        With :attr:`clock_times` it is ``go wtime <ms> btime <ms> winc <ms> binc
        <ms>``. A UCI clock has no free window, so each side's time is its bank
        plus the window, and the window is also the increment. The margins are
        taken off your own numbers.
        """
        if not self.clock_times:
            return f"go movetime {self.movetime_ms(state)}"
        clock = state.clock
        margin = self.send_margin_ms + self.engine_margin_ms
        mine = (
            max(self.min_movetime_ms, clock.window_ms + clock.my_bank_ms - margin),
            max(self.min_movetime_ms, clock.window_ms - margin),
        )
        theirs = (clock.window_ms + clock.opp_bank_ms, clock.window_ms)
        white, black = (mine, theirs) if state.side == "white" else (theirs, mine)
        return f"go wtime {white[0]} btime {black[0]} winc {white[1]} binc {black[1]}"

    def _wait_ms(self, state: ChessState, go: str) -> int:
        """How long to wait for the answer to ``go`` before sending ``stop``.

        An engine that was given the clocks chooses its own time, so it gets the
        window and up to half the bank: a search that hangs must not cost all of it.
        """
        if "wtime" in go.split():
            return state.clock.window_ms + state.clock.my_bank_ms // 2
        return self.movetime_ms(state) + self.engine_margin_ms

    # ------------------------------------------------------------------
    # Engine lifecycle
    # ------------------------------------------------------------------

    def _ensure_engine(self) -> UciEngine:
        engine = self._engine
        if engine is not None and engine.alive:
            return engine
        if engine is not None:
            logger.warning("the UCI engine stopped; restarting it")
            engine.close()
        engine = UciEngine(self.engine_command())
        engine.start()
        deadline = time.monotonic() + self.startup_timeout_ms / 1000.0
        engine.send("uci")
        if engine.read_until("uciok", deadline) is None:
            engine.close()
            raise UciEngineError("the UCI engine did not answer 'uci' with 'uciok'")
        for name, value in self.uci_options.items():
            if isinstance(value, bool):
                value = "true" if value else "false"
            engine.send(f"setoption name {name} value {value}")
        engine.send("ucinewgame")
        engine.send("isready")
        if engine.read_until("readyok", deadline) is None:
            engine.close()
            raise UciEngineError("the UCI engine did not answer 'isready' with 'readyok'")
        self._engine = engine
        self._stale_search = False
        return engine

    def close_engine(self) -> None:
        """Stop the engine process (``quit``). The next move starts it again."""
        if self._engine is not None:
            self._engine.close()
            self._engine = None

    def start_engine(self) -> bool:
        """Start the engine now and wait for it: ``uci``, the options, ``isready``.

        Call it before connecting (the starter's ``main()`` does): start-up
        is not on the clock, but anything still loading when the first
        request arrives is charged to that move. ``False`` (with an error
        logged) when the engine cannot start; moves are then the fallback
        until it does.
        """
        with self._lock:
            try:
                self._ensure_engine()
            except UciEngineError as exc:
                logger.error("%s; moves will be the fallback until it starts", exc)
                return False
        return True

    def on_match_start(self, match_info: dict) -> None:
        """Start the engine in the background (or reset it with ``ucinewgame``).

        Runs on a thread: the session loop must keep answering the server
        while a large engine loads. An engine started by :meth:`start_engine`
        before connecting only gets ``ucinewgame``.
        """
        super().on_match_start(match_info)
        self._answered = False
        self._silent_moves = 0
        threading.Thread(target=self._warm_up, name="uci-warm-up", daemon=True).start()

    def _warm_up(self) -> None:
        with self._lock:
            try:
                engine = self._ensure_engine()
            except UciEngineError as exc:
                logger.error("%s; moves will be the fallback until it starts", exc)
                return
            engine.send("ucinewgame")
            engine.send("isready")
            engine.read_until("readyok", time.monotonic() + self.startup_timeout_ms / 1000.0)

    def on_match_end(self, results: dict) -> None:
        """Stop the engine."""
        self.close_engine()

    # ------------------------------------------------------------------
    # One move
    # ------------------------------------------------------------------

    def choose_move(self, state: ChessState) -> str:
        """Ask the engine for its move; fall back to a listed move on any problem."""
        started = time.monotonic()
        if not self._answered and self._silent_moves >= MAX_SILENT_MOVES:
            return self.fallback_move(state)  # _no_answer() said so
        # The bridge's own deadline ends before the SDK's (timeout_ms less
        # send_margin_ms), so the bridge always answers first.
        deadline = started + max(state.timeout_ms - self.send_margin_ms, 1) / 1000.0
        if not self._lock.acquire(timeout=max(deadline - time.monotonic(), 0.001)):
            logger.warning("the UCI engine is still starting; playing the fallback move")
            return self.fallback_move(state)
        try:
            return self._search(state, started, deadline)
        finally:
            self._lock.release()

    def _no_answer(self, state: ChessState, go: str, why: str) -> str:
        """Report a move without an answer, and play the fallback."""
        self._silent_moves += 1
        if self._answered or self._silent_moves < MAX_SILENT_MOVES:
            logger.warning("%s (%s); playing the fallback move", why, go)
            return self.fallback_move(state)
        if "wtime" in go.split():
            advice = "It must answer this command with 'bestmove <move>'."
        else:
            advice = (
                "If it reads only the clock (wtime and btime), use chess-pack's --clock-times, "
                "or set clock_times = True in bot.py."
            )
        logger.error(
            "the UCI engine did not answer its first %d moves (last command: %s), so it is not "
            "asked again in this match and every move is the fallback. %s",
            self._silent_moves,
            go,
            advice,
        )
        self.close_engine()
        return self.fallback_move(state)

    def _search(self, state: ChessState, started: float, deadline: float) -> str:
        try:
            engine = self._ensure_engine()
        except UciEngineError as exc:
            logger.error("%s; playing the fallback move", exc)
            return self.fallback_move(state)

        go = self.go_command(state)
        search_deadline = min(
            deadline - self.engine_margin_ms / 1000.0,
            started + self._wait_ms(state, go) / 1000.0,
        )
        if self._stale_search:
            # A search from an earlier request may still be printing. Wait for
            # it to finish, and drop its late bestmove.
            engine.send("stop")
            engine.send("isready")
            if engine.read_until("readyok", search_deadline) is None:
                self.close_engine()
                return self._no_answer(
                    state, go, "the UCI engine is still not ready; restarting it next move"
                )
            self._stale_search = False

        position = f"position fen {state.start_fen}"
        if state.moves:
            position += " moves " + " ".join(state.moves)
        if not (engine.send(position) and engine.send(go)):
            self.close_engine()
            return self._no_answer(state, go, "the UCI engine is gone")

        line = engine.read_until("bestmove", max(search_deadline, started + 0.001))
        if line is None and engine.alive:
            engine.send("stop")
            line = engine.read_until(
                "bestmove", min(deadline, time.monotonic() + self.stop_grace_ms / 1000.0)
            )
            if line is None:
                self._stale_search = True
        if line is None:
            return self._no_answer(state, go, "the UCI engine gave no bestmove in time")

        self._answered = True
        self._silent_moves = 0
        parts = line.split()
        move = parts[1] if len(parts) > 1 else ""
        if move not in state.legal_moves:
            logger.warning(
                "the UCI engine answered %r, which is not one of the legal moves; "
                "playing the fallback move",
                line,
            )
            return self.fallback_move(state)
        return move


__all__ = ["ENGINE_ENV", "UciBridgeBot", "UciEngine", "UciEngineError"]
