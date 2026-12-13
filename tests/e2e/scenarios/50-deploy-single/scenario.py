"""`rita deploy single` through the real binary and the compose provider (a fake `docker` on PATH):
plan, apply with the plan's hash, verify; every step audited. The machine is tagged prod, so the
apply waits for the operator; a compose file that publishes a port is never brought up."""
import importlib.util
import json
import os
import pathlib

DAEMON = False  # started below, once the fake binary is on its PATH

INFRA = pathlib.Path(__file__).resolve().parents[2] / "scenarios-infra"
_spec = importlib.util.spec_from_file_location("infra_fixtures", INFRA / "harness.py")
fx = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fx)
SINGLE = INFRA.parents[2] / "deploy" / "single"


def rules(fakes, render):
    (fakes / "rules.json").write_text(json.dumps([
        {"match": r" config --services$", "stdout": "console\ndaemon\n"},
        {"match": r" config$", "stdout": render},
        {"match": r" ps --all --format json$", "stdout": fx.COMPOSE_PS},
    ]))


def docker(fakes):
    path = fakes / "calls.jsonl"
    return [" ".join(json.loads(line)["argv"]) for line in path.read_text().splitlines()] if path.exists() else []


def check(t, tags):
    fakes = t.dir / "fakes"
    (fakes / "bin").mkdir(parents=True)
    os.symlink(fx.FAKECLI, fakes / "bin" / "docker")
    rules(fakes, fx.COMPOSE_RENDER)
    for env in (t.env, t.operator_env):
        env["PATH"] = f"{fakes / 'bin'}:{env['PATH']}"
    t.profile(
        '[plugins]\nenable = ["compose"]\n[switches]\ncompose = "enforce"\n'
        f'[config.compose.targets.box]\nkind = "compose"\ntags = {json.dumps(tags)}\nproject = "rita"\nwait_timeout_s = 10\n'
        'verify = [{ name = "healthy", kind = "healthy" }]\n'
    )
    t.up()
    up = f"compose -p rita -f {SINGLE / 'compose.yaml'} up -d --wait --wait-timeout 10"

    # --plan changes nothing and needs no grant.
    code, out = t.rita("deploy", "single", "--target", "box", "--plan", "--session", t.session)
    assert code == 0 and "plan_hash:" in out and "start service daemon" not in out, out
    assert docker(fakes) and all(" up " not in line for line in docker(fakes)), docker(fakes)

    # The machine is tagged prod: the apply is refused, a request is opened, docker never runs `up`.
    code, out = t.rita("deploy", "single", "--target", "box", "--session", t.session)
    assert code == 3 and "infra:box" in out, f"deploy to a prod machine without a grant: {code} {out}"
    assert up not in docker(fakes), "deploy brought the project up without a grant"
    (request,) = [g for g in t.grants() if g["status"] == "pending" and g["name"] == "infra:box"]
    assert any(r["decision"] == "ask" and r["grant"] == "infra:box" and r["plugin"] == "compose" for r in t.audit())

    # The operator approves; the same command now plans, applies and verifies.
    assert t.operator("grant", "approve", request["id"])[0] == 0
    code, out = t.rita("deploy", "single", "--target", "box", "--session", t.session)
    assert code == 0 and "compose.apply on box: project rita is up and healthy" in out and "compose.verify on box: 1 post-conditions hold" in out, out
    assert docker(fakes).count(up) == 1, docker(fakes)
    words = {word for line in docker(fakes) for word in line.split()}
    assert not words & {"down", "-v", "--volumes", "prune"}, words
    tools = [r["tool"] for r in t.audit() if r["event"] == "invoke"]
    assert {"compose.plan", "compose.apply", "compose.verify"} <= set(tools), tools
    assert any(r["decision"] == "granted" and r["grant"] == "infra:box" for r in t.audit()), "the granted apply is on the record"

    # A compose file that would publish a port is flagged by the plan and never brought up, grant or not.
    rules(fakes, fx.COMPOSE_RENDER + "    ports:\n      - 7482:7482\n")
    code, out = t.rita("deploy", "single", "--target", "box", "--session", t.session)
    assert code == 1 and "flags: published port" in out and "forbidden" in out, f"{code} {out}"
    assert docker(fakes).count(up) == 1, "a compose file with a published port was brought up"

    code, out = t.rita("audit", "verify")
    assert code == 0, out


def run(t):
    check(t, ["prod"])


def red(t):  # the machine mis-tagged as dev: the apply goes through with no grant, so this must fail
    check(t, ["dev"])
