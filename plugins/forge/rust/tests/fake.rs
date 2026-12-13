//! The fake forge: the behaviours other plugins' tests script, and the trait rules it shares
//! with the real adapters.

use rita_forge::fake::SeedPr;
use rita_forge::*;

const A: &str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
const B: &str = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";

fn repo() -> Repo {
    Repo::parse("acme/app").unwrap()
}

fn forge() -> FakeForge {
    let f = FakeForge::new();
    f.seed_pr("acme/app", SeedPr::new("feature", A)).unwrap();
    f
}

fn status(context: &str, state: StatusState) -> NewStatus {
    NewStatus { context: context.into(), state, description: String::new(), target_url: String::new() }
}

#[test]
fn pull_requests_get_list_find_create_draft_and_comment() {
    let f = forge();
    let r = repo();
    assert_eq!(f.pr(&r, 1).unwrap().head_sha, A);
    assert_eq!(f.find_pr(&r, "feature").unwrap().unwrap().number, 1);
    assert_eq!(f.find_pr(&r, "nope").unwrap(), None);

    f.push("acme/app", "topic", B, "diff b\n", &["b.txt"]).unwrap();
    let new =
        NewPr { title: "Topic".into(), body: "why".into(), head: "topic".into(), base: "main".into(), draft: true };
    let pr = f.open_pr(&r, &new).unwrap();
    assert_eq!((pr.number, pr.draft, pr.head_sha.as_str(), pr.changed_files), (2, true, B, Some(1)));
    assert_eq!(f.list_prs(&r, PrFilter::Open).unwrap().len(), 2);
    assert_eq!(f.diff(&r, 2).unwrap(), b"diff b\n");
    assert_eq!(f.files(&r, 2).unwrap(), ["b.txt"]);

    let c = f.comment(&r, 2, "hello").unwrap();
    assert_eq!(f.comments(&r, 2).unwrap(), [c]);
    f.set_draft(&r, 2, false).unwrap();
    assert!(!f.pr(&r, 2).unwrap().draft);

    // Seeded red: a second open pull request for the same head, a missing branch, a missing PR.
    assert_eq!(f.open_pr(&r, &new).unwrap_err().kind, ErrorKind::Refused);
    let ghost = NewPr { head: "ghost".into(), ..new };
    assert_eq!(f.open_pr(&r, &ghost).unwrap_err().kind, ErrorKind::NotFound);
    assert_eq!(f.pr(&r, 99).unwrap_err().kind, ErrorKind::NotFound);
    assert_eq!(f.pr(&Repo::parse("no/repo").unwrap(), 1).unwrap_err().kind, ErrorKind::NotFound);
}

#[test]
fn statuses_set_and_get_branches_and_reviews() {
    let f = forge();
    let r = repo();
    f.set_status(&r, A, &status("rita/review", StatusState::Failure)).unwrap();
    f.set_status(&r, A, &status("rita/review", StatusState::Success)).unwrap();
    let all = f.statuses(&r, A).unwrap();
    assert_eq!(all.len(), 2, "the list is not reduced");
    assert_eq!(newest_per_context(&all)[0].state, CheckState::Success);
    assert!(f.statuses(&r, B).unwrap().is_empty());
    assert_eq!(f.set_status(&r, "feature", &status("x", StatusState::Success)).unwrap_err().kind, ErrorKind::Invalid);

    assert_eq!(f.branch(&r, "feature").unwrap().unwrap().sha, A);
    assert_eq!(f.branch(&r, "gone").unwrap(), None);
    assert_eq!(f.branches(&r).unwrap().len(), 2);

    f.require("acme/app", "main", &["ci"]).unwrap();
    assert_eq!(f.required_contexts(&r, "main").unwrap(), Some(vec!["ci".to_string()]));
    assert_eq!(f.required_contexts(&r, "feature").unwrap(), None);
    assert!(!f.has_ci_config(&r, "main").unwrap());

    let review = NewReview { event: ReviewEvent::RequestChanges, body: "no".into(), commit_sha: A.into() };
    assert_eq!(f.submit_review(&r, 1, &review).unwrap().state, ReviewState::ChangesRequested);
    assert_eq!(f.reviews(&r, 1).unwrap()[0].commit_sha, A);
}

#[test]
fn it_is_deterministic_and_logs_every_call() {
    let run = || {
        let f = forge();
        f.comment(&repo(), 1, "one").unwrap();
        f.set_status(&repo(), A, &status("ci", StatusState::Success)).unwrap();
        let _ = f.pr(&repo(), 9);
        (f.comments(&repo(), 1).unwrap(), f.statuses(&repo(), A).unwrap(), f.log())
    };
    assert_eq!(run(), run());
    let log = run().2;
    assert_eq!(
        log.iter().map(|c| (c.op.as_str(), c.ok)).collect::<Vec<_>>(),
        [("comment", true), ("set_status", true), ("pr", false), ("comments", true), ("statuses", true)]
    );
}

#[test]
fn merge_is_pinned_to_the_expected_head() {
    let f = forge();
    let r = repo();
    assert_eq!(f.merge(&r, 1, &Merge::pinned(B).unwrap()).unwrap_err().kind, ErrorKind::HeadMismatch);
    assert!(!f.pr(&r, 1).unwrap().merged);
    let m = f.merge(&r, 1, &Merge::pinned(A).unwrap()).unwrap();
    assert!(!m.already_merged && m.sha.is_some());
    let pr = f.pr(&r, 1).unwrap();
    assert!(pr.merged && pr.state == PrState::Closed);
    assert_eq!(f.branch(&r, "main").unwrap().unwrap().sha, m.sha.unwrap());
    assert!(f.merge(&r, 1, &Merge::pinned(A).unwrap()).unwrap().already_merged);
}

#[test]
fn a_draft_cannot_be_merged() {
    let f = FakeForge::new();
    f.seed_pr("acme/app", SeedPr::new("feature", A).draft()).unwrap();
    assert_eq!(f.merge(&repo(), 1, &Merge::pinned(A).unwrap()).unwrap_err().kind, ErrorKind::Refused);
}

// ---- scripted behaviours ----

#[test]
fn scripted_head_moves_between_calls() {
    let f = forge();
    f.script(
        Fault::on("pr", Effect::MoveHead { repo: "acme/app".into(), branch: "feature".into(), sha: B.into() }).after(1),
    );
    assert_eq!(f.pr(&repo(), 1).unwrap().head_sha, A);
    assert_eq!(f.pr(&repo(), 1).unwrap().head_sha, B);
    assert_eq!(f.merge(&repo(), 1, &Merge::pinned(A).unwrap()).unwrap_err().kind, ErrorKind::HeadMismatch);
}

#[test]
fn scripted_status_post_answers_403_then_500() {
    let f = forge();
    f.script(Fault::on("set_status", Effect::Fail { kind: ErrorKind::Denied, message: "403".into() }));
    f.script(Fault::on("set_status", Effect::Fail { kind: ErrorKind::Http, message: "500".into() }).after(1));
    assert_eq!(f.set_status(&repo(), A, &status("ci", StatusState::Success)).unwrap_err().kind, ErrorKind::Denied);
    assert_eq!(f.set_status(&repo(), A, &status("ci", StatusState::Success)).unwrap_err().kind, ErrorKind::Http);
    assert!(f.statuses(&repo(), A).unwrap().is_empty(), "a failed publish records nothing");
    f.set_status(&repo(), A, &status("ci", StatusState::Success)).unwrap();
}

#[test]
fn scripted_merge_already_merged_and_accepted_but_not_landed() {
    let f = forge();
    f.script(Fault::on("merge", Effect::MarkMerged { repo: "acme/app".into(), pr: 1 }));
    assert!(f.merge(&repo(), 1, &Merge::pinned(A).unwrap()).unwrap().already_merged);

    let f = forge();
    f.script(Fault::on("merge", Effect::Fail { kind: ErrorKind::NotLanded, message: "200 without a landing".into() }));
    assert_eq!(f.merge(&repo(), 1, &Merge::pinned(A).unwrap()).unwrap_err().kind, ErrorKind::NotLanded);
    assert!(!f.pr(&repo(), 1).unwrap().merged);
}

#[test]
fn scripted_comment_listing_fails_and_a_second_writer_posts_mid_run() {
    let f = forge();
    f.seed_comment("acme/app", 1, "ann", "first").unwrap();
    f.script(Fault::on("comments", Effect::Fail { kind: ErrorKind::Partial, message: "page 2 failed".into() }));
    assert_eq!(f.comments(&repo(), 1).unwrap_err().kind, ErrorKind::Partial);

    f.script(
        Fault::on(
            "comments",
            Effect::Comment { repo: "acme/app".into(), pr: 1, author: "bot".into(), body: "blocking".into() },
        )
        .after(2),
    );
    assert_eq!(f.comments(&repo(), 1).unwrap().len(), 1);
    let later = f.comments(&repo(), 1).unwrap();
    assert_eq!(later.len(), 2);
    assert!(later[1].created_ms > later[0].created_ms);
}

#[test]
fn a_required_context_that_never_posts_stays_absent() {
    let f = forge();
    f.require("acme/app", "main", &["ci", "never"]).unwrap();
    f.seed_status("acme/app", A, "ci", StatusState::Success).unwrap();
    let contexts: Vec<String> = f.statuses(&repo(), A).unwrap().into_iter().map(|c| c.context).collect();
    assert_eq!(contexts, ["ci"]);
    assert!(f.required_contexts(&repo(), "main").unwrap().unwrap().contains(&"never".to_string()));
}

#[test]
fn state_survives_in_a_file() {
    let dir = std::env::temp_dir().join(format!("rita-fake-forge-{}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join("state.json");
    let _ = std::fs::remove_file(&path);
    {
        let f = FakeForge::at(&path).unwrap();
        f.seed_pr("acme/app", SeedPr::new("feature", A)).unwrap();
        f.comment(&repo(), 1, "kept").unwrap();
    }
    let f = FakeForge::at(&path).unwrap();
    assert_eq!(f.comments(&repo(), 1).unwrap()[0].body, "kept");
    assert_eq!(f.log().len(), 2);
    std::fs::remove_dir_all(&dir).unwrap();
}
