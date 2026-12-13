//! The Gitea and GitHub adapters against a local stub HTTP server. No real forge is contacted:
//! these tests prove the requests the adapters send and how they read answers, not that a live
//! server agrees.

mod support;

use rita_forge::http::Config;
use rita_forge::*;
use serde_json::{json, Value};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use support::{stub, Seen, Stub};

const HEAD: &str = "1111111111111111111111111111111111111111";
const OTHER: &str = "2222222222222222222222222222222222222222";

fn repo() -> Repo {
    Repo::parse("acme/app").unwrap()
}

fn gitea(s: &Stub) -> Gitea {
    Gitea::new(Config::new(&s.base, Box::new(|| Ok("tok-gitea".to_string())))).unwrap()
}

fn github(s: &Stub) -> GitHub {
    GitHub::new(Config::new(&s.base, Box::new(|| Ok("tok-github".to_string())))).unwrap()
}

fn pr_json(title: &str, head: &str, merged: bool) -> Value {
    json!({"number": 7, "title": title, "body": "why", "state": if merged { "closed" } else { "open" }, "merged": merged,
           "node_id": "PR_node", "draft": false,
           "head": {"ref": "feature/x", "sha": head}, "base": {"ref": "main", "sha": OTHER}, "changed_files": 2})
}

fn comment_json(id: u64) -> Value {
    json!({"id": id, "body": format!("c{id}"), "user": {"login": "ann"}, "created_at": "2026-12-12T00:00:00Z"})
}

fn page_of(seen: &Seen) -> u32 {
    seen.path.split("&page=").nth(1).and_then(|p| p.split('&').next()).and_then(|p| p.parse().ok()).unwrap_or(0)
}

// ---- Gitea ----

#[test]
fn gitea_reads_a_pull_request_with_a_token_header() {
    let s = stub(|_| (200, pr_json("Draft: add clamp", HEAD, false).to_string()));
    let pr = gitea(&s).pr(&repo(), 7).unwrap();
    assert_eq!((pr.number, pr.head_sha.as_str(), pr.base_ref.as_str(), pr.changed_files), (7, HEAD, "main", Some(2)));
    assert!(pr.draft, "a Draft: title prefix is a draft on Gitea");
    let seen = &s.seen()[0];
    assert_eq!((seen.method.as_str(), seen.path.as_str()), ("GET", "/api/v1/repos/acme/app/pulls/7"));
    assert_eq!(seen.header("authorization"), "token tok-gitea");
    assert!(!seen.path.contains("tok-gitea"), "the token is never in the URL");
}

#[test]
fn gitea_opens_a_draft_with_a_title_prefix() {
    let s = stub(|r| (201, pr_json(r.json()["title"].as_str().unwrap(), HEAD, false).to_string()));
    let new = NewPr {
        title: "add clamp".into(),
        body: "b".into(),
        head: "feature/x".into(),
        base: "main".into(),
        draft: true,
    };
    let pr = gitea(&s).open_pr(&repo(), &new).unwrap();
    assert!(pr.draft);
    assert_eq!(s.seen()[0].json()["title"], "Draft: add clamp");
    assert_eq!(s.seen()[0].json()["head"], "feature/x");
}

#[test]
fn gitea_reads_every_page_of_comments() {
    let s = stub(|r| match page_of(r) {
        1 => (200, json!([comment_json(1), comment_json(2)]).to_string()),
        2 => (200, json!([comment_json(3)]).to_string()),
        _ => (200, "[]".to_string()),
    });
    let got = gitea(&s).comments(&repo(), 7).unwrap();
    assert_eq!(got.iter().map(|c| c.id).collect::<Vec<_>>(), [1, 2, 3]);
    assert_eq!(got[0].created_ms, 1_797_033_600_000);
    assert!(s.seen()[0].path.starts_with("/api/v1/repos/acme/app/issues/7/comments?limit=50&page=1"));
}

/// Seeded red: page 2 fails, so the call fails. The two comments of page 1 are not returned.
#[test]
fn gitea_a_listing_that_breaks_on_page_two_is_an_error_not_a_short_list() {
    let s = stub(|r| match page_of(r) {
        1 => (200, json!([comment_json(1), comment_json(2)]).to_string()),
        _ => (500, "boom".to_string()),
    });
    assert_eq!(gitea(&s).comments(&repo(), 7).unwrap_err().kind, ErrorKind::Partial);
}

/// Seeded red: a timestamp with no zone is refused rather than guessed.
#[test]
fn gitea_a_comment_time_without_an_offset_is_an_error() {
    let s = stub(|r| match page_of(r) {
        1 => (
            200,
            json!([{"id": 1, "body": "x", "user": {"login": "a"}, "created_at": "2026-12-12T00:00:00"}]).to_string(),
        ),
        _ => (200, "[]".to_string()),
    });
    assert_eq!(gitea(&s).comments(&repo(), 7).unwrap_err().kind, ErrorKind::Decode);
}

#[test]
fn gitea_publishes_a_status_only_on_201() {
    let status = NewStatus {
        context: "rita/review".into(),
        state: StatusState::Failure,
        description: "d".repeat(400),
        target_url: String::new(),
    };
    let s = stub(|_| (201, "{}".to_string()));
    gitea(&s).set_status(&repo(), HEAD, &status).unwrap();
    let seen = &s.seen()[0];
    assert_eq!(
        (seen.method.as_str(), seen.path.as_str()),
        ("POST", format!("/api/v1/repos/acme/app/statuses/{HEAD}").as_str())
    );
    assert_eq!(
        (seen.json()["state"].as_str(), seen.json()["context"].as_str()),
        (Some("failure"), Some("rita/review"))
    );
    assert_eq!(seen.json()["description"].as_str().unwrap().len(), 255);

    // Seeded red: 200, 403 and 500 are all "not published".
    for (code, kind) in [(200, ErrorKind::Http), (403, ErrorKind::Denied), (500, ErrorKind::Http)] {
        let s = stub(move |_| (code, "{}".to_string()));
        assert_eq!(gitea(&s).set_status(&repo(), HEAD, &status).unwrap_err().kind, kind, "{code}");
    }
    // A branch name is not a commit id; nothing is sent.
    let s = stub(|_| (201, "{}".to_string()));
    assert_eq!(gitea(&s).set_status(&repo(), "main", &status).unwrap_err().kind, ErrorKind::Invalid);
    assert!(s.seen().is_empty());
}

#[test]
fn gitea_reads_statuses_and_unknown_words_are_errors() {
    let s = stub(|r| match page_of(r) {
        1 => (
            200,
            json!([
            {"context": "ci", "status": "success", "updated_at": "2026-12-12T00:00:00Z"},
            {"context": "lint", "status": "warning", "created_at": "2026-12-12T00:00:01Z"}])
            .to_string(),
        ),
        _ => (200, "[]".to_string()),
    });
    let got = gitea(&s).statuses(&repo(), HEAD).unwrap();
    assert_eq!(got[0].state, CheckState::Success);
    assert_eq!(got[1].state, CheckState::Error);
    assert_eq!(got[1].at_ms, Some(1_797_033_601_000));
}

#[test]
fn gitea_required_contexts_and_branch_names_with_slashes() {
    let s = stub(|r| {
        if r.path.contains("branch_protections/release%2F1") {
            (200, json!({"enable_status_check": true, "status_check_contexts": ["ci", "rita/review"]}).to_string())
        } else {
            (404, "{}".to_string())
        }
    });
    assert_eq!(
        gitea(&s).required_contexts(&repo(), "release/1").unwrap(),
        Some(vec!["ci".to_string(), "rita/review".to_string()])
    );
    assert_eq!(gitea(&s).required_contexts(&repo(), "main").unwrap(), None);
    assert_eq!(gitea(&s).branch(&repo(), "gone").unwrap(), None);
}

fn merge_stub(first_read_head: &'static str, post_status: u16, merged_after: bool) -> Stub {
    let reads = Arc::new(AtomicUsize::new(0));
    stub(move |r| match r.method.as_str() {
        "GET" => {
            let n = reads.fetch_add(1, Ordering::SeqCst);
            (200, pr_json("t", first_read_head, n > 0 && merged_after).to_string())
        }
        _ => (post_status, "{}".to_string()),
    })
}

#[test]
fn gitea_merge_is_pinned_and_confirmed_at_source() {
    let s = merge_stub(HEAD, 200, true);
    let m = gitea(&s).merge(&repo(), 7, &Merge::pinned(HEAD).unwrap()).unwrap();
    assert!(!m.already_merged);
    let post = s.seen().into_iter().find(|r| r.method == "POST").unwrap();
    assert_eq!(post.path, "/api/v1/repos/acme/app/pulls/7/merge");
    assert_eq!((post.json()["Do"].as_str(), post.json()["head_commit_id"].as_str()), (Some("squash"), Some(HEAD)));
    assert_eq!(s.count("GET", "/pulls/7"), 2, "the pull request is re-read after the merge call");
}

/// Seeded red, three ways: accepted but not landed; head moved; refused.
#[test]
fn gitea_merge_failures_are_told_apart() {
    let s = merge_stub(HEAD, 200, false);
    assert_eq!(gitea(&s).merge(&repo(), 7, &Merge::pinned(HEAD).unwrap()).unwrap_err().kind, ErrorKind::NotLanded);

    let s = merge_stub(OTHER, 200, true);
    assert_eq!(gitea(&s).merge(&repo(), 7, &Merge::pinned(HEAD).unwrap()).unwrap_err().kind, ErrorKind::HeadMismatch);
    assert_eq!(s.count("POST", "/merge"), 0, "nothing is sent when the head is not the expected one");

    let s = merge_stub(HEAD, 405, false);
    assert_eq!(gitea(&s).merge(&repo(), 7, &Merge::pinned(HEAD).unwrap()).unwrap_err().kind, ErrorKind::Refused);
}

#[test]
fn gitea_a_405_counts_as_merged_only_when_the_source_says_so() {
    let s = merge_stub(HEAD, 405, true);
    let m = gitea(&s).merge(&repo(), 7, &Merge::pinned(HEAD).unwrap()).unwrap();
    assert!(m.already_merged);
}

#[test]
fn gitea_reviews_diff_and_files() {
    let s = stub(|r| {
        if r.path.ends_with(".diff") {
            (200, "diff --git a/x b/x\n".to_string())
        } else if r.path.contains("/files") {
            (200, if page_of(r) == 1 { json!([{"filename": "src/x.rs"}]).to_string() } else { "[]".into() })
        } else if r.method == "POST" {
            (200, json!({"id": 3, "user": {"login": "rita"}, "state": "REQUEST_CHANGES", "body": "no", "commit_id": HEAD}).to_string())
        } else {
            (
                200,
                if page_of(r) == 1 {
                    json!([{"id": 1, "user": {"login": "bo"}, "state": "APPROVED", "commit_id": HEAD, "submitted_at": "2026-12-12T00:00:00Z"}]).to_string()
                } else {
                    "[]".into()
                },
            )
        }
    });
    let g = gitea(&s);
    assert_eq!(g.diff(&repo(), 7).unwrap(), b"diff --git a/x b/x\n");
    assert_eq!(g.files(&repo(), 7).unwrap(), ["src/x.rs"]);
    assert_eq!(g.reviews(&repo(), 7).unwrap()[0].state, ReviewState::Approved);
    let r = g
        .submit_review(
            &repo(),
            7,
            &NewReview { event: ReviewEvent::RequestChanges, body: "no".into(), commit_sha: HEAD.into() },
        )
        .unwrap();
    assert_eq!(r.state, ReviewState::ChangesRequested);
    let post = s.seen().into_iter().find(|r| r.method == "POST").unwrap();
    assert_eq!(
        (post.json()["event"].as_str(), post.json()["commit_id"].as_str()),
        (Some("REQUEST_CHANGES"), Some(HEAD))
    );
}

// ---- GitHub ----

#[test]
fn github_sends_bearer_auth_and_asks_for_the_diff_by_accept_header() {
    let s = stub(|r| {
        if r.header("accept").contains("diff") {
            (200, "diff!".to_string())
        } else {
            (200, pr_json("t", HEAD, false).to_string())
        }
    });
    let g = github(&s);
    assert_eq!(g.pr(&repo(), 7).unwrap().head_sha, HEAD);
    assert_eq!(g.diff(&repo(), 7).unwrap(), b"diff!");
    let seen = s.seen();
    assert_eq!(seen[0].path, "/repos/acme/app/pulls/7");
    assert_eq!(seen[0].header("authorization"), "Bearer tok-github");
    assert_eq!(seen[0].header("accept"), "application/vnd.github+json");
    assert_eq!(seen[1].header("accept"), "application/vnd.github.diff");
    assert!(!seen[0].header("user-agent").is_empty());
}

#[test]
fn github_opens_a_draft_with_the_draft_flag() {
    let s = stub(|r| {
        let mut pr = pr_json("add clamp", HEAD, false);
        pr["draft"] = r.json()["draft"].clone();
        (201, pr.to_string())
    });
    let new = NewPr {
        title: "add clamp".into(),
        body: String::new(),
        head: "feature/x".into(),
        base: "main".into(),
        draft: true,
    };
    assert!(github(&s).open_pr(&repo(), &new).unwrap().draft);
    assert_eq!(s.seen()[0].json()["title"], "add clamp");
}

#[test]
fn github_statuses_join_commit_statuses_and_check_runs() {
    let s = stub(|r| {
        if r.path.contains("/check-runs") {
            (200, json!({"total_count": 2, "check_runs": if page_of(r) == 1 { json!([
                {"name": "build", "status": "completed", "conclusion": "success", "completed_at": "2026-12-12T00:00:00Z"},
                {"name": "e2e", "status": "in_progress", "conclusion": null}]) } else { json!([]) }}).to_string())
        } else if page_of(r) == 1 {
            (
                200,
                json!([{"context": "rita/review", "state": "failure", "updated_at": "2026-12-12T00:00:00Z"}])
                    .to_string(),
            )
        } else {
            (200, "[]".to_string())
        }
    });
    let got = github(&s).statuses(&repo(), HEAD).unwrap();
    let view: Vec<(&str, CheckState, CheckSource)> =
        got.iter().map(|c| (c.context.as_str(), c.state, c.source)).collect();
    assert_eq!(
        view,
        [
            ("rita/review", CheckState::Failure, CheckSource::Status),
            ("build", CheckState::Success, CheckSource::CheckRun),
            ("e2e", CheckState::Pending, CheckSource::CheckRun),
        ]
    );
}

/// Seeded red: the forge counts three check runs but serves one. That is an error.
#[test]
fn github_fewer_check_runs_than_counted_is_an_error() {
    let s = stub(|r| {
        if r.path.contains("/check-runs") {
            let runs = if page_of(r) == 1 {
                json!([{"name": "build", "status": "completed", "conclusion": "success"}])
            } else {
                json!([])
            };
            (200, json!({"total_count": 3, "check_runs": runs}).to_string())
        } else {
            (200, "[]".to_string())
        }
    });
    assert_eq!(github(&s).statuses(&repo(), HEAD).unwrap_err().kind, ErrorKind::Partial);
}

#[test]
fn github_status_description_is_cut_to_the_forge_limit() {
    let s = stub(|_| (201, "{}".to_string()));
    let status = NewStatus {
        context: "rita/review".into(),
        state: StatusState::Success,
        description: "d".repeat(400),
        target_url: String::new(),
    };
    github(&s).set_status(&repo(), HEAD, &status).unwrap();
    assert_eq!(s.seen()[0].json()["description"].as_str().unwrap().len(), 140);
    let s = stub(|_| (403, "{}".to_string()));
    assert_eq!(github(&s).set_status(&repo(), HEAD, &status).unwrap_err().kind, ErrorKind::Denied);
}

#[test]
fn github_changes_draft_state_through_graphql_and_checks_the_answer() {
    let s = stub(|r| {
        if r.path == "/graphql" {
            (200, json!({"data": {"markPullRequestReadyForReview": {"pullRequest": {"isDraft": false}}}}).to_string())
        } else {
            let mut pr = pr_json("t", HEAD, false);
            pr["draft"] = json!(true);
            (200, pr.to_string())
        }
    });
    github(&s).set_draft(&repo(), 7, false).unwrap();
    let call = s.seen().into_iter().find(|r| r.path == "/graphql").unwrap();
    assert!(call.json()["query"].as_str().unwrap().contains("markPullRequestReadyForReview"));
    assert_eq!(call.json()["variables"]["id"], "PR_node");

    // Seeded red: a GraphQL error is a refusal even though the HTTP status is 200.
    let s = stub(|r| {
        if r.path == "/graphql" {
            (200, json!({"errors": [{"message": "nope"}]}).to_string())
        } else {
            let mut pr = pr_json("t", HEAD, false);
            pr["draft"] = json!(true);
            (200, pr.to_string())
        }
    });
    assert_eq!(github(&s).set_draft(&repo(), 7, false).unwrap_err().kind, ErrorKind::Refused);
}

#[test]
fn github_merge_is_a_put_with_the_expected_sha() {
    let reads = Arc::new(AtomicUsize::new(0));
    let s = stub(move |r| match r.method.as_str() {
        "GET" => (200, pr_json("t", HEAD, reads.fetch_add(1, Ordering::SeqCst) > 0).to_string()),
        _ => (200, json!({"sha": OTHER, "merged": true}).to_string()),
    });
    let mut merge = Merge::pinned(HEAD).unwrap();
    merge.message = "body\n\nReviewed-SHA: x".into();
    let m = github(&s).merge(&repo(), 7, &merge).unwrap();
    assert_eq!(m.sha.as_deref(), Some(OTHER));
    let put = s.seen().into_iter().find(|r| r.method == "PUT").unwrap();
    assert_eq!((put.json()["sha"].as_str(), put.json()["merge_method"].as_str()), (Some(HEAD), Some("squash")));

    // Seeded red: 409 is a head mismatch; 200 without a landing is not a merge.
    let s =
        stub(
            |r| if r.method == "GET" { (200, pr_json("t", HEAD, false).to_string()) } else { (409, "{}".to_string()) },
        );
    assert_eq!(github(&s).merge(&repo(), 7, &Merge::pinned(HEAD).unwrap()).unwrap_err().kind, ErrorKind::HeadMismatch);
    let s =
        stub(
            |r| if r.method == "GET" { (200, pr_json("t", HEAD, false).to_string()) } else { (200, "{}".to_string()) },
        );
    assert_eq!(github(&s).merge(&repo(), 7, &Merge::pinned(HEAD).unwrap()).unwrap_err().kind, ErrorKind::NotLanded);
}

#[test]
fn github_required_contexts_join_both_lists_and_find_pr_filters_by_head() {
    let s = stub(|r| {
        if r.path.contains("required_status_checks") {
            (200, json!({"contexts": ["ci"], "checks": [{"context": "ci"}, {"context": "rita/review"}]}).to_string())
        } else if page_of(r) == 1 {
            (200, json!([pr_json("t", HEAD, false)]).to_string())
        } else {
            (200, "[]".to_string())
        }
    });
    let g = github(&s);
    assert_eq!(g.required_contexts(&repo(), "main").unwrap(), Some(vec!["ci".to_string(), "rita/review".to_string()]));
    assert_eq!(g.find_pr(&repo(), "feature/x").unwrap().unwrap().number, 7);
    assert!(s.seen().iter().any(|r| r.path.contains("head=acme:feature%2Fx")));
}

#[test]
fn the_base_url_and_the_token_come_from_configuration() {
    assert!(Gitea::new(Config::new("ftp://x", Box::new(|| Ok("t".into())))).is_err());
    assert!(GitHub::new(Config::new("http://user:pw@127.0.0.1", Box::new(|| Ok("t".into())))).is_err());
    // Seeded red: a token source that fails means no request is sent at all.
    let s = stub(|_| (200, "{}".to_string()));
    let g = Gitea::new(Config::new(&s.base, Box::new(|| Err(ForgeError::new(ErrorKind::Denied, "no token"))))).unwrap();
    assert_eq!(g.pr(&repo(), 7).unwrap_err().kind, ErrorKind::Denied);
    assert!(s.seen().is_empty());
}
