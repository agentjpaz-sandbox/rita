//! GitHub REST (and one GraphQL mutation for draft state). `base_url` is the API root: the public
//! one or an enterprise `/api/v3`. Written from the public API documentation and exercised only
//! against a local stub; see the README.

use crate::http::*;
use crate::types::*;
use crate::Forge;
use serde_json::{json, Value};

pub struct GitHub {
    rest: Rest,
    graphql_url: String,
}

const PAGE: u32 = 100;
const DESCRIPTION_MAX: usize = 140;

impl GitHub {
    pub fn new(cfg: Config) -> Result<GitHub> {
        GitHub::with_transport(cfg, None)
    }

    pub fn with_transport(cfg: Config, transport: Option<Box<dyn Transport>>) -> Result<GitHub> {
        let base = cfg.base_url.trim_end_matches('/').to_string();
        // Enterprise serves REST under /api/v3 and GraphQL under /api/graphql.
        let graphql_url = match base.strip_suffix("/api/v3") {
            Some(root) => format!("{root}/api/graphql"),
            None => format!("{base}/graphql"),
        };
        let rest = Rest::new(&base, "Bearer", cfg, transport)?
            .header("Accept", "application/vnd.github+json")
            .header("X-GitHub-Api-Version", "2022-11-28")
            .header("User-Agent", "rita-forge");
        Ok(GitHub { rest, graphql_url })
    }

    fn at(repo: &Repo, rest: &str) -> String {
        format!("/repos/{}/{}{rest}", repo.owner, repo.name)
    }

    fn pr_json(&self, repo: &Repo, n: u64) -> Result<Value> {
        self.rest.json("GET", &GitHub::at(repo, &format!("/pulls/{n}")), None, &[200])
    }

    fn check_runs(&self, repo: &Repo, sha: &str) -> Result<Vec<Check>> {
        let path = GitHub::at(repo, &format!("/commits/{sha}/check-runs"));
        let mut out = Vec::new();
        for page in 1..=100u32 {
            let v =
                self.rest.json("GET", &format!("{path}?per_page={PAGE}&page={page}"), None, &[200]).map_err(|e| {
                    if page == 1 {
                        e
                    } else {
                        ForgeError::new(ErrorKind::Partial, format!("page {page} of {path} failed: {e}"))
                    }
                })?;
            let total = need_u64(&v, "/total_count")?;
            let runs = v["check_runs"].as_array().ok_or_else(|| decode_err("check_runs"))?;
            for r in runs {
                let state = if r["status"].as_str() == Some("completed") {
                    // A completed run with no conclusion is an error, not a pass.
                    CheckState::from_forge(r["conclusion"].as_str().unwrap_or("missing"))
                } else {
                    CheckState::Pending
                };
                out.push(Check {
                    context: need_text(r, "/name")?,
                    state,
                    description: text(r, "/output/title"),
                    target_url: text(r, "/details_url"),
                    at_ms: opt_time(r, &["/completed_at", "/started_at"])?,
                    source: CheckSource::CheckRun,
                });
            }
            if out.len() as u64 >= total {
                return Ok(out);
            }
            if runs.is_empty() {
                break;
            }
        }
        Err(ForgeError::new(
            ErrorKind::Partial,
            format!("{path}: read {} check runs, fewer than the forge counted", out.len()),
        ))
    }
}

fn decode_review(v: &Value) -> Result<Review> {
    Ok(Review {
        id: need_u64(v, "/id")?,
        author: text(v, "/user/login"),
        state: match v["state"].as_str().unwrap_or_default() {
            "APPROVED" => ReviewState::Approved,
            "CHANGES_REQUESTED" => ReviewState::ChangesRequested,
            "COMMENTED" => ReviewState::Commented,
            "DISMISSED" => ReviewState::Dismissed,
            _ => ReviewState::Pending,
        },
        body: text(v, "/body"),
        commit_sha: text(v, "/commit_id"),
        submitted_ms: opt_time(v, &["/submitted_at"])?,
    })
}

fn decode_branch(v: &Value) -> Result<Branch> {
    Ok(Branch {
        name: need_text(v, "/name")?,
        sha: need_text(v, "/commit/sha")?,
        protected: v["protected"].as_bool().unwrap_or(false),
    })
}

impl Forge for GitHub {
    fn id(&self) -> &str {
        "github"
    }

    fn pr(&self, repo: &Repo, n: u64) -> Result<Pr> {
        decode_pr(&self.pr_json(repo, n)?, false)
    }

    fn list_prs(&self, repo: &Repo, filter: PrFilter) -> Result<Vec<Pr>> {
        let state = match filter {
            PrFilter::Open => "open",
            PrFilter::Closed => "closed",
            PrFilter::All => "all",
        };
        self.rest
            .pages(&GitHub::at(repo, &format!("/pulls?state={state}")), "per_page", PAGE)?
            .iter()
            .map(|v| decode_pr(v, false))
            .collect()
    }

    fn find_pr(&self, repo: &Repo, head: &str) -> Result<Option<Pr>> {
        let path = GitHub::at(repo, &format!("/pulls?state=open&head={}:{}", repo.owner, enc(head)));
        let mut found: Vec<Pr> =
            self.rest.pages(&path, "per_page", PAGE)?.iter().map(|v| decode_pr(v, false)).collect::<Result<_>>()?;
        found.retain(|p| p.head_ref == head);
        match found.len() {
            0 => Ok(None),
            1 => Ok(found.pop()),
            n => Err(ForgeError::new(ErrorKind::Refused, format!("{n} open pull requests have the head {head:?}"))),
        }
    }

    fn open_pr(&self, repo: &Repo, new: &NewPr) -> Result<Pr> {
        let body =
            json!({"title": new.title, "body": new.body, "head": new.head, "base": new.base, "draft": new.draft});
        decode_pr(&self.rest.json("POST", &GitHub::at(repo, "/pulls"), Some(&body), &[201])?, false)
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
        decode_pr(
            &self.rest.json("PATCH", &GitHub::at(repo, &format!("/pulls/{n}")), Some(&Value::Object(body)), &[200])?,
            false,
        )
    }

    fn set_draft(&self, repo: &Repo, n: u64, draft: bool) -> Result<()> {
        // REST cannot change draft state; GraphQL can.
        let v = self.pr_json(repo, n)?;
        if v["draft"].as_bool() == Some(draft) {
            return Ok(());
        }
        let node = need_text(&v, "/node_id")?;
        let mutation = if draft { "convertPullRequestToDraft" } else { "markPullRequestReadyForReview" };
        let query = format!(
            "mutation($id: ID!) {{ {mutation}(input: {{pullRequestId: $id}}) {{ pullRequest {{ isDraft }} }} }}"
        );
        let body = json!({"query": query, "variables": {"id": node}});
        let resp = self.rest.raw("POST", self.graphql_url.clone(), Some(&body), None)?;
        if resp.status != 200 {
            return Err(status_error("POST", "/graphql", &resp));
        }
        let answer = parse_json(&resp.body)?;
        let confirmed = answer.pointer(&format!("/data/{mutation}/pullRequest/isDraft")).and_then(Value::as_bool);
        if answer["errors"].as_array().is_some_and(|e| !e.is_empty()) || confirmed != Some(draft) {
            return Err(ForgeError::new(
                ErrorKind::Refused,
                format!("pull request {n} did not change its draft state"),
            ));
        }
        Ok(())
    }

    fn diff(&self, repo: &Repo, n: u64) -> Result<Vec<u8>> {
        let path = GitHub::at(repo, &format!("/pulls/{n}"));
        let resp =
            self.rest.raw("GET", format!("{}{path}", self.rest.base()), None, Some("application/vnd.github.diff"))?;
        if resp.status != 200 {
            return Err(status_error("GET", &path, &resp));
        }
        Ok(resp.body)
    }

    fn files(&self, repo: &Repo, n: u64) -> Result<Vec<String>> {
        self.rest
            .pages(&GitHub::at(repo, &format!("/pulls/{n}/files")), "per_page", PAGE)?
            .iter()
            .map(|v| need_text(v, "/filename"))
            .collect()
    }

    fn comments(&self, repo: &Repo, n: u64) -> Result<Vec<Comment>> {
        self.rest
            .pages(&GitHub::at(repo, &format!("/issues/{n}/comments")), "per_page", PAGE)?
            .iter()
            .map(decode_comment)
            .collect()
    }

    fn comment(&self, repo: &Repo, n: u64, body: &str) -> Result<Comment> {
        let v = self.rest.json(
            "POST",
            &GitHub::at(repo, &format!("/issues/{n}/comments")),
            Some(&json!({"body": body})),
            &[201],
        )?;
        decode_comment(&v)
    }

    /// Commit statuses and check runs together: a CI verdict on GitHub needs both lists.
    fn statuses(&self, repo: &Repo, sha: &str) -> Result<Vec<Check>> {
        check_sha(sha)?;
        let items = self.rest.pages(&GitHub::at(repo, &format!("/commits/{sha}/statuses")), "per_page", PAGE)?;
        let mut out = items
            .iter()
            .map(|v| {
                Ok(Check {
                    context: need_text(v, "/context")?,
                    state: CheckState::from_forge(v["state"].as_str().ok_or_else(|| decode_err("state"))?),
                    description: text(v, "/description"),
                    target_url: text(v, "/target_url"),
                    at_ms: opt_time(v, &["/updated_at", "/created_at"])?,
                    source: CheckSource::Status,
                })
            })
            .collect::<Result<Vec<Check>>>()?;
        out.extend(self.check_runs(repo, sha)?);
        Ok(out)
    }

    fn set_status(&self, repo: &Repo, sha: &str, status: &NewStatus) -> Result<()> {
        check_sha(sha)?;
        let body = json!({
            "state": status.state.as_str(),
            "context": status.context,
            "description": truncate(&status.description, DESCRIPTION_MAX),
            "target_url": if status.target_url.is_empty() { Value::Null } else { json!(status.target_url) },
        });
        self.rest.json("POST", &GitHub::at(repo, &format!("/statuses/{sha}")), Some(&body), &[201]).map(|_| ())
    }

    fn required_contexts(&self, repo: &Repo, branch: &str) -> Result<Option<Vec<String>>> {
        let path = GitHub::at(repo, &format!("/branches/{}/protection/required_status_checks", enc(branch)));
        let Some(v) = self.rest.get_opt(&path)? else { return Ok(None) };
        let mut contexts: Vec<String> =
            v["contexts"].as_array().into_iter().flatten().filter_map(|c| c.as_str().map(str::to_string)).collect();
        for c in v["checks"].as_array().into_iter().flatten().filter_map(|c| c["context"].as_str()) {
            if !contexts.iter().any(|x| x == c) {
                contexts.push(c.to_string());
            }
        }
        Ok(if contexts.is_empty() { None } else { Some(contexts) })
    }

    fn has_ci_config(&self, repo: &Repo, reference: &str) -> Result<bool> {
        let found =
            self.rest.get_opt(&GitHub::at(repo, &format!("/contents/.github/workflows?ref={}", enc(reference))))?;
        Ok(found.as_ref().and_then(Value::as_array).is_some_and(|a| !a.is_empty()))
    }

    fn branch(&self, repo: &Repo, name: &str) -> Result<Option<Branch>> {
        self.rest
            .get_opt(&GitHub::at(repo, &format!("/branches/{}", enc(name))))?
            .as_ref()
            .map(decode_branch)
            .transpose()
    }

    fn branches(&self, repo: &Repo) -> Result<Vec<Branch>> {
        self.rest.pages(&GitHub::at(repo, "/branches"), "per_page", PAGE)?.iter().map(decode_branch).collect()
    }

    fn reviews(&self, repo: &Repo, n: u64) -> Result<Vec<Review>> {
        self.rest
            .pages(&GitHub::at(repo, &format!("/pulls/{n}/reviews")), "per_page", PAGE)?
            .iter()
            .map(decode_review)
            .collect()
    }

    fn submit_review(&self, repo: &Repo, n: u64, review: &NewReview) -> Result<Review> {
        check_sha(&review.commit_sha)?;
        let event = match review.event {
            ReviewEvent::Approve => "APPROVE",
            ReviewEvent::RequestChanges => "REQUEST_CHANGES",
            ReviewEvent::Comment => "COMMENT",
        };
        let body = json!({"event": event, "body": review.body, "commit_id": review.commit_sha});
        decode_review(&self.rest.json(
            "POST",
            &GitHub::at(repo, &format!("/pulls/{n}/reviews")),
            Some(&body),
            &[200],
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
            "merge_method": match merge.method {
                MergeMethod::Squash => "squash",
                MergeMethod::Merge => "merge",
                MergeMethod::Rebase => "rebase",
            },
            "sha": merge.expected_head(),
        });
        if !merge.title.is_empty() {
            body["commit_title"] = json!(merge.title);
        }
        if !merge.message.is_empty() {
            body["commit_message"] = json!(merge.message);
        }
        let path = GitHub::at(repo, &format!("/pulls/{n}/merge"));
        let resp = self.rest.send("PUT", &path, Some(&body))?;
        let accepted = resp.status == 200;
        if !accepted && resp.status != 405 {
            let mut e = status_error("PUT", &path, &resp);
            if resp.status == 409 {
                e.kind = ErrorKind::HeadMismatch;
            }
            return Err(e);
        }
        let after = self.pr(repo, n)?;
        if !after.merged {
            return Err(if accepted {
                ForgeError::new(
                    ErrorKind::NotLanded,
                    format!("the forge accepted the merge of {n} but it is not merged"),
                )
            } else {
                status_error("PUT", &path, &resp)
            });
        }
        let sha = parse_json(&resp.body).ok().and_then(|v| v["sha"].as_str().map(str::to_string));
        // Branch deletion is a separate call; its failure does not undo a landed merge.
        let branch_deleted = accepted
            && merge.delete_branch
            && self
                .rest
                .send(
                    "DELETE",
                    &GitHub::at(
                        repo,
                        &format!(
                            "/git/refs/heads/{}",
                            before.head_ref.split('/').map(enc).collect::<Vec<_>>().join("/")
                        ),
                    ),
                    None,
                )
                .is_ok_and(|r| r.status == 204);
        Ok(Merged { sha: if accepted { sha } else { None }, already_merged: !accepted, branch_deleted })
    }
}
