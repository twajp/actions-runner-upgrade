"""Offline integration tests with a fake systemd service and tiny local release archives."""
import hashlib
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
import tarfile
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "runner-upgrade.py"


def write(path, text, executable=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if executable:
        path.chmod(0o755)


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.runner = self.root / "actions-runner"
        self.state = self.runner / "service-state"
        self.env = dict(os.environ, PATH=str(self.root / "tools") + os.pathsep + os.environ["PATH"])
        self.originals = {
            ".service": "actions.runner.example.test.service",
            ".runner": json.dumps({"agentName": "test"}),
            ".runner_migrated": json.dumps({"disableUpdate": True}),
            ".credentials": "fake-private-value",
            ".env": "fake-private-value",
            ".path": "test-path",
            "svc.sh": "test-service",
            "_work/preserve": "keep",
        }
        for name, value in self.originals.items():
            write(self.runner / name, value)
        write(self.runner / "_diag/Runner_sample.log",
              "Refresh message received. fake-private-value\nINFO SelfUpdaterV2 fake-private-value\n")
        write(self.state, "active")
        write(self.root / "tools/systemctl", f"""#!/bin/sh
echo LoadState=loaded
echo "ActiveState=$(cat service-state)"
echo User={pwd.getpwuid(os.getuid()).pw_name}
echo WorkingDirectory="$PWD"
echo "ExecStart={{ path=$PWD/runsvc.sh ; argv[]=$PWD/runsvc.sh ; ignore_errors=no ; }}"
echo MainPID=0
""", True)
        # Never contact the network. Simulate curl's --output behavior.
        write(self.root / "tools/curl", """#!/bin/sh
while [ "$#" -gt 1 ]; do
    if [ "$1" = "-o" ]; then cp ../distribution.tar.gz "$2"; exit $?; fi
    shift
done
exit 1
""", True)
        write(self.runner / "runsvc.sh", 'nodever="node20"\n', True)
        write(self.runner / "bin/Runner.Listener", "#!/bin/sh\necho 2.337.0\n", True)
        write(self.runner / "externals/node20/bin/node", "#!/bin/sh\necho v20.0.0\n", True)
        write(self.runner / "config.sh", "old")

    def package(self, target="2.339.1"):
        dist = self.root / "dist"
        write(dist / "bin/Runner.Listener",
              f"#!/bin/sh\nif [ -f fail-after-swap ]; then exit 3; fi\necho {target}\n", True)
        write(dist / "bin/runsvc.sh", 'nodever="node24"\n', True)
        write(dist / "externals/node24/bin/node", "#!/bin/sh\necho v24.0.0\n", True)
        write(dist / "run-helper.sh.template", "template")
        write(dist / "config.sh", "new")
        write(dist / "run.sh", "run")
        archive = self.root / "distribution.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(dist, arcname=".")
        return hashlib.sha256(archive.read_bytes()).hexdigest()

    def invoke(self, action, version=None, error=None, digest=None):
        # Only the test subprocess can accept the test fixture hash. The CLI has no bypass.
        cmd = [sys.executable, "-I", "-c", """
import runpy, sys
from unittest.mock import patch
tool, digest = sys.argv[1:3]
sys.argv = [tool] + sys.argv[3:]
with patch("platform.machine", return_value="x86_64"):
    mod = runpy.run_path(tool)
if digest:
    mod["HASHES"][sys.argv[2]]["x64"] = digest
try:
    mod["main"]()
except Exception as exc:
    sys.exit(str(exc))
""", str(SCRIPT), digest or "", action]
        if version:
            cmd.append(version)
        result = subprocess.run(cmd, cwd=self.runner, env=self.env,
                                text=True, capture_output=True, timeout=30)
        logs = result.stdout + result.stderr
        self.assertNotIn("fake-private-value", logs)
        if error is None:
            self.assertEqual(result.returncode, 0, logs)
        else:
            self.assertNotEqual(result.returncode, 0, logs)
            self.assertIn(error, logs)
        for name, value in self.originals.items():
            self.assertEqual((self.runner / name).read_text(), value, name)
        return logs

    def test_check(self):
        result = self.invoke("check")
        self.assertIn("省略 (既定値 false)", result)
        self.assertIn("disableUpdate=true", result)
        self.assertIn("Runner_sample.log 行 1", result)
        self.assertIn("Runner_sample.log 行 2", result)
        self.assertFalse((self.runner / ".runner-upgrade").exists())

    def test_active_service(self):
        self.invoke("apply", "2.339.1", error="停止していません")
        self.assertEqual((self.runner / "config.sh").read_text(), "old")

    def test_reject_bad_archive(self):
        self.package()
        self.invoke("prepare", "2.339.1", error="SHA-256 不一致")
        self.assertFalse(list((self.runner / ".runner-upgrade").glob("*.tar.gz")))

    def test_recheck_cached_archive(self):
        digest = self.package()
        self.invoke("prepare", "2.339.1", digest=digest)
        archive = next((self.runner / ".runner-upgrade").glob("*.tar.gz"))
        write(archive, "modified")
        write(self.state, "inactive")
        self.invoke("apply", "2.339.1", digest=digest, error="SHA-256 不一致")

    def test_preserve_custom_service(self):
        write(self.runner / "runsvc.sh", "custom", True)
        self.invoke("prepare", "2.339.1", digest=self.package(), error="独自の runsvc")
        self.assertEqual((self.runner / "runsvc.sh").read_text(), "custom")

    def test_restore_after_failed_validation(self):
        digest = self.package()
        self.invoke("prepare", "2.339.1", digest=digest)
        write(self.state, "inactive")
        write(self.runner / "fail-after-swap", "")
        self.invoke("apply", "2.339.1", digest=digest, error="元に戻します")
        self.assertEqual((self.runner / "config.sh").read_text(), "old")
        self.assertTrue((self.runner / "externals/node20/bin/node").exists())
        self.assertFalse((self.runner / "run-helper.sh.template").exists())

    def roundtrip(self, target, links):
        if links:
            for name in ("bin", "externals"):
                old = self.runner / (name + ".2.337.0")
                (self.runner / name).rename(old)
                (self.runner / name).symlink_to(old.name)
        digest = self.package(target)
        self.invoke("prepare", target, digest=digest)
        self.assertEqual((self.runner / "config.sh").read_text(), "old")
        write(self.state, "inactive")
        self.invoke("apply", target, digest=digest)
        self.assertEqual((self.runner / "config.sh").read_text(), "new")
        self.assertIn(target, (self.runner / "bin/Runner.Listener").read_text())
        self.assertIn("node24", (self.runner / "runsvc.sh").read_text())
        self.invoke("apply", target, error="退避済み")
        write(self.state, "active")
        self.invoke("rollback", error="停止していません")
        write(self.state, "inactive")
        self.invoke("rollback")
        self.assertEqual((self.runner / "config.sh").read_text(), "old")
        self.assertIn("node20", (self.runner / "runsvc.sh").read_text())
        self.assertFalse((self.runner / "run-helper.sh.template").exists())
        for name in ("bin", "externals"):
            self.assertEqual((self.runner / name).is_symlink(), links)

    def test_roundtrip_directories(self):
        self.roundtrip("2.339.1", False)

    def test_roundtrip_links(self):
        self.roundtrip("2.338.2", True)


if __name__ == "__main__":
    unittest.main()
