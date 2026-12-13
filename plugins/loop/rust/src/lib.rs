//! The `loop` plugin: a staged workflow as a state machine in code.
//!
//! - [`machine`]: the pure transition function. No I/O. Table-tested.
//! - [`runner`]: runs a check and reports one of four states. The exit code is the truth.
//! - [`ledger`]: the append-only ledger row and the small storage trait behind it.
//! - [`claim`]: one run per subject (a lease with an expiry).
//! - [`engine`]: one fire = one stage: brief the worker, measure the evidence, step, append a row.
//! - [`adapters`]: the seams to everything outside (worker, reviewer, forge, git).
//! - [`review`]: the review plugin through the core, and receipt verification against a trust store.
//! - [`wire`]: the only file that knows the plugin wire protocol.

pub mod adapters;
pub mod claim;
pub mod engine;
pub mod ledger;
pub mod machine;
pub mod review;
pub mod runner;
pub mod wire;

pub use engine::{fire, run_to_terminal, start, status, stop, Deps, FireError, RunConfig};
pub use ledger::{JsonFileStore, MemoryStore, Row, Storage};
pub use machine::{step, Budgets, CheckState, Counters, Evidence, LoopKind, LoopState, Stage, StepResult, Transition};
pub use runner::{CheckOutcome, FakeRunner, Limits, Runner, WorktreeRunner};
