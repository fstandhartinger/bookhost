import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


HERE = Path(__file__).parent


class RestoreRotationTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        root = Path(fixture.name)
        self.state = root / "tenants"
        self.state.mkdir()
        self.log = self.state / "restore-test.log"
        self.launcher = root / "restore-test-rotate.sh"
        shutil.copyfile(HERE / self.launcher.name, self.launcher)
        shutil.copyfile(HERE / "consumer-lock.sh", root / "consumer-lock.sh")
        (root / "limits.env").touch()
        stub = root / "restore-test.sh"
        stub.write_text(
            '#!/bin/bash\n'
            'printf "attempt %s\\n" "$1"\n'
            'if [[ "$1" == "${FAIL_TENANT:-}" ]]; then exit 7; fi\n'
        )
        stub.chmod(0o700)

    def add_tenant(self, name):
        tenant = self.state / name
        tenant.mkdir()
        (tenant / ".initialized").touch()
        (tenant / "docker-compose.yml").touch()
        return tenant

    def run_rotation(self, fail_tenant=""):
        return subprocess.run(
            ["bash", str(self.launcher)],
            capture_output=True,
            text=True,
            timeout=10,
            env={**os.environ, "PROVISIONER_STATE_DIR": str(self.state), "FAIL_TENANT": fail_tenant},
        )

    def test_ended_contract_cannot_block_active_restore(self):
        retired = self.add_tenant("retired")
        (retired / ".destroy_requested_at").touch()
        (retired / ".contract_end_destroy").touch()
        self.add_tenant("active")
        self.log.write_text("2026-12-01T04:10:00Z retired FAIL\n")

        result = self.run_rotation(fail_tenant="retired")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("attempt active", result.stdout)
        self.assertNotIn("attempt retired", result.stdout)
        self.assertIn("retired FAIL", self.log.read_text())
        self.assertTrue(self.log.read_text().endswith("active OK\n"))

    def test_active_failure_still_retried_and_reported(self):
        self.add_tenant("active")
        self.add_tenant("other")
        self.log.write_text("2026-12-01T04:10:00Z active FAIL\n")

        result = self.run_rotation(fail_tenant="active")

        self.assertEqual(result.returncode, 7)
        self.assertIn("attempt active", result.stdout)
        self.assertNotIn("attempt other", result.stdout)
        self.assertTrue(self.log.read_text().endswith("active FAIL\n"))

    def test_resumed_contract_returns_to_rotation(self):
        resumed = self.add_tenant("resumed")
        (resumed / ".destroy_requested_at").touch()
        (resumed / ".contract_end_destroy").touch()
        self.assertIn("keine Kandidaten", self.run_rotation().stdout)
        (resumed / ".destroy_requested_at").unlink()
        (resumed / ".contract_end_destroy").unlink()

        result = self.run_rotation()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("attempt resumed", result.stdout)
