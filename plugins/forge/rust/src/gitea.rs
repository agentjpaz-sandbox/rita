//! Gitea REST v1. Paths and bodies follow the calls the ported gate made; see the README for which
//! of them were checked against a live server (none: tests use a local stub).

use crate::http::*;
use crate::types::*;
use crate::Forge;
use serde_json::{json, Value};

pub struct Gitea {
    rest: Rest,
}

const PAGE: u32 = 50;
const DESCRIPTION_MAX: usize = 255;

impl Gitea {
    /// `cfg.base_url` is the site root, for example `http://127.0.0.1:3000`.
    pub fn new(cfg: Config) -> Result<Gitea> {
        Gitea::with_transport(cfg, None)
    }

    pub fn with_transport(cfg: Config, transport: Option<Box<dyn Transport>>) -> Result<Gitea> {
        let base = format!("{}/api/v1", cfg.base_url.trim_end_matches('/'));
        Ok(Gitea { rest: Rest::new(&base, "token", cfg, transport)?.header("Accept", "application/json") })
    }

    fn at(repo: &Repo, rest: &str) -> String {
        format!("/repos/{}/{}{rest}", repo.owner, repo.name)
    }
}

fn review_state(v: &Value) -> ReviewState {
    if v["dismissed"].as_bool() == Some(true) {
        return ReviewState::Dismissed;
    }
    match v["state"].as_str().unwrap_or_default() {
        "APPROVED" => ReviewState::Approved,
        "REQUEST_CHANGES" => ReviewState::ChangesRequested,
        "COMMENT" => ReviewState::Commented,
        _ => ReviewState::Pending,
    }
}

fn decode_review(v: &Value) -> Result<Review> {
    Ok(Review {
        id: need_u64(v, "/id")?,
        author: text(v, "/user/login"),
        state: review_state(v),
        body: text(v, "/body"),
        commit_sha: text(v, "/commit_id"),
        submitted_ms: opt_time(v, &["/submitted_at"])?,
    })
}

fn decode_branch(v: &Value) -> Result<Branch> {
    Ok(Branch {
        name: need_text(v, "/name")?,
        sha: need_text(v, "/commit/id")?,
        protected: v["protected"].as_bool().unwrap_or(false),
    })
}

impl Forge for Gitea {
    fn id(&self) -> &str {
        "gitea"
    }

    fn pr(&self, repo: &Repo, n: u64) -> Result<Pr> {
        decode_pr(&self.rest.json("GET", &Gitea::at(repo, &format!("/pulls/{n}")), None, &[200])?, true)
    }

    fn list_prs(&self, repo: &Repo, filter: PrFilter) -> Result<Vec<Pr>> {
        let state = match filter {
            PrFilter::Open => "open",
            PrFilter::Closed => "closed",
            PrFilter::All => "all",
        };
        self.rest
            .pages(&Gitea::at(repo, &format!("/pulls?state={state}")), "limit", PAGE)?
            .iter()
            .map(|v| decode_pr(v, true))
            .collect()
    }

    fn open_pr(&self, repo: &Repo, new: &NewPr) -> Result<Pr> {
        // Gitea has no draft flag on create: a draft is a title prefix.
        let title = if new.draft && draft_prefix(&new.title).is_none() {
            format!("Draft: {}", new.title)
        } else {
            new.title.clone()
        };
        let body = json!({"title": title, "body": new.body, "head": new.head, "base": new.base});
        decode_pr(&self.rest.json("POST", &Gitea::at(repo, "/pulls"), Some(&body), &[201])?, true)
    }

    fn edit_pr(&self, repo: &Repo, n: u64, patch: &PrPatch) -> Result<Pr> {
        let mut body = serde_json::Map::new();
        if let Some(t) = &patch.title {
            body.insert("title".into(), json!(t));
        }
        if let Some(b) = &patch.body {
            body.insert("body".into(), json!(b));
        }
        if let Some(s) = patch.state {
            body.insert("state".into(), json!(if s == PrState::Open { "open" } else { "closed" }));
        }
        let v = self.rest.json(
            "PATCH",
            &Gitea::at(repo, &format!("/pulls/{n}")),
            Some(&Value::Object(body)),
            &[200, 201],
        )?;
        decode_pr(&v, true)
    }

    fn set_draft(&self, repo: &Repo, n: u64, draft: bool) -> Result<()> {
        let pr = self.pr(repo, n)?;
        let title = match (draft, draft_prefix(&pr.title)) {
            (true, None) => format!("Draft: {}", pr.title),
            (false, Some(len)) => pr.title[len..].trim_start().to_string(),
            _ => return Ok(()),
        };
        let after = self.edit_pr(repo, n, &PrPatch { title: Some(title), ..PrPatch::default() })?;
        if after.draft != draft {
            return Err(ForgeError::new(
                ErrorKind::Refused,
                format!("pull request {n} did not change its draft state"),
            ));
        }
        Ok(())
    }

    fn diff(&self, repo: &Repo, n: u64) -> Result<Vec<u8>> {
        let path = Gitea::at(repo, &format!("/pulls/{n}.diff"));
        let resp = self.rest.raw("GET", format!("{}{path}", self.rest.base()), None, Some("text/plain"))?;
        if resp.status != 200 {
            return Err(status_error("GET", &path, &resp));
        }
        Ok(resp.body)
    }

    fn files(&self, repo: &Repo, n: u64) -> Result<Vec<String>> {
        self.rest
            .pages(&Gitea::at(repo, &format!("/pulls/{n}/files")), "limit", PAGE)?
            .iter()
            .map(|v| need_text(v, "/filename"))
            .collect()
    }

    fn comments(&self, repo: &Repo, n: u64) -> Result<Vec<Comment>> {
        self.rest
            .pages(&Gitea::at(repo, &format!("/issues/{n}/comments")), "limit", PAGE)?
            .iter()
            .map(decode_comment)
            .collect()
    }

    fn comment(&self, repo: &Repo, n: u64, body: &str) -> Result<Comment> {
        let v = self.rest.json(
            "POST",
            &Gitea::at(repo, &format!("/issues/{n}/comments")),
            Some(&json!({"body": body})),
            &[201],
        )?;
        decode_comment(&v)
    }

    fn statuses(&self, repo: &Repo, sha: &str) -> Result<Vec<Check>> {
        check_sha(sha)?;
        let items = self.rest.pages(&Gitea::at(repo, &format!("/commits/{sha}/statuses")), "limit", PAGE)?;
        items
            .iter()
            .map(|v| {
                // Gitea names the field `status`; `state` is accepted for older and newer servers.
                let word = v["status"].as_str().or(v["state"].as_str()).ok_or_else(|| decode_err("status"))?;
                Ok(Check {
                    context: need_text(v, "/context")?,
                    state: CheckState::from_forge(word),
                    description: text(v, "/description"),
                    target_url: text(v, "/target_url"),
                    at_ms: opt_time(v, &["/updated_at", "/created_at"])?,
                    source: CheckSource::Status,
                })
            })
            .collect()
    }

    fn set_status(&self, repo: &Repo, sha: &str, status: &NewStatus) -> Result<()> {
        check_sha(sha)?;
        let body = json!({
            "state": status.state.as_str(),
            "context": status.context,
            "description": truncate(&status.description, DESCRIPTION_MAX),
            "target_url": status.target_url,
        });
        // Only 201 counts as published.
        self.rest.json("POST", &Gitea::at(repo, &format!("/statuses/{sha}")), Some(&body), &[201]).map(|_| ())
    }

    fn required_contexts(&self, repo: &Repo, branch: &str) -> Result<Option<Vec<String>>> {
        let Some(v) = self.rest.get_opt(&Gitea::at(repo, &format!("/branch_protections/{}", enc(branch))))? else {
            return Ok(None);
        };
        if v["enable_status_check"].as_bool() == Some(false) {
            return Ok(None);
        }
        let contexts: Vec<String> = v["status_check_contexts"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|c| c.as_str().map(str::to_string))
            .collect();
        Ok(if contexts.is_empty() { None } else { Some(contexts) })
    }

    fn has_ci_config(&self, repo: &Repo, reference: &str) -> Result<bool> {
        for dir in [".gitea/workflows", ".github/workflows"] {
            let found = self.rest.get_opt(&Gitea::at(repo, &format!("/contents/{dir}?ref={}", enc(reference))))?;
            if found.as_ref().and_then(Value::as_array).is_some_and(|a| !a.is_empty()) {
                return Ok(true);
            }
        }
        Ok(false)
    }

    fn branch(&self, repo: &Repo, name: &str) -> Result<Option<Branch>> {
        self.rest
            .get_opt(&Gitea::at(repo, &format!("/branches/{}", enc(name))))?
            .as_ref()
            .map(decode_branch)
            .transpose()
    }

    fn branches(&self, repo: &Repo) -> Result<Vec<Branch>> {
        self.rest.pages(&Gitea::at(repo, "/branches"), "limit", PAGE)?.iter().map(decode_branch).collect()
    }

    fn reviews(&self, repo: &Repo, n: u64) -> Result<Vec<Review>> {
        self.rest
            .pages(&Gitea::at(repo, &format!("/pulls/{n}/reviews")), "limit", PAGE)?
            .iter()
            .map(decode_review)
            .collect()
    }

    fn submit_review(&self, repo: &Repo, n: u64, review: &NewReview) -> Result<Review> {
        check_sha(&review.commit_sha)?;
        let event = match review.event {
            ReviewEvent::Approve => "APPROVED",
            ReviewEvent::RequestChanges => "REQUEST_CHANGES",
            ReviewEvent::Comment => "COMMENT",
        };
        let body = json!({"event": event, "body": review.body, "commit_id": review.commit_sha});
        decode_review(&self.rest.json(
            "POST",
            &Gitea::at(repo, &format!("/pulls/{n}/reviews")),
            Some(&body),
            &[200, 201],
        )?)
    }

    fn merge(&self, repo: &Repo, n: u64, merge: &Merge) -> Result<Merged> {
        let before = self.pr(repo, n)?;
        if before.merged {
            return Ok(Merged { sha: None, already_merged: true, branch_deleted: false });
        }
        if before.head_sha != merge.expected_head() {
            return Err(ForgeError::new(
                ErrorKind::HeadMismatch,
                format!("the head is {}, not the expected {}", before.head_sha, merge.expected_head()),
            ));
        }
        let mut body = json!({
            "Do": match merge.method {
                MergeMethod::Squash => "squash",
                MergeMethod::Merge => "merge",
                MergeMethod::Rebase => "rebase",
            },
            "head_commit_id": merge.expected_head(),
            "delete_branch_after_merge": merge.delete_branch,
        });
        if !merge.title.is_empty() {
            body["MergeTitleField"] = json!(merge.title);
        }
        if !merge.message.is_empty() {
            body["MergeMessageField"] = json!(merge.message);
        }
        let path = Gitea::at(repo, &format!("/pulls/{n}/merge"));
        let resp = self.rest.send("POST", &path, Some(&body))?;
        let accepted = matches!(resp.status, 200 | 204);
        if !accepted && resp.status != 405 {
            let mut e = status_error("POST", &path, &resp);
            if resp.status == 409 {
                e.kind = ErrorKind::HeadMismatch;
            }
            return Err(e);
        }
        // A 200 is not a landing and a 405 can mean "already merged": the source decides.
        let after = self.pr(repo, n)?;
        match (after.merged, accepted) {
            (true, _) => {
                Ok(Merged { sha: None, already_merged: !accepted, branch_deleted: accepted && merge.delete_branch })
            }
            (false, true) => Err(ForgeError::new(
                ErrorKind::NotLanded,
                format!("the forge accepted the merge of {n} but it is not merged"),
            )),
            (false, false) => Err(status_error("POST", &path, &resp)),
        }
    }
}
