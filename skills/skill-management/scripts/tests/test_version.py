import importlib.util
import json
import plistlib
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
SKILL_ROOT = SCRIPTS_DIR.parent
MANAGE_DIR = SCRIPTS_DIR / "skillManage"
REPO_ROOT = SKILL_ROOT.parents[1]
VERIFY_SCRIPT = SCRIPTS_DIR / "verify-version.sh"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import skill_version  # noqa: E402
import skill_market  # noqa: E402

SPEC = importlib.util.spec_from_file_location("skill_browser_version_under_test", SCRIPTS_DIR / "skill-browser.py")
skill_browser = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(skill_browser)


class VersionConsistencyTests(unittest.TestCase):
    def test_version_sources_are_single_semver_and_monotonic_build(self):
        version_lines = (SKILL_ROOT / "VERSION").read_text(encoding="utf-8").splitlines()
        build_lines = (SKILL_ROOT / "BUILD").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(version_lines), 1)
        self.assertEqual(len(build_lines), 1)
        self.assertRegex(version_lines[0], r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
        self.assertRegex(build_lines[0], r"^[1-9]\d*$")
        self.assertEqual(skill_version.read_version(), version_lines[0])
        self.assertEqual(skill_version.read_build(), build_lines[0])
        self.assertGreaterEqual(int(build_lines[0]), 2)

    def test_server_module_market_and_plist_template_match_source(self):
        version = skill_version.read_version()
        build = skill_version.read_build()
        expected_server = f"skill-browser/{version}"
        self.assertEqual(skill_browser.SERVER_VERSION, expected_server)
        self.assertEqual(skill_browser.Handler.server_version, expected_server)
        self.assertEqual(skill_browser.Handler.version_string(None), expected_server)
        self.assertEqual(skill_market.UA, f"skillManage-market/{version} (+local skill-browser)")

        template = plistlib.loads((MANAGE_DIR / "Info.plist").read_bytes())
        self.assertEqual(template["CFBundleShortVersionString"], "__SKILL_VERSION__")
        self.assertEqual(template["CFBundleVersion"], "__SKILL_BUILD__")
        script = (MANAGE_DIR / "build.sh").read_text(encoding="utf-8")
        self.assertIn('VERSION_FILE="${SKILL_ROOT}/VERSION"', script)
        self.assertIn('BUILD_FILE="${SKILL_ROOT}/BUILD"', script)
        self.assertIn('plutil -replace CFBundleShortVersionString', script)
        self.assertIn('plutil -replace CFBundleVersion', script)
        self.assertNotIn("<string>1.0</string>", (MANAGE_DIR / "Info.plist").read_text(encoding="utf-8"))
        self.assertNotIn("<string>1</string>", (MANAGE_DIR / "Info.plist").read_text(encoding="utf-8"))
        self.assertTrue(build.isdigit())

    def test_http_version_and_health_endpoints_and_server_header(self):
        version = skill_version.read_version()
        build = int(skill_version.read_build())
        expected_server = f"skill-browser/{version}"
        server = skill_browser.Server(("127.0.0.1", 0), skill_browser.Handler, "fixture-token")
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            for route in ("/api/version", "/api/health"):
                with urllib.request.urlopen(base + route, timeout=5) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                    self.assertTrue(payload["ok"])
                    self.assertEqual(payload["version"], version)
                    self.assertEqual(payload["build"], build)
                    self.assertEqual(payload["server"], expected_server)
                    self.assertEqual(response.headers.get("Server"), expected_server)
            with urllib.request.urlopen(base + "/", timeout=5) as response:
                self.assertEqual(response.headers.get("Server"), expected_server)
                self.assertIn("Skill 管理与市场", response.read().decode("utf-8"))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_version_reader_rejects_invalid_or_missing_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, body in (("VERSION", "1.1\n"), ("VERSION", "1.0.0.0\n"), ("VERSION", "v1.1.0\n"), ("VERSION", ""), ("BUILD", "0\n"), ("BUILD", "02\n"), ("BUILD", "x\n")):
                (root / name).write_text(body, encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    skill_version.read_version(root) if name == "VERSION" else skill_version.read_build(root)
            (root / "VERSION").unlink()
            with self.assertRaises(RuntimeError):
                skill_version.read_version(root)

            (root / "VERSION").write_text("2.3.4\n", encoding="utf-8")
            (root / "BUILD").write_text("7\n", encoding="utf-8")
            self.assertEqual(skill_version.version_info(root)["server_version"], "skill-browser/2.3.4")
            self.assertEqual(skill_version.version_info(root)["tag"], "v2.3.4")
            self.assertEqual(skill_version.version_info(root)["build"], "7")

    def test_verify_script_detects_mismatched_bundle_and_passes_good_bundle(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bundle = root / "sample.app"
            contents = bundle / "Contents"
            contents.mkdir(parents=True)
            version = skill_version.read_version()
            build = skill_version.read_build()
            template = (MANAGE_DIR / "Info.plist").read_text(encoding="utf-8")
            (contents / "Info.plist").write_text(
                template.replace("__SKILL_VERSION__", version).replace("__SKILL_BUILD__", build),
                encoding="utf-8",
            )
            result = subprocess.run(
                ["bash", str(VERIFY_SCRIPT), "--app", str(bundle)],
                capture_output=True,
                text=True,
                cwd=str(REPO_ROOT),
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("VERSION CHECK OK", result.stdout)

            (contents / "Info.plist").write_text(
                template.replace("__SKILL_VERSION__", "0.9.9").replace("__SKILL_BUILD__", build),
                encoding="utf-8",
            )
            bad = subprocess.run(
                ["bash", str(VERIFY_SCRIPT), "--app", str(bundle)],
                capture_output=True,
                text=True,
                cwd=str(REPO_ROOT),
            )
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("CFBundleShortVersionString", bad.stdout)


if __name__ == "__main__":
    unittest.main()
