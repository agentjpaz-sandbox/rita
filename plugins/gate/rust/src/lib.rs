//! The merge gate. Rules are pure functions in [`decide`]; [`gate`] gathers evidence from a
//! [`rita_forge::Forge`] and a receipt source and applies them in a fixed order with fixed exit
//! codes; [`receipt`] defines and verifies `receipt/v1` review verdicts; [`status`] publishes the
//! verdict as a commit status; [`shim`] is the wire protocol.

pub mod decide;
pub mod gate;
pub mod invoke;
pub mod lock;
pub mod receipt;
pub mod shim;
pub mod status;

pub use gate::{
    Action, Clock, Config, Exit, Gate, Mode, Outcome, ReceiptSource, Request, ReviewRun, Reviewer, SystemClock,
};
pub use receipt::{authenticate, verify, Body, Expect, Keyring, Reject, Signer, Verdict, Verified};
