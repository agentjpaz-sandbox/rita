import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import tomllib
import unittest

HERE = pathlib.Path(__file__).resolve().parent
PLUGIN = HERE.parent
REPO = PLUGIN.parent.parent
THEMES = REPO / "themes"
sys.path.insert(0, str(PLUGIN))

sys.path.insert(0, str(REPO / "sdk" / "python"))

import rita_sdk as rita  # noqa: E402
import importlib.util  # noqa: E402

_spec = importlib.util.spec_from_file_location("themes_main", PLUGIN / "main.py")
_spec.loader.exec_module(importlib.util.module_from_spec(_spec))

from rita_themes import theme as T  # noqa: E402

STARTERS = ["metaphysics", "outdoors", "space", "games", "comics", "mathematics", "science", "medicine",
            "philosophy", "history"]
EVENTS = ["session_start", "prompt", "pre_tool", "post_tool", "session_end"]
PROTOCOL_FIELDS = ["v", "id", "event", "input", "session", "decision", "reason", "rule", "context", "route",
                   "invoke", "args", "result", "error", "api", "api_reply", "ok", "value"]


def all_words():
    words = set()
    for name in STARTERS:
        t = T.load(name)
        for term in t.terms.values():
            words.add(term["word"])
            words.add(term.get("label", term["word"]))
    return words


def doc(**terms):
    return {"theme": {"name": "x"}, "terms": terms}


class StarterThemes(unittest.TestCase):
    def test_all_ten_and_plain_exist_and_validate(self):
        self.assertEqual(sorted(T.find()), sorted(STARTERS + ["plain"]))
        self.assertEqual(T.check(sorted(T.find().values())), {})

    def test_the_rfc_tables_row_by_row(self):
        expect = {
            "metaphysics": {"instance": "shanti", "audit": "wyrd", "agent": "monad", "policy": "geas", "grant": "sigil",
                            "router": "upaya", "console": "akasha", "watch": "sakshi", "loop": "samsara",
                            "profile": "dharma", "plugin": "tattva", "target": "loka", "findings": "sutra", "org": "sangha"},
            "outdoors": {"instance": "Basecamp", "policy": "Patrol", "router": "Scout", "console": "Lodge", "grant": "Pass",
                         "profile": "Kit", "plugin": "Pack", "agent": "Ranger", "watch": "Lookout", "loop": "Trek",
                         "target": "Post", "audit": "Trail", "findings": "Field notes"},
            "space": {"instance": "Orbiter", "policy": "Flight director", "router": "Navigator", "console": "Mission control",
                      "grant": "Clearance", "profile": "Flight plan", "plugin": "Module", "agent": "Crew", "watch": "Capcom",
                      "loop": "Mission", "target": "Station", "audit": "Flight recorder", "findings": "Mission report"},
            "games": {"instance": "Player one", "policy": "Referee", "router": "Matchmaker", "console": "Hub", "grant": "Key",
                      "profile": "Loadout", "plugin": "Mod", "agent": "Party member", "watch": "Sentry", "loop": "Quest",
                      "target": "World", "audit": "Replay", "findings": "Codex"},
            "comics": {"instance": "HQ", "policy": "Guardian", "router": "Dispatcher", "console": "Headquarters",
                       "grant": "Badge", "profile": "Suit", "plugin": "Gadget", "agent": "Sidekick", "watch": "Night watch",
                       "loop": "Story arc", "target": "City", "audit": "Back issues", "findings": "Casebook"},
            "mathematics": {"instance": "QED", "policy": "Axiom", "router": "Functor", "console": "Blackboard",
                            "grant": "Given", "profile": "Basis", "plugin": "Function", "agent": "Solver",
                            "watch": "Monitor", "loop": "Proof", "target": "Domain", "audit": "Derivation",
                            "findings": "Theorems"},
            "science": {"instance": "Lab", "policy": "Control", "router": "Classifier", "console": "Bench", "grant": "Permit",
                        "profile": "Method", "plugin": "Instrument", "agent": "Researcher", "watch": "Observer",
                        "loop": "Experiment", "target": "Field site", "audit": "Lab notebook", "findings": "Papers"},
            "medicine": {"instance": "Practice", "policy": "Protocol", "router": "Triage", "console": "Nurses' station",
                         "grant": "Consent", "profile": "Regimen", "plugin": "Instrument", "agent": "Clinician",
                         "watch": "Resident", "loop": "Rounds", "target": "Ward", "audit": "Chart", "findings": "Case notes"},
            "philosophy": {"instance": "Stoa", "policy": "Ethic", "router": "Dialectic", "console": "Agora",
                           "grant": "Licence", "profile": "School", "plugin": "Concept", "agent": "Sage",
                           "watch": "Watchman", "loop": "Dialogue", "target": "Polis", "audit": "Journal",
                           "findings": "Treatises"},
            "history": {"instance": "Annal", "policy": "Magistrate", "router": "Quartermaster", "console": "Forum",
                        "grant": "Charter", "profile": "Era", "plugin": "Guild", "agent": "Envoy", "watch": "Sentinel",
                        "loop": "Campaign", "target": "Province", "audit": "Annals", "findings": "Chronicle"},
        }
        for name, rows in expect.items():
            t = T.load(name)
            self.assertEqual(sorted(t.terms), sorted(rows), name)
            for canonical, shown in rows.items():
                self.assertEqual(t.label(canonical).lower(), shown.lower(), f"{name}.{canonical}")
                self.assertEqual(t.resolve(t.terms[canonical]["word"]), canonical)

    def test_metaphysics_keeps_its_origins_meanings_and_acronyms(self):
        t = T.load("metaphysics").terms
        self.assertEqual(t["audit"], {"word": "wyrd", "origin": "Old English", "meaning": "The web of what has been done",
                                      "acronym": "Watch Your Robots Decide"})
        self.assertEqual(t["instance"], {"word": "shanti", "origin": "Sanskrit", "meaning": "Peace",
                                         "acronym": "SHANTI Handles Agents, Not The Inverse"})
        self.assertEqual(t["agent"]["origin"], "Leibniz")
        self.assertTrue(all("origin" in term and "meaning" in term for term in t.values()))

    def test_the_project_name_and_acronym(self):
        project = tomllib.loads((THEMES / "plain.toml").read_text())["project"]
        self.assertEqual(project, T.PROJECT)
        self.assertEqual((project["word"], project["acronym"], project["acronym_recursive"]),
                         ("rita", "Route, Inspect, Trust, Audit", "RITA Is Tethering Agents"))
        self.assertEqual(T.load("plain").terms, {})


class Validator(unittest.TestCase):
    def test_a_valid_theme(self):
        self.assertEqual(T.validate(doc(audit={"word": "ledger", "origin": "o", "meaning": "m", "acronym": "a"})), [])

    def test_failures(self):
        cases = {
            "unknown term": doc(database={"word": "vault"}),
            "two names, one word": doc(audit={"word": "ledger"}, findings={"word": "ledger"}),
            "another canonical name": doc(audit={"word": "policy"}),
            "an existing subcommand": doc(audit={"word": "share"}),
            "not typeable": doc(audit={"word": "Flight Recorder"}),
            "no word": doc(audit={"meaning": "m"}),
            "unknown field": doc(audit={"word": "ledger", "path": "audit.db"}),
            "a commands table": {**doc(), "commands": {"audit": "rm -rf"}},
            "a paths table": {**doc(), "paths": {"audit": "/tmp/x"}},
            "a protocol table": {**doc(), "protocol": {"event": "happening"}},
            "no name": {"terms": {}},
            "project outside plain": {**doc(), "project": {"word": "other"}},
            "multi-line": doc(audit={"word": "ledger", "meaning": "a\nb"}),
        }
        for name, d in cases.items():
            self.assertTrue(T.validate(d), name)

    def test_file_name_must_equal_theme_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp, "mine.toml")
            path.write_text('[theme]\nname = "other"\n')
            self.assertIn(str(path), T.check([str(path)]))
            path.write_text("[theme\n")
            self.assertIn(str(path), T.check([str(path)]))

    def test_check_command_exit_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = pathlib.Path(tmp, "bad.toml")
            bad.write_text('[theme]\nname = "bad"\n[terms.audit]\nword = "policy"\n')
            run = subprocess.run([sys.executable, "-m", "rita_themes", "check", str(bad)], cwd=PLUGIN, capture_output=True, text=True)
            self.assertEqual(run.returncode, 1)
            self.assertIn("canonical name", run.stdout)
        run = subprocess.run([sys.executable, "-m", "rita_themes", "check"], cwd=PLUGIN, capture_output=True, text=True)
        self.assertEqual((run.returncode, run.stdout), (0, ""))


class Display(unittest.TestCase):
    def test_first_mention_carries_the_canonical_name(self):
        t = T.load("metaphysics")
        text = t.render("The {audit} is append-only. Read the {audit} with the {console}; {dial} and {channel} are unchanged.")
        self.assertEqual(text, "The wyrd (audit) is append-only. Read the wyrd with the akasha (console); "
                               "dial and channel are unchanged.")
        self.assertEqual(t.render("again the {audit}"), "again the wyrd (audit)")      # per text, not per process

    def test_fallback_and_plain(self):
        self.assertEqual(T.load("outdoors").label("org"), "org")
        self.assertEqual(T.load("plain").render("the {audit} and the {policy}"), "the audit and the policy")
        self.assertEqual(T.load("space").render("{policy}"), "Flight director (policy)")
        self.assertEqual(T.load("space").render("{not_a_term} {nothing}"), "{not_a_term} {nothing}")

    def test_explain(self):
        r = T.explain("wyrd")[0]
        self.assertEqual((r["canonical"], r["theme"], r["origin"], r["acronym"]),
                         ("audit", "metaphysics", "Old English", "Watch Your Robots Decide"))
        self.assertEqual(T.explain("audit", active="metaphysics")[0]["word"], "wyrd")
        self.assertEqual(T.explain("audit")[0]["word"], "audit")
        self.assertEqual([r["theme"] for r in T.explain("instrument", active="science")], ["science", "medicine"])
        self.assertEqual(T.explain("Flight director")[0]["canonical"], "policy")
        self.assertEqual(T.explain("rita")[0]["acronym_recursive"], "RITA Is Tethering Agents")
        self.assertEqual(T.explain("nonsense"), [])
        run = subprocess.run([sys.executable, "-m", "rita_themes", "explain", "nonsense"], cwd=PLUGIN, capture_output=True)
        self.assertEqual(run.returncode, 1)
        run = subprocess.run([sys.executable, "-m", "rita_themes", "explain", "shanti"], cwd=PLUGIN, capture_output=True, text=True)
        self.assertIn("shanti (instance) [metaphysics]", run.stdout)
        self.assertIn("SHANTI Handles Agents, Not The Inverse", run.stdout)


class Use(unittest.TestCase):
    def test_use_sets_display_theme_and_nothing_else(self):
        with tempfile.TemporaryDirectory() as tmp:
            local = pathlib.Path(tmp, "local.toml")
            local.write_text('# mine\n[display]\ninstance_name = "shanti"\n\n[display.agents]\nwatch = "heimdall"\n\n[other]\ntheme = "untouched"\n')
            T.use("space", str(local))
            got = tomllib.loads(local.read_text())
            self.assertEqual(got, {"display": {"theme": "space", "instance_name": "shanti", "agents": {"watch": "heimdall"}},
                                   "other": {"theme": "untouched"}})
            T.use("metaphysics", str(local))
            self.assertEqual(tomllib.loads(local.read_text())["display"]["theme"], "metaphysics")
            self.assertEqual(local.read_text().count("theme ="), 2)
            self.assertEqual(T.active_name(str(local)), "metaphysics")
            self.assertEqual(T.active_name(str(local), plain=True), "plain")
            self.assertEqual(T.active_name(str(local), env_theme="plain"), "plain")
            T.use("plain", str(local))
            self.assertEqual(T.active_name(str(local)), "plain")
            self.assertEqual(sorted(os.listdir(tmp)), ["local.toml"])

    def test_use_creates_the_file_and_refuses_bad_themes_and_shared_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            local = pathlib.Path(tmp, "local.toml")
            T.use("history", str(local))
            self.assertEqual(local.read_text(), '[display]\ntheme = "history"\n')
            with self.assertRaises(T.ThemeError):
                T.use("no-such-theme", str(local))
            bad_dir = pathlib.Path(tmp, "themes")
            bad_dir.mkdir()
            (bad_dir / "bad.toml").write_text('[theme]\nname = "bad"\n[terms.audit]\nword = "policy"\n')
            with self.assertRaises(T.ThemeError):
                T.use("bad", str(local), [str(bad_dir)])
            self.assertEqual(local.read_text(), '[display]\ntheme = "history"\n')
            for shared in ("profile.toml", "plugin.toml", "org.toml"):
                with self.assertRaises(T.ThemeError):
                    T.use("space", str(pathlib.Path(tmp, shared)))
                self.assertFalse(pathlib.Path(tmp, shared).exists())

    def test_use_command_prints_the_mapping(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = subprocess.run([sys.executable, "-m", "rita_themes", "--local-file", os.path.join(tmp, "local.toml"),
                                  "use", "outdoors"], cwd=PLUGIN, capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn("instance  basecamp", run.stdout)
            listing = subprocess.run([sys.executable, "-m", "rita_themes", "--local-file", os.path.join(tmp, "local.toml"),
                                      "list"], cwd=PLUGIN, capture_output=True, text=True).stdout
            self.assertIn("* outdoors", listing)


class DisplayOnly(unittest.TestCase):
    """A theme changes displayed labels. It never changes a file name, a protocol field or a command."""

    def test_commands_a_themed_word_is_an_alias_for_the_canonical_command(self):
        for name in STARTERS:
            t = T.load(name)
            for canonical in T.CANONICAL:
                self.assertEqual(t.resolve(canonical), canonical, f"{name}: canonical {canonical} must always work")
                self.assertEqual(t.canonical_argv([canonical, "--json"]), [canonical, "--json"])
            for word, canonical in t.aliases().items():
                self.assertIn(canonical, T.CANONICAL)
                self.assertEqual(t.canonical_argv([word, "--json", word]), [canonical, "--json", word])
            self.assertFalse(set(t.aliases()) & T.RESERVED, name)
        m = T.load("metaphysics")
        self.assertEqual(m.canonical_argv(["wyrd", "tail"]), m.canonical_argv(["audit", "tail"]))
        self.assertEqual(m.canonical_argv(["share", "--latest"]), ["share", "--latest"])
        self.assertIsNone(m.resolve("trail"))          # another theme's word is not a command here

    def test_a_colliding_word_is_ignored_at_run_time(self):
        t = T.Theme({"theme": {"name": "x"}, "terms": {"audit": {"word": "policy"}, "grant": {"word": "share"}}})
        self.assertEqual(t.aliases(), {})
        self.assertEqual(t.canonical_argv(["policy"]), ["policy"])
        self.assertEqual(t.resolve("policy"), "policy")

    def test_machine_output_and_stored_records_carry_no_theme_word(self):
        record = {"v": 1, "event": "pre_tool", "audit": {"id": 7, "grant": "deploy", "policy": ["no-prod-db"]},
                  "plugin": "mask", "target": "dev", "path": "findings/2026-01-01-x/finding.toml"}
        stored = json.dumps(record, sort_keys=True)
        template = "{audit} entry 7: {grant} deploy under {policy} no-prod-db by {plugin} mask on {target} dev"
        seen = {}
        for name in STARTERS + ["plain"]:
            t = T.load(name)
            seen[name] = t.render(template)
            self.assertEqual(t.render(template, machine=True), T.load("plain").render(template))
            self.assertEqual(json.dumps(record, sort_keys=True), stored)       # rendering never touches the record
        self.assertEqual(len(set(seen.values())), len(seen))                    # each operator reads different labels
        machine = T.load("metaphysics").render(template, machine=True) + stored
        for word in all_words():
            self.assertNotRegex(machine.lower(), rf"(?<![a-z-]){word.lower()}(?![a-z-])", word)

    def test_seeded_red_the_themed_text_does_carry_theme_words(self):
        self.assertIn("wyrd", T.load("metaphysics").render("{audit}"))

    def test_protocol_fields_and_event_names_are_never_theme_words(self):
        words = {w.lower() for w in all_words()}
        self.assertFalse(words & set(EVENTS))
        self.assertFalse(words & set(T.CANONICAL))
        # themed words that happen to be English words used by the protocol are still only labels:
        # rendering a protocol message as machine output returns it unchanged, byte for byte.
        for name in STARTERS:
            for field in PROTOCOL_FIELDS + EVENTS:
                self.assertEqual(T.load(name).render("{" + field + "}", machine=True), "{" + field + "}" if field not in T.CANONICAL else field)

    def test_plugin_replies_use_canonical_keys_under_every_theme(self):
        invoke = lambda action, **args: rita.simulate_invoke(action, args)  # noqa: E731
        with tempfile.TemporaryDirectory() as tmp:
            local = os.path.join(tmp, "local.toml")
            keys = {}
            for name in ["plain", "metaphysics", "space"]:
                reply = invoke("use", name=name, local_file=local)
                explain = invoke("explain", word="audit", local_file=local)
                listing = invoke("list", local_file=local)
                keys[name] = (sorted(reply["result"]), sorted(listing["result"]["themes"][0]))
                self.assertEqual([t["name"] for t in listing["result"]["themes"] if t["active"]], [name])
                self.assertEqual(explain["result"]["readings"][0]["canonical"], "audit")
            self.assertEqual(keys["metaphysics"], keys["plain"])
            self.assertEqual(keys["space"], keys["plain"])
            self.assertEqual(invoke("render", text="{audit}", machine=True, local_file=local), {"result": {"text": "audit"}})
            self.assertEqual(invoke("render", text="{audit}", theme="metaphysics")["result"]["text"], "wyrd (audit)")
            self.assertEqual(invoke("explain", word="nonsense")["error"]["code"], "unknown_word")
            self.assertEqual(invoke("use", name="no-such", local_file=local)["error"]["code"], "theme_error")
            self.assertEqual(invoke("use", name="space")["error"]["code"], "no_local_file")
            for event in EVENTS:        # the plugin subscribes to no event: a themed word in a prompt changes nothing
                self.assertEqual(rita.simulate(event, {"prompt": "wyrd"}), {})

    def test_file_names_using_a_theme_changes_no_file_but_the_local_one(self):
        def snapshot(root):
            return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in sorted(pathlib.Path(root).rglob("*")) if p.is_file() and "__pycache__" not in p.parts}
        with tempfile.TemporaryDirectory() as tmp:
            for rel in ("findings/README.md", "audit/2026.jsonl", "profiles/personal/profile.toml", "plugins/mask/plugin.toml"):
                p = pathlib.Path(tmp, rel)
                p.parent.mkdir(parents=True)
                p.write_text("canonical\n")
            before, themes_before = snapshot(tmp), snapshot(THEMES)
            old = os.getcwd()
            os.chdir(tmp)
            try:
                for name in STARTERS:
                    t = T.use(name, os.path.join(tmp, "config", "local.toml"))
                    t.render("{findings} {audit} {profile} {plugin}")
                    T.explain("audit", active=name)
            finally:
                os.chdir(old)
            after = snapshot(tmp)
            self.assertEqual({k: v for k, v in after.items() if k != "config/local.toml"}, before)
            self.assertEqual(sorted(set(after) - set(before)), ["config/local.toml"])
            self.assertEqual(snapshot(THEMES), themes_before)
            self.assertTrue(pathlib.Path(tmp, "findings").is_dir())       # still findings/, not sutra/

    def test_the_manifest_declares_one_write(self):
        manifest = tomllib.loads((PLUGIN / "plugin.toml").read_text())
        self.assertEqual(manifest["capabilities"]["writes"], ["config:local.display"])
        self.assertEqual(manifest["capabilities"]["events"], [])
        self.assertEqual(sorted(manifest["actions"]), ["check", "explain", "list", "render", "use"])


if __name__ == "__main__":
    unittest.main()
