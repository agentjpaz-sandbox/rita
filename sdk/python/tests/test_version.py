"""The Python SDK's package version is rita's version: a release attaches both, built from one commit."""
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[3]


def version(path, section):
    text = (ROOT / path).read_text()
    block = text.split(f"[{section}]", 1)[1].split("\n[", 1)[0]
    return re.search(r'^version = "([^"]+)"', block, re.M).group(1)


class Version(unittest.TestCase):
    def test_the_sdk_package_has_the_workspace_version(self):
        cargo = version("Cargo.toml", "workspace.package")
        sdk = version("sdk/python/pyproject.toml", "project")
        self.assertEqual(sdk, cargo, "sdk/python/pyproject.toml: set version to the workspace version in Cargo.toml")

    def test_a_different_version_is_caught(self):
        text = '[project]\nname = "x"\nversion = "9.9.9"\n'
        block = text.split("[project]", 1)[1].split("\n[", 1)[0]
        self.assertNotEqual(re.search(r'^version = "([^"]+)"', block, re.M).group(1),
                            version("Cargo.toml", "workspace.package"))


if __name__ == "__main__":
    unittest.main()
