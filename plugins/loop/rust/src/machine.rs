//! The stage machine. One pure function, [`step`], decides what comes next from the current
//! state and from evidence the plugin measured itself. A worker's own account of its work is
//! never an input to the decision: it is only compared with the evidence, and a claim of success
//! the evidence does not support is recorded as `claim_unverified`.

use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

/// Which workflow a run follows.
#[derive(Serialize, Deserialize, Clone, Copy, PartialEq, Eq, Debug)]
#[serde(rename_all = "kebab-case")]
pub enum LoopKind {
    /// UNDERSTAND .. SHIP, ending at a draft pull request.
    DevLoop,
    /// One read-only stage: answer a question, change nothing.
    Investigate,
}

impl LoopKind {
    pub fn as_str(self) -> &'static str {
        match self {
            LoopKind::DevLoop => "dev-loop",
            LoopKind::Investigate => "investigate",
        }
    }
    pub fn first_stage(self) -> Stage {
        match self {
            LoopKind::DevLoop => Stage::Understand,
            LoopKind::Investigate => Stage::Investigate,
        }
    }
}

#[derive(Serialize, Deserialize, Clone, Copy, PartialEq, Eq, Hash, Debug, PartialOrd, Ord)]
#[serde(rename_all = "SCREAMING-KEBAB-CASE")]
pub enum Stage {
    Investigate,
    Understand,
    Spec,
    TestFirst,
    Implement,
    SelfVerify,
    Review,
    Ship,
    /// Terminal: the run did what it set out to do.
    Done,
    /// Terminal: the run stopped and a person must look (`needs_review`).
    Escalated,
}

impl Stage {
    pub const ALL: [Stage; 10] = [
        Stage::Investigate,
        Stage::Understand,
        Stage::Spec,
        Stage::TestFirst,
        Stage::Implement,
        Stage::SelfVerify,
        Stage::Review,
        Stage::Ship,
        Stage::Done,
        Stage::Escalated,
    ];

    pub fn terminal(self) -> bool {
        matches!(self, Stage::Done | Stage::Escalated)
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Stage::Investigate => "INVESTIGATE",
            Stage::Understand => "UNDERSTAND",
            Stage::Spec => "SPEC",
            Stage::TestFirst => "TEST-FIRST",
            Stage::Implement => "IMPLEMENT",
            Stage::SelfVerify => "SELF-VERIFY",
            Stage::Review => "REVIEW",
            Stage::Ship => "SHIP",
            Stage::Done => "DONE",
            Stage::Escalated => "ESCALATED",
        }
    }

    /// The stage number of the prose loop this machine replaces (0..7), for the legacy ledger text.
    pub fn legacy_number(self) -> u8 {
        match self {
            Stage::Investigate | Stage::Understand => 0,
            Stage::Spec => 1,
            Stage::TestFirst => 2,
            Stage::Implement => 3,
            Stage::SelfVerify => 4,
            Stage::Review => 5,
            Stage::Ship => 6,
            Stage::Done | Stage::Escalated => 7,
        }
    }

    /// The model alias a stage's worker runs under, or `None` when the plugin does the stage itself.
    pub fn alias(self) -> Option<&'static str> {
        match self {
            Stage::Investigate | Stage::Understand | Stage::Spec => Some("plan"),
            Stage::TestFirst => Some("test"),
            Stage::Implement => Some("write"),
            _ => None,
        }
    }
}

/// The result of a check the plugin ran. "Ran" is `Clean` or `Failed`; the other two mean the
/// check did not produce an answer, and neither is ever treated as a pass.
#[derive(Serialize, Deserialize, Clone, Copy, PartialEq, Eq, Debug)]
#[serde(rename_all = "lowercase")]
pub enum CheckState {
    /// Ran, exit code 0.
    Clean,
    /// Ran, non-zero exit code.
    Failed,
    /// Deliberately not run (the operator's configuration says so). Not a pass.
    Skipped,
    /// Could not run: no command, setup failure, missing image, timeout. Not a pass.
    Errored,
}

impl CheckState {
    pub fn ran(self) -> bool {
        matches!(self, CheckState::Clean | CheckState::Failed)
    }
}

#[derive(Serialize, Deserialize, Clone, PartialEq, Eq, Debug)]
#[serde(rename_all = "kebab-case", tag = "state")]
pub enum ReadOnly {
    /// An answer exists and the workspace is byte-for-byte what it was.
    Answered,
    NoAnswer,
    /// The workspace changed. An investigation may not write.
    Wrote,
    Errored,
}

#[derive(Serialize, Deserialize, Clone, PartialEq, Eq, Debug)]
#[serde(rename_all = "kebab-case", tag = "state")]
pub enum Scope {
    /// `trivial` comes from the run's configuration, never from the worker.
    Present {
        trivial: bool,
    },
    Missing,
    Errored,
}

#[derive(Serialize, Deserialize, Clone, PartialEq, Eq, Debug)]
#[serde(rename_all = "kebab-case", tag = "state")]
pub enum SpecCheck {
    Complete,
    MissingHeaders { headers: Vec<String> },
    Missing,
    Errored,
}

#[derive(Serialize, Deserialize, Clone, Copy, PartialEq, Eq, Debug)]
#[serde(rename_all = "kebab-case")]
pub enum DiffState {
    Changed,
    Empty,
    Errored,
}

#[derive(Serialize, Deserialize, Clone, Copy, PartialEq, Eq, Debug)]
#[serde(rename_all = "kebab-case")]
pub enum ReviewState {
    /// A receipt for exactly this tree with a clean verdict.
    Clean,
    /// A receipt for exactly this tree with blocking findings.
    Blocking,
    /// No receipt, or a receipt for another tree. The review did not happen as far as we can tell.
    Incomplete,
    Errored,
}

#[derive(Serialize, Deserialize, Clone, PartialEq, Eq, Debug)]
#[serde(rename_all = "kebab-case", tag = "state")]
pub enum ShipState {
    /// A draft pull request exists for the committed head.
    Opened {
        pr: u64,
    },
    Errored,
}

/// What the plugin measured for the stage it just ran.
#[derive(Serialize, Deserialize, Clone, PartialEq, Eq, Debug)]
#[serde(rename_all = "kebab-case", tag = "kind", content = "value")]
pub enum Evidence {
    Investigate(ReadOnly),
    Understand(Scope),
    Spec(SpecCheck),
    /// The exit state of the verify command (TEST-FIRST and SELF-VERIFY).
    Check(CheckState),
    Implement(DiffState),
    Review(ReviewState),
    Ship(ShipState),
}

#[derive(Serialize, Deserialize, Clone, PartialEq, Eq, Debug)]
#[serde(default)]
pub struct Budgets {
    /// A run escalates instead of starting fire number `max_fires + 1`.
    pub max_fires: u32,
    /// SELF-VERIFY failures before escalation (the third failure escalates).
    pub max_verify_failures: u32,
    /// Blocking REVIEW verdicts before escalation (the second escalates).
    pub max_review_blocks: u32,
    /// Consecutive fires without moving to a later stage before escalation.
    pub max_no_advance: u32,
}

impl Default for Budgets {
    fn default() -> Self {
        Budgets { max_fires: 12, max_verify_failures: 3, max_review_blocks: 2, max_no_advance: 3 }
    }
}

#[derive(Serialize, Deserialize, Clone, PartialEq, Eq, Debug, Default)]
#[serde(default)]
pub struct Counters {
    pub fires: u32,
    pub verify_back_edges: u32,
    pub review_back_edges: u32,
    pub no_advance: u32,
    /// How many times each stage has been fired.
    pub attempts: BTreeMap<Stage, u32>,
}

#[derive(Serialize, Deserialize, Clone, PartialEq, Eq, Debug)]
pub struct LoopState {
    pub stage: Stage,
    pub counters: Counters,
}

impl LoopState {
    pub fn initial(kind: LoopKind) -> LoopState {
        LoopState { stage: kind.first_stage(), counters: Counters::default() }
    }
}

#[derive(Serialize, Deserialize, Clone, Copy, PartialEq, Eq, Debug)]
#[serde(rename_all = "kebab-case")]
pub enum StepResult {
    Pass,
    /// The stage did not meet its exit condition; it will be fired again.
    Fail,
    /// Back to IMPLEMENT, within a budget.
    BackEdge,
    /// Terminal: a person must look.
    Escalate,
}

#[derive(Clone, PartialEq, Eq, Debug)]
pub struct Transition {
    pub next: Stage,
    pub result: StepResult,
    pub reason: String,
    pub counters: Counters,
    /// Which attempt at this stage the fire was (1-based).
    pub attempt: u32,
    /// The worker said it succeeded and the evidence says otherwise.
    pub claim_unverified: bool,
}

/// `Some(transition)` when the run may not fire again: the fire budget is spent. The engine calls
/// this before it briefs a worker, so an exhausted run spends nothing more.
pub fn budget_precheck(state: &LoopState, budgets: &Budgets) -> Option<Transition> {
    if state.stage.terminal() || state.counters.fires < budgets.max_fires {
        return None;
    }
    let mut counters = state.counters.clone();
    counters.fires += 1;
    Some(Transition {
        next: Stage::Escalated,
        result: StepResult::Escalate,
        reason: format!("fire budget spent: this would be fire {} of {}", counters.fires, budgets.max_fires),
        attempt: counters.attempts.get(&state.stage).copied().unwrap_or(0),
        counters,
        claim_unverified: false,
    })
}

/// Decide the transition for one fire. Pure: same inputs, same answer.
///
/// `claimed_success` is what the worker said about the thing the evidence measures. It never
/// changes `next` or `result`.
pub fn step(state: &LoopState, evidence: &Evidence, claimed_success: bool, budgets: &Budgets) -> Transition {
    use StepResult::{BackEdge, Escalate, Fail, Pass};

    if state.stage.terminal() {
        return Transition {
            next: state.stage,
            result: Fail,
            reason: "the run is already terminal".into(),
            counters: state.counters.clone(),
            attempt: 0,
            claim_unverified: false,
        };
    }
    if let Some(t) = budget_precheck(state, budgets) {
        return t;
    }

    let stage = state.stage;
    let mut c = state.counters.clone();
    c.fires += 1;
    let attempt = {
        let n = c.attempts.entry(stage).or_insert(0);
        *n += 1;
        *n
    };

    let (mut next, mut result, mut reason): (Stage, StepResult, String) = match (stage, evidence) {
        (Stage::Investigate, Evidence::Investigate(e)) => match e {
            ReadOnly::Answered => (Stage::Done, Pass, "answered; workspace unchanged".into()),
            ReadOnly::NoAnswer => (stage, Fail, "no answer artifact".into()),
            ReadOnly::Wrote => (Stage::Escalated, Escalate, "an investigation changed the workspace".into()),
            ReadOnly::Errored => (stage, Fail, "could not measure the workspace".into()),
        },
        (Stage::Understand, Evidence::Understand(e)) => match e {
            Scope::Present { trivial: true } => {
                (Stage::TestFirst, Pass, "scope written; SPEC skipped (trivial)".into())
            }
            Scope::Present { trivial: false } => (Stage::Spec, Pass, "scope written".into()),
            Scope::Missing => (stage, Fail, "no scope artifact".into()),
            Scope::Errored => (stage, Fail, "could not read the scope artifact".into()),
        },
        (Stage::Spec, Evidence::Spec(e)) => match e {
            SpecCheck::Complete => (Stage::TestFirst, Pass, "spec has every required header".into()),
            SpecCheck::MissingHeaders { headers } => {
                (stage, Fail, format!("spec is missing headers: {}", headers.join(", ")))
            }
            SpecCheck::Missing => (stage, Fail, "no spec artifact".into()),
            SpecCheck::Errored => (stage, Fail, "could not read the spec artifact".into()),
        },
        // TEST-FIRST passes only when the plugin saw the check run and fail (RED).
        (Stage::TestFirst, Evidence::Check(e)) => match e {
            CheckState::Failed => (Stage::Implement, Pass, "tests are red".into()),
            CheckState::Clean => (stage, Fail, "tests are not red: the check passes before any implementation".into()),
            CheckState::Skipped => (stage, Fail, "the check was skipped; red is unproven".into()),
            CheckState::Errored => (stage, Fail, "the check could not run; red is unproven".into()),
        },
        (Stage::Implement, Evidence::Implement(e)) => match e {
            DiffState::Changed => (Stage::SelfVerify, Pass, "the workspace changed".into()),
            DiffState::Empty => (stage, Fail, "the workspace did not change".into()),
            DiffState::Errored => (stage, Fail, "could not measure the workspace".into()),
        },
        (Stage::SelfVerify, Evidence::Check(e)) => match e {
            CheckState::Clean => (Stage::Review, Pass, "the check exits 0".into()),
            CheckState::Failed => {
                c.verify_back_edges += 1;
                if c.verify_back_edges >= budgets.max_verify_failures {
                    (Stage::Escalated, Escalate, format!("the check failed {} times", c.verify_back_edges))
                } else {
                    (Stage::Implement, BackEdge, format!("the check failed (failure {})", c.verify_back_edges))
                }
            }
            CheckState::Skipped => (stage, Fail, "the check was skipped; a skip is not a pass".into()),
            CheckState::Errored => (stage, Fail, "the check could not run; an error is not a pass".into()),
        },
        (Stage::Review, Evidence::Review(e)) => match e {
            ReviewState::Clean => (Stage::Ship, Pass, "clean review receipt for this tree".into()),
            ReviewState::Blocking => {
                c.review_back_edges += 1;
                if c.review_back_edges >= budgets.max_review_blocks {
                    (Stage::Escalated, Escalate, format!("review still blocking after {} rounds", c.review_back_edges))
                } else {
                    (Stage::Implement, BackEdge, "review has blocking findings".into())
                }
            }
            ReviewState::Incomplete => (stage, Fail, "no review receipt for this tree".into()),
            ReviewState::Errored => (stage, Fail, "the review could not run".into()),
        },
        (Stage::Ship, Evidence::Ship(e)) => match e {
            ShipState::Opened { pr } => (Stage::Done, Pass, format!("draft pull request {pr} opened")),
            // Report the failure; never work around it.
            ShipState::Errored => (Stage::Escalated, Escalate, "could not open the draft pull request".into()),
        },
        (_, other) => (stage, Fail, format!("evidence of the wrong kind for {}: {other:?}", stage.as_str())),
    };

    // Only a pass moves to a later stage. Everything else counts against the anti-drift budget.
    if result == Pass {
        c.no_advance = 0;
    } else {
        c.no_advance += 1;
        if result != Escalate && c.no_advance >= budgets.max_no_advance {
            reason = format!("{reason}; no stage advance in {} consecutive fires", c.no_advance);
            next = Stage::Escalated;
            result = Escalate;
        }
    }

    Transition { next, result, reason, counters: c, attempt, claim_unverified: claimed_success && result != Pass }
}
