//! What [`run_bot`](crate::run_bot) and
//! [`run_external_bot`](crate::run_external_bot) play: a bot of any game.
//!
//! A poker bot is a [`Bot`]. Every other game has a trait of its own and a
//! wrapper, `Game<B>`, that a bot is started in, and implements [`Playable`] for
//! that wrapper. Two blanket implementations, `impl<B: Bot> Playable for B` and
//! `impl<B: GameBot> Playable for B`, would conflict (E0119), and a marker
//! parameter that keeps them apart would be one more type parameter on
//! `run_bot`, which breaks `run_bot::<MyBot>(..)`.
//!
//! To add a game:
//!
//! 1. a module with its trait, its wrapper, `impl Playable for Game<B>` and a
//!    [`Player`], built on [`handshake`](crate::client::handshake),
//!    [`send_turn_action`](crate::client::send_turn_action) and
//!    [`call_hook`](crate::client::call_hook);
//! 2. its lines in `lib.rs`;
//! 3. its actions in [`Action`](crate::Action), if they need parameters.
//!
//! The tests at the end of this file do it for two toy games.

use crate::bot::Bot;
use crate::client::{run_session_with, MessageReader, MessageWriter, SessionContext};
use crate::error::Error;
use crate::lobby_challenges::InboundChallenge;
use crate::replaced::ReplacedAnswers;
use async_trait::async_trait;
use serde_json::Value;

/// Anything [`run_bot`](crate::run_bot) and
/// [`run_external_bot`](crate::run_external_bot) can play: a poker bot (every
/// [`Bot`]), or a bot of another game in that game's wrapper, such as
/// [`BigBadBots`](crate::BigBadBots)`(my_bot)`.
///
/// You do not implement it. Its methods and constants are not part of the API
/// and can change. Name it only in a function of your own that takes a bot of
/// any game:
///
/// ```no_run
/// # use chipzen_bot::{run_bot, AnyBot, Error, RunBotOptions};
/// async fn play(bot: impl AnyBot) -> Result<(), Error> {
///     let url = std::env::var("CHIPZEN_WS_URL").unwrap();
///     run_bot(&url, bot, RunBotOptions::default()).await.map(|_| ())
/// }
/// ```
#[diagnostic::on_unimplemented(
    message = "`{Self}` cannot be started as a bot",
    note = "a poker bot implements `Bot`",
    note = "a bot of another game is started in its wrapper, such as `BigBadBots(my_bot)`"
)]
pub trait AnyBot: Playable {}

impl<B: Playable> AnyBot for B {}

/// The inside of [`AnyBot`]. Its name is not reachable from outside the crate,
/// but its methods are, through `AnyBot`: the documentation there says that they
/// can change.
#[diagnostic::on_unimplemented(
    message = "`{Self}` cannot be started as a bot",
    note = "a poker bot implements `Bot`",
    note = "a bot of another game is started in its wrapper, such as `BigBadBots(my_bot)`"
)]
pub trait Playable: Sized + Send + 'static {
    /// The one game this bot plays, declared as `supported_games` when the user
    /// gives no list. `None` for a poker bot.
    const GAME: Option<&'static str>;

    type Player: Player;

    /// Take a seat with this bot, for all connections of one match.
    fn sit(self, safe_mode: bool) -> Result<Self::Player, Error>;

    fn answers_challenges() -> bool;
    fn on_challenge(&mut self, challenge: &InboundChallenge) -> Option<bool>;
    fn on_challenge_update(&mut self, msg: &Value);
}

/// A bot in its match, and what the client keeps of that match between two
/// connections.
#[async_trait]
pub trait Player: Send {
    /// Whether this game has its own clock, which runs on while the bot is not
    /// connected.
    const OWN_CLOCK: bool;

    /// Whether the last connection of a game with its own clock brought a new
    /// request. Asking resets it.
    fn progressed(&mut self) -> bool;

    /// Play one connection. The result is that of
    /// [`_run_session`](crate::client::_run_session).
    async fn session<R: MessageReader, W: MessageWriter>(
        &mut self,
        reader: &mut R,
        writer: &mut W,
        ctx: &SessionContext,
    ) -> Result<Option<Value>, Error>;
}

/// A poker bot decides on the session loop.
pub struct Poker<B> {
    bot: B,
    game_refused: bool,
}

impl<B: Bot> Playable for B {
    const GAME: Option<&'static str> = None;
    type Player = Poker<B>;

    fn sit(self, _safe_mode: bool) -> Result<Poker<B>, Error> {
        Ok(Poker {
            bot: self,
            game_refused: false,
        })
    }

    fn answers_challenges() -> bool {
        <B as Bot>::answers_challenges()
    }

    fn on_challenge(&mut self, challenge: &InboundChallenge) -> Option<bool> {
        Bot::on_challenge(self, challenge)
    }

    fn on_challenge_update(&mut self, msg: &Value) {
        Bot::on_challenge_update(self, msg);
    }
}

#[async_trait]
impl<B: Bot> Player for Poker<B> {
    const OWN_CLOCK: bool = false;

    fn progressed(&mut self) -> bool {
        false
    }

    async fn session<R: MessageReader, W: MessageWriter>(
        &mut self,
        reader: &mut R,
        writer: &mut W,
        ctx: &SessionContext,
    ) -> Result<Option<Value>, Error> {
        let mut replaced = ReplacedAnswers::new(ctx.token.as_deref(), ctx.ticket.as_deref());
        run_session_with(
            reader,
            writer,
            &mut self.bot,
            ctx,
            &mut replaced,
            &mut self.game_refused,
        )
        .await
    }
}

/// Two toy games next to poker and Big Bad Bots, each with a trait and a
/// wrapper of its own. All four play a match, with a reconnect, over real
/// sockets.
#[cfg(test)]
mod tests {
    use super::*;
    use crate::bigbadbots::{load_fixtures, FightAction, FightState};
    use crate::client::{call_hook, handshake, send_turn_action, FallbackAction};
    use crate::{
        run_bot, run_external_bot, Action, BigBadBots, BigBadBotsBot, ChipzenConfig, GameState,
        RetryPolicy, RunBotOptions, RunExternalOptions,
    };
    use futures_util::{SinkExt, StreamExt};
    use serde_json::json;
    use std::time::Duration;
    use tokio::net::{TcpListener, TcpStream};
    use tokio_tungstenite::tungstenite::handshake::server::{Request, Response};
    use tokio_tungstenite::tungstenite::Message;
    use tokio_tungstenite::{accept_hdr_async, WebSocketStream};

    // --- Take stones: turn by turn, a list of legal moves, a clock ---------

    trait StonesBot: Send + 'static {
        fn take(&mut self, moves: &[String], clock_ms: i64) -> String;
        fn on_match_start(&mut self, _msg: &Value) {}
    }

    struct Stones<B: StonesBot>(B);

    struct StonesPlayer<B> {
        bot: B,
        /// The last request and its answer, sent again when it is asked again.
        kept: Option<(Value, String)>,
        progressed: bool,
    }

    impl<B: StonesBot> Playable for Stones<B> {
        const GAME: Option<&'static str> = Some("stones");
        type Player = StonesPlayer<B>;

        fn sit(self, _safe_mode: bool) -> Result<StonesPlayer<B>, Error> {
            Ok(StonesPlayer {
                bot: self.0,
                kept: None,
                progressed: false,
            })
        }
        fn answers_challenges() -> bool {
            false
        }
        fn on_challenge(&mut self, _: &InboundChallenge) -> Option<bool> {
            None
        }
        fn on_challenge_update(&mut self, _: &Value) {}
    }

    #[async_trait]
    impl<B: StonesBot> Player for StonesPlayer<B> {
        const OWN_CLOCK: bool = true;

        fn progressed(&mut self) -> bool {
            std::mem::take(&mut self.progressed)
        }

        async fn session<R: MessageReader, W: MessageWriter>(
            &mut self,
            reader: &mut R,
            writer: &mut W,
            ctx: &SessionContext,
        ) -> Result<Option<Value>, Error> {
            toy_session(reader, writer, ctx, "stones", |msg| {
                if msg["type"] == "match_start" {
                    let bot = &mut self.bot;
                    call_hook("on_match_start", ctx.safe_mode, || bot.on_match_start(msg))?;
                    return Ok(None);
                }
                if let Some((id, answer)) = &self.kept {
                    if *id == msg["request_id"] {
                        return Ok(Some(answer.clone()));
                    }
                }
                self.progressed = true;
                let moves: Vec<String> = serde_json::from_value(msg["valid_actions"].clone())?;
                let answer = self
                    .bot
                    .take(&moves, msg["state"]["clock_ms"].as_i64().unwrap());
                self.kept = Some((msg["request_id"].clone(), answer.clone()));
                Ok(Some(answer))
            })
            .await
        }
    }

    // --- Walk: step by step, no clock ---------------------------------------

    trait WalkBot: Send + 'static {
        fn step(&mut self, position: i64) -> &'static str;
    }

    struct Walk<B: WalkBot>(B);

    struct WalkPlayer<B>(B);

    impl<B: WalkBot> Playable for Walk<B> {
        const GAME: Option<&'static str> = Some("walk");
        type Player = WalkPlayer<B>;

        fn sit(self, _safe_mode: bool) -> Result<WalkPlayer<B>, Error> {
            Ok(WalkPlayer(self.0))
        }
        fn answers_challenges() -> bool {
            false
        }
        fn on_challenge(&mut self, _: &InboundChallenge) -> Option<bool> {
            None
        }
        fn on_challenge_update(&mut self, _: &Value) {}
    }

    #[async_trait]
    impl<B: WalkBot> Player for WalkPlayer<B> {
        const OWN_CLOCK: bool = false;

        fn progressed(&mut self) -> bool {
            false
        }

        async fn session<R: MessageReader, W: MessageWriter>(
            &mut self,
            reader: &mut R,
            writer: &mut W,
            ctx: &SessionContext,
        ) -> Result<Option<Value>, Error> {
            toy_session(reader, writer, ctx, "walk", |msg| {
                let position = msg["state"]["position"].as_i64();
                Ok(position.map(|at| self.0.step(at).to_string()))
            })
            .await
        }
    }

    /// The message loop both toys share. `answer` gets every message.
    async fn toy_session<R: MessageReader, W: MessageWriter>(
        reader: &mut R,
        writer: &mut W,
        ctx: &SessionContext,
        game: &str,
        mut answer: impl FnMut(&Value) -> Result<Option<String>, Error> + Send,
    ) -> Result<Option<Value>, Error> {
        let own = [game.to_string()];
        let games = ctx.supported_games.as_deref().unwrap_or(&own);
        if !handshake(reader, writer, ctx, Some(game), Some(games)).await? {
            return Ok(None);
        }
        while let Some(raw) = reader.next().await? {
            let msg: Value = serde_json::from_str(&raw)?;
            if msg["type"] == "match_end" {
                return Ok(Some(msg));
            }
            if let Some(action) = answer(&msg)? {
                let id = msg["request_id"].as_str().unwrap();
                let action = FallbackAction::Raw(action);
                send_turn_action(writer, &ctx.match_id, id, action).await?;
            }
        }
        Ok(None)
    }

    // --- One bot for each game ----------------------------------------------

    /// Plays all four: which trait is used is up to the wrapper.
    #[derive(Default)]
    struct Everything {
        started: bool,
        asked: usize,
    }

    impl Bot for Everything {
        fn decide(&mut self, state: &GameState) -> Action {
            if state.to_call > 0 {
                Action::Call
            } else {
                Action::Check
            }
        }
    }
    impl BigBadBotsBot for Everything {
        fn act(&mut self, state: &FightState) -> Action {
            Action::act(match state.request_id.as_str() {
                "1" => FightAction::KickLow,
                _ => FightAction::Block,
            })
        }
    }
    impl StonesBot for Everything {
        fn on_match_start(&mut self, _: &Value) {
            self.started = true;
        }
        fn take(&mut self, moves: &[String], clock_ms: i64) -> String {
            assert!(self.started && clock_ms > 0);
            // Another answer every time, so that a second call would show.
            self.asked += 1;
            moves[self.asked - 1].clone()
        }
    }
    impl WalkBot for Everything {
        fn step(&mut self, position: i64) -> &'static str {
            if position < 3 {
                "right"
            } else {
                "left"
            }
        }
    }

    // --- The server ------------------------------------------------------------

    /// The two requests of a match, and how a table of this game says hello.
    struct Script {
        hello: Value,
        requests: [Value; 2],
    }

    fn script(game: &str, requests: [Value; 2]) -> Script {
        let mut hello = json!({ "type": "hello", "match_id": "m1", "selected_version": "1.0" });
        if game != "poker" {
            hello["game"] = json!({ "game_type": game, "variant": game, "state_shape": game });
        }
        let mut number = 0;
        let requests = requests.map(|mut request| {
            number += 1;
            request["type"] = json!("turn_request");
            request["match_id"] = json!("m1");
            request["request_id"] = json!(number.to_string());
            request
        });
        Script { hello, requests }
    }

    type Socket = WebSocketStream<TcpStream>;

    async fn accept(listener: &TcpListener) -> Socket {
        let choose = |offer: &Request, mut answer: Response| {
            if offer.headers().contains_key("sec-websocket-protocol") {
                let chosen = crate::BOT_TOKEN_SUBPROTOCOL.parse().unwrap();
                let headers = answer.headers_mut();
                headers.insert("sec-websocket-protocol", chosen);
            }
            Ok(answer)
        };
        let (stream, _) = listener.accept().await.unwrap();
        accept_hdr_async(stream, choose).await.unwrap()
    }

    async fn send(socket: &mut Socket, message: Value) {
        let text = Message::Text(message.to_string());
        socket.send(text).await.unwrap();
    }

    /// The bot's next frame of this type.
    async fn next(socket: &mut Socket, kind: &str) -> Value {
        loop {
            if let Message::Text(text) = socket.next().await.unwrap().unwrap() {
                let frame: Value = serde_json::from_str(&text).unwrap();
                if frame["type"] == kind {
                    return frame;
                }
            }
        }
    }

    /// Serves one match on two connections: the first breaks after the first
    /// answer, and the second asks the same again. Returns what the bot declared
    /// and its answers.
    async fn serve(listener: &TcpListener, script: Script) -> (Value, Vec<String>) {
        let [first, second] = script.requests;
        let mut answers = Vec::new();
        let mut declared = Value::Null;
        for requests in [vec![first.clone()], vec![first, second]] {
            let last = requests.len() == 2;
            let mut socket = accept(listener).await;
            send(&mut socket, script.hello.clone()).await;
            declared = next(&mut socket, "hello").await["supported_games"].clone();
            send(
                &mut socket,
                json!({ "type": "match_start", "match_id": "m1", "seats": [] }),
            )
            .await;
            for request in requests {
                send(&mut socket, request).await;
                let answer = next(&mut socket, "turn_action").await;
                answers.push(answer["action"].as_str().unwrap().to_string());
            }
            if last {
                send(
                    &mut socket,
                    json!({ "type": "match_end", "match_id": "m1" }),
                )
                .await;
                while let Some(Ok(_)) = socket.next().await {}
            }
        }
        (declared, answers)
    }

    /// Play the script through both entry points; both must go the same way.
    async fn play<B: AnyBot>(factory: fn() -> B, script: fn() -> Script) -> (Value, Vec<String>) {
        let retry_policy = RetryPolicy::new(3, 5, 10, 1.0).unwrap();
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let url = format!("ws://{address}/ws/match/m1/bot");
        let options = RunBotOptions {
            retry_policy,
            ..RunBotOptions::default()
        };
        let (end, direct) = tokio::join!(
            run_bot(&url, factory(), options),
            serve(&listener, script())
        );
        assert_eq!(end.unwrap().unwrap()["type"], "match_end");

        let options = RunExternalOptions {
            url: Some(format!("ws://{address}/ws/external/bot/b1")),
            token: Some("cz_extbot_x".into()),
            config: Some(ChipzenConfig::default()),
            retry_policy: Some(retry_policy),
            max_matches: Some(1),
            ..RunExternalOptions::default()
        };
        let server = async {
            let mut lobby = accept(&listener).await;
            send(&mut lobby, json!({ "type": "hello" })).await;
            let matched =
                json!({ "type": "matched", "match_id": "m1", "gateway_ws_url": "/ws/match" });
            send(&mut lobby, matched).await;
            let served = serve(&listener, script()).await;
            send(&mut lobby, json!({ "type": "evict" })).await;
            served
        };
        let (results, remote) = tokio::join!(run_external_bot(factory, options), server);
        let results = results.unwrap();
        assert!(results.len() == 1 && results[0].end.is_some());
        assert_eq!(direct, remote);
        direct
    }

    async fn in_time<T>(played: impl std::future::Future<Output = T>) -> T {
        let limit = Duration::from_secs(20);
        let played = tokio::time::timeout(limit, played).await;
        played.expect("the matches should be over")
    }

    #[tokio::test]
    async fn a_poker_match() {
        let script = || {
            script(
                "poker",
                [5, 0].map(|to_call| {
                    let state = json!({ "hand_number": 1, "phase": "preflop", "to_call": to_call });
                    json!({ "valid_actions": ["fold", "call", "check"], "state": state })
                }),
            )
        };
        let (declared, answers) = in_time(play(Everything::default, script)).await;
        assert_eq!(declared, Value::Null);
        assert_eq!(answers, ["call", "call", "check"]);
    }

    #[tokio::test]
    async fn a_big_bad_bots_match() {
        let script = || {
            let fight = |request: &Value| request["state"]["phase"] == "fight";
            let mut fixtures = load_fixtures().into_iter().map(|f| f.request);
            let mut request = fixtures.find(fight).unwrap();
            request.as_object_mut().unwrap().remove("seq");
            request["timeout_ms"] = json!(5000);
            script("bigbadbots", [request.clone(), request])
        };
        let (declared, answers) = in_time(play(|| BigBadBots(Everything::default()), script)).await;
        assert_eq!(declared, json!(["bigbadbots"]));
        assert_eq!(answers, ["kick_low", "kick_low", "block"]);
    }

    #[tokio::test]
    async fn a_toy_game_by_turns_with_a_clock_and_a_kept_answer() {
        let script = || {
            let request = json!({ "valid_actions": ["one", "two"], "state": { "clock_ms": 900 } });
            script("stones", [request.clone(), request])
        };
        let (declared, answers) = in_time(play(|| Stones(Everything::default()), script)).await;
        assert_eq!(declared, json!(["stones"]));
        assert_eq!(answers, ["one", "one", "two"]);
    }

    #[tokio::test]
    async fn a_toy_game_by_steps() {
        let script = || {
            script(
                "walk",
                [1, 4].map(|position| json!({ "state": { "position": position } })),
            )
        };
        let (declared, answers) = in_time(play(|| Walk(Everything::default()), script)).await;
        assert_eq!(declared, json!(["walk"]));
        assert_eq!(answers, ["right", "right", "left"]);
    }
}
