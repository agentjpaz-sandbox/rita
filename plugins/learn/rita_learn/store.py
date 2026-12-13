"""The plugin's only write path: its own directory of records, proposals and decisions.

Every file this plugin creates goes through `LearnStore._target`, which refuses any path that
leaves the store's root. There is no function here, or anywhere in the package, that takes a
path to a profile, a policy file or a rule file: a proposal is a record for a person to read.
"""
import json
import os

FORBIDDEN_PARTS = ("policy", "profiles", "rules", "orgs", "guardrails")


class StoreError(Exception):
    pass


class LearnStore:
    def __init__(self, root):
        self.root = os.path.realpath(root)
        if any(part in FORBIDDEN_PARTS for part in self.root.split(os.sep)):
            raise StoreError("the learn store may not live inside policy, profiles, rules or orgs")
        for sub in ("proposals", "sessions"):
            os.makedirs(os.path.join(self.root, sub), exist_ok=True)

    def _target(self, *parts):
        path = os.path.realpath(os.path.join(self.root, *parts))
        if os.path.commonpath([path, self.root]) != self.root or path == self.root:
            raise StoreError("refused: a path outside the learn store")
        return path

    def _append(self, name, obj):
        with open(self._target(name), "a", encoding="utf-8") as f:
            f.write(json.dumps(obj, sort_keys=True) + "\n")

    def _lines(self, name):
        path = self._target(name)
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]

    # sessions: counters for a session that is still running (counts only; removed at session end)
    def bump_session(self, session_hash, **counts):
        if not (isinstance(session_hash, str) and session_hash.isalnum()):
            raise StoreError("bad session id")
        path = self._target("sessions", session_hash + ".json")
        state = {}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                state = json.load(f)
        for key, n in counts.items():
            state[key] = int(state.get(key, 0)) + int(n)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(state, f, sort_keys=True)

    def pop_session(self, session_hash):
        if not (isinstance(session_hash, str) and session_hash.isalnum()):
            raise StoreError("bad session id")
        path = self._target("sessions", session_hash + ".json")
        if not os.path.exists(path):
            return {}
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
        os.unlink(path)
        return state

    # records: scrubbed inputs
    def add_record(self, record):
        self._append("records.jsonl", record)

    def records(self):
        return self._lines("records.jsonl")

    # timeline: every gate decision, kept or not
    def add_decision(self, decision):
        self._append("decisions.jsonl", decision)

    def decisions(self):
        return self._lines("decisions.jsonl")

    # proposals: only what the gate let through (or an operator forced)
    def write_proposal(self, proposal):
        pid = proposal["id"]
        if not (isinstance(pid, str) and pid.isalnum()):
            raise StoreError("bad proposal id")
        path = self._target("proposals", pid + ".json")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(proposal, f, sort_keys=True, indent=2)
            f.write("\n")
        os.replace(tmp, path)
        return path

    def proposals(self):
        folder = self._target("proposals")
        out = []
        for name in sorted(os.listdir(folder)):
            if name.endswith(".json"):
                with open(os.path.join(folder, name), encoding="utf-8") as f:
                    out.append(json.load(f))
        return out

    def proposal(self, pid):
        return next((p for p in self.proposals() if p["id"] == pid), None)
