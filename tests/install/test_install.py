"""install.sh against a local release (RITA_RELEASE_URL=file://...): both channels, and a bad checksum."""
import hashlib, os, platform, subprocess, tarfile, tempfile, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TARGETS = {("Linux", "x86_64"): "x86_64-unknown-linux-gnu", ("Linux", "aarch64"): "aarch64-unknown-linux-gnu",
           ("Linux", "arm64"): "aarch64-unknown-linux-gnu", ("Darwin", "arm64"): "aarch64-apple-darwin"}
TARGET = TARGETS.get((platform.system(), platform.machine()))


@unittest.skipIf(TARGET is None, "install.sh has no release for this platform")
class Install(unittest.TestCase):
    def release(self, tmp: Path, name: str, corrupt: bool = False) -> Path:
        dist, pkg = tmp / "dist", tmp / "pkg" / name
        (pkg / "bin").mkdir(parents=True)
        (pkg / "share/rita").mkdir(parents=True)
        rita = pkg / "bin/rita"
        rita.write_text("#!/bin/sh\necho 'rita 0.0.0 (test)'\n")
        rita.chmod(0o755)
        dist.mkdir()
        tgz = dist / f"{name}.tar.gz"
        with tarfile.open(tgz, "w:gz") as t:
            t.add(pkg, arcname=name)
        digest = hashlib.sha256(tgz.read_bytes()).hexdigest()
        if corrupt:
            digest = "0" * 64
        (dist / f"{name}.tar.gz.sha256").write_text(f"{digest}  {name}.tar.gz\n")
        return dist

    def install(self, tmp: Path, dist: Path, channel: str | None):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GITHUB_", "RUNNER_", "CHANNEL", "VERSION"))}
        env.update(RITA_RELEASE_URL=f"file://{dist}", INSTALL_DIR=str(tmp / "opt"), BIN_DIR=str(tmp / "bin"))
        if channel:
            env["CHANNEL"] = channel
        return subprocess.run(["bash", str(ROOT / "install.sh")], env=env, capture_output=True, text=True)

    def test_stable_from_a_local_release(self):
        # The default channel. It used to exit 1 with no message: `[ ... ] && echo -beta` failed under set -e.
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            p = self.install(tmp, self.release(tmp, f"rita-{TARGET}"), None)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("rita 0.0.0 (test)", p.stdout)
            self.assertEqual(subprocess.run([str(tmp / "bin/rita")], capture_output=True, text=True).stdout.strip(),
                             "rita 0.0.0 (test)")

    def test_beta_from_a_local_release(self):
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            p = self.install(tmp, self.release(tmp, f"rita-beta-{TARGET}"), "beta")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertTrue((tmp / "bin/rita").exists())

    def test_seeded_red_a_bad_checksum_stops_it(self):
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            p = self.install(tmp, self.release(tmp, f"rita-{TARGET}", corrupt=True), None)
            self.assertEqual(p.returncode, 1)
            self.assertIn("does not match its sha256", p.stderr)
            self.assertFalse((tmp / "bin/rita").exists())


if __name__ == "__main__":
    unittest.main()
