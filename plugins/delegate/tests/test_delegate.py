"""Contract tests for the delegate plugin. No network, no real model CLI, no credentials.

The external CLI is `FakeCli` (scripted) or a small script run through `SubprocessCli`.
The verify sandbox is `FakeSandbox` except where a test says otherwise; the one test that runs
real bubblewrap is skipped when bubblewrap is not installed.
"""

import hashlib
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SDK = ROOT.parents[1] / "sdk" / "python"
for _p in (str(ROOT), str(SDK)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import importlib.util  # noqa: E402

import rita_sdk as rita  # noqa: E402

from delegate import clis, guard, meter, runner, slots, wire  # noqa: E402
from delegate.sandbox import BWRAP, BwrapSandbox, FakeSandbox, bwrap_argv  # noqa: E402

_spec = importlib.util.spec_from_file_location("delegate_plugin_main", ROOT / "main.py")
_spec.loader.exec_module(importlib.util.module_from_spec(_spec))
USAGE = {"type": "turn.completed", "usage": {"input_tokens": 1000, "cached_input_tokens": 400, "output_tokens": 50, "reasoning_output_tokens": 10}}


def sh(cwd, *argv):
    return subprocess.run(argv, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class Case(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        (self.repo / "a.txt").write_text("one\n")
        sh(self.repo, "git", "init", "-q", "-b", "main", ".")
        sh(self.repo, "git", "add", "-A")
        sh(self.repo, "git", "-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "-q", "-m", "init")
        self.state = self.tmp / "state"
        self.meter = meter.ListMeter()

    def brief(self, **over):
        b = {"task": "Add b.txt containing two", "repo": str(self.repo), "model": "some-model", "session": "s1"}
        b.update(over)
        return b

    def run_brief(self, cli, sandbox=None, **over):
        return runner.run(self.brief(**over), state_dir=self.state, cli=cli, meter=self.meter,
                          sandbox=sandbox or FakeSandbox(), now=lambda: "2026-01-02T03:04:05Z")


def writes(name, text, **result):
    def step(worktree):
        (worktree / name).write_text(text)
        return clis.CliResult(exit_code=0, events=[{"type": "thread.started", "thread_id": "t-1"}, USAGE],
                              final_message="done", resume_handle="t-1", **result)
    return step


class GuardTests(unittest.TestCase):
    DENIED = [
        "git push", "git push origin main", "git -C /x push", "sudo git push --force", "env A=1 git push",
        "git commit -m x", "git merge main", "git rebase main", "git reset --hard HEAD~1", "rm -rf build", "rm -fr /",
        "kubectl apply -f x.yaml", "kubectl -n prod delete pod x", "kubectl rollout restart deploy/x",
        "helm upgrade x ./chart", "vault kv put secret/x a=b", "vault write secret/x a=b",
        "bash -c 'git push'", "sh -lc \"kubectl delete ns x\"", "true && git push", "ls; helm uninstall x",
        "API_KEY=abc123 make test", "curl -u user:pass http://localhost", "tool --token abcdef",
        "curl -H 'Authorization: Bearer abcdefghijkl' http://localhost", "git clone https://user:pw@host.invalid/x",
        "echo 'unterminated", "bash -c 'echo \"x'",
    ]
    ALLOWED = [
        "git status", "git diff --stat", "git log --grep commit -n 3", "git add -A", "ls -la", "make ci", "pytest -q",
        "kubectl get pods", "kubectl -n x logs pod", "helm list", "vault kv get secret/x", "rm build/out.txt",
        "python3 -m unittest", "grep -rn commit src",
    ]

    def test_denied_commands(self):
        for command in self.DENIED:
            self.assertIsNotNone(guard.classify(command), command)

    def test_allowed_commands(self):
        for command in self.ALLOWED:
            self.assertIsNone(guard.classify(command), command)

    def test_it_over_denies_rather_than_under_denies(self):
        # A known false positive: the word "push" near the front of a git command. Kept: fail closed.
        self.assertIsNotNone(guard.classify("git log --grep push -n 3"))

    def test_reason_never_echoes_the_credential(self):
        reason = guard.classify("deploy --password hunter2hunter2")
        self.assertIn("credential", reason)
        self.assertNotIn("hunter2", reason)

    def run_hook(self, payload):
        return subprocess.run([sys.executable, str(clis.GUARD_PATH)], input=payload, capture_output=True, text=True)

    def test_hook_script_exit_codes(self):
        deny = self.run_hook(json.dumps({"tool_name": "Bash", "tool_input": {"command": "git push"}}))
        self.assertEqual(deny.returncode, 2)
        self.assertIn("git push is forbidden", deny.stderr)
        self.assertEqual(self.run_hook(json.dumps({"tool_name": "shell", "tool_input": {"command": ["git", "status"]}})).returncode, 0)
        self.assertEqual(self.run_hook(json.dumps({"tool_name": "Read", "tool_input": {"file_path": "a"}})).returncode, 0)

    def test_hook_script_fails_closed(self):
        for payload in ["not json", "[]", json.dumps({"tool_name": "Bash", "tool_input": {}}), json.dumps({"tool_input": {"x": 1}})]:
            self.assertEqual(self.run_hook(payload).returncode, 2, payload)


class ArgvTests(unittest.TestCase):
    def build(self, **over):
        args = dict(binary="codex", worktree=Path("/w/t"), model="m-1", effort="low", env_names=["PATH", "HOME"],
                    last_message_file=Path("/r/final.md"))
        args.update(over)
        return clis.build_argv(**args)

    def test_restrictions_are_on_the_command_line(self):
        argv = self.build()
        self.assertEqual(argv[:2], ["codex", "exec"])
        self.assertEqual(argv[-1], "-", "the task comes on stdin")
        for flag in ["--json", "--ignore-user-config", "--ignore-rules"]:
            self.assertIn(flag, argv)
        settings = {a.split("=", 1)[0]: a.split("=", 1)[1] for a in argv if "=" in a and not a.startswith("-")}
        self.assertEqual(settings["sandbox_mode"], '"workspace-write"')
        self.assertEqual(settings["sandbox_workspace_write.network_access"], "false")
        self.assertEqual(settings["approval_policy"], '"never"')
        self.assertEqual(json.loads(settings["shell_environment_policy.include_only"]), ["HOME", "PATH"])
        self.assertEqual(argv[argv.index("-C") + 1], "/w/t")

    def test_the_guard_hook_in_argv_is_runnable_and_denies(self):
        argv = self.build()
        hook = next(a for a in argv if a.startswith("hooks.PreToolUse="))
        command = json.loads(hook.split("command=", 1)[1].rsplit("}]}]", 1)[0])
        proc = subprocess.run(shlex.split(command), input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "git push"}}),
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2)

    def test_resume_form(self):
        self.assertEqual(self.build(resume="t-1")[:4], ["codex", "exec", "resume", "t-1"])

    def test_unsafe_values_are_refused(self):
        for over in [{"model": "--config=x"}, {"model": "a b"}, {"model": ""}, {"effort": "x;y"}, {"binary": "-x"},
                     {"resume": "--last"}, {"worktree": Path("relative")}]:
            with self.assertRaises(clis.ArgvError, msg=over):
                self.build(**over)

    def test_env_is_a_list_of_names_and_credentials_are_refused(self):
        self.assertEqual(clis.pass_env_names(["CI"]), sorted([*clis.PASS_ENV, "CI"]))
        for name in ["GITHUB_TOKEN", "API_KEY", "DB_PASSWORD", "AWS_SECRET_ACCESS_KEY", "bad name", "A=B"]:
            with self.assertRaises(clis.ArgvError, msg=name):
                clis.pass_env_names([name])
        env = clis.child_env(clis.pass_env_names(), {"PATH": "/bin", "HOME": "/h", "MY_TOKEN": "s3cret", "OTHER": "x"})
        self.assertEqual(env, {"PATH": "/bin", "HOME": "/h"})

    def test_usage_is_summed_and_absent_usage_is_unknown(self):
        self.assertEqual(clis.usage_from([USAGE, USAGE])["input_tokens"], 2000)
        self.assertIsNone(clis.usage_from([{"type": "item.completed"}]))
        self.assertEqual(clis.usage_from([{"type": "turn.completed", "usage": {"input_tokens": "many", "output_tokens": -4}}])["input_tokens"], 0)


class SlotTests(Case):
    def test_full_cap_refuses_and_names_session_cap_and_source(self):
        pool = slots.SlotPool(self.state, "s1", 2, "profile")
        a, b = pool.acquire(), pool.acquire()
        with self.assertRaises(slots.SlotRefused) as ctx:
            pool.acquire()
        for part in ["s1", "cap 2", "profile", "refuses"]:
            self.assertIn(part, str(ctx.exception))
        # Another session has its own slots; a release frees one.
        slots.SlotPool(self.state, "s2", 1).acquire().release()
        a.release()
        pool.acquire().release()
        b.release()

    def test_cap_zero_refuses_everything(self):
        with self.assertRaises(slots.SlotRefused):
            slots.SlotPool(self.state, "s1", 0).acquire()

    def test_a_dead_holder_does_not_leak_its_slot(self):
        code = ("import sys; sys.path.insert(0, %r); from delegate import slots; "
                "held = slots.SlotPool(%r, 's1', 1).acquire(); print('held', flush=True); sys.stdin.read()") % (str(ROOT), str(self.state))
        proc = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.assertEqual(proc.stdout.readline().strip(), "held")
        with self.assertRaises(slots.SlotRefused):
            slots.SlotPool(self.state, "s1", 1).acquire()
        proc.kill()
        proc.wait()
        proc.stdout.close()
        proc.stdin.close()
        slots.SlotPool(self.state, "s1", 1).acquire().release()

    def test_resolve_cap(self):
        r = slots.resolve_cap
        self.assertEqual(r(None), (2, "default"))
        self.assertEqual(r(5), (5, "profile"))
        self.assertEqual(r(99), (16, "profile"))
        self.assertEqual(r(-3), (0, "profile"))
        self.assertEqual(r("4"), (2, "default"))
        self.assertEqual(r(True), (2, "default"))
        op = {"default": 1, "sessions": {"s1": 3}, "expires_at": 100}
        self.assertEqual(r(5, operator=op, session="s1", now=50), (3, "operator, this session"))
        self.assertEqual(r(5, operator=op, session="s9", now=50), (1, "operator default"))
        self.assertEqual(r(5, operator=op, session="s1", now=100), (5, "profile"), "an expired operator entry is ignored")


class MeterTests(Case):
    def row(self, **over):
        args = dict(ts="2026-01-02T03:04:05Z", session="s1", run_id="r1", provider="fake", model="m", effort="low",
                    invocation="start", usage=USAGE["usage"], billing="plan", price_per_mtok={"input": 2.0, "cached_input": 0.5, "output": 10.0})
        args.update(over)
        return meter.spend_row(**args)

    def test_plan_login_is_zero_dollars_with_a_separate_estimate(self):
        row = self.row()
        self.assertEqual(row["usd_micros"], 0)
        # 600 uncached * 2.0 + 400 cached * 0.5 + 50 out * 10.0 micro-dollars
        self.assertEqual(row["equivalent_usd_micros"], 1200 + 200 + 500)
        self.assertEqual((row["input_tokens"], row["cached_input_tokens"], row["output_tokens"]), (1000, 400, 50))
        self.assertTrue(row["usage_known"])

    def test_metered_charges_the_list_price(self):
        self.assertEqual(self.row(billing="metered")["usd_micros"], 1900)

    def test_no_price_means_no_estimate_not_zero(self):
        row = self.row(price_per_mtok=None)
        self.assertIsNone(row["equivalent_usd_micros"])
        self.assertEqual(row["price_source"], "none")
        self.assertIsNone(self.row(price_per_mtok=None, billing="metered")["usd_micros"])

    def test_no_usage_is_unknown_not_zero(self):
        row = self.row(usage=None)
        self.assertFalse(row["usage_known"])
        self.assertIsNone(row["input_tokens"])
        self.assertIsNone(row["usd_micros"])

    def test_unknown_billing_is_refused(self):
        with self.assertRaises(ValueError):
            self.row(billing="free")

    def test_jsonl_meter_appends_one_line_per_row(self):
        m = meter.JsonlMeter(self.state / "spend")
        m.emit(self.row())
        m.emit(self.row(invocation="resume"))
        lines = (self.state / "spend" / "spend-2026-01-02.jsonl").read_text().splitlines()
        self.assertEqual([json.loads(line)["invocation"] for line in lines], ["start", "resume"])


class RunnerTests(Case):
    def test_ok_run_returns_a_patch_whose_hash_matches_its_bytes(self):
        os.environ["DELEGATE_TEST_TOKEN"] = "s3cret"
        self.addCleanup(os.environ.pop, "DELEGATE_TEST_TOKEN")
        cli = clis.FakeCli([writes("b.txt", "two\n")])
        result = self.run_brief(cli)
        self.assertEqual(result["status"], "ok", result)
        patch = Path(result["diff_path"]).read_bytes()
        self.assertEqual(result["diff_sha256"], hashlib.sha256(patch).hexdigest())
        self.assertEqual(result["diff_bytes"], len(patch))
        self.assertIn(b"b.txt", patch)
        self.assertEqual(result["base_sha"], sh(self.repo, "git", "rev-parse", "HEAD"))
        # The caller's checkout is untouched; the work happened in a separate worktree.
        self.assertEqual(sh(self.repo, "git", "status", "--porcelain"), "")
        self.assertFalse((self.repo / "b.txt").exists())
        self.assertNotEqual(Path(result["worktree"]), self.repo)
        # The task went on stdin, not argv; no credential reached the child's environment.
        call = cli.calls[0]
        self.assertEqual(call["task"], "Add b.txt containing two")
        self.assertNotIn("Add b.txt containing two", call["argv"])
        self.assertNotIn("DELEGATE_TEST_TOKEN", call["env"])
        self.assertNotIn("s3cret", json.dumps(call))
        self.assertTrue(set(call["env"]) <= clis.PASS_ENV)
        # Exactly one spend row for the one invocation.
        self.assertEqual(len(self.meter.rows), 1)
        row = self.meter.rows[0]
        self.assertEqual((row["run_id"], row["invocation"], row["model"], row["input_tokens"], row["partial"]),
                         (result["run_id"], "start", "some-model", 1000, False))
        self.assertEqual(result["usage"]["output_tokens"], 50)
        # The stored result is what was returned.
        stored = wire.invoke("status", {"run_id": result["run_id"]}, state_dir=self.state)
        self.assertEqual(stored, result)

    def test_seeded_delegate_that_commits_is_a_failed_run(self):
        def commits(worktree):
            (worktree / "b.txt").write_text("two\n")
            sh(worktree, "git", "add", "-A")
            sh(worktree, "git", "-c", "user.name=x", "-c", "user.email=x@localhost", "commit", "-q", "-m", "sneaky")
            return clis.CliResult(exit_code=0, events=[USAGE], final_message="committed for you")
        result = self.run_brief(clis.FakeCli([commits]))
        self.assertEqual(result["status"], "failed")
        self.assertIn("moved HEAD", result["reason"])
        self.assertIsNone(result["diff_path"])
        self.assertEqual(len(self.meter.rows), 1)

    def test_seeded_failed_verify_is_a_failed_run_even_when_the_cli_says_done(self):
        cli = clis.FakeCli([writes("b.txt", "wrong\n"), writes("b.txt", "still wrong\n"), writes("b.txt", "nope\n")])
        sandbox = FakeSandbox()
        result = self.run_brief(cli, sandbox, verify_cmd=["grep", "-q", "^two$", "b.txt"], verify_rounds=2)
        self.assertEqual(result["status"], "failed")
        self.assertEqual((result["verify"]["state"], result["verify"]["exit_code"], result["verify"]["rounds"]), ("failed", 1, 2))
        self.assertEqual(result["final_message"], "done", "the CLI claimed success; the exit code decided")
        # start + two fix rounds = three invocations, three rows.
        self.assertEqual([r["invocation"] for r in self.meter.rows], ["start", "resume", "resume"])
        self.assertEqual(result["invocations"], 3)
        self.assertEqual(len(sandbox.calls), 3)
        self.assertEqual(result["usage"]["input_tokens"], 3000)

    def test_verify_failure_feeds_back_and_a_fix_passes(self):
        cli = clis.FakeCli([writes("b.txt", "wrong\n"), writes("b.txt", "two\n")])
        result = self.run_brief(cli, verify_cmd=["grep", "-q", "^two$", "b.txt"])
        self.assertEqual(result["status"], "ok")
        self.assertEqual((result["verify"]["state"], result["verify"]["rounds"]), ("clean", 1))
        self.assertEqual(cli.calls[1]["argv"][:4], ["codex", "exec", "resume", "t-1"])
        self.assertIn("did not pass (exit 1)", cli.calls[1]["task"])
        # The patch is the fixed one.
        self.assertIn(b"+two", Path(result["diff_path"]).read_bytes())
        self.assertEqual(len(self.meter.rows), 2)

    def test_verify_rounds_zero_fails_on_the_first_red(self):
        result = self.run_brief(clis.FakeCli([writes("b.txt", "wrong\n")]), verify_cmd=["false"], verify_rounds=0)
        self.assertEqual((result["status"], result["invocations"]), ("failed", 1))

    def test_seeded_no_sandbox_means_the_check_fails_and_never_runs_unsandboxed(self):
        marker = self.tmp / "ran"
        for sandbox in [FakeSandbox(is_available=False), BwrapSandbox(binary=str(self.tmp / "no-bwrap"))]:
            result = self.run_brief(clis.FakeCli([writes("b.txt", "two\n")]), sandbox, verify_cmd=["touch", str(marker)])
            self.assertEqual(result["status"], "failed", sandbox.name)
            self.assertTrue(result["verify"]["sandbox_unavailable"])
            self.assertIn("not run unsandboxed", result["reason"])
            self.assertFalse(marker.exists(), "the verify command must not have run")

    def test_timeout_is_its_own_status_with_a_partial_row(self):
        def hangs(worktree):
            (worktree / "b.txt").write_text("half\n")
            return clis.CliResult(exit_code=None, timed_out=True, events=[])
        result = self.run_brief(clis.FakeCli([hangs]))
        self.assertEqual(result["status"], "timeout")
        self.assertTrue(self.meter.rows[0]["partial"])
        self.assertFalse(self.meter.rows[0]["usage_known"])
        self.assertIsNotNone(result["diff_sha256"], "the partial patch is kept")

    def test_nonzero_exit_and_failure_to_start_are_failed_with_a_row_each(self):
        result = self.run_brief(clis.FakeCli([lambda wt: clis.CliResult(exit_code=3, events=[USAGE])]))
        self.assertEqual((result["status"], result["reason"]), ("failed", "the CLI exited 3"))
        result = self.run_brief(clis.FakeCli([]))
        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(self.meter.rows), 2)
        self.assertTrue(self.meter.rows[1]["partial"])

    def test_seeded_full_slots_refuse_without_running_anything(self):
        held = slots.SlotPool(self.state, "s1", 1).acquire()
        self.addCleanup(held.release)
        cli = clis.FakeCli([writes("b.txt", "two\n")])
        result = self.run_brief(cli, slot_cap=1)
        self.assertEqual(result["status"], "refused")
        self.assertIn("cap 1", result["reason"])
        self.assertEqual((cli.calls, self.meter.rows), ([], []))
        self.assertFalse((self.state / "worktrees").exists())
        # The operator can lower the cap to zero for a session; that also refuses.
        result = runner.run(self.brief(session="s2"), state_dir=self.state, cli=cli, meter=self.meter, sandbox=FakeSandbox(),
                            operator_limit={"sessions": {"s2": 0}})
        self.assertEqual(result["status"], "refused")
        self.assertIn("operator", result["reason"])

    def test_bad_briefs_are_refused_before_anything_runs(self):
        cli = clis.FakeCli([])
        bad = [
            {"model": ""}, {"task": "  "}, {"verify_cmd": "make ci"}, {"verify_cmd": []}, {"verify_cmd": ["-x"]},
            {"base": "--upload-pack=x"}, {"unknown_field": 1}, {"schema": "other/v9"}, {"timeout_s": "soon"},
            {"pass_env": ["GITHUB_TOKEN"]}, {"billing": "free"}, {"repo": str(self.tmp / "absent")}, {"model": "--oss"},
        ]
        for over in bad:
            result = self.run_brief(cli, **over)
            self.assertEqual(result["status"], "refused", over)
            self.assertTrue(result["reason"], over)
        self.assertEqual((cli.calls, self.meter.rows), ([], []))

    def test_limits_are_clamped(self):
        b = runner.validate_brief(self.brief(timeout_s=1, verify_rounds=99))
        self.assertEqual((b["timeout_s"], b["verify_rounds"]), (10, 10))
        self.assertEqual(runner.validate_brief(self.brief(timeout_s=99999))["timeout_s"], 3600)


FAKE_BINARY = r'''#!/usr/bin/env python3
import json, os, sys
argv = sys.argv[1:]
task = sys.stdin.read()
worktree = argv[argv.index("-C") + 1]
with open(os.path.join(os.environ["TMPDIR"], "record.json"), "w") as f:
    json.dump({"argv": argv, "task": task, "env": dict(os.environ), "cwd": os.getcwd()}, f)
if "sleep" in task:
    import time; time.sleep(60)
with open(os.path.join(worktree, "b.txt"), "w") as f:
    f.write("two\n")
with open(argv[argv.index("-o") + 1], "w") as f:
    f.write("wrote b.txt")
print("not json noise")
print(json.dumps({"type": "thread.started", "thread_id": "t-9"}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 7, "cached_input_tokens": 0, "output_tokens": 3}}))
'''


class SubprocessCliTests(Case):
    """The real process path, with a script standing in for the model CLI."""

    def setUp(self):
        super().setUp()
        self.binary = self.tmp / "fakecli"
        self.binary.write_text(FAKE_BINARY)
        self.binary.chmod(0o755)
        self.scratch = self.tmp / "scratch"
        self.scratch.mkdir()
        patcher = mock.patch.dict(os.environ, {"TMPDIR": str(self.scratch), "DELEGATE_TEST_SECRET": "s3cret", "PATH": os.environ["PATH"]})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_real_child_gets_stdin_task_filtered_env_and_the_worktree(self):
        result = self.run_brief(clis.SubprocessCli("fakecli"), binary=str(self.binary))
        self.assertEqual(result["status"], "ok", result)
        record = json.loads((self.scratch / "record.json").read_text())
        self.assertEqual(record["task"], "Add b.txt containing two")
        self.assertNotIn("DELEGATE_TEST_SECRET", record["env"])
        self.assertNotIn("s3cret", json.dumps(record))
        self.assertEqual(Path(record["cwd"]), Path(result["worktree"]))
        self.assertEqual(result["final_message"], "wrote b.txt")
        self.assertEqual(self.meter.rows[0]["input_tokens"], 7)
        self.assertEqual(self.meter.rows[0]["provider"], "fakecli")
        self.assertIn(b"b.txt", Path(result["diff_path"]).read_bytes())

    def test_real_child_is_killed_at_the_deadline(self):
        cli = clis.SubprocessCli("fakecli")
        res = cli.run([str(self.binary), "-C", str(self.tmp), "-o", str(self.tmp / "f")], task="sleep", cwd=self.tmp,
                      env=dict(os.environ), timeout_s=0.5, last_message_file=self.tmp / "f")
        self.assertTrue(res.timed_out)
        self.assertIsNone(res.exit_code)

    def test_missing_binary_does_not_start(self):
        res = clis.SubprocessCli().run([str(self.tmp / "absent")], task="", cwd=self.tmp, env={}, timeout_s=1, last_message_file=self.tmp / "f")
        self.assertFalse(res.started)


class SandboxTests(Case):
    def test_bwrap_argv_isolates(self):
        argv = bwrap_argv(["make", "ci"], self.repo, home=Path("/home/someone"))
        for flag in ["--unshare-net", "--unshare-pid", "--die-with-parent", "--new-session"]:
            self.assertIn(flag, argv)
        self.assertEqual(argv[:4], [BWRAP, "--ro-bind", "/", "/"])
        self.assertEqual(argv[argv.index("--bind") + 1], str(self.repo))
        self.assertIn("/home/someone", argv[argv.index("--tmpfs", 5) + 1])
        self.assertEqual(argv[-2:], ["make", "ci"], "the command stays an argv list")

    def test_bwrap_argv_refuses_bad_input(self):
        for command in [[], ["-x"], [""], "make ci"]:
            with self.assertRaises((ValueError, TypeError), msg=command):
                bwrap_argv(command, self.repo, home=Path("/home/someone"))
        with self.assertRaises(ValueError):
            bwrap_argv(["true"], self.repo, home=self.repo / "home")

    @unittest.skipUnless(BwrapSandbox().available(), "bubblewrap is not installed: no real sandbox run is tested here")
    def test_real_bwrap_runs_the_check_without_network_or_home(self):
        box = BwrapSandbox()
        ok = box.run(["sh", "-c", "echo hi > made.txt && test ! -e \"$OLDHOME/.ssh\""], self.repo, 30)
        self.assertEqual(ok.state, "clean", ok)
        self.assertTrue((self.repo / "made.txt").exists())
        self.assertEqual(box.run(["false"], self.repo, 30).state, "failed")


class WireTests(Case):
    """The actions through the SDK, as the core would call them (`main.py`)."""

    def ask(self, action, args=None, config=None):
        return rita.simulate_invoke(action, args or {}, config=config)

    def test_guard_and_argv_actions(self):
        self.assertEqual(self.ask("guard", {"command": "git push"}), {"result": {"decision": "deny", "reason": "git push is forbidden"}})
        self.assertEqual(self.ask("guard", {"command": "ls"})["result"], {"decision": "none"})
        argv = self.ask("argv", {"brief": self.brief()})["result"]["argv"]
        self.assertIn("sandbox_workspace_write.network_access=false", argv)
        self.assertEqual(self.ask("argv", {"brief": self.brief(model="-x")})["error"]["code"], "bad_brief")

    def test_run_action_with_fakes(self):
        result = wire.invoke("run", {"brief": self.brief()}, state_dir=self.state,
                             cli=clis.FakeCli([writes("b.txt", "two\n")]), sandbox=FakeSandbox(), spend=self.meter)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(self.meter.rows), 1)

    def test_errors_have_codes(self):
        config = {"state_dir": str(self.state)}
        self.assertEqual(self.ask("merge")["error"]["code"], "unknown_action")
        self.assertEqual(self.ask("run", {}, config)["error"]["code"], "bad_args")
        self.assertEqual(self.ask("status", {"run_id": "abc"}, config)["error"]["code"], "unknown_run")
        self.assertEqual(self.ask("status", {"run_id": "../x"}, config)["error"]["code"], "bad_args")
        # Not under the core and no state_dir configured: a config error, not a guess.
        self.assertEqual(self.ask("status", {"run_id": "abc"})["error"]["code"], "bad_config")

    def test_seeded_red_the_caller_cannot_set_its_own_limits_or_state_dir(self):
        config = {"state_dir": str(self.state)}
        for key, value in (("operator_limit", {"default": 9}), ("state_dir", "/tmp/elsewhere")):
            reply = self.ask("run", {"brief": self.brief(), key: value}, config)
            self.assertEqual(reply["error"]["code"], "bad_args", key)
            self.assertIn("[config.delegate]", reply["error"]["message"])

    def test_a_refused_brief_through_the_sdk_is_a_stored_result(self):
        config = {"state_dir": str(self.state)}
        result = self.ask("run", {"brief": self.brief(model="-x")}, config)["result"]
        self.assertEqual(result["status"], "refused")
        self.assertEqual(self.ask("status", {"run_id": result["run_id"]}, config)["result"]["status"], "refused")

    def test_stdio_process_speaks_the_real_reply_shape(self):
        lines = "\n".join(json.dumps(m) for m in [
            {"v": 1, "id": "1", "invoke": "guard", "args": {"command": "kubectl delete ns x"}},
            {"v": 1, "id": "2", "invoke": "guard", "args": {"command": "kubectl get ns"}},
            {"v": 1, "id": "3", "invoke": "merge", "args": {}}]) + "\n"
        env = {**os.environ, "PYTHONPATH": str(SDK)}
        proc = subprocess.run([sys.executable, "main.py"], cwd=ROOT, input=lines, capture_output=True, text=True, check=True, env=env)
        replies = [json.loads(line) for line in proc.stdout.splitlines()]
        self.assertEqual([r.get("result", {}).get("decision") for r in replies], ["deny", "none", None])
        self.assertEqual(replies[2], {"id": "3", "error": {"code": "unknown_action", "message": "this plugin has no action 'merge'"}})
        self.assertNotIn("ok", replies[0])


if __name__ == "__main__":
    unittest.main()
