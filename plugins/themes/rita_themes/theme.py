"""Load, validate and apply a name theme.

A theme maps canonical names to words a person reads and may type. It is applied at the edges
only: `label` when text is rendered for a person, `resolve` when a person types a word. Nothing
here is given a file path, a protocol message or a stored record to rewrite, and the validator
rejects any theme key that is not a display field.
"""
import os
import re
import tomllib

# The only keys allowed under [terms], with what each one is (RFC, "Plain names underneath").
CANONICAL = {
    "core": "The Rust binary: events, policy, grants, audit, meter",
    "policy": "The deny-only rule engine",
    "router": "Whatever returns a routing decision",
    "console": "The web UI",
    "grant": "A scoped, time-boxed exception",
    "dial": "A named preset over config keys",
    "profile": "A bundle of plugins, policy and dials",
    "plugin": "Anything loaded through the plugin contract",
    "agent": "A role definition",
    "watch": "An always-on agent that monitors signals",
    "loop": "A staged workflow",
    "target": "A machine, cluster or cloud app",
    "channel": "A chat or notification transport",
    "audit": "The append-only record",
    "findings": "Shared lessons and proposals",
    "org": "An organisation module",
    "instance": "One operator's running copy",
}
# Words a theme may not take: they are, or may become, real subcommands.
RESERVED = set(CANONICAL) | {
    "rita", "help", "version", "theme", "share", "learn", "inspect", "status", "init", "run", "daemon",
    "gate", "simulate", "doctor", "config", "invoke", "preflight", "explain", "list", "use", "check", "plain",
    "up", "down", "hook", "dev", "test", "new"}
PROJECT = {"word": "rita", "origin": 'Sanskrit ṛta, said "rita"',
           "meaning": "The order that keeps everything running as it should, which the gods uphold but do not own",
           "acronym": "Route, Inspect, Trust, Audit", "acronym_recursive": "RITA Is Tethering Agents"}
TERM_FIELDS = ("word", "label", "origin", "meaning", "acronym")
_WORD = re.compile(r"^[a-z][a-z0-9-]*$")
_NAME = re.compile(r"^[a-z][a-z0-9-]*$")


class ThemeError(Exception):
    pass


def validate(doc, file_name=None, reserved=RESERVED):
    """Problems with one parsed theme file, as strings. Empty means valid."""
    problems = []
    for key in doc:
        if key not in ("theme", "terms", "project"):
            problems.append(f"unknown table [{key}]: a theme holds display words only")
    theme = doc.get("theme")
    if not isinstance(theme, dict) or not isinstance(theme.get("name"), str) or not _NAME.match(theme.get("name", "")):
        problems.append("[theme] name is missing or is not a lower-case word")
        theme = {}
    for key in theme:
        if key not in ("name", "title"):
            problems.append(f"unknown key theme.{key}")
    if file_name is not None and theme.get("name") and theme["name"] != file_name:
        problems.append(f"theme name {theme['name']!r} does not equal the file name {file_name!r}")
    if "project" in doc:
        if theme.get("name") != "plain":
            problems.append("[project] belongs to the plain theme only: no theme renames the project")
        for key in doc["project"]:
            if key not in PROJECT:
                problems.append(f"unknown key project.{key}")
    terms = doc.get("terms", {})
    if not isinstance(terms, dict):
        return problems + ["[terms] is not a table"]
    seen = {}
    for canonical, term in terms.items():
        if canonical not in CANONICAL:
            problems.append(f"unknown term {canonical!r}: not a canonical name")
            continue
        if not isinstance(term, dict):
            problems.append(f"terms.{canonical} is not a table")
            continue
        for key, value in term.items():
            if key not in TERM_FIELDS:
                problems.append(f"unknown key terms.{canonical}.{key}")
            elif not isinstance(value, str) or not value.strip() or "\n" in value:
                problems.append(f"terms.{canonical}.{key} is not one line of text")
        word = term.get("word")
        if not isinstance(word, str) or not _WORD.match(word):
            problems.append(f"terms.{canonical}.word is missing or cannot be typed as a subcommand")
            continue
        if word in reserved and word != canonical:
            problems.append(f"terms.{canonical}.word {word!r} is a canonical name or an existing subcommand")
        if word in seen:
            problems.append(f"{seen[word]!r} and {canonical!r} both map to {word!r}")
        seen[word] = canonical
    return problems


class Theme:
    def __init__(self, doc, path=None):
        self.name = doc["theme"]["name"]
        self.title = doc["theme"].get("title", self.name)
        self.path = path
        self.terms = {c: dict(t) for c, t in doc.get("terms", {}).items()}
        self._by_word = {t["word"]: c for c, t in self.terms.items() if t["word"] not in RESERVED}

    def label(self, canonical):
        """What a person reads for a canonical name. A term the theme leaves out is its canonical name."""
        term = self.terms.get(canonical)
        return (term.get("label") or term["word"]) if term else canonical

    def resolve(self, word):
        """The canonical name for something a person typed, or None. A canonical name always resolves to itself."""
        if word in CANONICAL:
            return word
        return self._by_word.get(word.lower())

    def aliases(self):
        """Themed subcommand aliases: {word: canonical}. Canonical commands exist beside them, always."""
        return dict(self._by_word)

    def canonical_argv(self, argv):
        """The command line that is run: a themed first word becomes its canonical command; the rest is untouched."""
        if argv and argv[0] in self._by_word:
            return [self._by_word[argv[0]], *argv[1:]]
        return list(argv)

    def render(self, template, machine=False):
        """Text for a person. `{audit}` becomes the themed label, followed by the canonical name in
        brackets the first time it appears in this text. With `machine=True` (--json, --porcelain,
        anything stored or sent to a plugin) the canonical names are used and no theme word appears."""
        introduced = set()

        def sub(match):
            canonical = match.group(1)
            if canonical not in CANONICAL:
                return match.group(0)
            label = self.label(canonical)
            if machine or label == canonical:
                return canonical
            if canonical in introduced:
                return label
            introduced.add(canonical)
            return f"{label} ({canonical})"
        return re.sub(r"\{([a-z]+)\}", sub, template)

    def mapping(self):
        return [{"canonical": c, **self.terms[c]} for c in CANONICAL if c in self.terms]


PLAIN = Theme({"theme": {"name": "plain", "title": "Plain"}})


def default_dir():
    return os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "themes"))


def find(dirs=None):
    """{name: path} for every theme file in `dirs`; a later directory overrides an earlier one."""
    found = {}
    for folder in dirs or [default_dir()]:
        if os.path.isdir(folder):
            for name in sorted(os.listdir(folder)):
                if name.endswith(".toml"):
                    found[name[:-5]] = os.path.join(folder, name)
    return found


def load_file(path):
    """A validated Theme, or ThemeError listing every problem."""
    try:
        with open(path, "rb") as f:
            doc = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ThemeError(f"{os.path.basename(path)}: {e}") from None
    problems = validate(doc, file_name=os.path.basename(path)[:-5])
    if problems:
        raise ThemeError(f"{os.path.basename(path)}: " + "; ".join(problems))
    return Theme(doc, path)


def load(name, dirs=None):
    if name == "plain" and "plain" not in find(dirs):
        return PLAIN
    path = find(dirs).get(name)
    if path is None:
        raise ThemeError(f"no theme named {name!r}")
    return load_file(path)


def check(paths):
    """{path: [problems]} for the files that have any."""
    out = {}
    for path in paths:
        try:
            load_file(path)
        except ThemeError as e:
            out[path] = str(e).split(": ", 1)[1].split("; ")
    return out


def explain(word, active=None, dirs=None):
    """Every reading of `word`: the active theme first, then the others. A canonical name gives its themed word."""
    word = word.strip().lower()
    if word == PROJECT["word"]:
        return [{"canonical": "rita", "theme": None, "what": "The project", **PROJECT}]
    themes = []
    for name in find(dirs):
        try:
            themes.append(load(name, dirs))
        except ThemeError:
            continue
    themes.sort(key=lambda t: (t.name != (active or ""), t.name))
    out = []
    for t in themes:
        for canonical, term in t.terms.items():
            typed_canonical = word == canonical and t.name == (active or "")
            if term["word"] == word or term.get("label", "").lower() == word or typed_canonical:
                out.append({"canonical": canonical, "theme": t.name, "what": CANONICAL[canonical], **term})
    if not out and word in CANONICAL:
        out.append({"canonical": word, "theme": None, "word": word, "what": CANONICAL[word]})
    return out


def use(name, local_file, dirs=None):
    """Validate the theme, then set `display.theme` in the operator's own local file. Returns the Theme.

    This is the only write in the plugin, and the only key it sets. A theme is per operator: the
    file is theirs, never a shared profile.
    """
    theme = load(name, dirs)
    base = os.path.basename(local_file)
    if base in ("profile.toml", "plugin.toml", "org.toml") or not base.endswith(".toml"):
        raise ThemeError("a theme is set in the operator's own local file, never in a shared one")
    lines = []
    if os.path.exists(local_file):
        with open(local_file, encoding="utf-8") as f:
            lines = f.read().splitlines()
    entry = f'theme = "{theme.name}"'
    start = next((i for i, l in enumerate(lines) if l.strip() == "[display]"), None)
    if start is None:
        lines += ([""] if lines and lines[-1].strip() else []) + ["[display]", entry]
    else:
        end = next((i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")), len(lines))
        at = next((i for i in range(start + 1, end) if re.match(r"\s*theme\s*=", lines[i])), None)
        if at is None:
            lines.insert(start + 1, entry)
        else:
            lines[at] = entry
    text = "\n".join(lines) + "\n"
    if tomllib.loads(text).get("display", {}).get("theme") != theme.name:
        raise ThemeError("the local file could not be updated safely; set display.theme by hand")
    os.makedirs(os.path.dirname(os.path.abspath(local_file)), exist_ok=True)
    tmp = local_file + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, local_file)
    return theme


def active_name(local_file=None, plain=False, env_theme=None):
    """Which theme applies: --plain and RITA_THEME win over the local file; no choice means plain."""
    if plain:
        return "plain"
    if env_theme:
        return env_theme
    if local_file and os.path.exists(local_file):
        with open(local_file, "rb") as f:
            return tomllib.load(f).get("display", {}).get("theme", "plain")
    return "plain"
