import hashlib
import shutil
import tempfile
import unittest
from pathlib import Path

from platform_automation import bundle_action as prepare
from platform_automation.verify_bundle import verify_bundle

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONSUMER_APPLICATION = PROJECT_ROOT / "examples" / "consumer" / "application"
SOPS_FIXTURE = (
    PROJECT_ROOT
    / "tests"
    / "fixtures"
    / "app-contract"
    / "deploy"
    / "secrets.lab.sops.yaml"
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()

    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)

    return digest.hexdigest()


class BundleActionTest(unittest.TestCase):
    def test_prepares_example_bundle_and_outputs_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_root = Path(temporary_directory)
            application_root = temporary_root / "application"
            shutil.copytree(CONSUMER_APPLICATION, application_root)
            shutil.copy2(
                SOPS_FIXTURE,
                application_root / "deploy" / "secrets.staging.sops.yaml",
            )
            manifest_path = application_root / "deploy" / "platform.yml"
            bundle_path = temporary_root / "example.bundle.tar.gz"
            github_output = temporary_root / "github-output"

            values = prepare.prepare_bundle(
                manifest_path=manifest_path,
                bundle_path=bundle_path,
                github_output=github_output,
                minimum_age_recipients=2,
            )

            self.assertTrue(bundle_path.is_file())
            self.assertGreater(bundle_path.stat().st_size, 0)
            self.assertEqual(
                verify_bundle(bundle_path).digest,
                values["bundle_digest"],
            )
            self.assertEqual(
                values["bundle_digest"],
                sha256_file(bundle_path),
            )
            self.assertEqual(values["project"], "platform-example")
            self.assertEqual(values["environment"], "staging")
            self.assertEqual(
                values["healthcheck_host"],
                "app.example.invalid",
            )
            self.assertEqual(
                values["healthcheck_path"],
                "/healthz",
            )
            self.assertEqual(values["healthcheck_protected"], "false")

            written_outputs = dict(
                line.split("=", 1)
                for line in github_output.read_text(encoding="utf-8").splitlines()
            )

            self.assertEqual(written_outputs, values)
            self.assertEqual(
                written_outputs["bundle_path"],
                str(bundle_path.resolve()),
            )

    def test_action_installs_release_wheel_without_checkout_imports(self) -> None:
        action = (
            PROJECT_ROOT / ".github" / "actions" / "build-bundle" / "action.yml"
        ).read_text(encoding="utf-8")
        entrypoint = (
            PROJECT_ROOT / "src" / "platform_automation" / "bundle_action.py"
        ).read_text(encoding="utf-8")

        self.assertIn("platform-prepare-bundle", action)
        self.assertIn("minimum-age-recipients", action)
        self.assertIn("platform_automation_runtime-*.whl", action)
        self.assertNotIn("parents[3]", entrypoint)
        self.assertNotIn("sys.path", entrypoint)

    def test_rejects_multiline_github_output(self) -> None:
        with self.assertRaisesRegex(
            ValueError,
            "cannot contain line breaks",
        ):
            prepare.require_safe_output(
                "project",
                "unsafe\nvalue",
            )


class HealthcheckBehindLoginTest(unittest.TestCase):
    """What the proxy answers on the healthcheck address when a domain is closed."""

    def manifest(self, auth=None, path="/healthz") -> dict:
        domain = {"host": "app.example.invalid", "tls": True}
        if auth is not None:
            domain["auth"] = auth
        return {
            "domains": [domain, {"host": "second.example.invalid", "tls": True}],
            "service": {"healthcheck": {"path": path}},
        }

    def test_an_open_host_is_asked_as_before(self) -> None:
        self.assertFalse(prepare.healthcheck_behind_login(self.manifest()))

    def test_a_host_closed_whole_answers_the_login_first(self) -> None:
        auth = {"username": "viewer", "password_env": "SITE_PASSWORD"}

        self.assertTrue(prepare.healthcheck_behind_login(self.manifest(auth)))

    def test_closed_paths_matter_only_when_they_cover_the_healthcheck(self) -> None:
        def auth(*paths):
            return {
                "username": "viewer",
                "password_env": "SITE_PASSWORD",
                "paths": list(paths),
            }

        self.assertFalse(
            prepare.healthcheck_behind_login(self.manifest(auth("/admin")))
        )
        self.assertTrue(
            prepare.healthcheck_behind_login(self.manifest(auth("/admin", "/healthz")))
        )
        self.assertTrue(
            prepare.healthcheck_behind_login(
                self.manifest(auth("/internal"), path="/internal/health")
            )
        )
        # a path that merely starts with the same letters is another path
        self.assertFalse(
            prepare.healthcheck_behind_login(
                self.manifest(auth("/health"), path="/healthz")
            )
        )

    def test_only_the_first_domain_is_the_one_verified(self) -> None:
        manifest = self.manifest()
        manifest["domains"][1]["auth"] = {
            "username": "viewer",
            "password_env": "SITE_PASSWORD",
        }

        self.assertFalse(prepare.healthcheck_behind_login(manifest))


class VerifyStepTest(unittest.TestCase):
    """The workflow's last look through the proxy knows a closed host."""

    def setUp(self) -> None:
        root = Path(__file__).resolve().parents[1]
        self.workflow = (root / ".github/workflows/reusable-deploy.yml").read_text(
            encoding="utf-8"
        )
        self.action = (root / ".github/actions/build-bundle/action.yml").read_text(
            encoding="utf-8"
        )

    def test_the_answer_is_read_rather_than_failed_on(self) -> None:
        step = self.workflow.split("- name: Verify deployed release", 1)[1].split(
            "- name:", 1
        )[0]

        # --fail turned the 401 of a closed host into a failed deployment
        self.assertNotIn("--fail", step)
        self.assertIn("--write-out '%{http_code} %{redirect_url}'", step)
        self.assertIn('[ "${HEALTHCHECK_PROTECTED}" = "true" ]', step)
        self.assertIn('[ "${status}" != "401" ]', step)

    def test_the_proxys_redirect_to_https_is_followed_not_trusted(self) -> None:
        """With a certificate the proxy redirects before the application and
        before any password; a redirect alone proves neither."""
        step = self.workflow.split("- name: Verify deployed release", 1)[1].split(
            "- name:", 1
        )[0]

        self.assertIn('= "https://${HEALTHCHECK_HOST}${HEALTHCHECK_PATH}" ]', step)
        self.assertIn("--resolve '${HEALTHCHECK_HOST}:443:127.0.0.1'", step)

    def test_the_step_decides_every_case_the_proxy_can_answer(self) -> None:
        import os
        import subprocess

        import yaml

        document = yaml.safe_load(self.workflow)
        script = next(
            step["run"]
            for job in document["jobs"].values()
            for step in job.get("steps", [])
            if step.get("name") == "Verify deployed release"
        )
        host, path = "app.example.invalid", "/healthz"
        secure = f"https://{host}{path}"
        cases = (
            # closed, over HTTP, over HTTPS (None: must not be asked), passes
            ("true", "401 ", None, True),
            ("true", f"301 {secure}", "401 ", True),
            ("true", f"301 {secure}", "200 ", False),
            ("true", "200 ", None, False),
            ("true", f"301 {secure}", "000 ", False),
            ("false", "200 ", None, True),
            ("false", f"301 {secure}", "200 ", True),
            ("false", f"301 {secure}", "502 ", False),
            ("false", f"302 http://{host}/login", None, True),
            ("false", "404 ", None, False),
            ("false", "000 ", None, False),
            ("false", f"301 {secure}", "401 ", False),
        )
        with tempfile.TemporaryDirectory() as directory:
            stub = Path(directory) / "tailscale"
            stub.write_text(
                "#!/bin/sh\n"
                'case "$*" in\n'
                '  *"platform status"*) echo "{}" ;;\n'
                '  *"https://"*) printf "%s" "$STUB_HTTPS"; echo https >> "$STUB_LOG" ;;\n'
                '  *) printf "%s" "$STUB_HTTP"; echo http >> "$STUB_LOG" ;;\n'
                "esac\n",
                encoding="utf-8",
            )
            stub.chmod(0o755)
            for closed, plain, secured, passes in cases:
                log = Path(directory) / "log"
                log.write_text("", encoding="utf-8")
                result = subprocess.run(
                    ["bash", "-e", "-o", "pipefail", "-c", script],
                    env={
                        **os.environ,
                        "PATH": f"{directory}:{os.environ['PATH']}",
                        "STUB_HTTP": plain,
                        "STUB_HTTPS": secured or "999 ",
                        "STUB_LOG": str(log),
                        "HEALTHCHECK_PROTECTED": closed,
                        "HEALTHCHECK_HOST": host,
                        "HEALTHCHECK_PATH": path,
                        "PROJECT": "example",
                        "ENVIRONMENT": "production",
                        "TARGET_HOST": "platform-host-1",
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                )
                case = (closed, plain, secured)
                self.assertEqual(result.returncode == 0, passes, (case, result.stderr))
                asked = log.read_text(encoding="utf-8").split()
                self.assertEqual("https" in asked, secured is not None, case)

    def test_the_action_hands_the_answer_over(self) -> None:
        self.assertIn("steps.prepare.outputs.healthcheck_protected", self.action)
        self.assertIn("steps.bundle.outputs.healthcheck_protected", self.workflow)


if __name__ == "__main__":
    unittest.main()
