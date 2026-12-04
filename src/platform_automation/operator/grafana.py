"""Reading a host's Grafana from the workstation: a port, and a key to read with.

Grafana publishes nothing on the host, so everything here goes through the
operator's SSH tunnel. Two things an operator kept doing by hand live here:
finding a local port when the usual one is taken — two hosts are two
Grafanas — and handing a tool or a colleague a key that can read logs and
metrics and change nothing.
"""

import base64
import json
import os
import socket
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Optional

SERVICE_ACCOUNT = "platform-read"
TOKEN_DAYS = 30
PORT_ATTEMPTS = 20


class GrafanaError(RuntimeError):
    pass


def free_local_port(preferred: int, attempts: int = PORT_ATTEMPTS) -> Optional[int]:
    """The preferred port, or the next one nobody listens on.

    A second tunnel no longer fails because the first is open; it lands one
    port further and says so. None when the whole range is taken.
    """
    for port in range(preferred, preferred + attempts):
        probe = socket.socket()
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            continue
        finally:
            probe.close()
        return port
    return None


def password_path(root: Path, host) -> Optional[Path]:
    """Where the operator keeps this host's Grafana admin password."""
    from .context import load_yaml
    from .doctor import host_secret_path

    key = "observability_grafana_admin_password_source"
    path = host_secret_path(root, host, key)
    if path is not None:
        return path
    shared = load_yaml(root / "inventory/group_vars/all/local-secrets.yml")
    value = shared.get(key) if isinstance(shared, dict) else None
    return Path(str(value)).expanduser() if value else None


def read_password(path: Optional[Path]) -> str:
    if path is None:
        raise GrafanaError(
            "the inventory names no observability_grafana_admin_password_source"
        )
    try:
        password = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as error:
        raise GrafanaError(f"cannot read {path}") from error
    if not password:
        raise GrafanaError(f"{path} is empty")
    return password


def token_path(password_file: Path, host_name: str) -> Path:
    """Beside the admin password: the directory that already holds this host's secrets."""
    return password_file.parent / f"{host_name}-grafana-read.token"


def address_path(password_file: Path, host_name: str) -> Path:
    """Where an open tunnel says how to reach it; gone when it closes."""
    return password_file.parent / f"{host_name}-grafana.url"


def write_private(path: Path, text: str) -> None:
    """Replace the file with one that was private before the secret went in.

    Opening an existing file keeps the permissions it has, so a token written
    into a file someone left readable is readable while it is written. A new
    file is created private and moved into place instead.
    """
    import tempfile

    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def answers(url: str) -> bool:
    """Whether something listens where an announcement points."""
    try:
        port = int(url.rsplit(":", 1)[1])
    except (IndexError, ValueError):
        return False
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
    except OSError:
        return False
    return True


def announce(path: Path, url: str, alive=answers) -> bool:
    """Say where the open tunnel is; True when the file is now this tunnel's.

    Another console may hold a tunnel to the same host. Its announcement is
    left alone while that tunnel answers, so closing either one never takes
    the address away from the other.
    """
    try:
        current = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        current = ""
    if current and current != url and alive(current):
        return False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(url + "\n", encoding="utf-8")
    except OSError:
        return False
    return True


def withdraw(path: Path, url: str) -> None:
    """Remove the announcement only while it is still this tunnel's."""
    try:
        if path.read_text(encoding="utf-8").strip() == url:
            path.unlink()
    except (OSError, UnicodeDecodeError):
        pass


def call(
    base_url: str,
    password: str,
    method: str,
    path: str,
    body: Optional[dict] = None,
    opener=urllib.request.urlopen,
) -> Any:
    credentials = base64.b64encode(f"admin:{password}".encode("utf-8")).decode("ascii")
    request = urllib.request.Request(
        f"{base_url}{path}",
        method=method,
        data=None if body is None else json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": f"Basic {credentials}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with opener(request, timeout=15) as response:
            return json.loads(response.read().decode("utf-8") or "null")
    except urllib.error.HTTPError as error:
        if error.code == 401:
            raise GrafanaError(
                "Grafana refused the admin password in the file"
            ) from error
        raise GrafanaError(
            f"Grafana answered {error.code} to {method} {path}"
        ) from error
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise GrafanaError(f"Grafana did not answer {method} {path}") from error


def issue_read_token(
    base_url: str,
    password: str,
    stamp: str,
    days: int = TOKEN_DAYS,
    opener=urllib.request.urlopen,
) -> str:
    """A token of the Viewer service account, created on first use.

    Viewer reads dashboards and queries both data sources; it cannot edit,
    administer or reach the host. The token expires on its own, so a key
    handed out for a task does not outlive it by years.
    """
    query = urllib.parse.quote(SERVICE_ACCOUNT)
    found = call(
        base_url,
        password,
        "GET",
        f"/api/serviceaccounts/search?query={query}",
        opener=opener,
    )
    accounts = found.get("serviceAccounts") if isinstance(found, dict) else None
    account = next(
        (
            item
            for item in accounts or []
            if isinstance(item, dict) and item.get("name") == SERVICE_ACCOUNT
        ),
        None,
    )
    if account is None:
        account = call(
            base_url,
            password,
            "POST",
            "/api/serviceaccounts",
            {"name": SERVICE_ACCOUNT, "role": "Viewer", "isDisabled": False},
            opener=opener,
        )
    elif account.get("role") != "Viewer":
        # someone widened it by hand; a key to read must not inherit that
        raise GrafanaError(
            f"the service account {SERVICE_ACCOUNT} is {account.get('role')}, not"
            " Viewer; set it back in Grafana before issuing a token"
        )
    identifier = account.get("id") if isinstance(account, dict) else None
    if not isinstance(identifier, int):
        raise GrafanaError("Grafana returned no service account id")
    created = call(
        base_url,
        password,
        "POST",
        f"/api/serviceaccounts/{identifier}/tokens",
        {"name": f"{SERVICE_ACCOUNT}-{stamp}", "secondsToLive": days * 86400},
        opener=opener,
    )
    key = created.get("key") if isinstance(created, dict) else None
    if not isinstance(key, str) or not key:
        raise GrafanaError("Grafana returned no token")
    return key


def reading_commands(token_file: Path, address_file: Path) -> str:
    """What to hand to whoever reads: both data sources, through the tunnel."""
    token = f'$(cat "{token_file}")'
    base = f'$(cat "{address_file}")'
    return "\n".join(
        [
            "# logs (Loki), the last hour of one service:",
            f'curl -s -H "Authorization: Bearer {token}" --get \\',
            f'  "{base}/api/datasources/proxy/uid/platform-loki/loki/api/v1/query_range" \\',
            '  --data-urlencode \'query={project="<project>",environment="<environment>",service="web"}\' \\',
            '  --data-urlencode "start=$(($(date +%s) - 3600))" --data-urlencode "end=$(date +%s)" \\',
            "  --data-urlencode 'limit=1000'",
            "",
            "# metrics (Prometheus), one instant query:",
            f'curl -s -H "Authorization: Bearer {token}" --get \\',
            f'  "{base}/api/datasources/proxy/uid/platform-prometheus/api/v1/query" \\',
            "  --data-urlencode 'query=platform_database_up'",
        ]
    )
