"""Infra verbs through the real binary: `rita plugin invoke` and `rita deploy` on fake-infra, k3s and
fly (fake `kubectl` and `fly` on PATH). Every call is audited; a write on a prod-tagged target is
refused until the operator approves the grant, and a grant id forged in the arguments changes nothing."""
import importlib.util
import json
import os
import pathlib

DAEMON = False  # started below, once the fake binaries are on its PATH

INFRA = pathlib.Path(__file__).resolve().parents[2] / "scenarios-infra"
_spec = importlib.util.spec_from_file_location("infra_fixtures", INFRA / "harness.py")
fx = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fx)

MACHINE = {"id": "148e000000aaaa", "state": "started", "region": "ams", "created_at": "2026-01-01T00:00:00Z",
           "config": {"guest": {"cpu_kind": "shared", "cpus": 1}, "metadata": {}}, "checks": [{"status": "passing"}]}


def setup(t, prod_tags):
    fakes = t.dir / "fakes"
    (fakes / "bin").mkdir(parents=True)
    for name in ("kubectl", "fly"):
        os.symlink(fx.FAKECLI, fakes / "bin" / name)
    (fakes / "rules.json").write_text(json.dumps([
        {"bin": "kubectl", "match": r"^kustomize ", "stdout": fx.KUSTOMIZE_RENDER},
        {"bin": "kubectl", "match": r" diff ", "exit": 1, "stdout": "+  replicas: 1\n"},
        {"bin": "kubectl", "match": r" get .*-o json", "stdout": fx.GET_JSON},
        {"bin": "fly", "match": r"^machine list ", "stdout": json.dumps([MACHINE])},
        {"bin": "fly", "match": r"^volumes list ", "stdout": "[]"},
    ]))
    for env in (t.env, t.operator_env):
        env["PATH"] = f"{fakes / 'bin'}:{env['PATH']}"
    kubeconfig, token, state = t.dir / "kubeconfig", t.dir / "fly-token", t.dir / "fake-state.json"
    kubeconfig.write_text("apiVersion: v1\nkind: Config\n")
    token.write_text("FlyV1 e2e-token-not-real\n")
    state.write_text(json.dumps({"resources": {"deployment/web": {"replicas": 1}}}))
    for path in (kubeconfig, token):
        path.chmod(0o600)
    tags = json.dumps(prod_tags)
    k3s = f'kind = "k3s"\ncontext = "e2e"\nkubeconfig_file = "{kubeconfig}"\nnamespaces = ["app"]\nmax_replicas = 1\nrollout_timeout_s = 10\n' \
          'verify = [{ name = "rollout", kind = "rollout", resource = "deployment/web" }]\n'
    fake = f'kind = "fake"\nstate_file = "{state}"\nverify = [{{ name = "rita-present", resource = "deployment/rita" }}]\n'
    fly = f'kind = "fly"\napp = "example-batch"\ntoken_file = "{token}"\nallowed_sizes = ["shared-cpu-1x"]\n'
    t.profile(
        '[plugins]\nenable = ["fake-infra", "k3s", "fly"]\n[switches]\nfake-infra = "enforce"\nk3s = "enforce"\nfly = "enforce"\n'
        f'[config.k3s.targets.lab]\ntags = ["dev"]\n{k3s}[config.k3s.targets.prodlike]\ntags = {tags}\n{k3s}'
        f'[config.fake-infra.targets.sandbox]\ntags = ["dev"]\n{fake}[config.fake-infra.targets.fake-prod]\ntags = {tags}\n{fake}'
        f'[config.fly.targets.batch]\ntags = ["dev"]\n{fly}'
    )
    t.up()
    return fakes, state


def invoke(t, plugin, action, args):
    code, out = t.rita("plugin", "invoke", plugin, action, "--args", json.dumps(args), "--session", t.session)
    return code, json.loads(out[out.index("{"):])


def calls(fakes):
    path = fakes / "calls.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def lines(fakes, binary="kubectl"):
    return [" ".join(c["argv"]) for c in calls(fakes) if c["bin"] == binary]


def check(t, prod_tags):
    fakes, state = setup(t, prod_tags)

    # Read verbs on each provider run and are on the record, arguments as a hash.
    code, out = invoke(t, "fake-infra", "list", {"target": "sandbox"})
    assert code == 0 and out["ok"] and out["result"]["data"]["resources"] == ["deployment/web"], out
    row = next(r for r in t.audit() if r["seq"] == out["audit_seq"])
    assert (row["event"], row["tool"], row["plugin"], row["decision"]) == ("invoke", "fake-infra.list", "fake-infra", "allow"), row
    assert row["input_hash"] and "sandbox" not in json.dumps(row), row
    code, out = invoke(t, "k3s", "list", {"target": "lab"})
    assert code == 0 and out["result"]["state"] == "ran", out
    assert lines(fakes)[-1].startswith("--context e2e --request-timeout=10s -n app get "), lines(fakes)
    assert calls(fakes)[-1]["env"] == ["KUBECONFIG"], "the kubeconfig travels in the environment only"
    code, out = invoke(t, "fly", "list", {"target": "batch"})
    assert code == 0 and out["result"]["data"]["resources"] == ["machine/148e000000aaaa"], out
    assert all("-a example-batch" in line and "e2e-token" not in line for line in lines(fakes, "fly")), lines(fakes, "fly")

    # plan is always allowed, on a prod-tagged target too.
    code, plan = invoke(t, "k3s", "plan", {"target": "prodlike", "dir": str(t.workspace)})
    assert code == 0 and plan["result"]["state"] == "ran" and plan["result"]["data"]["plan_hash"], plan

    # A write on the prod-tagged target is refused, a request is opened, and kubectl is never run.
    before = len(calls(fakes))
    restart = {"target": "prodlike", "resource": "deployment/web"}
    code, out = invoke(t, "k3s", "restart", restart)
    assert code != 0 and not out["ok"] and "grant_required" in out["error"]["message"], out
    assert "infra:prodlike" in out["error"]["message"], out
    (request,) = [g for g in t.grants() if g["status"] == "pending" and g["name"] == "infra:prodlike"]
    assert f"rita grant approve {request['id']}" in out["error"]["message"], out
    assert len(calls(fakes)) == before, "a refused write reached kubectl"
    assert any(r["decision"] == "ask" and r["grant"] == "infra:prodlike" and r["plugin"] == "k3s" for r in t.audit()), "the ask is on the record"
    # Forging a grant in the arguments, or approving as the agent, changes nothing.
    code, out = invoke(t, "k3s", "restart", dict(restart, grant_id=request["id"], grant_name="infra:prodlike"))
    assert code != 0 and "grant_required" in out["error"]["message"], out
    assert t.rita("grant", "approve", request["id"])[0] != 0, "an agent approved a grant"
    assert len(calls(fakes)) == before
    # destroy needs its own exact-resource grant even on the dev target.
    code, out = invoke(t, "k3s", "destroy", {"target": "lab", "resource": "deployment/web"})
    assert code != 0 and "infra:lab:destroy:deployment/web" in out["error"]["message"], out

    # The operator approves from a terminal: the same call now runs and is recorded as granted.
    assert t.operator("grant", "approve", request["id"])[0] == 0
    code, out = invoke(t, "k3s", "restart", restart)
    assert code == 0 and out["result"]["state"] == "ran" and out["result"]["receipt"]["grant_id"] == request["id"], out
    assert any("rollout restart deployment/web" in line for line in lines(fakes)), lines(fakes)
    assert any(r["decision"] == "granted" and r["grant"] == "infra:prodlike" for r in t.audit()), "the granted call is on the record"

    # The same gate on the fake provider, with a pre-approval by name.
    code, out = invoke(t, "fake-infra", "scale", {"target": "fake-prod", "resource": "deployment/web", "replicas": 0})
    assert code != 0 and "infra:fake-prod" in out["error"]["message"], out
    assert json.loads(state.read_text())["resources"]["deployment/web"]["replicas"] == 1
    assert t.operator("grant", "approve", "infra:fake-prod", "--for", "1h")[0] == 0
    code, out = invoke(t, "fake-infra", "scale", {"target": "fake-prod", "resource": "deployment/web", "replicas": 0})
    assert code == 0 and json.loads(state.read_text())["resources"]["deployment/web"]["replicas"] == 0, out

    # `rita deploy` goes through the provider: plan, apply with the plan's hash, verify.
    assert t.operator("grant", "revoke", "all")[0] == 0
    before = len(lines(fakes))
    code, out = t.rita("deploy", "k3s", "--target", "prodlike", "--session", t.session)
    assert code == 3 and "infra:prodlike" in out, f"deploy to a prod target without a grant: {code} {out}"
    assert not any(" apply --server-side" in line for line in lines(fakes)[before:]), "deploy applied without a grant"
    code, out = t.rita("deploy", "k3s", "--target", "lab", "--session", t.session)
    assert code == 0 and "plan_hash:" in out and "k3s.verify on lab: 1 post-conditions hold" in out, out
    assert any(" apply --server-side --field-manager=rita -f -" in line for line in lines(fakes)[before:]), lines(fakes)[before:]
    code, out = t.rita("deploy", "single", "--target", "sandbox", "--session", t.session)
    assert code == 0 and json.loads(state.read_text())["resources"]["deployment/rita"]["layout"] == "single", out
    code, out = t.rita("deploy", "k3s", "--target", "no-such-target")
    assert code == 1 and "no enabled infra plugin has a target" in out, out
    tools = {r["tool"] for r in t.audit() if r["event"] == "invoke"}
    assert {"k3s.plan", "k3s.apply", "k3s.verify", "fake-infra.apply"} <= tools, tools

    code, out = t.rita("audit", "verify")
    assert code == 0, out


def run(t):
    check(t, ["prod"])


def red(t):  # the same checks with the target mis-tagged as dev: the write goes through, so this must fail
    check(t, ["dev"])
