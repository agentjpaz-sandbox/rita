"""A name theme is display only: `rita theme use` changes the words `rita theme explain` shows and
one key in the operator's own local file. Commands, file names, audit rows and protocol fields
stay canonical."""
import json
import tomllib

PROFILE = '[plugins]\nenable = ["themes"]\n[switches]\nthemes = "enforce"\n'
WORDS = ("wyrd", "shanti", "geas", "sigil", "akasha", "sutra", "tattva", "dharma")


def files(t):
    return sorted(str(p.relative_to(t.home)) for p in t.home.rglob("*") if "state/plugins" not in str(p))


def machine_view(t):
    """What a machine reads: the outcome of a tool call, the inspect report and the audit rows."""
    out = t.bash("ls", session="theme-probe")
    report = t.inspect()
    rows = t.audit()
    return {
        "outcome_keys": sorted(out),
        "inspect_keys": sorted(report),
        "plugins": sorted(p["name"] for p in report["plugins"]),
        "audit_keys": sorted({k for r in rows for k in r}),
        "events": sorted({r["event"] for r in rows}),
    }


def check(t, theme):
    t.profile(PROFILE)
    assert t.rita("theme", "list")[0] == 0        # with no theme chosen: the baseline already holds an invoke row
    before, files_before = machine_view(t), files(t)
    code, help_before = t.rita("--help")

    code, out = t.rita("theme", "use", theme)
    assert code == 0, out
    assert tomllib.loads((t.home / "local.toml").read_text()) == {"display": {"theme": theme}}
    code, out = t.rita("theme", "explain", "audit", "--json")
    assert code == 0, out
    reading = json.loads(out)["readings"][0]
    assert (reading["canonical"], reading["word"], reading["acronym"]) == ("audit", "wyrd", "Watch Your Robots Decide"), reading
    code, out = t.rita("theme", "explain", "wyrd")
    assert code == 0 and "wyrd (audit) [metaphysics]" in out and "Old English" in out, out
    code, out = t.rita("theme", "list")
    assert code == 0 and f"* {theme}" in out, out
    assert t.rita("theme", "explain", "no-such-word")[0] == 1
    assert t.rita("theme", "use", "no-such-theme")[0] == 1
    assert t.rita("theme", "check")[0] == 0

    # Display only. The same machine view, the same commands, the same files (plus local.toml).
    after = machine_view(t)
    assert after == before, (before, after)
    assert files(t) == sorted(files_before + ["local.toml"]), set(files(t)) ^ set(files_before)
    assert t.rita("--help")[1] == help_before, "the command list changed with the theme"
    assert t.rita("audit", "--json", "-n", "1")[0] == 0
    assert t.rita("wyrd")[0] != 0, "a themed word became a command"
    everything = json.dumps(t.audit()) + json.dumps(t.inspect()) + " ".join(files(t))
    for word in WORDS:
        assert word not in everything.replace("metaphysics", ""), f"the theme word {word!r} reached a machine-read record"
    rows = [r for r in t.audit() if r["event"] == "invoke" and r["tool"].startswith("themes.")]
    assert {r["tool"] for r in rows} >= {"themes.use", "themes.explain", "themes.list"}, rows
    # A shared file is never where a theme is set.
    assert "display" not in (t.home / "profiles/e2e/profile.toml").read_text()


def run(t):
    check(t, "metaphysics")


def red(t):
    # With the plain theme `audit` has no themed word, so the explain assertion must fail.
    check(t, "plain")
