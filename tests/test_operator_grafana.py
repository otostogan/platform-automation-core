import io
import json
import socket
import stat
import tempfile
import unittest
import urllib.error
from pathlib import Path

from platform_automation.operator.grafana import (
    GrafanaError,
    SERVICE_ACCOUNT,
    address_path,
    announce,
    free_local_port,
    issue_read_token,
    read_password,
    reading_commands,
    token_path,
    withdraw,
    write_private,
)


class FakeGrafana:
    """Answers the service account API; records what was asked."""

    def __init__(self, accounts=None, status=None) -> None:
        self.accounts = list(accounts or [])
        self.status = status
        self.requests = []

    def __call__(self, request, timeout=None):
        body = json.loads(request.data) if request.data else None
        self.requests.append((request.get_method(), request.full_url, body))
        self.headers = dict(request.header_items())
        if self.status is not None:
            raise urllib.error.HTTPError(
                request.full_url, self.status, "refused", None, io.BytesIO(b"")
            )
        path = request.full_url.split("://", 1)[1].split("/", 1)[1]
        if path.startswith("api/serviceaccounts/search"):
            answer = {"serviceAccounts": self.accounts}
        elif path == "api/serviceaccounts":
            answer = {"id": 7, "name": body["name"], "role": body["role"]}
        elif path.endswith("/tokens"):
            answer = {"id": 1, "name": body["name"], "key": "glsa_synthetic"}
        else:
            raise AssertionError(path)
        return io.BytesIO(json.dumps(answer).encode("utf-8"))


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def opener_for(fake):
    def opener(request, timeout=None):
        return Response(fake(request, timeout).getvalue())

    return opener


class FreeLocalPortTest(unittest.TestCase):
    def test_the_preferred_port_when_nobody_holds_it(self) -> None:
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        free = probe.getsockname()[1]
        probe.close()

        self.assertEqual(free_local_port(free), free)

    def test_a_second_tunnel_lands_one_port_further(self) -> None:
        """Two hosts are two Grafanas; the second no longer fails on the first."""
        holder = socket.socket()
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        self.addCleanup(holder.close)
        taken = holder.getsockname()[1]

        found = free_local_port(taken)

        self.assertIsNotNone(found)
        self.assertGreater(found, taken)

    def test_a_full_range_is_said_rather_than_guessed(self) -> None:
        holder = socket.socket()
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        self.addCleanup(holder.close)

        self.assertIsNone(free_local_port(holder.getsockname()[1], attempts=1))


class IssueReadTokenTest(unittest.TestCase):
    def issue(self, fake) -> str:
        return issue_read_token(
            "http://127.0.0.1:13000",
            "admin-password",
            "20260101T000000Z",
            opener=opener_for(fake),
        )

    def test_the_account_is_created_as_a_viewer_on_first_use(self) -> None:
        fake = FakeGrafana()

        self.assertEqual(self.issue(fake), "glsa_synthetic")

        methods = [(method, url.split("/api/")[1]) for method, url, _ in fake.requests]
        self.assertEqual(
            methods,
            [
                ("GET", f"serviceaccounts/search?query={SERVICE_ACCOUNT}"),
                ("POST", "serviceaccounts"),
                ("POST", "serviceaccounts/7/tokens"),
            ],
        )
        self.assertEqual(fake.requests[1][2]["role"], "Viewer")
        token = fake.requests[2][2]
        self.assertEqual(token["name"], f"{SERVICE_ACCOUNT}-20260101T000000Z")
        # a key handed out for a task does not outlive it by years
        self.assertEqual(token["secondsToLive"], 30 * 86400)

    def test_an_existing_account_is_reused(self) -> None:
        fake = FakeGrafana([{"id": 3, "name": SERVICE_ACCOUNT, "role": "Viewer"}])

        self.issue(fake)

        self.assertEqual(len(fake.requests), 2)
        self.assertTrue(fake.requests[1][1].endswith("/api/serviceaccounts/3/tokens"))

    def test_an_account_of_another_name_is_not_taken_for_ours(self) -> None:
        fake = FakeGrafana(
            [{"id": 3, "name": f"{SERVICE_ACCOUNT}-old", "role": "Admin"}]
        )

        self.issue(fake)

        self.assertEqual(fake.requests[1][0:2][0], "POST")
        self.assertTrue(fake.requests[1][1].endswith("/api/serviceaccounts"))

    def test_an_account_widened_by_hand_issues_nothing(self) -> None:
        fake = FakeGrafana([{"id": 3, "name": SERVICE_ACCOUNT, "role": "Admin"}])

        with self.assertRaisesRegex(GrafanaError, "not Viewer"):
            self.issue(fake)
        self.assertEqual(len(fake.requests), 1)

    def test_a_refused_password_is_named(self) -> None:
        with self.assertRaisesRegex(GrafanaError, "refused the admin password"):
            self.issue(FakeGrafana(status=401))

    def test_the_password_travels_in_a_header_not_in_the_address(self) -> None:
        fake = FakeGrafana()

        self.issue(fake)

        for _, url, _ in fake.requests:
            self.assertNotIn("admin-password", url)
        self.assertTrue(fake.headers["Authorization"].startswith("Basic "))


class FilesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.keys = Path(self.temporary.name) / "keys"

    def test_the_token_lies_beside_the_admin_password(self) -> None:
        password = self.keys / "grafana-admin-password"

        self.assertEqual(
            token_path(password, "platform-host-1"),
            self.keys / "platform-host-1-grafana-read.token",
        )
        self.assertEqual(
            address_path(password, "platform-host-1"),
            self.keys / "platform-host-1-grafana.url",
        )

    def test_the_token_file_is_private_even_when_replaced(self) -> None:
        path = self.keys / "platform-host-1-grafana-read.token"
        self.keys.mkdir()
        path.write_text("old\n", encoding="utf-8")
        path.chmod(0o644)

        held = path.open(encoding="utf-8")  # a reader that had the old file open
        self.addCleanup(held.close)

        write_private(path, "glsa_synthetic\n")

        self.assertEqual(path.read_text(encoding="utf-8"), "glsa_synthetic\n")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        # the secret went into a new private file; the readable one never held it
        self.assertEqual(held.read(), "old\n")
        self.assertEqual([item.name for item in self.keys.iterdir()], [path.name])

    def test_closing_one_tunnel_keeps_the_address_of_another(self) -> None:
        path = self.keys / "platform-host-1-grafana.url"
        first, second = "http://127.0.0.1:13000", "http://127.0.0.1:13001"
        alive = {first}

        self.assertTrue(announce(path, first, alive=lambda url: url in alive))
        # a second console, same host: the first tunnel still answers
        self.assertFalse(announce(path, second, alive=lambda url: url in alive))
        withdraw(path, second)
        self.assertEqual(path.read_text(encoding="utf-8").strip(), first)

        withdraw(path, first)
        self.assertFalse(path.exists())

    def test_an_address_left_by_a_dead_tunnel_is_taken_over(self) -> None:
        path = self.keys / "platform-host-1-grafana.url"
        self.keys.mkdir()
        path.write_text("http://127.0.0.1:13000\n", encoding="utf-8")

        self.assertTrue(
            announce(path, "http://127.0.0.1:13001", alive=lambda url: False)
        )
        self.assertEqual(
            path.read_text(encoding="utf-8").strip(), "http://127.0.0.1:13001"
        )

    def test_a_missing_or_empty_password_file_is_said(self) -> None:
        with self.assertRaises(GrafanaError):
            read_password(None)
        with self.assertRaises(GrafanaError):
            read_password(self.keys / "absent")
        self.keys.mkdir()
        (self.keys / "empty").write_text("\n", encoding="utf-8")
        with self.assertRaises(GrafanaError):
            read_password(self.keys / "empty")

    def test_the_commands_read_the_token_and_the_address_from_files(self) -> None:
        text = reading_commands(self.keys / "h.grafana-read.token", self.keys / "h.url")

        # neither the token nor a port is written into what gets pasted around
        self.assertNotIn("glsa_", text)
        self.assertNotIn("13000", text)
        self.assertIn("uid/platform-loki/loki/api/v1/query_range", text)
        self.assertIn("uid/platform-prometheus/api/v1/query", text)
        self.assertIn(f'$(cat "{self.keys / "h.grafana-read.token"}")', text)


if __name__ == "__main__":
    unittest.main()
