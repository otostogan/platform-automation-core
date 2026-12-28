import subprocess
import unittest
from pathlib import Path

from platform_automation.operator.core_update import (
    preselected,
    CoreUpdateError,
    artifact_url,
    host_version,
    install_collection,
    parse_recap,
    parse_runtime_version,
    playbook_command,
    rewrite_pin,
    run_playbook,
    verdict,
)

REQUIREMENTS = """---
collections:
    - name: community.general
      version: "8.6.0"

    - name: >-
          https://github.com/otostogan/platform-automation-core/releases/download/v0.16.0/otostogan-platform-0.16.0.tar.gz
      type: url
"""

RECAP = """
PLAY RECAP *********************************************************************
platform-host-1            : ok=116  changed=1    unreachable=0    failed=0    skipped=15   rescued=0    ignored=0
platform-host-2            : ok=0    changed=0    unreachable=1    failed=0    skipped=0    rescued=0    ignored=0
"""


def completed(stdout="", code=0, stderr=""):
    return subprocess.CompletedProcess([], code, stdout.encode(), stderr.encode())


class PinTest(unittest.TestCase):
    def test_both_halves_of_the_url_move_together(self) -> None:
        text = rewrite_pin(REQUIREMENTS, "v0.16.1")
        self.assertIn("download/v0.16.1/otostogan-platform-0.16.1.tar.gz", text)
        self.assertNotIn("0.16.0", text)
        self.assertIn('version: "8.6.0"', text, "community.general is untouched")

    def test_a_file_without_exactly_one_pin_is_refused(self) -> None:
        with self.assertRaises(CoreUpdateError):
            rewrite_pin("collections: []\n", "v0.16.1")
        with self.assertRaises(CoreUpdateError):
            rewrite_pin(REQUIREMENTS, "0.16.1")

    def test_artifact_url(self) -> None:
        self.assertEqual(
            artifact_url("v0.16.1"),
            "https://github.com/otostogan/platform-automation-core/releases/download/v0.16.1/otostogan-platform-0.16.1.tar.gz",
        )


class HostVersionTest(unittest.TestCase):
    def test_version_is_read_from_the_runtime_file_over_ssh(self) -> None:
        calls = []

        def runner(command, **_):
            calls.append(command)
            return completed('__version__ = "0.16.1"\n')

        found = host_version(
            "platform-host-1.tailnet.example.net", "ops", Path("/k/ops"), runner
        )
        self.assertEqual(found.version, "v0.16.1")
        self.assertIn("-i", calls[0])
        self.assertTrue(any(a.startswith("ops@") for a in calls[0]))
        self.assertIsNone(parse_runtime_version("nothing here"))

    def test_an_unreachable_host_is_reported_not_raised(self) -> None:
        runner = lambda command, **_: completed("", 255, "ssh: connect: no route\n")
        found = host_version("platform-host-1", "ops", None, runner)
        self.assertIsNone(found.version)
        self.assertIn("no route", found.error)


class PreselectionTest(unittest.TestCase):
    def test_hosts_behind_the_target_start_ticked(self) -> None:
        versions = {"a": "v0.20.0", "b": "v0.21.0", "c": None}
        self.assertEqual(preselected(versions, "v0.21.0"), {"a", "c"})

    def test_when_none_is_behind_all_start_ticked(self) -> None:
        # converging again on the same pin: plain Enter must do something
        versions = {"a": "v0.21.0", "b": "v0.21.0"}
        self.assertEqual(preselected(versions, "v0.21.0"), {"a", "b"})
        self.assertEqual(preselected({}, "v0.21.0"), set())


class RecapTest(unittest.TestCase):
    def test_recap_lines_are_parsed_per_host(self) -> None:
        recap = parse_recap(RECAP)
        self.assertEqual(recap["platform-host-1"]["changed"], 1)
        self.assertEqual(recap["platform-host-2"]["unreachable"], 1)
        self.assertEqual(parse_recap("no recap at all"), {})

    def test_verdict_names_the_problem_per_host(self) -> None:
        recap = parse_recap(RECAP)
        self.assertEqual(verdict(recap, ["platform-host-1"], second=False), [])
        self.assertIn(
            "not idempotent", verdict(recap, ["platform-host-1"], second=True)[0]
        )
        self.assertIn(
            "unreachable", verdict(recap, ["platform-host-2"], second=False)[0]
        )
        self.assertIn(
            "no recap line", verdict(recap, ["platform-host-3"], second=False)[0]
        )

    def test_playbook_command_limits_to_the_chosen_hosts(self) -> None:
        command = playbook_command(Path("/infra"), "converge", ["a", "b"])
        self.assertEqual(command[1], "otostogan.platform.converge")
        self.assertEqual(command[-2:], ["--limit", "a,b"])


class RequirementsWithoutGalaxyTest(unittest.TestCase):
    """What the core installs from, and what it tells consumers to install from.

    Galaxy holds none of this code and was unreachable for days; every file
    here names the source repository instead, by a commit and not a tag.
    """

    ROOT = Path(__file__).resolve().parents[1]
    FILES = (
        "requirements.yml",
        "examples/consumer/company-infra/requirements.yml",
        "src/platform_automation/templates/infra/requirements.yml",
    )

    def entries(self, relative: str) -> list:
        import re

        import yaml

        text = (self.ROOT / relative).read_text(encoding="utf-8")
        # the template carries {{tokens}} in a URL; they are still YAML scalars
        document = yaml.safe_load(re.sub(r"\{\{(\w+)\}\}", r"\1", text))
        return document["collections"]

    def test_every_dependency_names_where_it_comes_from(self) -> None:
        for relative in self.FILES:
            for entry in self.entries(relative):
                with self.subTest(file=relative, name=entry["name"]):
                    # a bare namespace.name is a question to Galaxy
                    self.assertIn(entry.get("type"), ("git", "url"), entry)
                    self.assertTrue(entry["name"].startswith("https://github.com/"))

    def test_a_git_dependency_is_pinned_by_commit(self) -> None:
        import re

        seen = set()
        for relative in self.FILES:
            for entry in self.entries(relative):
                if entry.get("type") == "git":
                    self.assertRegex(str(entry["version"]), r"^[0-9a-f]{40}$", relative)
                    seen.add((entry["name"], entry["version"]))
        # one dependency, one commit, the same in all three files
        self.assertEqual(len(seen), 1, seen)

    def test_the_consumer_workflow_installs_dependencies_first(self) -> None:
        workflow = (
            self.ROOT / "examples/consumer/company-infra/.github/workflows/converge.yml"
        ).read_text(encoding="utf-8")

        requirements = workflow.index("--requirement requirements.yml")
        artifact = workflow.index("ansible-galaxy collection install --force")
        self.assertLess(requirements, artifact)


class InstallTest(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile

        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / ".venv/bin").mkdir(parents=True)
        (self.root / ".venv/bin/ansible-galaxy").write_text("#!/bin/sh\n")
        (self.root / ".venv/bin/ansible-playbook").write_text("#!/bin/sh\n")

    def test_galaxy_timeout_falls_back_to_the_artifact_url(self) -> None:
        calls = []

        def runner(command, **_):
            calls.append(command)
            if command[-1].endswith("requirements.yml"):
                return completed(
                    "ERROR! Failed to download collection tar: The read operation timed out\n",
                    1,
                )
            return completed("otostogan.platform:0.16.1 was installed successfully\n")

        used = install_collection(self.root, "v0.16.1", runner)
        self.assertEqual(len(calls), 2)
        self.assertIn("download/v0.16.1/", used)
        # asking for the dependencies of the artifact is asking Galaxy again
        self.assertIn("--no-deps", calls[1])
        self.assertNotIn("--no-deps", calls[0])

    def test_a_galaxy_outage_does_not_stop_the_pin(self) -> None:
        def runner(command, **_):
            if command[-1].endswith("requirements.yml"):
                return completed(
                    "ERROR! Error when finding available api versions from default"
                    " (HTTP Code: 503, Message: Service Unavailable)\n",
                    1,
                )
            return completed("otostogan.platform:0.16.1 was installed successfully\n")

        self.assertIn("--no-deps", install_collection(self.root, "v0.16.1", runner))

    def test_both_attempts_failing_names_the_last_error(self) -> None:
        runner = lambda command, **_: completed("ERROR! nope\n", 1)
        with self.assertRaisesRegex(CoreUpdateError, "nope"):
            install_collection(self.root, "v0.16.1", runner)

    def test_missing_venv_is_named(self) -> None:
        (self.root / ".venv/bin/ansible-galaxy").unlink()
        with self.assertRaisesRegex(CoreUpdateError, "venv"):
            install_collection(self.root, "v0.16.1", lambda command, **_: completed())

    def test_playbook_output_is_streamed_and_kept(self) -> None:
        class Process:
            stdout = iter(
                [
                    "TASK [x]\n",
                    "PLAY RECAP\n",
                    "h : ok=1 changed=0 unreachable=0 failed=0\n",
                ]
            )

            def wait(self):
                return 0

        echoed = []
        code, output = run_playbook(
            self.root,
            playbook_command(self.root, "converge", ["h"]),
            spawn=lambda *a, **k: Process(),
            echo=echoed.append,
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(echoed), 3)
        self.assertEqual(parse_recap(output)["h"]["ok"], 1)
