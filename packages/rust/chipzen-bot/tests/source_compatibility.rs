//! Code for poker bots that compiled with 0.7.0. The functions here are never
//! called: this file only has to compile. Each is a spot that a change to the
//! signature of `run_bot` or `run_external_bot` can break.

#![allow(dead_code)]

use chipzen_bot::bigbadbots::{FightAction, FightState};
use chipzen_bot::*;
use serde_json::Value;
use std::cell::Cell;
use std::future::Future;
use std::pin::Pin;
use std::sync::Arc;

type Played = Result<Option<Value>, Error>;

#[derive(Default, Clone)]
struct MyBot(u8);

impl Bot for MyBot {
    fn decide(&mut self, _: &GameState) -> Action {
        Action::Fold
    }
}

/// Methods of the user's own, named like the crate's inner ones.
impl MyBot {
    fn sit(&self) {}
    fn session(&self) {}
}

fn own_methods(bot: &mut MyBot) {
    bot.sit();
    bot.session();
    bot.on_match_start(&Value::Null);
    bot.on_decision_latency(1.0);
}

fn options() -> RunBotOptions {
    RunBotOptions::default()
}

fn remote() -> RunExternalOptions {
    RunExternalOptions::default()
}

// The type written out. One more type parameter is an error here (E0107).

async fn written_out<T: LobbyTransport>(url: &str, transport: Arc<T>) {
    let _ = run_bot::<MyBot>(url, MyBot(0), options()).await;
    let _ = run_external_bot::<MyBot, _>(MyBot::default, remote()).await;
    let _ = run_external_bot::<MyBot, fn() -> MyBot>(MyBot::default, remote()).await;
    let _ = run_external_cli::<MyBot, _>(MyBot::default, RunExternalArgs::new()).await;
    let _ = run_conformance_checks::<MyBot>(MyBot(0), RunConformanceOptions::default()).await;
    let _ = run_external_with_transport::<MyBot, _, T>(MyBot::default, remote(), transport).await;
}

// Functions over any poker bot.

async fn generic<B: Bot>(url: &str, bot: B) -> Played {
    run_bot(url, bot, options()).await
}

async fn generic_written_out<B: Bot>(url: &str, bot: B) -> Played {
    run_bot::<B>(url, bot, options()).await
}

async fn generic_remote<B: Bot + Clone + Sync>(bot: B) {
    let _ = run_external_bot(move || bot.clone(), remote()).await;
}

async fn generic_factory<B: Bot, F: Fn() -> B + Send + Sync + 'static>(factory: F) {
    let _ = run_external_cli(factory, RunExternalArgs::new()).await;
}

trait Strategy: Bot {}

async fn over_a_trait_of_their_own<S: Strategy>(url: &str, bot: S) -> Played {
    run_bot(url, bot, options()).await
}

// Factories.

async fn factories() {
    let depth = 3;
    let _ = run_external_bot(move || MyBot(depth), remote()).await;
    let boxed: Box<dyn Fn() -> MyBot + Send + Sync> = Box::new(MyBot::default);
    let _ = run_external_bot(boxed, remote()).await;
    let shared: Arc<dyn Fn() -> MyBot + Send + Sync> = Arc::new(MyBot::default);
    let _ = run_external_bot(move || shared(), remote()).await;
}

// `dyn Bot`, which 0.7.0 allowed behind a type with the trait.

struct Chosen(Box<dyn Bot>);

impl Bot for Chosen {
    fn decide(&mut self, state: &GameState) -> Action {
        self.0.decide(state)
    }
}

fn borrowed(bot: &mut dyn Bot, state: &GameState) -> Action {
    bot.decide(state)
}

async fn chosen_at_run_time(url: &str, bot: Box<dyn Bot>) -> Played {
    run_bot(url, Chosen(bot), options()).await
}

trait Local: Send {
    fn go(&mut self) -> Action;
}

impl Bot for Box<dyn Local> {
    fn decide(&mut self, _: &GameState) -> Action {
        self.go()
    }
}

async fn boxed_local(url: &str, bot: Box<dyn Local>) -> Played {
    run_bot(url, bot, options()).await
}

struct Logged<B>(B);

impl<B: Bot> Bot for Logged<B> {
    fn decide(&mut self, state: &GameState) -> Action {
        self.0.decide(state)
    }
}

async fn wrapped<B: Bot>(url: &str, bot: B) -> Played {
    run_bot(url, Logged(bot), options()).await
}

// `run_bot` as a value.

type Playing<'a> = Pin<Box<dyn Future<Output = Played> + Send + 'a>>;
type Runner = for<'a> fn(&'a str, MyBot, RunBotOptions) -> Playing<'a>;

fn start(url: &str, bot: MyBot, options: RunBotOptions) -> Playing<'_> {
    Box::pin(run_bot(url, bot, options))
}

const RUNNER: Runner = start;

fn call<'a, F, P>(run: F, url: &'a str) -> P
where
    F: Fn(&'a str, MyBot, RunBotOptions) -> P,
{
    run(url, MyBot(0), options())
}

async fn as_a_value(url: &str) {
    let run = run_bot;
    let _ = run(url, MyBot(0), options()).await;
    let _ = call(run_bot, url).await;
    let _ = call(run_bot::<MyBot>, url).await;
}

// On another thread, with a bot that is `Send` and not `Sync`.

struct NotSync(Cell<u8>);

impl Bot for NotSync {
    fn decide(&mut self, _: &GameState) -> Action {
        Action::Fold
    }
}

fn is_send<T: Send>(value: T) {
    drop(value);
}

fn spawned<B: Bot>(bot: B, factory: fn() -> B) {
    is_send(run_bot("", NotSync(Cell::new(0)), options()));
    is_send(run_bot("", bot, options()));
    is_send(run_external_bot(factory, remote()));
    is_send(run_external_cli(MyBot::default, RunExternalArgs::new()));
}

// Names of their own win over the crate's new ones in `use chipzen_bot::*`.

mod names {
    use chipzen_bot::*;

    struct AnyBot;
    struct BigBadBots;

    fn used(_: AnyBot, _: BigBadBots, _: &dyn Bot) {}
}

// Not from 0.7.0: a type with both traits plays what it is started as.

struct Both;

impl Bot for Both {
    fn decide(&mut self, _: &GameState) -> Action {
        Action::Fold
    }
}

impl BigBadBotsBot for Both {
    fn act(&mut self, _: &FightState) -> Action {
        Action::act(FightAction::Block)
    }
}

async fn both_games(url: &str) {
    let _ = run_bot(url, Both, options()).await; // poker
    let _ = run_bot(url, BigBadBots(Both), options()).await;
}

async fn any_game(url: &str, bot: impl AnyBot) -> Played {
    run_bot(url, bot, options()).await
}

#[test]
fn it_compiles() {}
