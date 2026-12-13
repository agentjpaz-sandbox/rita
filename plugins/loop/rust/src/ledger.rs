//! The ledger: append-only rows; the current state of a run is its last row. Counters are stored
//! in every row, never inferred from history, so a run resumes from the ledger alone.

use crate::claim::{self, ClaimError, Lease};
use crate::machine::{Counters, Evidence, LoopState, Stage, StepResult};
use crate::runner::CheckOutcome;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::BTreeMap;
use std::io::Write;
use std::path::{Path, PathBuf};

pub const KIND_START: &str = "loop.start";
pub const KIND_STAGE: &str = "loop.stage";
pub const KIND_COMPLETE: &str = "loop.complete";

#[derive(Serialize, Deserialize, Clone, PartialEq, Debug)]
pub struct GroundTruth {
    pub cmd: Vec<String>,
    pub runner: String,
    pub exit_code: Option<i32>,
    /// `clean | failed | skipped | errored`
    pub state: String,
    pub output_tail: String,
    pub output_sha256: String,
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub detail: String,
}

impl From<&CheckOutcome> for GroundTruth {
    fn from(o: &CheckOutcome) -> Self {
        GroundTruth {
            cmd: o.argv.clone(),
            runner: o.runner.clone(),
            exit_code: o.exit_code,
            state: serde_json::to_value(o.state).ok().and_then(|v| v.as_str().map(str::to_string)).unwrap_or_default(),
            output_tail: o.output_tail.clone(),
            output_sha256: o.output_sha256.clone(),
            detail: o.detail.clone(),
        }
    }
}

/// What is recorded about the worker that ran a stage. Its claims are stored so they can be
/// compared with the evidence; they decide nothing.
#[derive(Serialize, Deserialize, Clone, PartialEq, Debug, Default)]
#[serde(default)]
pub struct WorkerInfo {
    pub agent: String,
    pub alias: String,
    pub model: String,
    /// The worker said the stage is done.
    pub claimed_done: bool,
    /// The worker said the verify command passes.
    pub claimed_check_passes: bool,
    pub same_family_as_writer: bool,
    pub input_tokens: u64,
    pub output_tokens: u64,
}

#[derive(Serialize, Deserialize, Clone, PartialEq, Debug)]
pub struct Row {
    pub v: u32,
    pub kind: String,
    #[serde(rename = "loop")]
    pub loop_name: String,
    pub run: String,
    pub subject: String,
    /// Position of this row within its run, from 0. A store refuses a row out of sequence.
    pub seq: u64,
    pub fire: u32,
    pub stage: Stage,
    #[serde(default)]
    pub attempt: u32,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub result: Option<StepResult>,
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub reason: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub evidence: Option<Evidence>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ground_truth: Option<GroundTruth>,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub claim_unverified: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub worker: Option<WorkerInfo>,
    /// The git tree of the workspace after the stage (everything staged, written as a tree).
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub tree_sha: String,
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub head_sha: String,
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub base_sha: String,
    pub next_stage: Stage,
    pub counters: Counters,
    /// `loop.complete`: `done | needs_review | stopped`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub outcome: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub pr: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub review_receipt: Option<String>,
    /// `loop.start`: the run's configuration, so a resume needs nothing but the ledger.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub config: Option<Value>,
    pub ts: String,
}

impl Row {
    /// The state a run is in after this row.
    pub fn state(&self) -> LoopState {
        LoopState { stage: self.next_stage, counters: self.counters.clone() }
    }

    /// The text block earlier tools wrote as a tracker comment, for trackers and local files that
    /// still show it. A projection only; nothing reads it back.
    pub fn render_legacy(&self) -> String {
        let mut out = format!(
            "DEV-LOOP STAGE {} — {}\nattempt: {}\nresult: {}\n",
            self.stage.legacy_number(),
            self.stage.as_str(),
            self.attempt,
            match self.result {
                Some(StepResult::Pass) => "pass",
                Some(StepResult::BackEdge) => "back-edge",
                Some(StepResult::Fail) | Some(StepResult::Escalate) => "fail",
                None => "n/a",
            }
        );
        if let Some(g) = &self.ground_truth {
            out.push_str(&format!(
                "ground_truth:\n  cmd: {}\n  exit_code: {}\n  state: {}\n  output_tail: |\n",
                g.cmd.join(" "),
                g.exit_code.map(|c| c.to_string()).unwrap_or_else(|| "none".into()),
                g.state
            ));
            for line in g.output_tail.lines() {
                out.push_str(&format!("    {line}\n"));
            }
        }
        out.push_str(&format!("next_stage: {}\nts: {}\n", self.next_stage.legacy_number(), self.ts));
        out
    }
}

#[derive(Clone, PartialEq, Eq, Debug)]
pub enum StoreError {
    Io(String),
    /// A complete line of the ledger is not a row.
    Corrupt(String),
    /// The row's `seq` is not the next one for its run: another writer got there first.
    OutOfSequence {
        run: String,
        expected: u64,
        got: u64,
    },
}

impl std::fmt::Display for StoreError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            StoreError::Io(m) => write!(f, "ledger i/o: {m}"),
            StoreError::Corrupt(m) => write!(f, "ledger corrupt: {m}"),
            StoreError::OutOfSequence { run, expected, got } => {
                write!(f, "row for run {run} is out of sequence: expected seq {expected}, got {got}")
            }
        }
    }
}

/// The store the loop needs: an append-only ledger and a claim table. The core store will
/// implement this; the two implementations here need no database.
pub trait Storage {
    /// Append one row. Must refuse a row whose `seq` is not the count of rows already in its run.
    fn append(&mut self, row: &Row) -> Result<(), StoreError>;
    fn all(&self) -> Result<Vec<Row>, StoreError>;
    /// Take or renew the lease on `key` (see [`claim::decide`]). Must be atomic.
    fn claim(&mut self, key: &str, owner: &str, now: u64, ttl: u64) -> Result<Lease, ClaimError>;
    /// Drop the lease if `owner` holds it. Returns whether one was dropped.
    fn release(&mut self, key: &str, owner: &str) -> Result<bool, StoreError>;

    fn rows(&self, run: &str) -> Result<Vec<Row>, StoreError> {
        Ok(self.all()?.into_iter().filter(|r| r.run == run).collect())
    }
    fn head(&self, run: &str) -> Result<Option<Row>, StoreError> {
        Ok(self.rows(run)?.pop())
    }
}

fn check_seq(existing: &[Row], row: &Row) -> Result<(), StoreError> {
    let expected = existing.iter().filter(|r| r.run == row.run).count() as u64;
    if row.seq != expected {
        return Err(StoreError::OutOfSequence { run: row.run.clone(), expected, got: row.seq });
    }
    Ok(())
}

/// A ledger in memory, for tests and for a single-process dry run.
#[derive(Default, Clone)]
pub struct MemoryStore {
    pub rows: Vec<Row>,
    pub leases: BTreeMap<String, Lease>,
}

impl Storage for MemoryStore {
    fn append(&mut self, row: &Row) -> Result<(), StoreError> {
        check_seq(&self.rows, row)?;
        self.rows.push(row.clone());
        Ok(())
    }
    fn all(&self) -> Result<Vec<Row>, StoreError> {
        Ok(self.rows.clone())
    }
    fn claim(&mut self, key: &str, owner: &str, now: u64, ttl: u64) -> Result<Lease, ClaimError> {
        let lease = claim::decide(self.leases.get(key), key, owner, now, ttl)?;
        self.leases.insert(key.to_string(), lease.clone());
        Ok(lease)
    }
    fn release(&mut self, key: &str, owner: &str) -> Result<bool, StoreError> {
        if self.leases.get(key).is_some_and(|l| l.owner == owner) {
            self.leases.remove(key);
            return Ok(true);
        }
        Ok(false)
    }
}

/// A ledger in a directory: `ledger.jsonl` (one row per line, appended and synced) and
/// `claims.json`. Every read-modify-write holds an exclusive lock on `lock`, so several
/// processes can share the directory.
pub struct JsonFileStore {
    dir: PathBuf,
}

impl JsonFileStore {
    pub fn open(dir: impl AsRef<Path>) -> Result<JsonFileStore, StoreError> {
        let dir = dir.as_ref().to_path_buf();
        std::fs::create_dir_all(&dir).map_err(io)?;
        Ok(JsonFileStore { dir })
    }

    fn ledger(&self) -> PathBuf {
        self.dir.join("ledger.jsonl")
    }
    fn claims(&self) -> PathBuf {
        self.dir.join("claims.json")
    }

    fn locked<T>(&self, f: impl FnOnce() -> T) -> Result<T, StoreError> {
        let lock = std::fs::OpenOptions::new().create(true).append(true).open(self.dir.join("lock")).map_err(io)?;
        lock.lock().map_err(io)?;
        let out = f();
        let _ = lock.unlock();
        Ok(out)
    }

    /// Rows plus the byte length of the valid prefix. A last line with no newline is a torn
    /// write from a crash: it is not a row and is left out.
    fn read(&self) -> Result<(Vec<Row>, u64), StoreError> {
        let bytes = match std::fs::read(self.ledger()) {
            Ok(b) => b,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok((Vec::new(), 0)),
            Err(e) => return Err(io(e)),
        };
        let valid = bytes.iter().rposition(|b| *b == b'\n').map(|i| i + 1).unwrap_or(0);
        let mut rows = Vec::new();
        for (n, line) in bytes[..valid].split(|b| *b == b'\n').enumerate() {
            if line.is_empty() {
                continue;
            }
            rows.push(serde_json::from_slice(line).map_err(|e| StoreError::Corrupt(format!("line {}: {e}", n + 1)))?);
        }
        Ok((rows, valid as u64))
    }

    fn read_claims(&self) -> Result<BTreeMap<String, Lease>, String> {
        match std::fs::read(self.claims()) {
            Ok(b) => serde_json::from_slice(&b).map_err(|e| format!("claims.json: {e}")),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(BTreeMap::new()),
            Err(e) => Err(e.to_string()),
        }
    }

    fn write_claims(&self, claims: &BTreeMap<String, Lease>) -> Result<(), String> {
        let tmp = self.dir.join(format!("claims.json.tmp.{}", std::process::id()));
        let body = serde_json::to_vec(claims).map_err(|e| e.to_string())?;
        std::fs::write(&tmp, body).map_err(|e| e.to_string())?;
        std::fs::rename(&tmp, self.claims()).map_err(|e| e.to_string())
    }
}

fn io(e: std::io::Error) -> StoreError {
    StoreError::Io(e.to_string())
}

impl Storage for JsonFileStore {
    fn append(&mut self, row: &Row) -> Result<(), StoreError> {
        self.locked(|| {
            let (rows, valid) = self.read()?;
            check_seq(&rows, row)?;
            let mut file = std::fs::OpenOptions::new().create(true).append(true).open(self.ledger()).map_err(io)?;
            // Drop a torn tail so the new row starts on its own line.
            if file.metadata().map_err(io)?.len() != valid {
                file.set_len(valid).map_err(io)?;
            }
            let mut line = serde_json::to_vec(row).map_err(|e| StoreError::Io(e.to_string()))?;
            line.push(b'\n');
            file.write_all(&line).map_err(io)?;
            file.sync_all().map_err(io)
        })?
    }

    fn all(&self) -> Result<Vec<Row>, StoreError> {
        self.locked(|| self.read().map(|(rows, _)| rows))?
    }

    fn claim(&mut self, key: &str, owner: &str, now: u64, ttl: u64) -> Result<Lease, ClaimError> {
        self.locked(|| {
            let mut claims = self.read_claims().map_err(ClaimError::Store)?;
            let lease = claim::decide(claims.get(key), key, owner, now, ttl)?;
            claims.insert(key.to_string(), lease.clone());
            self.write_claims(&claims).map_err(ClaimError::Store)?;
            Ok(lease)
        })
        .map_err(|e| ClaimError::Store(e.to_string()))?
    }

    fn release(&mut self, key: &str, owner: &str) -> Result<bool, StoreError> {
        self.locked(|| {
            let mut claims = self.read_claims().map_err(StoreError::Io)?;
            if claims.get(key).is_some_and(|l| l.owner == owner) {
                claims.remove(key);
                self.write_claims(&claims).map_err(StoreError::Io)?;
                return Ok(true);
            }
            Ok(false)
        })?
    }
}
