//! The rita core: what must be fast, must work with nothing else installed, or must be trusted.
//!
//! | Part | Module | Fails |
//! | --- | --- | --- |
//! | Event loop | [`engine`] | open for hints, closed for policy |
//! | Policy | [`policy`] | closed |
//! | Grants | [`grants`] | closed |
//! | Audit and receipts | `rita_store` and [`receipts`] | closed |
//! | Meter | [`meter`] | open |
//! | Secrets | [`secrets`] | closed |
//! | Plugin host | [`host`], [`manifest`] | open per plugin, closed for `required` |
//! | Profiles and switches | [`profile`] | closed |
//!
//! The core never imports a plugin. Built-in plugins reach it as [`host::Builtin`] values handed
//! to [`engine::Engine::new`] by the binary.

pub mod engine;
pub mod grants;
pub mod host;
pub mod manifest;
pub mod meter;
pub mod operator;
pub mod policy;
pub mod profile;
pub mod receipts;
pub mod secrets;
pub mod util;

pub use engine::{Answer, Asker, Engine, Options};
pub use host::Builtin;
pub use util::Home;
