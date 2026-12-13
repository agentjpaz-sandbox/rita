"""A route binds to a model. A router's route is an alias (`fast`, `deep`); the profile's
`[aliases]` binds it to a concrete model id, and the prompt's outcome carries it (`route.model`)
with a context line naming it, through rita's own adapter and Claude Code's. An unbound alias does
not fall back silently: the context says it is unbound and names the fix. Seeded red: with no
`[aliases]` the route binds to no model."""

ROUTER = '[plugins]\nenable = ["fake-router"]\n[switches]\nfake-router = "enforce"\n'


def check(t, aliases):
    t.profile(ROUTER + aliases)
    out = t.raw("prompt", {"prompt": "rename this variable"})
    assert (out["route"]["route"], out["route"].get("model")) == ("fast", "e2e-model-small"), out
    assert any("route=fast -> model=e2e-model-small" in c for c in out["context"]), out
    # `deep` has no binding: said, with the fix, and no model is made up.
    long = t.raw("prompt", {"prompt": "word " * 60})
    assert long["route"]["route"] == "deep" and "model" not in long["route"], long
    assert any("route=deep" in c and "is not bound" in c and "Fix: add deep =" in c for c in long["context"]), long
    cc = t.hook("prompt", {"prompt": "add a test"})
    assert "model=e2e-model-small" in cc["hookSpecificOutput"]["additionalContext"], cc
    # The route is a hint either way: the prompt is never held up by a binding.
    assert out["decision"] == long["decision"] == "allow"


def run(t):
    check(t, '[aliases]\nfast = "e2e-model-small"\n')


def red(t):
    check(t, "")
