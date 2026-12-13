"""`rita paths` tells an add-on where this rita finds things: its root, the Python SDK and the profile
and plugin search directories, in search order, as JSON or one value per call. A missing SDK is an
error that names the fix, never an empty line. Seeded red: a root with no SDK in it."""
import json


def check(t, env):
    code, out = t.rita("paths", "sdk-python", env=env)
    assert code == 0 and out.strip().endswith("sdk/python"), (code, out)


def run(t):
    code, out = t.rita("paths")
    assert code == 0, out
    paths = json.loads(out)
    assert set(paths) == {"root", "sdk-python", "config", "state", "profiles", "plugins"}, paths
    # RITA_PLUGIN_PATH comes first, then the config directory, then the root.
    assert paths["plugins"][0] == t.env["RITA_PLUGIN_PATH"].split(":")[0], paths["plugins"]
    assert paths["plugins"][-1] == paths["root"] + "/plugins", paths["plugins"]
    code, out = t.rita("paths", "plugins")
    assert code == 0 and out.splitlines() == paths["plugins"], out
    check(t, t.env)
    code, out = t.rita("paths", "sdk-python", env=dict(t.env, RITA_ROOT=str(t.dir), RITA_SDK_PATH=""))
    assert code == 1 and "Fix:" in out and "sdk-python" in out, (code, out)


def red(t):
    check(t, dict(t.env, RITA_ROOT=str(t.dir), RITA_SDK_PATH=""))
