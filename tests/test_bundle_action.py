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
        self.assertIn("--write-out '%{http_code}'", step)
        self.assertIn('[ "${HEALTHCHECK_PROTECTED}" = "true" ]', step)
        self.assertIn('[ "${status}" != "401" ]', step)

    def test_the_action_hands_the_answer_over(self) -> None:
        self.assertIn("steps.prepare.outputs.healthcheck_protected", self.action)
        self.assertIn("steps.bundle.outputs.healthcheck_protected", self.workflow)


if __name__ == "__main__":
    unittest.main()
