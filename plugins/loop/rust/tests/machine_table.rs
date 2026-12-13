//! The transition table, budgets and the four check states, as a table over the pure `step`.

use rita_loop::machine::*;

fn at(stage: Stage) -> LoopState {
    LoopState { stage, counters: Counters::default() }
}

fn go(stage: Stage, ev: Evidence) -> Transition {
    step(&at(stage), &ev, false, &Budgets::default())
}

#[test]
fn happy_path_edges() {
    use StepResult::Pass;
    let table = [
        (Stage::Understand, Evidence::Understand(Scope::Present { trivial: false }), Stage::Spec),
        (Stage::Understand, Evidence::Understand(Scope::Present { trivial: true }), Stage::TestFirst),
        (Stage::Spec, Evidence::Spec(SpecCheck::Complete), Stage::TestFirst),
        (Stage::TestFirst, Evidence::Check(CheckState::Failed), Stage::Implement),
        (Stage::Implement, Evidence::Implement(DiffState::Changed), Stage::SelfVerify),
        (Stage::SelfVerify, Evidence::Check(CheckState::Clean), Stage::Review),
        (Stage::Review, Evidence::Review(ReviewState::Clean), Stage::Ship),
        (Stage::Ship, Evidence::Ship(ShipState::Opened { pr: 1 }), Stage::Done),
        (Stage::Investigate, Evidence::Investigate(ReadOnly::Answered), Stage::Done),
    ];
    for (stage, ev, next) in table {
        let t = go(stage, ev.clone());
        assert_eq!((t.next, t.result), (next, Pass), "{stage:?} with {ev:?}");
        assert_eq!(t.counters.fires, 1);
        assert_eq!(t.counters.no_advance, 0);
        assert_eq!(t.attempt, 1);
    }
}

#[test]
fn evidence_that_is_not_a_pass_never_advances() {
    // Every one of these stays on its stage with result fail.
    let table = [
        (Stage::Understand, Evidence::Understand(Scope::Missing)),
        (Stage::Understand, Evidence::Understand(Scope::Errored)),
        (Stage::Spec, Evidence::Spec(SpecCheck::Missing)),
        (Stage::Spec, Evidence::Spec(SpecCheck::Errored)),
        (Stage::Spec, Evidence::Spec(SpecCheck::MissingHeaders { headers: vec!["Assumptions".into()] })),
        (Stage::TestFirst, Evidence::Check(CheckState::Clean)),
        (Stage::TestFirst, Evidence::Check(CheckState::Skipped)),
        (Stage::TestFirst, Evidence::Check(CheckState::Errored)),
        (Stage::Implement, Evidence::Implement(DiffState::Empty)),
        (Stage::Implement, Evidence::Implement(DiffState::Errored)),
        (Stage::SelfVerify, Evidence::Check(CheckState::Skipped)),
        (Stage::SelfVerify, Evidence::Check(CheckState::Errored)),
        (Stage::Review, Evidence::Review(ReviewState::Incomplete)),
        (Stage::Review, Evidence::Review(ReviewState::Errored)),
        (Stage::Investigate, Evidence::Investigate(ReadOnly::NoAnswer)),
        (Stage::Investigate, Evidence::Investigate(ReadOnly::Errored)),
        // Evidence of the wrong kind for the stage is not evidence.
        (Stage::SelfVerify, Evidence::Review(ReviewState::Clean)),
        (Stage::Review, Evidence::Check(CheckState::Clean)),
        (Stage::Ship, Evidence::Check(CheckState::Clean)),
    ];
    for (stage, ev) in table {
        let t = go(stage, ev.clone());
        assert_eq!((t.next, t.result), (stage, StepResult::Fail), "{stage:?} with {ev:?}");
        assert_eq!(t.counters.no_advance, 1);
    }
}

#[test]
fn four_check_states_are_distinct_at_self_verify() {
    let results: Vec<(Stage, StepResult)> =
        [CheckState::Clean, CheckState::Failed, CheckState::Skipped, CheckState::Errored]
            .into_iter()
            .map(|s| {
                let t = go(Stage::SelfVerify, Evidence::Check(s));
                (t.next, t.result)
            })
            .collect();
    assert_eq!(results[0], (Stage::Review, StepResult::Pass));
    assert_eq!(results[1], (Stage::Implement, StepResult::BackEdge));
    assert_eq!(results[2], (Stage::SelfVerify, StepResult::Fail));
    assert_eq!(results[3], (Stage::SelfVerify, StepResult::Fail));
    assert!(CheckState::Clean.ran() && CheckState::Failed.ran());
    assert!(!CheckState::Skipped.ran() && !CheckState::Errored.ran());
}

#[test]
fn a_claim_changes_nothing_but_the_flag() {
    for claimed in [false, true] {
        let t = step(&at(Stage::SelfVerify), &Evidence::Check(CheckState::Failed), claimed, &Budgets::default());
        assert_eq!((t.next, t.result), (Stage::Implement, StepResult::BackEdge));
        assert_eq!(t.claim_unverified, claimed);
        let t = step(&at(Stage::SelfVerify), &Evidence::Check(CheckState::Errored), claimed, &Budgets::default());
        assert_eq!((t.next, t.result), (Stage::SelfVerify, StepResult::Fail));
        assert_eq!(t.claim_unverified, claimed);
        // A true claim backed by evidence is not flagged.
        let t = step(&at(Stage::SelfVerify), &Evidence::Check(CheckState::Clean), claimed, &Budgets::default());
        assert!(!t.claim_unverified);
    }
}

#[test]
fn verify_back_edge_budget_third_failure_escalates() {
    let b = Budgets::default();
    let mut s = at(Stage::SelfVerify);
    for failure in 1..=3u32 {
        let t = step(&s, &Evidence::Check(CheckState::Failed), true, &b);
        assert_eq!(t.counters.verify_back_edges, failure);
        if failure < 3 {
            assert_eq!((t.next, t.result), (Stage::Implement, StepResult::BackEdge));
            // IMPLEMENT passes, back to SELF-VERIFY.
            let s2 = LoopState { stage: t.next, counters: t.counters };
            let t2 = step(&s2, &Evidence::Implement(DiffState::Changed), false, &b);
            assert_eq!(t2.next, Stage::SelfVerify);
            s = LoopState { stage: t2.next, counters: t2.counters };
        } else {
            assert_eq!((t.next, t.result), (Stage::Escalated, StepResult::Escalate));
        }
    }
}

#[test]
fn review_back_edge_budget_second_block_escalates() {
    let b = Budgets::default();
    let t = step(&at(Stage::Review), &Evidence::Review(ReviewState::Blocking), false, &b);
    assert_eq!((t.next, t.result, t.counters.review_back_edges), (Stage::Implement, StepResult::BackEdge, 1));
    let s = LoopState { stage: Stage::Review, counters: t.counters };
    let t = step(&s, &Evidence::Review(ReviewState::Blocking), false, &b);
    assert_eq!((t.next, t.result, t.counters.review_back_edges), (Stage::Escalated, StepResult::Escalate, 2));
}

#[test]
fn ship_failure_escalates_and_investigate_write_escalates() {
    let t = go(Stage::Ship, Evidence::Ship(ShipState::Errored));
    assert_eq!((t.next, t.result), (Stage::Escalated, StepResult::Escalate));
    let t = go(Stage::Investigate, Evidence::Investigate(ReadOnly::Wrote));
    assert_eq!((t.next, t.result), (Stage::Escalated, StepResult::Escalate));
}

/// Every blocking state has an exit: a stage that keeps failing escalates on the third fire.
#[test]
fn no_advance_in_three_fires_escalates_from_every_stage() {
    let stuck = [
        (Stage::Understand, Evidence::Understand(Scope::Missing)),
        (Stage::Spec, Evidence::Spec(SpecCheck::Missing)),
        (Stage::TestFirst, Evidence::Check(CheckState::Clean)),
        (Stage::Implement, Evidence::Implement(DiffState::Empty)),
        (Stage::SelfVerify, Evidence::Check(CheckState::Errored)),
        (Stage::SelfVerify, Evidence::Check(CheckState::Skipped)),
        (Stage::Review, Evidence::Review(ReviewState::Incomplete)),
        (Stage::Investigate, Evidence::Investigate(ReadOnly::NoAnswer)),
    ];
    for (stage, ev) in stuck {
        let mut s = at(stage);
        for fire in 1..=3 {
            let t = step(&s, &ev, false, &Budgets::default());
            if fire < 3 {
                assert_eq!((t.next, t.result), (stage, StepResult::Fail), "{stage:?} fire {fire}");
            } else {
                assert_eq!((t.next, t.result), (Stage::Escalated, StepResult::Escalate), "{stage:?} fire {fire}");
                assert!(t.reason.contains("no stage advance"));
            }
            s = LoopState { stage: t.next, counters: t.counters };
        }
    }
}

#[test]
fn fire_budget_escalates_before_the_thirteenth_fire() {
    let b = Budgets::default();
    let mut s = at(Stage::Implement);
    s.counters.fires = 12;
    assert!(budget_precheck(&s, &b).is_some());
    // Even perfect evidence does not buy a thirteenth fire.
    let t = step(&s, &Evidence::Implement(DiffState::Changed), false, &b);
    assert_eq!((t.next, t.result, t.counters.fires), (Stage::Escalated, StepResult::Escalate, 13));
    s.counters.fires = 11;
    assert!(budget_precheck(&s, &b).is_none());
    assert_eq!(step(&s, &Evidence::Implement(DiffState::Changed), false, &b).next, Stage::SelfVerify);
}

#[test]
fn terminal_states_do_not_move_and_step_is_pure() {
    for stage in [Stage::Done, Stage::Escalated] {
        let t = go(stage, Evidence::Check(CheckState::Clean));
        assert_eq!(t.next, stage);
        assert_eq!(t.counters, Counters::default());
    }
    let s = at(Stage::SelfVerify);
    let a = step(&s, &Evidence::Check(CheckState::Failed), true, &Budgets::default());
    let b = step(&s, &Evidence::Check(CheckState::Failed), true, &Budgets::default());
    assert_eq!(a, b);
    assert_eq!(s, at(Stage::SelfVerify));
}

#[test]
fn stage_names_on_the_wire() {
    assert_eq!(serde_json::to_string(&Stage::TestFirst).unwrap(), "\"TEST-FIRST\"");
    assert_eq!(serde_json::to_string(&Stage::SelfVerify).unwrap(), "\"SELF-VERIFY\"");
    assert_eq!(serde_json::to_string(&StepResult::BackEdge).unwrap(), "\"back-edge\"");
    for s in Stage::ALL {
        assert_eq!(serde_json::to_string(&s).unwrap(), format!("\"{}\"", s.as_str()));
    }
}
