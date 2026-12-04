"""The interactive front door: ``platform`` with no arguments.

Every choice ends in something that already exists — a host command with
``--json``, a playbook, a ``gh`` dispatch. The command is always printed
before it runs; a choice that is not wired yet prints only the command, so
what the console *would* do is never a guess.
"""

import json
import os
import re
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Optional

from .. import __version__
from ..validate_manifest import (
    DEFAULT_SCHEMA,
    load_json,
    load_yaml,
    resolve_compose_path,
    validate_compose,
    validate_manifest,
)
from .context import Context, detect
from .doctor import diagnose
from .remote import checked_run, run_platform
from .tailnet import read_tailnet

INSTALL_HINT = "pip install 'platform-automation-runtime[operator]'"
HANDBOOK = "docs/handbook.html"

CYAN = "\033[36m"
GREEN = "\033[32m"
RED = "\033[31m"
DIM = "\033[2m"
BOLD = "\033[1m"
RESET = "\033[0m"


class ConsoleUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class Action:
    label: str
    command: str
    run: Optional[Callable[[], int]] = None
    anchor: str = ""
    remote: bool = False


def explain_host_error(error: str, core_pin: Optional[str]) -> Optional[str]:
    """Turn a refusal the host printed into the fact behind it, when we know it."""
    if "invalid choice:" in error and "argument command" in error:
        pinned = f"; the infrastructure pins {core_pin}" if core_pin else ""
        return (
            f"the host runs a core older than this console ({__version__}) and "
            f"does not have that command yet{pinned}. Move the pin and converge."
        )
    if "Permission denied (publickey" in error:
        return "the host did not accept your SSH key; check the inventory key path with: platform doctor"
    if "Could not resolve hostname" in error:
        return "MagicDNS did not resolve the name; check Tailscale on this machine with: platform doctor"
    return None


def tailnet_gate(tailnet) -> Optional[str]:
    """What stops a remote action before ssh is even tried; None when nothing does."""
    if not tailnet.available:
        return f"Tailscale is not available here: {tailnet.error}"
    if tailnet.backend_state != "Running":
        return (
            f"Tailscale on this machine is {tailnet.backend_state}; MagicDNS names "
            "do not resolve until it runs. Start it (`tailscale up`) and retry."
        )
    return None


def load_prompts():
    """Import the prompt toolkit lazily: hosts install the wheel without it."""
    try:
        import questionary
        from questionary import Style
    except ImportError as error:
        raise ConsoleUnavailable(
            "interactive prompts need the operator extra: " + INSTALL_HINT
        ) from error

    style = Style(
        [
            ("qmark", "fg:cyan bold"),
            ("question", "bold"),
            ("answer", "fg:cyan bold"),
            ("pointer", "fg:cyan bold"),
            ("highlighted", "fg:cyan bold"),
            ("selected", "fg:cyan"),
            ("instruction", "fg:#888888"),
        ]
    )
    return questionary, style


# ------------------------------------------------------------------ rendering


def banner(context: Context, stream=sys.stdout) -> None:
    where = {
        "host": "on a platform host",
        "infra": "infrastructure repository",
        "app": "application repository",
        "nowhere": "no repository here",
    }[context.kind]

    print(f"{BOLD}platform{RESET} {DIM}{__version__}{RESET} · {where}", file=stream)

    if context.kind == "infra":
        names = ", ".join(host.name for host in context.hosts) or "no hosts yet"
        pin = context.core_pin or "no core pin"
        print(f"{DIM}{context.root} · {names} · core {pin}{RESET}", file=stream)
    elif context.kind == "app":
        scopes = ", ".join(f"{s.project}/{s.environment}" for s in context.environments)
        target = (
            ", ".join(
                (
                    f"{'/'.join(names)} → {host}"
                    if len(context.hosts_in_use()) > 1
                    else host
                )
                for host, names in context.hosts_in_use()
                if host
            )
            or "target host unknown"
        )
        pin = context.core_pin or "no core pin"
        print(
            f"{DIM}{context.root} · {scopes} · {target} · core {pin}{RESET}",
            file=stream,
        )
    elif context.kind == "nowhere":
        print(f"{DIM}{context.root}{RESET}", file=stream)

    print(file=stream)


def render_status(document: dict) -> str:
    """The same facts ``platform status`` prints, arranged for a glance."""
    lines = [
        f"{BOLD}{document.get('project')}/{document.get('environment')}{RESET}  "
        f"{DIM}{document.get('release_count', 0)} release record(s){RESET}"
    ]

    retired = document.get("retired")
    if retired:
        lines.append(
            f"  {DIM}RETIRED {retired.get('retired_at', '')[:16]} · last {retired.get('last_release_tag')}"
            f" · stopped, domains released, data kept — revive with Deploy{RESET}"
        )
    current = document.get("current")
    if not current:
        lines.append("  current release: none")
    else:
        health = (current.get("healthcheck") or {}).get("status")
        migration = (current.get("migration") or {}).get("status")
        lines.append(
            f"  current release: {current.get('release_tag')}  "
            f"status={current.get('status')}  healthcheck={health}  migration={migration}"
        )

    backups = document.get("backups")
    if backups:
        lines.append(
            f"  backups: {backups.get('count', 0)}  latest={backups.get('latest') or 'none'}"
        )
        window = backups.get("loss_window") or {}
        if window.get("overdue"):
            lines.append(
                f"  {RED}loss window: unknown — the schedule has stopped producing dumps{RESET}"
            )
        elif window.get("newest_age_minutes") is not None:
            lines.append(
                f"  loss window now: up to {window['newest_age_minutes']} minute(s)"
            )
        verified = backups.get("last_verified")
        if verified:
            lines.append(
                f"  last proven restorable: {verified.get('outcome')} on {verified.get('stamp')}"
            )
        else:
            lines.append("  last proven restorable: never")
        offsite = backups.get("offsite") or {}
        if offsite.get("state"):
            lines.append(f"  offsite: {offsite['state']}")

    return "\n".join(lines)


def render_projects(document: dict) -> str:
    entries = document.get("projects") or []
    if not entries:
        return "No projects on this host"

    lines = [
        f"{'PROJECT':<24} {'ENV':<11} {'RELEASE':<22} {'STATUS':<11} {'HEALTH':<10} RECORDS"
    ]
    for entry in entries:
        shown = entry.get("current") or entry.get("latest")
        release = shown["release_tag"] if shown else "-"
        status = (
            "retired"
            if entry.get("retired")
            else (shown["status"] if shown else "none")
        )
        health = shown.get("healthcheck", "-") if shown else "-"
        healthy = status == "deployed" and health == "succeeded"
        colour = (
            GREEN if healthy else (DIM if status == "retired" or not shown else RED)
        )
        lines.append(
            f"{entry['project']:<24} {entry['environment']:<11} {release:<22} "
            f"{colour}{status:<11}{RESET} {health:<10} {entry.get('release_count', 0)}"
        )
    return "\n".join(lines)


def human_size(value) -> str:
    """Bytes as an operator reads them: 810 KB, 1.2 MB, 3.4 GB; a dash when unknown."""
    if not isinstance(value, int):
        return "-"
    amount = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if amount < 1024 or unit == "TB":
            return (
                f"{int(amount)} {unit}"
                if unit == "B" or amount >= 100
                else f"{amount:.1f} {unit}"
            )
        amount /= 1024
    return f"{amount:.1f} TB"


def render_backups(document: dict) -> str:
    entries = document.get("backups") or []
    if not entries:
        return f"No backups for {document.get('project')}/{document.get('environment')}"

    from ..backup_runtime import taken_at

    # TAKEN is this machine's clock, not the host's: the stamp is UTC and
    # the operator reads it where they sit.
    lines = [
        f"{'STAMP':<18} {'TAKEN (local)':<17} {'AGE':<8} {'REASON':<14} {'SIZE':>10}  "
        f"{'RELEASE':<22} {'OFF':<4} VERIFIED"
    ]
    for entry in entries:
        stamp = str(entry.get("stamp", "")).split("-", 1)[0]
        try:
            taken, age = taken_at(str(entry.get("stamp", "")))
        except ValueError:
            taken, age = "-", "-"
        size = human_size(entry.get("bytes"))
        offsite = {None: "n/a", True: "yes", False: "NO"}.get(
            entry.get("offsite"), "n/a"
        )
        lines.append(
            f"{stamp:<18} {taken:<17} {age:<8} {(entry.get('reason') or '-'):<14} {size:>10}  "
            f"{(entry.get('release_tag') or '-'):<22} {offsite:<4} "
            f"{'yes' if entry.get('verified') else ''}"
        )
    return "\n".join(lines)


def render_exports(document: dict) -> str:
    entries = document.get("exports") or []
    if not entries:
        return f"No exports declared for {document.get('project')}/{document.get('environment')}"
    lines = [f"{'EXPORT':<20} {'SCHEDULE':<22} LAST RUN"]
    for entry in entries:
        last = entry.get("last")
        if last is None:
            outcome = "never ran"
        elif last.get("outcome") == "sent":
            outcome = (
                f"{GREEN}sent{RESET} {last.get('sent_at')}  {last.get('rows')} rows"
                f"  → {', '.join(last.get('to') or [])}"
            )
        else:
            outcome = (
                f"{RED}FAILED{RESET} {last.get('started_at')}  {last.get('error')}"
            )
        schedule = (
            entry.get("schedule") if entry.get("declared") else "no longer declared"
        )
        lines.append(f"{entry.get('name', ''):<20} {schedule or '-':<22} {outcome}")
    return "\n".join(lines)


def render_export_result(card: dict) -> str:
    return "\n".join(
        [
            f"{GREEN}export sent{RESET}  {card.get('name')}",
            f"  attachment {card.get('attachment')}  {card.get('rows')} rows",
            f"  to         {', '.join(card.get('to') or [])}",
            f"  release    {card.get('release_tag')}",
        ]
    )


def export_action(context: Context, scope, prompts, remote=None) -> Action:
    """Send one declared export now: the way to see a new job work before Monday."""
    remote = remote or run_platform
    ident = ["--project", scope.project, "--environment", scope.environment]
    target_host = context.target_host

    def run() -> int:
        questionary, style = prompts
        if not target_host:
            print(f"{RED}deploy.yml names no target_host{RESET}")
            return 1
        listing = remote(target_host, "ops", ["exports", *ident])
        if not listing.ok:
            return report_failure(listing.error, context.core_pin)
        jobs = [e for e in listing.document.get("exports") or [] if e.get("declared")]
        if not jobs:
            print(
                "The serving release declares no exports; add an `exports` block to"
                " the manifest and deploy."
            )
            return 1
        job = choose(
            questionary,
            style,
            "Export",
            jobs,
            lambda e: f"{e['name']}  ({e.get('schedule')})  → {', '.join(e.get('to') or [])}",
        )
        arguments = ["export", *ident, "--name", job["name"]]
        shown = f"ssh ops@{target_host} 'sudo -n platform {' '.join(arguments)} --json'"
        print(f"{DIM}→ {shown}{RESET}")
        result = remote(target_host, "ops", arguments, timeout=900)
        if not result.ok:
            return report_failure(result.error, context.core_pin)
        print(render_export_result(result.document))
        return 0

    return Action(
        "Exports: send one now",
        f"platform export {' '.join(ident)} --name …",
        run,
        "#/ref-cli-export",
        remote=True,
    )


def render_backup_result(document: dict) -> str:
    lines = [
        f"{GREEN}dump written{RESET}  {document.get('path')}",
        f"  size       {document.get('bytes')} bytes",
        f"  release    {document.get('release_tag') or document.get('release_id')}",
        f"  removed by retention  {len(document.get('removed_backups') or [])}",
    ]
    for warning in document.get("warnings") or []:
        lines.append(f"  warning    {warning}")
    offsite = document.get("offsite") or {}
    state = offsite.get("state")
    if state == "not-configured":
        lines.append("  offsite    not configured; the dump stays on this host")
    elif state == "failed":
        lines.append(f"  {RED}offsite    FAILED — {offsite.get('error')}{RESET}")
    elif state:
        lines.append(
            f"  offsite    {len(offsite.get('uploaded') or [])} object(s) uploaded"
        )
    return "\n".join(lines)


def render_verification(document: dict) -> str:
    colour = GREEN if document.get("outcome") == "succeeded" else RED
    stamp = str(document.get("stamp", "")).split("-", 1)[0]
    return "\n".join(
        [
            f"{colour}restore {document.get('outcome')}{RESET}  dump {stamp}",
            f"  query      {document.get('query')}",
            f"  result     {document.get('result')}",
            f"  verified   {document.get('verified_at')}",
            "  restored into a throwaway container; the live database was not touched",
        ]
    )


# -------------------------------------------------------------------- actions


def report_failure(error: str, core_pin: Optional[str]) -> int:
    print(f"{RED}{error}{RESET}")
    reason = explain_host_error(error, core_pin)
    if reason:
        print(f"  {reason}")
        anchor = "#/flow-core-update" if "older" in reason else "#/flow-incidents"
        print(f"{DIM}  handbook: {HANDBOOK}{anchor}{RESET}")
    return 1


def remote_action(
    label: str,
    host: str,
    user: str,
    arguments: list,
    render,
    anchor: str,
    identity=None,
    core_pin=None,
    timeout: Optional[int] = None,
) -> Action:
    shown = f"ssh {user}@{host} 'sudo -n platform {' '.join(arguments)} --json'"
    patience = {} if timeout is None else {"timeout": timeout}

    def run() -> int:
        result = run_platform(host, user, arguments, identity=identity, **patience)
        if not result.ok:
            return report_failure(result.error, core_pin)
        print(render(result.document))
        return 0

    return Action(label, shown, run, anchor, remote=True)


def validate_action(root: Path, manifest_path: Path) -> Action:
    def run() -> int:
        document = load_yaml(root / manifest_path)
        errors = validate_manifest(document, load_json(DEFAULT_SCHEMA))
        if not errors:
            compose = load_yaml(resolve_compose_path(root, document["compose_file"]))
            errors = validate_compose(document, compose)
        if not errors:
            from ..observability_bundle import local_errors

            errors = local_errors(root, document)
        if errors:
            print(f"{RED}invalid application contract: {manifest_path}{RESET}")
            for error in errors:
                print(f"  - {error}")
            return 1
        print(f"{GREEN}valid application contract: {manifest_path}{RESET}")
        return 0

    return Action(
        "Validate manifest and Compose",
        f"platform-validate-manifest {manifest_path}",
        run,
        "#/ref-manifest",
    )


def host_connection(host) -> tuple:
    user = host.user or "ops"
    address = host.address or host.name
    identity = Path(host.key_file).expanduser() if host.key_file else None
    return address, user, identity


def fetch_scopes(host, core_pin=None) -> list:
    """Ask the host which projects it holds; an empty answer is not an error."""
    address, user, identity = host_connection(host)
    result = run_platform(address, user, ["projects"], identity=identity)
    if not result.ok:
        report_failure(result.error, core_pin)
        return []
    return [
        (entry["project"], entry["environment"])
        for entry in result.document.get("projects") or []
    ]


def scoped_action(
    host, prompts, label, verb, render, anchor, core_pin=None, timeout=None
) -> Action:
    """A host action that first asks which project and environment it is about."""
    address, user, identity = host_connection(host)
    questionary, style = prompts
    patience = {} if timeout is None else {"timeout": timeout}

    def run() -> int:
        scopes = fetch_scopes(host, core_pin)
        if not scopes:
            print("The host reports no projects; nothing to select.")
            return 1
        project, environment = choose(
            questionary, style, "Project", scopes, lambda s: f"{s[0]}/{s[1]}"
        )
        arguments = [verb, "--project", project, "--environment", environment]
        shown = f"ssh {user}@{address} 'sudo -n platform {' '.join(arguments)} --json'"
        print(f"{DIM}→ running:{RESET}  {shown}")
        result = run_platform(address, user, arguments, identity=identity, **patience)
        if not result.ok:
            return report_failure(result.error, core_pin)
        print(render(result.document))
        return 0

    shown = f"ssh {user}@{address} 'sudo -n platform {verb} --project … --environment … --json'"
    return Action(label, shown, run, anchor, remote=True)


# A dump or a restore of a real database outlasts the default patience. The
# host allows thirty minutes to decrypt and an hour to restore; giving up
# before the host does would report a failure while a restore is still
# rewriting the live database.
BACKUP_TIMEOUT_SECONDS = 7200


def converge_hosts(root: Path, hosts: list, confirm=None, play=None) -> int:
    """Converge twice, then readiness; the second pass must change nothing.

    ``confirm`` is asked once, after the first command is shown and before
    anything runs. Returns 0, 1 on a failure, 130 when declined.
    """
    from .core_update import (
        CoreUpdateError,
        parse_recap,
        playbook_command,
        run_playbook,
        verdict,
    )

    try:
        for attempt in (1, 2):
            command = playbook_command(root, "converge", hosts)
            print()
            print(f"{DIM}→ converge #{attempt}: {' '.join(command)}{RESET}")
            if attempt == 1 and confirm is not None and not confirm():
                print("cancelled before converge")
                return 130
            code, output = (play or run_playbook)(root, command)
            problems = verdict(parse_recap(output), hosts, second=(attempt == 2))
            if code != 0 or problems:
                print()
                for problem in problems or [f"ansible-playbook exited {code}"]:
                    print(f"{RED}{problem}{RESET}")
                print(f"{DIM}  handbook: {HANDBOOK}#/flow-core-update{RESET}")
                return 1
            print(f"{GREEN}converge #{attempt}: clean{RESET}")
        return check_readiness(root, hosts, play)
    except CoreUpdateError as error:
        print(f"{RED}{error}{RESET}")
        return 1


def check_readiness(root: Path, hosts: list, play=None) -> int:
    from .core_update import (
        CoreUpdateError,
        parse_recap,
        playbook_command,
        run_playbook,
        verdict,
    )

    command = playbook_command(root, "readiness", hosts)
    print()
    print(f"{DIM}→ readiness: {' '.join(command)}{RESET}")
    try:
        code, output = (play or run_playbook)(root, command)
    except CoreUpdateError as error:
        print(f"{RED}{error}{RESET}")
        return 1
    problems = verdict(parse_recap(output), hosts, second=False)
    if code != 0 or problems:
        for problem in problems or [f"ansible-playbook exited {code}"]:
            print(f"{RED}{problem}{RESET}")
        return 1
    print(f"{GREEN}readiness: passed{RESET}")
    return 0


def converge_action(context: Context, host, prompts) -> Action:
    questionary, style = prompts

    def run() -> int:
        code = converge_hosts(
            context.root,
            [host.name],
            confirm=lambda: questionary.confirm(
                f"Run converge twice on {host.name}?", default=True, style=style
            ).ask(),
        )
        if code == 0:
            print()
            print(
                f"{GREEN}{host.name}: second converge changed nothing, readiness passed{RESET}"
            )
        return code

    return Action(
        "Converge (twice)",
        f".venv/bin/ansible-playbook otostogan.platform.converge --inventory inventory/hosts.yml --limit {host.name}",
        run,
        "#/flow-core-update",
        remote=True,
    )


def bootstrap_action(
    context: Context, host, prompts, runner=None, play=None, sleeper=None
) -> Action:
    """A new host, from the provider's SSH to a converged member of the tailnet.

    The handbook's steps 8–12 in its order: bootstrap over the public
    address, prove ``ops`` over the tailnet, preflight, converge twice,
    readiness. Each step stops the run; none is skipped.
    """
    from . import bootstrap
    from .core_update import (
        CoreUpdateError,
        parse_recap,
        playbook_command,
        run_playbook,
        verdict,
    )

    address, user, identity = host_connection(host)
    root = context.root
    runner = runner or checked_run
    play = play or run_playbook
    sleeper = sleeper or time.sleep

    def playbook(name: str, inventory: str) -> int:
        command = playbook_command(root, name, [host.name], inventory=inventory)
        print()
        print(f"{DIM}→ {name}: {' '.join(command)}{RESET}")
        try:
            code, output = play(root, command)
        except CoreUpdateError as error:
            print(f"{RED}{error}{RESET}")
            return 1
        problems = verdict(parse_recap(output), [host.name], second=False)
        if code != 0 or problems:
            print()
            for problem in problems or [f"ansible-playbook exited {code}"]:
                print(f"{RED}{problem}{RESET}")
            print(f"{DIM}  handbook: {HANDBOOK}#/flow-new-host{RESET}")
            return 1
        print(f"{GREEN}{name}: clean{RESET}")
        return 0

    def run() -> int:
        questionary, style = prompts
        handover = bootstrap.handover_probe(address, user, identity)

        entry = bootstrap.bootstrap_entry(root, host.name)
        if entry is None:
            print(f"{RED}{host.name} is not in {bootstrap.BOOTSTRAP_INVENTORY}{RESET}")
            print(f"{DIM}  add it with: platform new host{RESET}")
            return 1

        print(f"{DIM}→ {bootstrap.shown(handover)}{RESET}")
        already, _ = bootstrap.wait_for_handover(handover, runner, sleeper, attempts=1)
        if already:
            print(
                f"{host.name} already answers as {user} over the tailnet;"
                " bootstrap is behind it."
            )
            if not questionary.confirm(
                "Continue from preflight: converge twice and readiness?",
                default=True,
                style=style,
            ).ask():
                print("cancelled — nothing changed on the host")
                return 130
        else:
            state, key_path = bootstrap.auth_key_state(root)
            if state == "symlink":
                print(
                    f"{RED}{key_path} is a symbolic link; the tailnet auth key must be"
                    f" a regular file{RESET}"
                )
                print(f"{DIM}  handbook: {HANDBOOK}#/flow-new-host{RESET}")
                return 1
            if state == "missing-file":
                print(f"{RED}the tailnet auth key is not at {key_path}{RESET}")
                print(
                    f"{DIM}  a one-off key for tag:server-platform, mode 0600 —"
                    f" handbook: {HANDBOOK}#/flow-new-host{RESET}"
                )
                return 1
            if state == "not-configured":
                print(
                    f"{RED}{bootstrap.AUTH_KEY} is not set in {bootstrap.SHARED_SECRETS}{RESET}"
                )
                print(
                    "  Without it someone has to run tailscale up on the host by hand,"
                    " and the console"
                )
                print(
                    f"  cannot finish the run. {DIM}handbook: {HANDBOOK}#/flow-new-host{RESET}"
                )
                return 1

            probe = bootstrap.root_probe(entry)
            print(f"{DIM}→ {bootstrap.shown(probe)}{RESET}")
            reachable, reason = bootstrap.answers(probe, runner)
            if not reachable:
                print(
                    f"{RED}{entry.user}@{entry.address} does not let this key in: {reason}{RESET}"
                )
                print(
                    f"{DIM}  install the ops public key for {entry.user} first —"
                    f" handbook: {HANDBOOK}#/flow-new-host{RESET}"
                )
                return 1

            print()
            print(f"{BOLD}Bootstrap {host.name} at {entry.address}:{RESET}")
            print(
                "  1. bootstrap over the provider's SSH: users ops and deploy, Tailscale"
            )
            print(f"  2. prove {user}@{address} over the tailnet")
            print("  3. preflight, converge twice, readiness")
            print(
                "  Convergence closes public SSH. Keep the provider's console open"
                " until readiness passes."
            )
            if not questionary.confirm("Start?", default=False, style=style).ask():
                print("cancelled — nothing changed on the host")
                return 130

            if playbook("bootstrap", bootstrap.BOOTSTRAP_INVENTORY) != 0:
                return 1

            print()
            print(f"{DIM}→ {bootstrap.shown(handover)}{RESET}")
            joined, detail = bootstrap.wait_for_handover(handover, runner, sleeper)
            if not joined:
                print(
                    f"{RED}{user}@{address} is not reachable over the tailnet: {detail}{RESET}"
                )
                print(
                    "  Nothing further was run: convergence would close the public SSH"
                    " you still have."
                )
                print(f"{DIM}  handbook: {HANDBOOK}#/flow-new-host{RESET}")
                return 1
            print(
                f"{GREEN}handover: {user} over the tailnet, sudo and a tailnet address{RESET}"
            )

        if playbook("preflight", "inventory/hosts.yml") != 0:
            return 1
        code = converge_hosts(root, [host.name], play=play)
        if code != 0:
            return code
        print()
        print(
            f"{GREEN}{host.name}: bootstrapped, second converge changed nothing,"
            f" readiness passed{RESET}"
        )
        print(
            "Next: reboot the host once and run Readiness again — the handbook's"
            " reboot acceptance."
        )
        print("      Then commit both inventories and docs/RECIPIENTS.md.")
        return 0

    return Action(
        "Bootstrap: first run on a new host",
        f".venv/bin/ansible-playbook otostogan.platform.bootstrap --inventory inventory/bootstrap.yml --limit {host.name}",
        run,
        "#/flow-new-host",
        # The first step goes over the public address, but the run cannot end
        # without this workstation on the tailnet — and a stopped client here
        # would read as "a new host" and spend the one-off key for nothing.
        remote=True,
    )


def readiness_action(context: Context, host) -> Action:
    return Action(
        "Readiness",
        f".venv/bin/ansible-playbook otostogan.platform.readiness --inventory inventory/hosts.yml --limit {host.name}",
        lambda: check_readiness(context.root, [host.name]),
        "#/flow-new-host",
        remote=True,
    )


def host_actions(context: Context, host, prompts=None) -> list:
    address, user, identity = host_connection(host)
    ssh = f"ssh {user}@{address}"
    actions = [
        remote_action(
            "Status of every project",
            address,
            user,
            ["projects"],
            render_projects,
            "#/ref-cli",
            identity,
            core_pin=context.core_pin,
        ),
    ]
    if prompts is not None:
        actions += [
            scoped_action(
                host,
                prompts,
                "Project: status",
                "status",
                render_status,
                "#/flow-deploy",
            ),
            scoped_action(
                host,
                prompts,
                "Project: backups",
                "backups",
                render_backups,
                "#/flow-backups",
            ),
        ]
    if prompts is not None:
        actions.append(logs_action(context, address, user, identity, prompts))
        actions.append(grafana_action(context, host, prompts))
        actions.append(grafana_token_action(context, host, prompts))
        actions.append(alerts_action(context, host, prompts))
    if prompts is not None:
        actions += [
            scoped_action(
                host,
                prompts,
                "Backups: take one now",
                "backup",
                render_backup_result,
                "#/flow-backups",
                timeout=BACKUP_TIMEOUT_SECONDS,
            ),
            scoped_action(
                host,
                prompts,
                "Backups: prove restorable",
                "verify-backup",
                render_verification,
                "#/flow-backups",
                timeout=BACKUP_TIMEOUT_SECONDS,
            ),
            converge_action(context, host, prompts),
            readiness_action(context, host),
            bootstrap_action(context, host, prompts),
        ]
        return actions
    actions += [
        Action(
            "Backups: take one now",
            f"{ssh} 'sudo -n platform backup --project <p> --environment <e> --json'",
            None,
            "#/flow-backups",
        ),
        Action(
            "Backups: prove restorable",
            f"{ssh} 'sudo -n platform verify-backup --project <p> --environment <e> --json'",
            None,
            "#/flow-backups",
        ),
        Action(
            "Converge (twice)",
            ".venv/bin/ansible-playbook otostogan.platform.converge --inventory inventory/hosts.yml",
            None,
            "#/flow-new-host",
        ),
        Action(
            "Readiness",
            ".venv/bin/ansible-playbook otostogan.platform.readiness --inventory inventory/hosts.yml",
            None,
            "#/flow-new-host",
        ),
    ]
    return actions


def deploy_command(dispatch_inputs: tuple, environment: str) -> str:
    """The dispatch the application's own workflow declares, input by input.

    Workflows differ — one takes ``environment`` and ``ref``, another takes an
    image reference and a release tag — so the names come from the file, and
    only the environment is filled in when the workflow asks for one.
    """
    if not dispatch_inputs:
        return "gh workflow run deploy.yml  (deploy.yml declares no workflow_dispatch inputs)"
    parts = ["gh", "workflow", "run", "deploy.yml"]
    for name in dispatch_inputs:
        value = environment if name == "environment" else f"<{name}>"
        parts += ["-f", f"{name}={value}"]
    return " ".join(parts)


def deploy_action(
    context: Context, scope, prompts, preset_ref: Optional[str] = None
) -> Action:
    """Dispatch the application's Deploy workflow and watch the run it started."""
    from .deploy import (
        DeployError,
        current_branch,
        default_label,
        dispatch,
        dispatch_arguments,
        find_run,
        latest_release,
        list_run_ids,
        redeploy_label,
        release_tags,
        serving_release_tag,
        tag_prefix,
        watch,
    )

    root = context.root
    ident = ["--project", scope.project, "--environment", scope.environment]

    def run() -> int:
        questionary, style = prompts
        text, select = make_prompts(questionary, style)
        from .wizard import BACK, CANCEL

        branch = current_branch(root)
        inputs = context.dispatch_inputs
        if not inputs:
            print(
                f"{RED}deploy.yml declares no workflow_dispatch inputs; nothing to dispatch{RESET}"
            )
            return 1

        ref = preset_ref or ""
        if "ref" in inputs and preset_ref is None:
            tags = release_tags(root)
            LATEST, OTHER = "latest release", "another ref…"
            chosen = select(
                "What to deploy",
                [LATEST, *tags, OTHER],
                lambda v: {
                    LATEST: "latest release (ref left empty)",
                    OTHER: "type a tag, branch or commit",
                }.get(v, v),
            )
            if chosen in (BACK, CANCEL):
                print("cancelled — nothing dispatched")
                return 130
            if chosen == OTHER:
                chosen = text("Ref", "", lambda v: bool(v.strip()) or "required")
                if chosen in (BACK, CANCEL):
                    print("cancelled — nothing dispatched")
                    return 130
            ref = "" if chosen == LATEST else chosen.strip()

        if branch:
            answer = text(
                "Run the workflow from branch (the tailnet credential is bound to one)",
                branch,
                lambda v: bool(v.strip()) or "required",
            )
            if answer in (BACK, CANCEL):
                print("cancelled — nothing dispatched")
                return 130
            branch = answer.strip()

        label = ""
        # The host answers a dispatch of the release it already serves with
        # a no-op. Say so before the dispatch, and offer the full flow under
        # a new name — what an operator who just emptied the database wants.
        # An empty ref deploys GitHub's latest release — ask GitHub which, as
        # the workflow does, rather than guess from local tags.
        effective = ref or (latest_release(root) if "ref" in inputs else "") or ""
        expected = (
            default_label(scope.environment, effective, tag_prefix(root))
            if effective
            else None
        )
        if expected and "label" in inputs:
            status = None
            if context.target_host and tailnet_gate(read_tailnet()) is None:
                status = run_platform(context.target_host, "ops", ["status", *ident])
            if status is None or not status.ok:
                # Without the host's answer the operator knows better than
                # the console whether this tag already serves.
                answer = text(
                    f"Label (Enter keeps {expected}; a new one redeploys a release"
                    " that already serves)",
                    "",
                    lambda v: True,
                )
                if answer in (BACK, CANCEL):
                    print("cancelled — nothing dispatched")
                    return 130
                label = answer.strip()
            elif serving_release_tag(status.document) == expected:
                print()
                print(
                    f"{BOLD}{effective} is the release serving {scope.environment} now.{RESET}"
                )
                print(
                    f"{DIM}  dispatched as-is the host only refreshes the image and secrets:"
                    f" no migrations, no restart{RESET}"
                )
                again = questionary.confirm(
                    "Run the whole flow again — migrations, seeds, restart — under a new label?",
                    default=False,
                    style=style,
                ).ask()
                if not again:
                    print("cancelled — nothing dispatched")
                    return 130
                label = redeploy_label(scope.environment, effective)
                # The label names this tag; deploy exactly it, not "latest"
                # as GitHub may see it a moment later.
                ref = effective

        arguments = dispatch_arguments(inputs, scope.environment, ref, label, branch)
        print()
        print(f"{DIM}→ gh {' '.join(arguments)}{RESET}")
        if scope.environment == "production":
            typed = questionary.text(
                "This is production. Type the environment name to confirm",
                style=style,
            ).ask()
            if typed != "production":
                print("cancelled — nothing dispatched")
                return 130
        elif not questionary.confirm("Dispatch?", default=True, style=style).ask():
            print("cancelled — nothing dispatched")
            return 130

        try:
            known = list_run_ids(root, branch)
            dispatch(root, arguments)
            print(f"{GREEN}dispatched{RESET} — waiting for the run to appear…")
            started = find_run(root, branch, known)
            print(f"{DIM}  {started.url}{RESET}")
            print()
            code = watch(root, started)
        except DeployError as error:
            print(f"{RED}{error}{RESET}")
            return 1

        print()
        if code == 0:
            print(f"{GREEN}deployment succeeded{RESET}")
        else:
            print(
                f"{RED}deployment failed — see the run above; the previous release keeps serving{RESET}"
            )
            print(f"{DIM}  handbook: {HANDBOOK}#/flow-incidents{RESET}")
        if context.target_host:
            status = remote_action(
                "Status on the host",
                context.target_host,
                "ops",
                ["status", *ident],
                render_status,
                "#/flow-deploy",
                core_pin=context.core_pin,
            )
            print()
            print(f"{DIM}→ {status.command}{RESET}")
            status.run()
        return code

    return Action(
        "Deploy",
        "gh workflow run deploy.yml … (ref and branch are asked first)",
        run,
        "#/flow-deploy",
    )


def secrets_action(context: Context, environment: str, verb: str) -> Action:
    """push: encrypt .env.<env> into the ciphertext (what the hook does); pull: read it back."""
    argv = [verb, environment]
    label = (
        f"Secrets: push .env.{environment} → ciphertext"
        if verb == "push"
        else f"Secrets: pull ciphertext → .env.{environment} (needs a key)"
    )

    def run() -> int:
        return run_secrets(context, argv)

    return Action(label, f"platform secrets {' '.join(argv)}", run, "#/flow-new-app")


def rollback_action(context: Context, scope, prompts) -> Action:
    """Two routes, one gate: the target is chosen by the ledger's own rules."""
    from .rollback import (
        blocked_by_deploying,
        current_tag,
        eligible_targets,
        migrations_between,
        version_of,
    )
    from .deploy import tag_prefix

    ident = ["--project", scope.project, "--environment", scope.environment]
    target_host = context.target_host

    def run() -> int:
        questionary, style = prompts
        text, select = make_prompts(questionary, style)
        from .wizard import BACK, CANCEL

        if not target_host:
            print(
                f"{RED}deploy.yml names no target_host; the ledger cannot be read{RESET}"
            )
            return 1
        print(f"{DIM}→ reading the release history from {target_host}{RESET}")
        result = run_platform(target_host, "ops", ["status", *ident])
        if not result.ok:
            return report_failure(result.error, context.core_pin)
        document = result.document
        if document.get("retired"):
            print(
                f"{RED}this application is retired on the host; Deploy revives it{RESET}"
            )
            return 1
        if blocked_by_deploying(document):
            print(
                f"{RED}a release is still deploying: its migration outcome is unknown,"
                f" and a rollback on top could seal a data loss{RESET}"
            )
            print(f"{DIM}  handbook: {HANDBOOK}#/flow-incidents{RESET}")
            return 1
        targets = eligible_targets(document)
        if not targets:
            print(
                "nothing to roll back to: no earlier release with a successful"
                " deployment and a passed healthcheck"
            )
            return 1

        print(f"  current: {current_tag(document) or 'none'}")
        chosen = select(
            "Roll back to",
            targets,
            lambda t: f"{t.release_tag:<28} {t.updated_at[:16]}"
            + ("  migrated" if t.migration == "succeeded" else ""),
        )
        if chosen in (BACK, CANCEL):
            print("cancelled")
            return 130

        migrated = migrations_between(document, chosen.release_tag)
        print()
        print(f"{BOLD}A rollback moves the application, not the data.{RESET}")
        if migrated:
            print(
                f"{RED}{len(migrated)} release(s) after {chosen.release_tag} ran a"
                f" migration: {', '.join(migrated)}.{RESET}"
            )
            print(
                "  The schema stays where those migrations left it; the older code"
                " may not know it. Restore the pre-migration dump too —"
                " handbook #/flow-backups."
            )
        else:
            print("  No migration ran after that release; a rollback is enough.")
        if not questionary.confirm(
            "Understood — continue?", default=False, style=style
        ).ask():
            print("cancelled")
            return 130

        CI = "Redeploy through GitHub (normal)"
        HOST = "On the host, from its disk (emergency)"
        route = select(
            "How",
            [CI, HOST],
            lambda v: v
            + (
                "  — full build, migrations, healthcheck"
                if v == CI
                else "  — no CI or registry needed"
            ),
        )
        if route in (BACK, CANCEL):
            print("cancelled")
            return 130

        if route == CI:
            version = version_of(chosen.release_tag, tag_prefix(context.root))
            if version is None:
                version = text(
                    f"{chosen.release_tag} carries no version; ref to deploy",
                    "",
                    lambda v: bool(v.strip()) or "required",
                )
                if version in (BACK, CANCEL):
                    print("cancelled")
                    return 130
            print(f"{DIM}→ Deploy with ref={version}{RESET}")
            return deploy_action(context, scope, prompts, preset_ref=version).run()

        arguments = ["rollback", *ident, "--to", chosen.release_tag]
        shown = f"ssh ops@{target_host} 'sudo -n platform {' '.join(arguments)} --json'"
        print(f"{DIM}→ {shown}{RESET}")
        typed = questionary.text(
            f"Type the release tag to confirm ({chosen.release_tag})", style=style
        ).ask()
        if typed != chosen.release_tag:
            print("cancelled — nothing changed on the host")
            return 130
        result = run_platform(target_host, "ops", arguments, timeout=600)
        if not result.ok:
            code = report_failure(result.error, context.core_pin)
            if "registry" in (result.error or "") or "image" in (result.error or ""):
                print(
                    f"{DIM}  the image is no longer on the host: pass registry"
                    f" credentials by hand — handbook #/flow-rollback, step 3{RESET}"
                )
            return code
        print(f"{GREEN}rolled back to {chosen.release_tag}{RESET}")
        status = run_platform(target_host, "ops", ["status", *ident])
        if status.ok:
            print(render_status(status.document))
        return 0

    return Action(
        "Roll back",
        "platform rollback … (target chosen from the ledger)",
        run,
        "#/flow-rollback",
        remote=True,
    )


GRAFANA_PORT = 13000


def grafana_tunnel(host, port: int):
    """Open the tunnel to the host's Grafana; ``(process, None)`` or ``(None, why)``.

    Grafana publishes nothing on the host, so the container's address is
    asked first and the operator's SSH carries the rest.
    """
    import shlex

    from .logs import ssh_command

    address, user, identity = host_connection(host)
    inspect = shlex.join(
        [
            "sudo",
            "-n",
            "docker",
            "inspect",
            "--format",
            "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
            "platform-grafana",
        ]
    )
    print(f"{DIM}→ ssh {user}@{address} '{inspect}'{RESET}")
    found = checked_run(
        ssh_command(address, user, inspect, identity),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        timeout=30,
    )
    container = found.stdout.decode("utf-8", "replace").strip()
    if found.returncode != 0 or not container:
        return None, "not running"
    command = ["ssh", "-N", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes"]
    if identity is not None:
        command += ["-i", str(identity)]
    command += ["-L", f"127.0.0.1:{port}:{container}:3000", f"{user}@{address}"]
    return subprocess.Popen(command, stdin=subprocess.DEVNULL), None


def close_tunnel(tunnel) -> None:
    if tunnel.poll() is None:
        tunnel.terminate()
        try:
            tunnel.wait(timeout=5)
        except subprocess.TimeoutExpired:
            tunnel.kill()


def grafana_not_running(host) -> None:
    print(f"{RED}Grafana is not running on {host.name}{RESET}")
    print(
        f"{DIM}  set observability_enabled: true for the host and converge —"
        f" handbook: {HANDBOOK}#/ref-observability{RESET}"
    )


def grafana_action(context: Context, host, prompts) -> Action:
    """Grafana publishes nothing on the host; the operator's SSH carries it for a while."""
    import select

    from . import grafana

    address, user, _ = host_connection(host)

    def run() -> int:
        port = grafana.free_local_port(GRAFANA_PORT)
        if port is None:
            print(
                f"{RED}127.0.0.1:{GRAFANA_PORT}–{GRAFANA_PORT + grafana.PORT_ATTEMPTS - 1}"
                f" are all busy — close a tunnel first{RESET}"
            )
            return 1
        tunnel, _ = grafana_tunnel(host, port)
        if tunnel is None:
            grafana_not_running(host)
            return 1
        password_file = grafana.password_path(context.root, host)
        # Said in a file while the tunnel is open, so whoever reads with a
        # token finds the port without being told; removed when it closes.
        announced = (
            grafana.address_path(password_file, host.name) if password_file else None
        )
        try:
            if announced is not None:
                try:
                    announced.write_text(f"http://127.0.0.1:{port}\n", encoding="utf-8")
                except OSError:
                    announced = None
            print()
            print(f"{GREEN}Grafana is at http://127.0.0.1:{port}{RESET}")
            if port != GRAFANA_PORT:
                print(
                    f"{DIM}  {GRAFANA_PORT} is taken by another tunnel; this one is on {port}{RESET}"
                )
            print("  user      admin")
            print(
                "  password  "
                + (
                    f"the content of {password_file}"
                    if password_file
                    else "the file named by observability_grafana_admin_password_source"
                )
            )
            print(
                f"{DIM}  nothing is published on the host; this tunnel is the only way in{RESET}"
            )
            print()
            print("Press Enter to close the tunnel.")
            while tunnel.poll() is None:
                ready, _, _ = select.select([sys.stdin], [], [], 1.0)
                if ready:
                    sys.stdin.readline()
                    break
            else:
                print(f"{RED}the ssh tunnel exited (code {tunnel.returncode}){RESET}")
        except KeyboardInterrupt:
            print()
        finally:
            close_tunnel(tunnel)
            if announced is not None:
                announced.unlink(missing_ok=True)
        print(f"{GREEN}tunnel closed{RESET}")
        return 0

    return Action(
        "Grafana: open through a tunnel",
        f"ssh -N -L {GRAFANA_PORT}:<grafana>:3000 {user}@{address}",
        run,
        "#/ref-observability",
        remote=True,
    )


def grafana_token_action(context: Context, host, prompts, opener=None) -> Action:
    """A key that reads logs and metrics and changes nothing, for a tool or a colleague."""
    import socket
    import time
    from datetime import datetime, timezone

    from . import grafana

    address, user, _ = host_connection(host)

    def run() -> int:
        questionary, style = prompts
        password_file = grafana.password_path(context.root, host)
        try:
            password = grafana.read_password(password_file)
        except grafana.GrafanaError as error:
            print(f"{RED}{error}{RESET}")
            return 1
        token_file = grafana.token_path(password_file, host.name)
        address_file = grafana.address_path(password_file, host.name)
        print(
            f"{BOLD}A read-only key to the Grafana of {host.name}:{RESET} the Viewer service"
            f" account {grafana.SERVICE_ACCOUNT}."
        )
        print(
            "  it reads dashboards, logs and metrics; it cannot edit, administer or reach the host."
        )
        print(
            f"  the token expires in {grafana.TOKEN_DAYS} days and is written to {token_file} (mode 0600)."
        )
        if token_file.exists():
            print(
                f"{DIM}  that file holds an earlier token; it is replaced, and the earlier one"
                f" stays valid until it expires{RESET}"
            )
        if not questionary.confirm("Issue it?", default=True, style=style).ask():
            print("cancelled — nothing issued")
            return 130
        port = grafana.free_local_port(GRAFANA_PORT)
        if port is None:
            print(f"{RED}no free local port for the tunnel{RESET}")
            return 1
        tunnel, _ = grafana_tunnel(host, port)
        if tunnel is None:
            grafana_not_running(host)
            return 1
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and tunnel.poll() is None:
                try:
                    socket.create_connection(("127.0.0.1", port), timeout=1).close()
                    break
                except OSError:
                    time.sleep(0.3)
            else:
                print(f"{RED}the tunnel to Grafana did not open{RESET}")
                return 1
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            arguments = {} if opener is None else {"opener": opener}
            token = grafana.issue_read_token(
                f"http://127.0.0.1:{port}", password, stamp, **arguments
            )
        except grafana.GrafanaError as error:
            print(f"{RED}{error}{RESET}")
            return 1
        finally:
            close_tunnel(tunnel)
        grafana.write_private(token_file, token + "\n")
        print()
        print(f"{GREEN}written: {token_file}{RESET}  (mode 0600)")
        print(
            "It works while a tunnel is open — Grafana: open through a tunnel —"
            f" which writes its address to {address_file}."
        )
        print()
        print(grafana.reading_commands(token_file, address_file))
        print()
        print(
            f"{DIM}  to withdraw it: Grafana → Administration → Users and access →"
            f" Service accounts → {grafana.SERVICE_ACCOUNT}{RESET}"
        )
        return 0

    return Action(
        "Grafana: issue a read-only token",
        f"POST /api/serviceaccounts … as admin through ssh -L to {user}@{address}",
        run,
        "#/ref-observability",
        remote=True,
    )


def alerts_action(context: Context, host, prompts, opener=None) -> Action:
    """Ask for the bot and the chat, prove both, then write a file and two lines."""
    from . import alerts
    from .context import load_yaml as read_document

    questionary, style = prompts
    relative = f"inventory/host_vars/{host.name}/local-secrets.yml"
    secrets_path = context.root / relative
    REFRESH, MANUAL = object(), object()

    def ask_token(location: Path) -> Optional[str]:
        """The token to use, or None when the operator backs out."""
        existing = alerts.read_token(location)
        if (
            existing
            and questionary.confirm(
                f"Keep the bot token already in {location}?", default=True, style=style
            ).ask()
        ):
            return existing
        answer = questionary.password(
            "Bot token (Telegram → @BotFather → /newbot)",
            validate=lambda value: alerts.valid_token(value)
            or "a token looks like 123456789:AA… — paste it whole",
            style=style,
        ).ask()
        return answer.strip() if answer else None

    def ask_chat(token: str, current: str) -> Optional[str]:
        while True:
            print(f"{DIM}→ GET {alerts.masked('getUpdates')}{RESET}")
            try:
                chats = alerts.recent_chats(token, opener=opener)
            except alerts.AlertsError as error:
                print(f"{RED}{error}{RESET}")
                chats = []
            if not chats:
                print(
                    "No chat has written to the bot yet. Send it any message — or add it"
                    " to a group and write there — then refresh."
                )
            options = [*chats, REFRESH, MANUAL]
            chosen = choose(
                questionary,
                style,
                "Chat to send alerts to",
                options,
                lambda o: (
                    "↻ Refresh the list"
                    if o is REFRESH
                    else (
                        f"Type a chat id{f' (now {current})' if current else ''}"
                        if o is MANUAL
                        else f"{o.title}  ({o.kind} {o.id})"
                    )
                ),
            )
            if chosen is REFRESH:
                continue
            if chosen is not MANUAL:
                return chosen.id
            answer = questionary.text(
                "Chat id",
                default=current,
                validate=lambda value: alerts.valid_chat(value)
                or "a number; a group's id is negative",
                style=style,
            ).ask()
            return answer.strip() if answer else None

    def run() -> int:
        document = read_document(secrets_path)  # None when missing or broken
        location = alerts.token_location(document)
        if location is None:
            location = questionary.text(
                "Where to keep the bot token (a file outside any repository)",
                validate=lambda value: bool(value.strip()) or "a path is required",
                style=style,
            ).ask()
            if not location:
                print("cancelled — nothing written")
                return 130
            location = location.strip()
        token_path = Path(location).expanduser()
        current = (
            str(document.get(alerts.CHAT_KEY) or "")
            if isinstance(document, dict)
            else ""
        )

        token = ask_token(token_path)
        if token is None:
            print("cancelled — nothing written")
            return 130
        try:
            print(f"{DIM}→ GET {alerts.masked('getMe')}{RESET}")
            name = alerts.bot_name(token, opener=opener)
        except alerts.AlertsError as error:
            print(f"{RED}{error}{RESET}")
            return 1
        print(f"{GREEN}bot: {name}{RESET}")

        chat = ask_chat(token, current)
        if chat is None:
            print("cancelled — nothing written")
            return 130

        if questionary.confirm(
            f"Send a test message to {chat}?", default=True, style=style
        ).ask():
            print(f"{DIM}→ POST {alerts.masked('sendMessage')} chat_id={chat}{RESET}")
            try:
                alerts.send_test(token, chat, host.name, opener=opener)
                print(f"{GREEN}sent — check the chat{RESET}")
            except alerts.AlertsError as error:
                print(f"{RED}{error}{RESET}")
                if not questionary.confirm(
                    "Save these settings anyway?", default=False, style=style
                ).ask():
                    print("cancelled — nothing written")
                    return 130

        try:
            text = secrets_path.read_text(encoding="utf-8")
        except OSError:
            text = ""
        try:
            updated = alerts.set_values(text, location, chat)
        except alerts.AlertsError as error:
            print(f"{RED}{error}{RESET}")
            return 1
        if alerts.read_token(token_path) != token:
            print(f"{DIM}→ write {token_path} (mode 0600){RESET}")
            alerts.write_token(token_path, token)
        print(
            f"{DIM}→ set {alerts.TOKEN_KEY} and {alerts.CHAT_KEY} in {relative}{RESET}"
        )
        secrets_path.parent.mkdir(parents=True, exist_ok=True)
        secrets_path.write_text(updated, encoding="utf-8")
        print(f"{GREEN}saved — {relative} is ignored by git, nothing to commit{RESET}")
        print(
            "Next: converge this host so Grafana picks the channel up —"
            " platform update → current pin."
        )
        return 0

    return Action(
        "Alerts: set up Telegram",
        f"write <keys>/{alerts.TOKEN_FILE} (0600) and two keys in {relative}",
        run,
        "#/ref-observability",
    )


def logs_action(context: Context, host, user, identity, prompts, scope=None) -> Action:
    """Pick a container, follow it, Ctrl-C back to the list. ps and logs only."""
    from .logs import (
        PROXY_CONTAINERS,
        LogsError,
        follow_container,
        follow_nginx_for,
        follow_project,
        list_containers,
        ssh_command,
    )

    def manifest_domains() -> list:
        if scope is None:
            return []
        document = load_yaml(context.root / scope.manifest)
        try:
            return [str(d["host"]) for d in document["domains"]]
        except (KeyError, TypeError):
            return []

    def run() -> int:
        questionary, style = prompts
        if not host:
            print(f"{RED}no host to read logs from{RESET}")
            return 1
        app = f"{scope.project}-{scope.environment}" if scope else None
        database = f"platform-db-{scope.project}-{scope.environment}" if scope else None
        while True:
            try:
                containers = list_containers(
                    host, user, [app, database] if scope else None, identity
                )
            except LogsError as error:
                print(f"{RED}{error}{RESET}")
                return 1
            options = []
            if scope:
                own = [c for c in containers if c.project == app]
                if len(own) > 1:
                    options.append(
                        (
                            "all services together ("
                            + " + ".join(c.service for c in own)
                            + ")",
                            follow_project(app),
                        )
                    )
                for c in own:
                    options.append(
                        (
                            f"{c.service:<18} {DIM}{c.status}{RESET}",
                            follow_container(c.name),
                        )
                    )
                for c in containers:
                    if c.project == database:
                        options.append(
                            (
                                f"{'database':<18} {DIM}{c.status}{RESET}",
                                follow_container(c.name),
                            )
                        )
                domains = manifest_domains()
                if domains:
                    options.append(
                        (
                            f"{'nginx':<18} {DIM}only {', '.join(domains)}{RESET}",
                            follow_nginx_for(domains),
                        )
                    )
                for name, label in PROXY_CONTAINERS[1:]:
                    options.append((label, follow_container(name)))
            else:
                for c in containers:
                    shown = c.name if not c.service else f"{c.project}/{c.service}"
                    options.append(
                        (
                            f"{shown:<40} {DIM}{c.status}{RESET}",
                            follow_container(c.name),
                        )
                    )
            if not options:
                print("nothing is running for this application on the host")
                return 1
            answer = questionary.select(
                "Logs of",
                choices=[
                    questionary.Choice(
                        title=re.sub(r"\x1b\[[0-9;]*m", "", title), value=remote
                    )
                    for title, remote in options
                ]
                + [questionary.Choice(title="← Back", value=BACK)],
                style=style,
                pointer="»",
                instruction="(enter to follow, Ctrl-C returns here)",
            ).ask()
            if answer is None or answer is BACK:
                return 0
            print(f"{DIM}→ ssh {user}@{host} '{answer}'   (Ctrl-C to stop){RESET}")
            try:
                subprocess.call(ssh_command(host, user, answer, identity, tty=True))
            except KeyboardInterrupt:
                pass
            print()

    return Action(
        "Logs",
        "docker logs --follow … (choose a service)",
        run,
        "#/flow-incidents",
        remote=True,
    )


def exec_action(context: Context, scope, prompts) -> Action:
    """One command in a fresh container of the serving release, output live."""
    from .logs import ssh_command
    from .oneoff import (
        OneOffError,
        check_input_file,
        compose_services,
        remote_command,
        split_command,
    )

    target_host = context.target_host
    name = f"{scope.project}/{scope.environment}"

    def run() -> int:
        questionary, style = prompts
        text, select = make_prompts(questionary, style)
        from .wizard import BACK, CANCEL

        if not target_host:
            print(f"{RED}deploy.yml names no target_host{RESET}")
            return 1
        blocked = tailnet_gate(read_tailnet())
        if blocked:
            print(f"{RED}{blocked}{RESET}")
            return 1
        try:
            services = compose_services(context.root, scope.manifest)
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"{RED}cannot read the Compose services: {error}{RESET}")
            return 1
        if not services:
            print(f"{RED}the Compose file declares no services{RESET}")
            return 1
        service = select(
            "Service (its image, settings and networks)", services, lambda s: s
        )
        if service in (BACK, CANCEL):
            print("cancelled")
            return 130
        typed = text(
            "Command (no shell: words only, e.g. node dist/generate-quarter.js 10000)",
            "",
            lambda v: bool(v.strip()) or "required",
        )
        if typed in (BACK, CANCEL):
            print("cancelled")
            return 130
        try:
            argv = split_command(typed)
        except OneOffError as error:
            print(f"{RED}{error}{RESET}")
            return 1
        # A file on this machine becomes the command's standard input: the
        # bytes go through ssh into the container and are stored nowhere.
        input_path = text(
            "Input file (stdin) — path on this workstation, empty — none",
            "",
            lambda v: (not v.strip()) or check_input_file(v.strip()),
        )
        if input_path in (BACK, CANCEL):
            print("cancelled")
            return 130
        input_file = (
            Path(input_path.strip()).expanduser() if input_path.strip() else None
        )
        remote = remote_command(
            scope.project,
            scope.environment,
            service,
            argv,
            stdin=input_file is not None,
        )
        print()
        print(
            f"{BOLD}Run in a fresh {service} container of {name} on {target_host}:{RESET}"
        )
        print("  the serving container is not touched; the task shares its image,")
        print("  secrets and networks, and its memory limit from the Compose file.")
        if input_file is None:
            print(f"{DIM}→ ssh -t ops@{target_host} '{remote}'{RESET}")
        else:
            print(
                f"  input: {input_file} ({input_file.stat().st_size} bytes), output to this terminal"
            )
            print(f"{DIM}→ ssh -T ops@{target_host} '{remote}' < {input_file}{RESET}")
        if not questionary.confirm("Run it?", default=True, style=style).ask():
            print("cancelled — nothing ran on the host")
            return 130
        print()
        if input_file is None:
            code = subprocess.call(
                ssh_command(target_host, "ops", remote, None, tty=True)
            )
        else:
            command = ssh_command(target_host, "ops", remote, None, tty=False)
            command.insert(1, "-T")
            with input_file.open("rb") as stream:
                code = subprocess.call(command, stdin=stream)
        print()
        if code == 0:
            print(f"{GREEN}finished with exit code 0{RESET}")
        else:
            print(f"{RED}finished with exit code {code}{RESET}")
        return code

    return Action(
        "Run a script inside the application (one-off container, e.g. node dist/seed.js)",
        f"ssh -t ops@{target_host or '<target host>'} 'sudo -n platform exec --project <p> --environment <e> --service <s> -- …'",
        run,
        "#/ref-cli-exec",
        remote=True,
    )


MANUAL_DEPLOY_TIMEOUT_SECONDS = 1800


def manual_deploy_action(context: Context, scope, prompts) -> Action:
    """The three steps of the Deploy workflow, by hand: image, bundle, platform deploy.

    Break-glass only: while GitHub answers the console points at Deploy and
    asks the operator to spell out that this is an emergency. Every step
    prints its command first; the registry login is the operator's own and
    is never shown.
    """
    import hashlib
    import tempfile

    from ..build_bundle import BundleError, create_bundle
    from ..validate_manifest import load_yaml
    from .logs import ssh_command
    from .manual import (
        BREAK_GLASS,
        ManualError,
        build_command,
        build_platforms,
        bundle_minimum_recipients,
        deploy_command,
        digest_command,
        github_reachable,
        image_repository,
        manual_label,
        pushed_digest,
        registry_credentials,
        remote_bundle_path,
        remove_command,
        require_deployable,
        transfer_command,
        workspace,
    )
    from .remote import checked_run

    root = context.root
    target_host = context.target_host
    name = f"{scope.project}/{scope.environment}"
    ident = ["--project", scope.project, "--environment", scope.environment]

    def over_ssh(remote: str, stdin=subprocess.DEVNULL, timeout=120):
        return checked_run(
            ssh_command(target_host, "ops", remote),
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=timeout,
        )

    def run() -> int:
        questionary, style = prompts
        from .wizard import BACK, CANCEL

        if not target_host:
            print(f"{RED}deploy.yml names no target_host{RESET}")
            return 1
        blocked = tailnet_gate(read_tailnet())
        if blocked:
            print(f"{RED}{blocked}{RESET}")
            return 1

        # What is deployed must be exactly what the image is built from.
        try:
            state = workspace(root)
            require_deployable(state)
            manifest = load_yaml(root / scope.manifest)
            repository = image_repository(manifest)
            username, token = registry_credentials(
                Path.home() / ".docker" / "config.json"
            )
        except (ManualError, OSError, ValueError) as error:
            print(f"{RED}{error}{RESET}")
            return 1

        print()
        print(f"{BOLD}Deploy {name} without GitHub — a break-glass action.{RESET}")
        print("  The image is built here, not from a reviewed run; the host records")
        print(f"  the release as manual. Normal deployments go through Deploy.")
        if github_reachable(root):
            print()
            print(f"{RED}GitHub answers right now: the normal path is open.{RESET}")
            typed = questionary.text(
                f"Type {BREAK_GLASS} to continue by hand anyway, Enter to cancel",
                style=style,
            ).ask()
            if typed != BREAK_GLASS:
                print("cancelled — use Deploy")
                return 130

        platforms = build_platforms(root)
        label = manual_label(scope.environment, state.tag)
        remote_path = remote_bundle_path(scope.project, scope.environment, label)
        print()
        print(f"  commit    {state.commit}")
        print(f"  tag       {state.tag}")
        print(f"  image     {repository}:{state.tag}  ({platforms})")
        print(f"  registry  logged in as {username}")
        print(f"  label     {label}")
        print(f"  host      {target_host}")
        if scope.environment == "production":
            typed = questionary.text(
                "This is production. Type the environment name to confirm",
                style=style,
            ).ask()
            if typed != "production":
                print("cancelled — nothing built, nothing deployed")
                return 130
        elif not questionary.confirm(
            "Build and deploy?", default=False, style=style
        ).ask():
            print("cancelled — nothing built, nothing deployed")
            return 130

        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            metadata = work / "image.json"
            command = build_command(repository, state, platforms, metadata)
            print()
            print(f"{DIM}→ {shlex.join(command)}{RESET}")
            if subprocess.call(command, cwd=str(root)) != 0:
                print(f"{RED}the image did not build or push; nothing deployed{RESET}")
                return 1
            try:
                digest = pushed_digest(metadata)
            except ManualError as error:
                print(f"{RED}{error}{RESET}")
                return 1
            image = f"{repository}@{digest}"
            print(f"{GREEN}pushed{RESET} {image}")

            bundle = work / f"{scope.project}-{scope.environment}.bundle.tar.gz"
            print()
            print(f"{DIM}→ platform-prepare-bundle --manifest {scope.manifest}{RESET}")
            try:
                create_bundle(
                    root / scope.manifest,
                    bundle,
                    app_root=root,
                    minimum_age_recipients=bundle_minimum_recipients(root),
                )
            except (BundleError, OSError, ValueError) as error:
                print(f"{RED}the bundle did not build: {error}{RESET}")
                return 1
            local_digest = hashlib.sha256(bundle.read_bytes()).hexdigest()
            print(f"{GREEN}bundle{RESET} {local_digest}")

            print()
            print(
                f"{DIM}→ ssh ops@{target_host} '{transfer_command(remote_path)}' < bundle{RESET}"
            )
            with bundle.open("rb") as stream:
                sent = over_ssh(transfer_command(remote_path), stdin=stream)
            if sent.returncode != 0:
                print(f"{RED}the bundle did not reach the host: {_stderr(sent)}{RESET}")
                return 1
            check = over_ssh(digest_command(remote_path))
            if _stdout(check).strip() != local_digest:
                over_ssh(remove_command(remote_path))
                print(
                    f"{RED}the transferred bundle digest does not match; removed{RESET}"
                )
                return 1

            remote = deploy_command(
                scope.project, scope.environment, remote_path, image, label, username
            )
            print()
            print(
                f"{DIM}→ ssh ops@{target_host} '{remote}'  (registry token on stdin){RESET}"
            )
            token_file = work / "token"
            token_file.touch(mode=0o600)
            token_file.write_text(f"{token}\n", encoding="utf-8")
            try:
                with token_file.open("rb") as stream:
                    deployed = over_ssh(
                        remote, stdin=stream, timeout=MANUAL_DEPLOY_TIMEOUT_SECONDS
                    )
            finally:
                token_file.unlink(missing_ok=True)
                over_ssh(remove_command(remote_path))

        if deployed.returncode != 0:
            print(f"{RED}deployment failed — the previous release keeps serving{RESET}")
            print(_stderr(deployed).strip())
            print(f"{DIM}  handbook: {HANDBOOK}#/flow-incidents{RESET}")
            return 1
        try:
            document = json.loads(_stdout(deployed))
        except ValueError:
            document = {}
        print()
        if document.get("reused"):
            print(f"{RED}{label} already served; the host touched nothing{RESET}")
        else:
            print(f"{GREEN}deployed{RESET} {label}")
        status = remote_action(
            "Status on the host",
            target_host,
            "ops",
            ["status", *ident],
            render_status,
            "#/flow-deploy",
            core_pin=context.core_pin,
        )
        print(f"{DIM}→ {status.command}{RESET}")
        return status.run()

    return Action(
        "Deploy without GitHub (break-glass: build here, push, platform deploy)",
        "docker buildx build --push … · platform-prepare-bundle · ssh ops@host 'sudo -n platform deploy …'",
        run,
        "#/ref-cli-deploy-manual",
        remote=True,
    )


TRANSFER_TIMEOUT_SECONDS = 1800


def transfer_action(context: Context, scope, prompts) -> Action:
    """A dump from another host: fetched, re-keyed here, imported there, then restored.

    The source host's identity must be on this machine — that is what makes
    the operator, and not the host, the one who can move a backup across the
    boundary between two hosts' keys.
    """
    import tempfile

    from .config import infras as registered_infras
    from .context import read_hosts, read_retired_hosts
    from .doctor import host_secret_path
    from .logs import ssh_command
    from .remote import checked_run
    from .transfer import (
        TransferError,
        backup_entries,
        candidate_sources,
        describe_entry,
        dump_remote_path,
        fetch_command,
        import_command,
        rekey,
        sops_recipients,
    )

    root = context.root
    target_host = context.target_host
    name = f"{scope.project}/{scope.environment}"

    def run() -> int:
        questionary, style = prompts
        text, select = make_prompts(questionary, style)
        from .wizard import BACK, CANCEL

        if not target_host:
            print(f"{RED}deploy.yml names no target_host{RESET}")
            return 1
        blocked = tailnet_gate(read_tailnet())
        if blocked:
            print(f"{RED}{blocked}{RESET}")
            return 1
        try:
            recipients = sops_recipients(root)
        except (TransferError, OSError, ValueError) as error:
            print(f"{RED}{error}{RESET}")
            return 1

        sources = candidate_sources(
            target_host,
            registered_infras(),
            read_hosts,
            read_retired_hosts,
            host_secret_path,
        )
        if not sources:
            print(
                f"{RED}no other host is registered on this machine (platform infra add <path>){RESET}"
            )
            return 1
        source = select("Source host", sources, lambda s: s.label)
        if source in (BACK, CANCEL):
            print("cancelled")
            return 130
        if source.age_key is None or not source.age_key.is_file():
            print(
                f"{RED}the age identity of {source.name} is not on this machine;"
                f" its local-secrets.yml must point at it{RESET}"
            )
            return 1

        source_project = text("Project on the source host", scope.project)
        if source_project in (BACK, CANCEL):
            print("cancelled")
            return 130
        source_environment = text("Environment on the source host", scope.environment)
        if source_environment in (BACK, CANCEL):
            print("cancelled")
            return 130
        ident = ["--project", source_project, "--environment", source_environment]

        listing = run_platform(
            source.address, "ops", ["backups", *ident], identity=source.key_file
        )
        if not listing.ok:
            return report_failure(listing.error, None)
        entries = backup_entries(listing.document)
        if not entries:
            print(
                f"{RED}{source.name} holds no backups of {source_project}/{source_environment}{RESET}"
            )
            return 1
        entry = select("Backup to move (newest first)", entries, describe_entry)
        if entry in (BACK, CANCEL):
            print("cancelled")
            return 130
        stamp = str(entry["stamp"])
        remote_dump = dump_remote_path(source_project, source_environment, stamp)
        remote_import = import_command(
            scope.project,
            scope.environment,
            stamp,
            source,
            source_project,
            source_environment,
        )

        print()
        print(
            f"{BOLD}Move {stamp} from {source.name} to {name} on {target_host}.{RESET}"
        )
        print(
            f"  decrypted here with {source.age_key}, re-encrypted to {len(recipients)} recipients"
        )
        print("  from .sops.yaml; the plaintext exists only in a pipe on this machine.")
        print(
            f"{DIM}→ ssh ops@{source.address} '{fetch_command(remote_dump)}' > dump{RESET}"
        )
        print(f"{DIM}→ age -d -i … dump | age -r … > rekeyed{RESET}")
        print(f"{DIM}→ ssh ops@{target_host} '{remote_import}' < rekeyed{RESET}")
        if not questionary.confirm("Move it?", default=True, style=style).ask():
            print("cancelled — nothing fetched")
            return 130

        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            work.chmod(0o700)
            dump = work / f"{stamp}.dump.age"
            rekeyed = work / f"{stamp}.rekeyed.age"
            with dump.open("wb") as sink:
                fetched = subprocess.run(
                    ssh_command(
                        source.address,
                        "ops",
                        fetch_command(remote_dump),
                        source.key_file,
                    ),
                    stdin=subprocess.DEVNULL,
                    stdout=sink,
                    stderr=subprocess.PIPE,
                    check=False,
                    timeout=TRANSFER_TIMEOUT_SECONDS,
                )
            if fetched.returncode != 0 or dump.stat().st_size == 0:
                print(
                    f"{RED}the dump did not arrive from {source.name}: {_stderr(fetched).strip()}{RESET}"
                )
                return 1
            print(f"{GREEN}fetched{RESET} {dump.stat().st_size} bytes")
            try:
                rekey(dump, rekeyed, source.age_key, recipients)
            except TransferError as error:
                print(f"{RED}{error}{RESET}")
                return 1
            print(
                f"{GREEN}re-keyed{RESET} to {', '.join(r[:12] + '…' for r in recipients)}"
            )
            with rekeyed.open("rb") as stream:
                imported = checked_run(
                    ssh_command(target_host, "ops", remote_import),
                    stdin=stream,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=False,
                    timeout=TRANSFER_TIMEOUT_SECONDS,
                )
        if imported.returncode != 0:
            print(
                f"{RED}{target_host} did not accept the dump: {_stderr(imported).strip()}{RESET}"
            )
            return 1
        try:
            document = json.loads(_stdout(imported))
        except ValueError:
            document = {}
        print(f"{GREEN}imported{RESET} as {document.get('stamp', stamp)} under {name}")
        print()
        if questionary.confirm(
            "Restore it now? (the usual restore: proven first, the live database replaced)",
            default=False,
            style=style,
        ).ask():
            return restore_action(context, scope, prompts).run()
        print(f"{DIM}  later: Backups: restore → {stamp}{RESET}")
        return 0

    return Action(
        "Backups: move one here from another host (re-key on this machine, import, restore)",
        "ssh ops@<source> 'sudo -n platform backups …' · age -d | age -r … · ssh ops@<target> 'sudo -n platform backup-import …'",
        run,
        "#/ref-cli-backup-import",
        remote=True,
    )


def _stdout(result) -> str:
    value = result.stdout
    return (
        value.decode("utf-8", "replace") if isinstance(value, bytes) else (value or "")
    )


def _stderr(result) -> str:
    value = result.stderr
    return (
        value.decode("utf-8", "replace") if isinstance(value, bytes) else (value or "")
    )


def database_actions(context: Context, scope, prompts) -> list:
    """A tunnel for the operator's own client, or psql on the host. Both leave no door open."""
    import select

    ident = ["--project", scope.project, "--environment", scope.environment]
    target_host = context.target_host
    container = f"platform-db-{scope.project}-{scope.environment}-postgres-1"
    LOCAL_PORT = 15432

    def gate(questionary, style) -> bool:
        print()
        print(
            f"{BOLD}Full rights on live data.{RESET} There is no read-only mode; an UPDATE without"
        )
        print(
            "WHERE is undone only from a dump. Take one first if you intend to change anything."
        )
        return bool(questionary.confirm("Continue?", default=False, style=style).ask())

    def tunnel() -> int:
        questionary, style = prompts
        if not target_host:
            print(f"{RED}deploy.yml names no target_host{RESET}")
            return 1
        if not gate(questionary, style):
            print("cancelled")
            return 130
        from .grafana import free_local_port

        port = free_local_port(LOCAL_PORT)
        if port is None:
            print(f"{RED}no free local port from {LOCAL_PORT} up{RESET}")
            return 1
        arguments = ["database-session", *ident, "--minutes", "30"]
        print(
            f"{DIM}→ ssh ops@{target_host} 'sudo -n platform {' '.join(arguments)} --json'{RESET}"
        )
        result = run_platform(target_host, "ops", arguments)
        if not result.ok:
            return report_failure(result.error, context.core_pin)
        session = result.document
        ssh = subprocess.Popen(
            [
                "ssh",
                "-N",
                "-o",
                "BatchMode=yes",
                "-o",
                "ExitOnForwardFailure=yes",
                "-L",
                f"127.0.0.1:{port}:{session['address']}:{session['port']}",
                f"ops@{target_host}",
            ],
            stdin=subprocess.DEVNULL,
        )
        try:
            print()
            print(
                f"{GREEN}Tunnel open for {session['minutes']} min{RESET}  (pgAdmin, TablePlus, psql…)"
            )
            print(f"  host      127.0.0.1")
            print(f"  port      {port}")
            print(f"  database  {session['database']}")
            print(f"  user      {session['user']}")
            print(f"  password  {session['password']}")
            print(
                f"  url       postgresql://{session['user']}:{session['password']}@127.0.0.1:{port}/{session['database']}"
            )
            print(
                f"{DIM}  expires {session['expires_at']} · the role is dropped when this closes{RESET}"
            )
            print()
            print("Press Enter to close the tunnel.")
            deadline = time.monotonic() + session["minutes"] * 60
            while time.monotonic() < deadline:
                if ssh.poll() is not None:
                    print(f"{RED}the ssh tunnel exited (code {ssh.returncode}){RESET}")
                    break
                ready, _, _ = select.select([sys.stdin], [], [], 1.0)
                if ready:
                    sys.stdin.readline()
                    break
            else:
                print("time is up — closing")
        except KeyboardInterrupt:
            print()
        finally:
            if ssh.poll() is None:
                ssh.terminate()
                try:
                    ssh.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    ssh.kill()
            closing = run_platform(
                target_host,
                "ops",
                ["database-session", *ident, "--close", session["user"]],
            )
            if closing.ok:
                print(f"{GREEN}tunnel closed, role {session['user']} dropped{RESET}")
            else:
                print(
                    f"{RED}tunnel closed but the role could not be dropped: {closing.error}{RESET}"
                )
                print(
                    f"{DIM}  it expires at {session['expires_at']} anyway; or: {session['close_with']}{RESET}"
                )
        print(f"{DIM}  handbook: {HANDBOOK}#/flow-database{RESET}")
        return 0

    def psql() -> int:
        questionary, style = prompts
        if not target_host:
            print(f"{RED}deploy.yml names no target_host{RESET}")
            return 1
        if not gate(questionary, style):
            print("cancelled")
            return 130
        remote = f"sudo -n docker exec -it {container} psql -U app -d app"
        print(f"{DIM}→ ssh -t ops@{target_host} '{remote}'{RESET}")
        print(f"{DIM}  \\dt tables · \\d+ name · \\q leaves{RESET}")
        code = subprocess.call(["ssh", "-t", f"ops@{target_host}", "--", remote])
        print(f"{DIM}  handbook: {HANDBOOK}#/flow-database{RESET}")
        return code

    return [
        Action(
            "Database: tunnel for your own client (30 min)",
            f"platform database-session … + ssh -L {LOCAL_PORT}",
            tunnel,
            "#/flow-database",
            remote=True,
        ),
        Action(
            "Database: psql on the host",
            f"ssh -t ops@{target_host or '<host>'} 'sudo -n docker exec -it {container} psql -U app -d app'",
            psql,
            "#/flow-database",
            remote=True,
        ),
    ]


def retire_action(context: Context, scope, prompts, purge: bool = False) -> Action:
    """Retire keeps every byte; purge is the irreversible half and needs retire first."""
    ident = ["--project", scope.project, "--environment", scope.environment]
    target_host = context.target_host
    verb = "purge" if purge else "retire"
    label = (
        "Purge: delete data, backups and history (irreversible)"
        if purge
        else "Retire: stop and free the domains (data kept)"
    )

    def run() -> int:
        questionary, style = prompts
        if not target_host:
            print(f"{RED}deploy.yml names no target_host{RESET}")
            return 1
        print()
        if purge:
            print(f"{BOLD}This deletes on {target_host}:{RESET}")
            print(
                "  the database volume, every local dump, the release bundles and the ledger."
            )
            print(
                "  Offsite copies stay: the host cannot delete them. Nothing is recoverable from the host afterwards."
            )
            print(
                f"{DIM}  requires a retired application; handbook #/flow-retire{RESET}"
            )
            typed = questionary.text(
                f"Type {scope.project}/{scope.environment} to confirm", style=style
            ).ask()
            if typed != f"{scope.project}/{scope.environment}":
                print("cancelled — nothing changed on the host")
                return 130
            arguments = [verb, *ident, "--confirm-destructive"]
        else:
            print(
                f"{BOLD}Retire {scope.project}/{scope.environment} on {target_host}:{RESET}"
            )
            print(
                "  containers stopped, domains released from nginx, backup schedule off."
            )
            print(
                "  Kept: database volume, local dumps, offsite copies, ledger. A Deploy brings it back."
            )
            if not questionary.confirm("Retire now?", default=False, style=style).ask():
                print("cancelled")
                return 130
            arguments = [verb, *ident]
        shown = f"ssh ops@{target_host} 'sudo -n platform {' '.join(arguments)} --json'"
        print(f"{DIM}→ {shown}{RESET}")
        result = run_platform(target_host, "ops", arguments, timeout=900)
        if not result.ok:
            return report_failure(result.error, context.core_pin)
        document = result.document
        if purge:
            print(f"{GREEN}purged{RESET}")
            for path in document.get("removed") or []:
                print(f"  removed {path}")
        else:
            print(
                f"{GREEN}retired — last release {document.get('last_release')}{RESET}"
            )
            print(
                f"  domains released: {', '.join(document.get('domains_released') or []) or 'none'}"
            )
            print(f"  kept: {'; '.join(document.get('kept') or [])}")
        print(f"{DIM}  handbook: {HANDBOOK}#/flow-retire{RESET}")
        return 0

    return Action(label, f"platform {verb} …", run, "#/flow-retire", remote=True)


def safety_dump_would_prune(entries: list, chosen: dict, retain: Optional[int]) -> bool:
    """Would one more dump push ``chosen`` out of retention?

    ``entries`` are newest first. A new dump keeps the newest ``retain`` and
    drops the rest, so the oldest dump is always the first to go; the console
    does not know the host's limit for certain, so the oldest is treated as
    at risk whatever the manifest here says, and the manifest's limit — when
    it can be read — widens that, never narrows it.
    """
    position = entries.index(chosen)
    if position == len(entries) - 1:
        return True
    return retain is not None and position >= retain - 1


def local_retain(root: Path, manifest_path) -> Optional[int]:
    from .context import load_yaml as read_document

    document = read_document(root / manifest_path) if manifest_path else None
    try:
        retain = (document["database"].get("backup") or {}).get("retain")
    except (KeyError, TypeError, AttributeError):
        return None
    return retain if isinstance(retain, int) and not isinstance(retain, bool) else None


def bucket_entry(item) -> dict:
    """A bucket-only dump as the choice shows it: what the stamp and the listing say.

    An older host lists bare stamps; a newer one adds the size. The reason
    is the stamp's own suffix; the release stays unknown until fetched.
    """
    stamp = str(item.get("stamp", "")) if isinstance(item, dict) else str(item)
    reason = stamp.split("-", 1)[1] if "-" in stamp else None
    size = item.get("bytes") if isinstance(item, dict) else None
    return {"stamp": stamp, "offsite_only": True, "reason": reason, "bytes": size}


def reader_credentials_default(context: Context) -> Optional[Path]:
    """Where the operator keeps the bucket's reader key: the infrastructure's key dir."""
    from .config import infras
    from .context import read_hosts, read_retired_hosts

    target = (getattr(context, "target_host", None) or "").split(".")[0]
    if not target:
        return None
    for infra in infras():
        names = {
            h.name for h in (*read_hosts(infra.path), *read_retired_hosts(infra.path))
        }
        if target in names:
            keys = infra.keys or (
                Path.home() / ".config" / "platform-keys" / infra.name
            )
            return keys / "reader-s3.env"
    return None


def restore_action(context: Context, scope, prompts, remote=None) -> Action:
    """Replace the live database with a dump — after the dump is proven to restore.

    The handbook's order, enforced rather than recommended: choose a dump by
    name, prove that very dump, keep a copy of what is about to be replaced,
    type the application's name, restore.
    """
    remote = remote or run_platform
    ident = ["--project", scope.project, "--environment", scope.environment]
    target_host = context.target_host
    name = f"{scope.project}/{scope.environment}"

    def call(arguments, timeout=None):
        shown = f"ssh ops@{target_host} 'sudo -n platform {' '.join(arguments)} --json'"
        print(f"{DIM}→ {shown}{RESET}")
        patience = {} if timeout is None else {"timeout": timeout}
        return remote(target_host, "ops", arguments, **patience)

    def run() -> int:
        questionary, style = prompts
        if not target_host:
            print(f"{RED}deploy.yml names no target_host{RESET}")
            return 1

        listing = call(["backups", *ident])
        if not listing.ok:
            return report_failure(listing.error, context.core_pin)
        # Newest first, whatever order the host lists them in: a stamp
        # begins with its UTC time, so it sorts as text. Dumps that retention
        # already removed here but the bucket still keeps are offered too;
        # one of those is fetched before anything else happens.
        entries = sorted(
            [
                *(listing.document.get("backups") or []),
                *(
                    bucket_entry(item)
                    for item in listing.document.get("offsite_only") or []
                ),
            ],
            key=lambda entry: str(entry.get("stamp", "")),
            reverse=True,
        )
        if not entries:
            print(
                f"No dump of {name} on the host or in the bucket; nothing to restore from."
            )
            print(f"{DIM}  handbook {HANDBOOK}#/flow-database{RESET}")
            return 1
        # Without the deployed release there is nothing to compare a dump
        # against, and the warning about a foreign schema could not be given.
        status = call(["status", *ident])
        if not status.ok:
            print(
                f"{RED}cannot tell which release is deployed; nothing was changed{RESET}"
            )
            return report_failure(status.error, context.core_pin)
        current = (status.document.get("current") or {}).get("release_tag")

        def describe(entry):
            from ..backup_runtime import taken_at

            stamp = str(entry.get("stamp", ""))
            try:
                taken, age = taken_at(stamp)
            except ValueError:
                taken, age = "-", "-"
            when = f"{taken}  {age:<8}"
            if entry.get("offsite_only"):
                return (
                    f"{stamp.split('-', 1)[0]}  {when} {entry.get('reason') or '-':<14}"
                    f" {'in the bucket':<16} {human_size(entry.get('bytes')):>9}  fetched, then proven"
                )
            proven = "proven" if entry.get("verified") else "not proven"
            return (
                f"{stamp.split('-', 1)[0]}  {when} {entry.get('reason') or '-':<14}"
                f" {entry.get('release_tag') or '-':<16} {human_size(entry.get('bytes')):>9}  {proven}"
            )

        chosen = choose(
            questionary,
            style,
            "Dump to restore",
            [*entries, BACK],
            lambda e: ("← Back" if e is BACK else describe(e)),
        )
        if chosen is BACK:
            print("cancelled — nothing changed on the host")
            return 130
        stamp = chosen["stamp"]

        print()
        print(f"{BOLD}Restore {name} on {target_host} from {stamp}:{RESET}")
        print("  the live database is replaced by the dump. Everything written after")
        print("  the dump was taken is lost. The application is not restarted.")
        # A bucket-only dump says nothing about its release until fetched.
        if (
            current
            and chosen.get("release_tag")
            and chosen.get("release_tag") != current
        ):
            print(
                f"  {RED}this dump was taken on {chosen.get('release_tag')};"
                f" {current} is deployed now.{RESET}"
            )
            print(
                "  The schema is inside the dump: a newer application may fail on the"
                " first query for a column the dump lacks."
            )

        if chosen.get("offsite_only"):
            # The host holds no reader key; it is the operator's, streamed
            # for this one command and never written on the host.
            credentials = reader_credentials_default(context)
            answer = questionary.text(
                "Reader credentials for the bucket (a file with AWS_ACCESS_KEY_ID and"
                " AWS_SECRET_ACCESS_KEY, yours, not the host's)",
                default=str(credentials) if credentials else "",
                style=style,
            ).ask()
            if not answer:
                print("cancelled — nothing fetched")
                return 130
            credentials = Path(answer).expanduser()
            if not credentials.is_file():
                print(f"{RED}{credentials} is not a file{RESET}")
                return 1
            print()
            print(
                f"Fetching {stamp} from the bucket and proving it; the key goes on stdin."
            )
            print(
                f"{DIM}→ ssh ops@{target_host} 'sudo -n platform verify-backup"
                f" {' '.join(ident)} --from {stamp} --from-offsite --json' < {credentials}{RESET}"
            )
            with credentials.open("rb") as stream:
                proof = remote(
                    target_host,
                    "ops",
                    ["verify-backup", *ident, "--from", stamp, "--from-offsite"],
                    timeout=BACKUP_TIMEOUT_SECONDS,
                    stdin=stream,
                )
            if not proof.ok:
                print(
                    f"{RED}the dump was not fetched or does not restore; nothing changed{RESET}"
                )
                return report_failure(proof.error, context.core_pin)
            print(render_verification(proof.document))
        elif not chosen.get("verified"):
            print()
            print("This dump has not been proven to restore; proving it first.")
            proof = call(
                ["verify-backup", *ident, "--from", stamp], BACKUP_TIMEOUT_SECONDS
            )
            if not proof.ok:
                print(
                    f"{RED}the dump does not restore; the live database was not touched{RESET}"
                )
                return report_failure(proof.error, context.core_pin)
            print(render_verification(proof.document))

        print()
        retain = local_retain(context.root, getattr(scope, "manifest", None))
        # Retention acts on what is on the host: the local dumps, plus the one
        # just fetched from the bucket. Other bucket-only dumps are not there.
        on_host = [e for e in entries if not e.get("offsite_only") or e is chosen]
        if safety_dump_would_prune(on_host, chosen, retain):
            print(
                f"{RED}No dump of the current state will be taken.{RESET} The host keeps a"
                " limited number of dumps,"
            )
            print(
                "  and one more could push this one — among the oldest — out before it is"
                " restored."
            )
            print(
                "  There will be no way back to the current data. To have one, restore a"
                " newer dump,"
            )
            print("  or raise database.backup.retain and deploy first.")
        elif questionary.confirm(
            "Take a dump of the current state first? It is the only way back.",
            default=True,
            style=style,
        ).ask():
            safety = call(["backup", *ident], BACKUP_TIMEOUT_SECONDS)
            if not safety.ok:
                print(f"{RED}no safety dump; the live database was not touched{RESET}")
                return report_failure(safety.error, context.core_pin)
            print(render_backup_result(safety.document))
            if stamp in (safety.document.get("removed_backups") or []):
                print(
                    f"{RED}retention removed {stamp} while taking the safety dump;"
                    f" the live database was not touched{RESET}"
                )
                return 1

        print()
        typed = questionary.text(f"Type {name} to restore", style=style).ask()
        if typed != name:
            print("cancelled — nothing changed in the live database")
            return 130

        result = call(
            ["restore", *ident, "--from", stamp, "--confirm-destructive"],
            BACKUP_TIMEOUT_SECONDS,
        )
        if not result.ok:
            return report_failure(result.error, context.core_pin)
        document = result.document
        print(f"{GREEN}restored{RESET}  {document.get('stamp')}")
        print(f"  taken on release  {document.get('release_tag')}")
        if document.get("revision_gap"):
            print(f"  {RED}{document['revision_gap']}{RESET}")
        print("Next: Status on the host, then open the application and check it.")
        return 0

    return Action(
        "Database: restore from a dump (replaces live data)",
        f"platform restore {' '.join(ident)} --from <stamp> --confirm-destructive",
        run,
        "#/ref-cli",
        remote=True,
    )


def rotate_action(context: Context, scope, prompts, remote=None) -> Action:
    remote = remote or run_platform
    ident = ["--project", scope.project, "--environment", scope.environment]
    target_host = context.target_host
    name = f"{scope.project}/{scope.environment}"
    arguments = ["rotate-database-password", *ident, "--confirm-disruptive"]

    def run() -> int:
        questionary, style = prompts
        if not target_host:
            print(f"{RED}deploy.yml names no target_host{RESET}")
            return 1
        print()
        print(f"{BOLD}Rotate the database password of {name} on {target_host}:{RESET}")
        print("  a new password is set in the database, stored encrypted on the host,")
        print(
            "  and the application is restarted to pick it up — a short interruption."
        )
        print(
            "  Open database tunnels keep working; their roles have their own passwords."
        )
        if not questionary.confirm(
            "Rotate and restart now?", default=False, style=style
        ).ask():
            print("cancelled — nothing changed on the host")
            return 130
        shown = f"ssh ops@{target_host} 'sudo -n platform {' '.join(arguments)} --json'"
        print(f"{DIM}→ {shown}{RESET}")
        result = remote(target_host, "ops", arguments, timeout=900)
        if not result.ok:
            return report_failure(result.error, context.core_pin)
        document = result.document
        print(f"{GREEN}rotated{RESET}  {document.get('rotated_at')}")
        print(f"  encrypted to {document.get('recipients')} recipient(s)")
        print("  application restarted with the new credential")
        print("Next: Status on the host.")
        return 0

    return Action(
        "Database: rotate the password (restarts the application)",
        f"platform {' '.join(arguments)}",
        run,
        "#/ref-cli",
        remote=True,
    )


def app_actions(context: Context, scope, prompts=None) -> list:
    # every action below talks to the host this environment is deployed to
    context = context.for_environment(scope.environment)
    target = context.target_host or "<target host>"
    ident = ["--project", scope.project, "--environment", scope.environment]
    actions = [
        (
            deploy_action(context, scope, prompts)
            if prompts
            else Action(
                "Deploy",
                deploy_command(context.dispatch_inputs, scope.environment),
                None,
                "#/flow-deploy",
            )
        ),
        (
            rollback_action(context, scope, prompts)
            if prompts
            else Action("Roll back", "platform rollback …", None, "#/flow-rollback")
        ),
        remote_action(
            "Status on the host",
            target,
            "ops",
            ["status", *ident],
            render_status,
            "#/flow-deploy",
        ),
        remote_action(
            "Backups: list",
            target,
            "ops",
            ["backups", *ident],
            render_backups,
            "#/flow-backups",
        ),
        remote_action(
            "Backups: take one now",
            target,
            "ops",
            ["backup", *ident],
            render_backup_result,
            "#/flow-backups",
            timeout=BACKUP_TIMEOUT_SECONDS,
        ),
        remote_action(
            "Backups: prove restorable",
            target,
            "ops",
            ["verify-backup", *ident],
            render_verification,
            "#/flow-backups",
            timeout=BACKUP_TIMEOUT_SECONDS,
        ),
        remote_action(
            "Exports: list and last runs",
            target,
            "ops",
            ["exports", *ident],
            render_exports,
            "#/ref-cli-exports",
        ),
        validate_action(context.root, scope.manifest),
        secrets_action(context, scope.environment, "push"),
        secrets_action(context, scope.environment, "pull"),
    ]
    if prompts:
        actions.insert(
            3, logs_action(context, context.target_host, "ops", None, prompts, scope)
        )
        actions.append(exec_action(context, scope, prompts))
        actions.append(manual_deploy_action(context, scope, prompts))
        actions.append(transfer_action(context, scope, prompts))
        actions.append(export_action(context, scope, prompts))
        actions += database_actions(context, scope, prompts)
        actions += [
            restore_action(context, scope, prompts),
            rotate_action(context, scope, prompts),
            retire_action(context, scope, prompts),
            retire_action(context, scope, prompts, purge=True),
        ]
    if context.target_host is None:
        actions = [
            a for a in actions if a.run is None or a.label.startswith("Validate")
        ]
    return actions


def perform(action: Action) -> int:
    print()
    if action.run is None:
        print(f"{DIM}→ this will run:{RESET}")
        print(f"  {action.command}")
        print(f"{DIM}  (not wired yet — shown so the console never guesses){RESET}")
        return 0

    if action.remote:
        blocked = tailnet_gate(read_tailnet())
        if blocked:
            print(f"{RED}{blocked}{RESET}")
            print(
                f"{DIM}  handbook: {HANDBOOK}#/flow-incidents · or run: platform doctor{RESET}"
            )
            return 1

    print(f"{DIM}→ running:{RESET}  {action.command}")
    print()
    code = action.run()
    if code == 0 and action.anchor:
        print(f"{DIM}  handbook: {HANDBOOK}{action.anchor}{RESET}")
    return code


# ---------------------------------------------------------------------- menus


def choose(questionary, style, message: str, options: list, describe: Callable):
    answer = questionary.select(
        message,
        choices=[
            questionary.Choice(title=describe(item), value=item) for item in options
        ],
        style=style,
        pointer="»",
        instruction="(↑↓ to move, enter to select)",
    ).ask()

    if answer is None:  # Ctrl-C or Esc
        raise KeyboardInterrupt

    return answer


EXIT = object()
BACK = object()


def choose_scope(context: Context, questionary, style):
    """The first question: which host, or which environment. None means exit."""
    if context.kind == "infra":
        options = [*context.hosts, EXIT]
        answer = choose(
            questionary,
            style,
            "Host",
            options,
            lambda h: "Exit" if h is EXIT else h.name,
        )
    else:
        options = [*context.environments, EXIT]
        answer = choose(
            questionary,
            style,
            "Environment",
            options,
            lambda s: "Exit" if s is EXIT else f"{s.project}/{s.environment}",
        )
    return None if answer is EXIT else answer


MENU_GROUPS = (
    # (title, label prefixes) — what is reached for daily stays at the top level
    ("Observability", ("Grafana:", "Alerts:")),
    ("Converge & readiness", ("Converge", "Readiness", "Bootstrap:")),
    ("Database & backups", ("Database:", "Backups:", "Exports:")),
    ("Secrets & config", ("Secrets:", "Validate ")),
    ("Retire or purge", ("Retire:", "Purge:")),
)


def group_of(label: str) -> Optional[str]:
    for title, prefixes in MENU_GROUPS:
        if label.startswith(prefixes):
            return title
    return None


def menu_entries(actions: list) -> list:
    """Top-level entries: an Action, or ``(group title, [actions])`` in MENU_GROUPS order."""
    grouped: dict = {}
    entries = []
    for action in actions:
        title = group_of(action.label)
        if title is None:
            entries.append(action)
        else:
            grouped.setdefault(title, []).append(action)
    for title, _ in MENU_GROUPS:
        if len(grouped.get(title, [])) == 1:
            entries.append(grouped[title][0])  # a group of one is just the action
        elif title in grouped:
            entries.append((title, grouped[title]))
    return entries


def pick_action(questionary, style, actions: list):
    """Choose an action, descending into a group and coming back up with ← Back."""
    entries = menu_entries(actions)
    while True:
        chosen = choose(
            questionary,
            style,
            "Action",
            [*entries, BACK],
            lambda e: (
                "← Back"
                if e is BACK
                else f"{e[0]} ▸" if isinstance(e, tuple) else e.label
            ),
        )
        if chosen is BACK or not isinstance(chosen, tuple):
            return chosen
        title, members = chosen
        inner = choose(
            questionary,
            style,
            title,
            [*members, BACK],
            lambda a: "← Back" if a is BACK else a.label,
        )
        if inner is not BACK:
            return inner


def run_menu(context: Context) -> int:
    """Stay in the console: after an action, return to the first question.

    An operator rarely wants exactly one thing; leaving after every action
    meant re-entering the context each time. Esc, Ctrl-C or the Exit item end
    the session.
    """
    questionary, style = load_prompts()

    if context.kind == "infra" and not context.hosts:
        print("The inventory lists no hosts yet. Start with: platform new host")
        return 1
    if context.kind == "app" and not context.environments:
        print(
            "No platform/v1 manifest found under deploy/. Start with: platform new app"
        )
        return 1
    if context.kind not in ("infra", "app"):
        print("Nothing to operate here. Start with: platform new")
        return 1

    while True:
        scope = choose_scope(context, questionary, style)
        if scope is None:
            return 0

        if context.kind == "infra":
            actions = host_actions(context, scope, prompts=(questionary, style))
        else:
            actions = app_actions(context, scope, prompts=(questionary, style))

        action = pick_action(questionary, style, actions)
        if action is BACK:
            continue
        perform(action)
        print()


NEW_TARGETS = [
    (
        "company-infra",
        "Company infrastructure repository — inventory, pins, key layout",
    ),
    ("host", "Add a host to this infrastructure repository"),
    ("app", "Prepare an application — deploy/, workflows, encrypted secrets"),
]


def make_prompts(questionary, style) -> tuple:
    """``text`` and ``select`` with the wizard's back/cancel conventions."""
    from .wizard import BACK, CANCEL, is_back

    def text(message, default="", validate=None):
        # The previous value is shown, not pre-typed: a pre-filled buffer is
        # how a new answer gets glued onto the old one. Empty Enter keeps it.
        default = "" if default is None else str(default)
        keeps = f"Enter keeps {default} · " if default else ""

        def check(value):
            if is_back(value) or (value == "" and default):
                return True
            return validate(value) if validate else True

        answer = questionary.text(
            message,
            validate=check,
            style=style,
            instruction=f"({keeps}< to go back)",
        ).ask()
        if answer is None:
            return CANCEL
        if is_back(answer):
            return BACK
        return default if answer == "" and default else answer

    def select(message, options, describe):
        answer = questionary.select(
            message,
            choices=[questionary.Choice(title=describe(o), value=o) for o in options]
            + [questionary.Choice(title="← Back", value=BACK)],
            style=style,
            pointer="»",
            instruction="(↑↓ to move, enter to select)",
        ).ask()
        return CANCEL if answer is None else answer

    return text, select


def review_screen(questionary, style, steps, shown, question):
    """Show every answer, offer to change one, or confirm. None means confirm."""
    from .wizard import CANCEL

    WRITE = object()

    def review(state):
        print()
        print(f"{BOLD}Review{RESET}")
        for step in steps:
            if step.applies(state) and step.key in state:
                print(f"  {step.label:<22} {shown(state, step)}")
        options = [s for s in steps if s.applies(state) and s.key in state]
        # A choice whose value is None would be indistinguishable from Ctrl-C
        # (ask() returns None for both), so "write" is a sentinel of its own.
        answer = questionary.select(
            question,
            choices=[questionary.Choice(title="Yes, write", value=WRITE)]
            + [
                questionary.Choice(title=f"Change: {s.label}", value=s.key)
                for s in options
            ]
            + [questionary.Choice(title="Cancel", value=CANCEL)],
            style=style,
            pointer="»",
        ).ask()
        if answer is None:
            return CANCEL
        return None if answer is WRITE else answer

    return review


def ask_app(context: Context, questionary, style) -> "AppAnswers":
    """Ask only what cannot be read; show what was; let every answer be revisited."""
    from .config import infras as registered_infras
    from .context import read_collection_pin, read_hosts
    from .doctor import age_recipient, host_secret_path
    from .recipients import host_recipient, read_recipients, recovery_recipient
    from .scaffold import (
        AppAnswers,
        DATABASE_MODES,
        DOMAIN_PATTERN,
        ENVIRONMENTS,
        OWNER_PATTERN,
        PROJECT_PATTERN,
        SECRET_NAME_PATTERN,
        DEFAULT_TAG_PREFIX,
        DEFAULT_VERSION_FILE,
        TAG_PREFIX_PATTERN,
        git_org,
        is_monorepo,
        normalize_owner,
        package_version,
        suggested_tag_prefix,
        version_files,
    )
    from .wizard import BACK, CANCEL, Step, is_back, run_wizard

    root = context.root
    hint = "(< to go back)"

    text, select = make_prompts(questionary, style)

    def number(message, key, default, low, high):
        def ask(state):
            answer = text(
                message,
                state.get(key, default),
                lambda v: (v.isdigit() and low <= int(v) <= high) or f"{low}–{high}",
            )
            return answer if answer in (BACK, CANCEL) else int(answer)

        return ask

    # -------------------------------------------------------------- steps
    def ask_project(state):
        return text(
            "Project",
            state.get("project")
            or (root.name if PROJECT_PATTERN.match(root.name) else ""),
            lambda v: bool(PROJECT_PATTERN.match(v))
            or "lowercase, digits and dashes, 2–63 chars",
        )

    def ask_owner(state):
        # Typed as the org spells itself, kept as GHCR spells it: lowercase.
        answer = text(
            "ghcr.io owner (org)",
            state.get("owner") or git_org(root) or "",
            lambda v: bool(OWNER_PATTERN.match(normalize_owner(v)))
            or "letters, digits, dashes — lowercased for ghcr.io",
        )
        return answer if answer in (BACK, CANCEL) else normalize_owner(answer)

    # A repository that holds more than this application keeps the version
    # beside the application and names its releases after it. Asked only
    # there: a repository that is the application has nothing to choose.
    candidates = version_files(root) if is_monorepo(root) else [DEFAULT_VERSION_FILE]

    def ask_version_file(state):
        def describe(path):
            version = package_version(root / path)
            where = "repository root" if path == DEFAULT_VERSION_FILE else "workspace"
            return f"{path}  ({where}, {version or 'no version yet'})"

        answer = select(
            "Version file (the release is tagged when its version changes)",
            candidates,
            describe,
        )
        if answer in (BACK, CANCEL) or answer == state.get("version_file"):
            return answer
        # The prefix belongs to the file: another file means another name.
        # Set here as well as asked next, because a change made from the
        # review screen re-asks this step alone — and must not leave the
        # workspace application with the repository-wide tag.
        if answer == DEFAULT_VERSION_FILE:
            state.pop("tag_prefix", None)
        else:
            state["tag_prefix"] = suggested_tag_prefix(answer)
        return answer

    def ask_tag_prefix(state):
        return text(
            "Release tag prefix (crm-v tags a release crm-v1.2.3)",
            state.get("tag_prefix")
            or suggested_tag_prefix(state.get("version_file", DEFAULT_VERSION_FILE)),
            lambda v: bool(TAG_PREFIX_PATTERN.match(v))
            or "v, or a lowercase name and -v",
        )

    def ask_environments(state):
        chosen = set(state.get("environments") or ("lab", "production"))
        answer = questionary.checkbox(
            "Environments",
            choices=[questionary.Choice(e, checked=e in chosen) for e in ENVIRONMENTS],
            style=style,
            instruction="(space to toggle, enter to confirm)",
        ).ask()
        if answer is None:
            return CANCEL
        return tuple(answer) if answer else BACK

    def ask_domain(environment):
        def ask(state):
            return text(
                f"Domain for {environment}",
                state.get(f"domain:{environment}", ""),
                lambda v: bool(DOMAIN_PATTERN.match(v))
                or "lowercase, at least one dot",
            )

        return ask

    def env_applies(environment):
        return lambda state: environment in (state.get("environments") or ())

    def ask_host(state):
        """Infrastructure → host → target, recipients and pin; or typed."""
        known = registered_infras()
        if not known:
            print(
                f"{DIM}  no infrastructure registered (platform infra add <path>) — asking instead{RESET}"
            )
            return {}
        infra = (
            known[0]
            if len(known) == 1
            else select("Infrastructure", known, lambda i: f"{i.name}  {i.path}")
        )
        if infra in (BACK, CANCEL):
            return infra
        hosts = read_hosts(infra.path)
        if not hosts:
            print(f"{DIM}  {infra.name} lists no hosts yet — asking instead{RESET}")
            return {}
        host = select(
            "Target host", list(hosts), lambda h: f"{h.name}  {h.address or ''}"
        )
        if host in (BACK, CANCEL):
            return host
        published = read_recipients(infra.path)
        recipient_host = host_recipient(published, host.name) or ""
        if not recipient_host:
            key_path = host_secret_path(infra.path, host, "secrets_age_key_source")
            if key_path is not None and key_path.is_file():
                recipient_host = age_recipient(key_path, subprocess.run) or ""
        derived = {
            "target_host": host.address or host.name,
            "recipient_host": recipient_host,
            "recipient_recovery": recovery_recipient(published) or "",
            "core_pin": read_collection_pin(infra.path),
        }
        print(
            f"{DIM}  {infra.name}: host {derived['target_host']} · recipients "
            f"{'host ✓' if derived['recipient_host'] else 'host ?'} "
            f"{'recovery ✓' if derived['recipient_recovery'] else 'recovery ?'}"
            f" · core {derived['core_pin'] or '?'}{RESET}"
        )
        return derived

    def derived(state, key):
        return (state.get("infra") or {}).get(key) or ""

    def ask_target(state):
        return text(
            "Target host (MagicDNS name)",
            state.get("target_host", ""),
            lambda v: bool(v) or "required",
        )

    def ask_recipient(label, key):
        def ask(state):
            return text(
                f"{label} age recipient (age1…)",
                state.get(key, ""),
                lambda v: v.startswith("age1") or "age1…",
            )

        return ask

    def ask_database(state):
        return select(
            "Database",
            list(DATABASE_MODES),
            lambda m: {
                "docker": "platform-owned (docker)",
                "external": "external — the platform will not back it up",
                "none": "none — a static site or an app without a database",
            }[m],
        )

    def has_database(state):
        return state.get("database_mode") != "none"

    def ask_major(state):
        return select("PostgreSQL major", [18, 17, 16], str)

    def ask_schedule(state):
        return select(
            "Scheduled backups",
            [True, False],
            lambda on: (
                "yes — a timer takes dumps"
                if on
                else "no — only the dump before each migration"
            ),
        )

    def ask_query(state):
        return text("Restore validation query", state.get("restore_query", "SELECT 1"))

    def ask_secret_names(state):
        answer = text(
            "Secret names, comma-separated (values come later via sops)",
            ", ".join(state.get("secret_names") or ("API_TOKEN", "SESSION_SECRET")),
            lambda v: all(
                SECRET_NAME_PATTERN.match(n.strip()) for n in v.split(",") if n.strip()
            )
            or "environment variable names",
        )
        if answer in (BACK, CANCEL):
            return answer
        return tuple(n.strip() for n in answer.split(",") if n.strip())

    steps = [
        Step("project", ask_project, label="Project"),
        Step("owner", ask_owner, label="ghcr.io owner"),
        Step(
            "version_file",
            ask_version_file,
            lambda st: len(candidates) > 1,
            label="Version file",
        ),
        Step(
            "tag_prefix",
            ask_tag_prefix,
            lambda st: st.get("version_file", DEFAULT_VERSION_FILE)
            != DEFAULT_VERSION_FILE,
            label="Release tag prefix",
        ),
        Step("environments", ask_environments, label="Environments"),
        *[
            Step(f"domain:{e}", ask_domain(e), env_applies(e), label=f"Domain for {e}")
            for e in ENVIRONMENTS
        ],
        Step("infra", ask_host, label="Infrastructure and host"),
        Step(
            "target_host",
            ask_target,
            lambda st: not derived(st, "target_host"),
            label="Target host",
        ),
        Step(
            "recipient_host",
            ask_recipient("Host", "recipient_host"),
            lambda st: not derived(st, "recipient_host"),
            label="Host recipient",
        ),
        Step(
            "recipient_recovery",
            ask_recipient("Recovery", "recipient_recovery"),
            lambda st: not derived(st, "recipient_recovery"),
            label="Recovery recipient",
        ),
        Step(
            "internal_port",
            number("Internal port", "internal_port", 3000, 1, 65535),
            label="Internal port",
        ),
        Step(
            "healthcheck_path",
            lambda st: text(
                "Healthcheck path",
                st.get("healthcheck_path", "/"),
                lambda v: v.startswith("/") or "starts with /",
            ),
            label="Healthcheck path",
        ),
        Step(
            "healthcheck_timeout",
            number("Healthcheck timeout, seconds", "healthcheck_timeout", 120, 1, 3600),
            label="Healthcheck timeout",
        ),
        Step("database_mode", ask_database, label="Database"),
        Step("postgres_major", ask_major, has_database, label="PostgreSQL major"),
        Step(
            "backup_enabled",
            ask_schedule,
            lambda st: st.get("database_mode") == "docker",
            label="Scheduled backups",
        ),
        Step(
            "backup_interval",
            number("Backup every N minutes", "backup_interval", 15, 15, 1440),
            lambda st: st.get("database_mode") == "docker"
            and st.get("backup_enabled", True),
            label="Backup interval",
        ),
        Step(
            "backup_retain",
            number("Keep N dumps locally", "backup_retain", 3, 1, 100),
            lambda st: st.get("database_mode") == "docker"
            and st.get("backup_enabled", True),
            label="Dumps to keep",
        ),
        Step("restore_query", ask_query, has_database, label="Restore query"),
        Step("secret_names", ask_secret_names, label="Secret names"),
    ]

    def shown(state, step):
        value = state.get(step.key)
        if step.key == "infra":
            return f"{derived(state, 'target_host') or 'typed below'} · core {derived(state, 'core_pin') or '—'}"
        if isinstance(value, bool):
            return "yes" if value else "no"
        if isinstance(value, (tuple, list)):
            return ", ".join(str(v) for v in value)
        return "" if value is None else str(value)

    review = review_screen(questionary, style, steps, shown, "Write these files?")
    state = run_wizard(steps, review=review)
    infra = state.get("infra") or {}
    environments = state["environments"]
    version_file = state.get("version_file", DEFAULT_VERSION_FILE)
    return AppAnswers(
        project=state["project"],
        owner=state["owner"],
        environments=environments,
        domains={e: state[f"domain:{e}"] for e in environments},
        target_host=infra.get("target_host") or state.get("target_host", ""),
        recipient_host=infra.get("recipient_host") or state.get("recipient_host", ""),
        recipient_recovery=infra.get("recipient_recovery")
        or state.get("recipient_recovery", ""),
        internal_port=state["internal_port"],
        healthcheck_path=state["healthcheck_path"],
        healthcheck_timeout=state["healthcheck_timeout"],
        database_mode=state["database_mode"],
        backup_enabled=state.get("backup_enabled", True),
        postgres_major=state.get("postgres_major", 18),
        backup_interval=state.get("backup_interval", 15),
        backup_retain=state.get("backup_retain", 3),
        restore_query=state.get("restore_query", "SELECT 1"),
        secret_names=state["secret_names"],
        version_file=version_file,
        tag_prefix=(
            state.get("tag_prefix") or suggested_tag_prefix(version_file)
            if version_file != DEFAULT_VERSION_FILE
            else DEFAULT_TAG_PREFIX
        ),
        **({"core_pin": infra["core_pin"]} if infra.get("core_pin") else {}),
    )


def host_steps(
    questionary, style, text, known: dict, published: dict, suffix, prefix=""
):
    """The questions a host needs; shared by ``new host`` and ``new company-infra``.

    ``known`` holds what an existing host already answered (or Nones), and the
    recovery question is asked only when nothing is published yet.
    """
    from .hosts import HOST_PATTERN, INTERFACE_PATTERN, IPV4_PATTERN
    from .scaffold import DOMAIN_PATTERN
    from .wizard import CANCEL, Step

    def ask_name(state):
        return text(
            f"{prefix}Host name",
            state.get("name", ""),
            lambda v: bool(HOST_PATTERN.match(v)) or "lowercase, digits and dashes",
        )

    def ask_public(state):
        return text(
            "Public address from the provider",
            state.get("public_address", ""),
            lambda v: bool(IPV4_PATTERN.match(v) or DOMAIN_PATTERN.match(v))
            or "IPv4 or hostname",
        )

    def ask_tailnet(state):
        default = state.get("tailnet") or (
            f"{state['name']}.{suffix}" if suffix else ""
        )
        return text(
            "Tailnet address (MagicDNS name)",
            default,
            lambda v: bool(DOMAIN_PATTERN.match(v)) or "lowercase, at least one dot",
        )

    def ask_interface(state):
        return text(
            "Public network interface",
            state.get("interface") or known.get("interface") or "eth0",
            lambda v: bool(INTERFACE_PATTERN.match(v))
            or "an interface name such as eth0",
        )

    def ask_ssh(state):
        default = (
            state.get("ssh_key")
            or known.get("ssh_key")
            or f"~/.ssh/{state['name']}-ops"
        )
        return text(
            "Operator SSH private key", default, lambda v: bool(v) or "required"
        )

    def ask_keys_dir(state):
        return text(
            "Directory for age keys",
            state.get("keys_dir") or known.get("keys_dir") or "~/.config/platform-keys",
            lambda v: bool(v) or "required",
        )

    def ask_recovery(state):
        if published.get("recovery"):
            return False
        answer = questionary.confirm(
            "No recovery recipient is published yet. Generate the company recovery key now?",
            default=True,
            style=style,
        ).ask()
        return CANCEL if answer is None else answer

    return [
        Step("name", ask_name, label="Host"),
        Step("public_address", ask_public, label="Public address"),
        Step("tailnet", ask_tailnet, label="Tailnet address"),
        Step("interface", ask_interface, label="Interface"),
        Step("ssh_key", ask_ssh, label="SSH key"),
        Step("keys_dir", ask_keys_dir, label="Keys dir"),
        Step("recovery", ask_recovery, label="Recovery key"),
    ]


def host_from_state(state: dict, offsite: bool) -> "HostAnswers":
    from .hosts import HostAnswers

    return HostAnswers(
        name=state["name"],
        public_address=state["public_address"],
        tailnet=state["tailnet"],
        interface=state["interface"],
        ssh_key=state["ssh_key"],
        keys_dir=state["keys_dir"],
        offsite=offsite,
        recovery_needed=bool(state.get("recovery")),
    )


def tailnet_suffix(fallback=None):
    from .tailnet import read_tailnet

    if fallback:
        return fallback
    tailnet = read_tailnet()
    if tailnet.self_dns and "." in tailnet.self_dns:
        return tailnet.self_dns.rstrip(".").split(".", 1)[1]
    return None


def shown_host(state, step):
    if step.key == "recovery":
        return "generate now" if state["recovery"] else "already published"
    return state[step.key]


def ask_new_host(context: Context, questionary, style) -> "HostAnswers":
    """Two age keys are made, not asked; the rest defaults to what the last host answered."""
    from .hosts import defaults_from, offsite_enabled
    from .recipients import read_recipients
    from .wizard import run_wizard

    root = context.root
    text, _ = make_prompts(questionary, style)
    known = defaults_from(root)
    steps = host_steps(
        questionary,
        style,
        text,
        known,
        read_recipients(root),
        tailnet_suffix(known["suffix"]),
    )
    review = review_screen(
        questionary,
        style,
        steps,
        shown_host,
        "Write these files and generate the keys?",
    )
    state = run_wizard(steps, review=review)
    return host_from_state(state, offsite_enabled(root))


def ask_company(questionary, style, root: Path) -> "CompanyAnswers":
    from .company import (
        ACME_PRODUCTION,
        ACME_STAGING,
        COMPANY_PATTERN,
        EMAIL_PATTERN,
        SSH_PUBLIC_PATTERN,
        CompanyAnswers,
    )
    from .wizard import BACK, CANCEL, Step, run_wizard

    text, select = make_prompts(questionary, style)
    user = os.environ.get("USER") or "operator"

    def ask_company_name(state):
        return text(
            "Company (short, lowercase)",
            state.get("company")
            or (root.name if COMPANY_PATTERN.match(root.name) else ""),
            lambda v: bool(COMPANY_PATTERN.match(v)) or "lowercase, digits and dashes",
        )

    def ask_email(state):
        return text(
            "ACME contact email (Let's Encrypt notices)",
            state.get("acme_email", ""),
            lambda v: bool(EMAIL_PATTERN.match(v)) or "an email address",
        )

    def ask_ca(state):
        return select(
            "ACME directory",
            [ACME_STAGING, ACME_PRODUCTION],
            lambda v: (
                "staging — start here, switch after acceptance"
                if v == ACME_STAGING
                else "production — rate-limited on failed validations"
            ),
        )

    def ask_operator(state):
        return text(
            "Your name (key comment ops:<name>)",
            state.get("operator") or user,
            lambda v: bool(v.strip()) or "required",
        )

    def ask_operator_key(state):
        return text(
            "Your ops SSH private key (generated if missing)",
            state.get("operator_key") or f"~/.ssh/{state['company']}-ops",
            lambda v: bool(v) or "required",
        )

    def ask_second(state):
        answer = text(
            "Second operator's public key line (Enter to skip)",
            state.get("second", ""),
            lambda v: v == ""
            or bool(SSH_PUBLIC_PATTERN.match(v.strip()))
            or "an OpenSSH public key line",
        )
        return answer

    company = [
        Step("company", ask_company_name, label="Company"),
        Step("acme_email", ask_email, label="ACME email"),
        Step("acme_ca", ask_ca, label="ACME CA"),
        Step("operator", ask_operator, label="Operator"),
        Step("operator_key", ask_operator_key, label="Ops SSH key"),
        Step("second", ask_second, label="Second operator"),
    ]
    known = {"ssh_key": None, "keys_dir": None, "interface": None}

    def keys_dir_default(state):
        return f"~/.config/platform-keys/{state['company']}"

    host = host_steps(
        questionary, style, text, known, {}, tailnet_suffix(), prefix="First "
    )

    def ask_host_ssh(state):
        return text(
            "Operator SSH private key",
            state.get("ssh_key") or state["operator_key"],
            lambda v: bool(v) or "required",
        )

    def ask_host_keys_dir(state):
        return text(
            "Directory for age keys",
            state.get("keys_dir") or keys_dir_default(state),
            lambda v: bool(v) or "required",
        )

    overrides = {"ssh_key": ask_host_ssh, "keys_dir": ask_host_keys_dir}
    host = [
        replace(step, ask=overrides[step.key]) if step.key in overrides else step
        for step in host
    ]
    steps = company + host

    def shown(state, step):
        if step.key == "acme_ca":
            return "staging" if state["acme_ca"] == ACME_STAGING else "production"
        if step.key == "second":
            return state["second"][:40] + "…" if state["second"] else "none yet"
        if step.key in {
            "recovery",
            "name",
            "public_address",
            "tailnet",
            "interface",
            "ssh_key",
            "keys_dir",
        }:
            return shown_host(state, step)
        return state[step.key]

    review = review_screen(
        questionary, style, steps, shown, "Create the repository and generate the keys?"
    )
    state = run_wizard(steps, review=review)
    return CompanyAnswers(
        company=state["company"],
        acme_email=state["acme_email"],
        acme_ca=state["acme_ca"],
        operator=state["operator"],
        operator_key=state["operator_key"],
        extra_ops_keys=(state["second"].strip(),) if state["second"].strip() else (),
        host=host_from_state(state, offsite=False),
    )


def run_new_company(context: Context, questionary, style) -> int:
    from .company import (
        ANSIBLE_CORE,
        CONTROLLER_PYTHON,
        CompanyError,
        controller_python,
        next_steps,
        venv_commands,
        write_company,
    )
    from .wizard import Cancelled

    if context.kind in ("infra", "app"):
        print(
            f"{RED}new company-infra starts from an empty directory, not inside {context.kind} {context.root}{RESET}"
        )
        return 2
    root = Path.cwd()
    try:
        answers = ask_company(questionary, style, root)
        print()
        print(
            f"{DIM}→ ssh-keygen -t ed25519 -f {answers.operator_key} (if missing){RESET}"
        )
        print(f"{DIM}→ age-keygen --output {answers.host.age_key}{RESET}")
        print(f"{DIM}→ age-keygen --output {answers.host.recovery_key}{RESET}")
        result = write_company(root, answers)
    except CompanyError as error:
        print(f"{RED}{error}{RESET}")
        return 1
    except Cancelled:
        print("cancelled — nothing written")
        return 130

    for label, recipient in result.recipients.items():
        print(f"{GREEN}{label}: {recipient}{RESET}")
    print(f"{GREEN}ops key: {result.operator_public_key[:40]}…{RESET}")
    print("Written (nothing committed):")
    for relative in result.written:
        print(f"  {relative}")
    if result.git_initialised:
        print(f"{DIM}git init done; registered in ~/.config/platform/config.yml{RESET}")

    python = controller_python()
    if python is None:
        low, high = CONTROLLER_PYTHON
        print(
            f"{RED}no Python {low[0]}.{low[1]}–{high[0]}.{high[1]} on this machine;"
            f" ansible-core {ANSIBLE_CORE} runs on nothing newer{RESET}"
        )
        print(
            "  Install one (python3.11 from Homebrew, or the Xcode command line"
            " tools) and run the venv step by hand:"
        )
        # Shown, not offered: running them with the Python at hand would
        # build the very venv this check exists to prevent.
        for command in venv_commands("python3.11"):
            print(f"  {command}")
        print()
        print(next_steps(answers, result))
        print(f"{DIM}  handbook: {HANDBOOK}#/flow-new-host{RESET}")
        return 0
    commands = venv_commands(python)
    print()
    print("Controller venv and the pinned collection:")
    for command in commands:
        print(f"  {command}")
    answer = questionary.confirm(
        "Run these now? (a couple of minutes)", default=True, style=style
    ).ask()
    if answer:
        for command in commands:
            print(f"{DIM}→ {command}{RESET}")
            completed = subprocess.run(command, shell=True, cwd=str(root))
            if completed.returncode != 0:
                print(f"{RED}failed: {command}{RESET}")
                return 1
        print(f"{GREEN}collection installed{RESET}")

    print()
    print(next_steps(answers, result))
    print(f"{DIM}  handbook: {HANDBOOK}#/flow-new-host{RESET}")
    return 0


def run_new_host(context: Context, questionary, style) -> int:
    from .hosts import HostError, next_steps, plan_host, write_host
    from .wizard import Cancelled

    if context.kind != "infra":
        print(f"{RED}new host works inside an infrastructure repository{RESET}")
        return 2
    try:
        answers = ask_new_host(context, questionary, style)
        plan = plan_host(context.root, answers)
        print()
        for label, path in plan.keys:
            print(f"{DIM}→ age-keygen --output {path}{RESET}")
        for path in plan.passwords:
            print(f"{DIM}→ random password, mode 0600 → {path}{RESET}")
        recipients = write_host(context.root, answers, plan)
    except HostError as error:
        print(f"{RED}{error}{RESET}")
        return 1
    except Cancelled:
        print("cancelled — nothing written")
        return 130

    for label, recipient in recipients.items():
        print(f"{GREEN}{label}: {recipient}{RESET}")
    print("Written (nothing committed):")
    for relative in plan.files:
        print(f"  {relative}")
    print()
    print(next_steps(answers, recipients))
    print(f"{DIM}  handbook: {HANDBOOK}#/flow-new-host{RESET}")
    return 0


def run_new_app(context: Context, questionary, style) -> int:
    from .wizard import Cancelled
    from .scaffold import (
        ScaffoldError,
        encrypt_secrets,
        existing_targets,
        next_steps,
        render_app,
        validate_app,
        write_files,
    )

    root = context.root if context.kind != "nowhere" else Path.cwd()
    try:
        answers = ask_app(context, questionary, style)
        files = render_app(answers)
        clashes = existing_targets(root, files)
        if clashes:
            print(f"{RED}refusing to overwrite: {', '.join(clashes)}{RESET}")
            print(
                "new app never edits what is already there; remove or rename these first"
            )
            return 1
        print()
        print(f"{DIM}→ writing {len(files)} files under {root}{RESET}")
        written = write_files(root, files)
        encrypted = encrypt_secrets(root, files)
        report = validate_app(root, files)
        from .secrets import enable_hooks

        hooks = enable_hooks(root)
    except ScaffoldError as error:
        print(f"{RED}{error}{RESET}")
        return 1
    except Cancelled:
        print("cancelled — nothing written")
        return 130

    failed = 0
    for relative, errors in report.items():
        if errors:
            failed += 1
            print(f"{RED}invalid application contract: {relative}{RESET}")
            for error in errors:
                print(f"  - {error}")
        else:
            print(f"{GREEN}valid application contract: {relative}{RESET}")
    for relative in encrypted:
        print(f"{GREEN}encrypted: {relative}{RESET}")
    if hooks:
        lefthook_hint(root)
    else:
        print(
            f"{DIM}not a git repository yet — after git init: git config core.hooksPath .githooks{RESET}"
        )
    print()
    print(next_steps(answers, written))
    print(f"{DIM}  handbook: {HANDBOOK}#/flow-new-app{RESET}")
    return 1 if failed else 0


def run_new(context: Context, target: Optional[str]) -> int:
    questionary, style = load_prompts()

    if target is None:
        # Choice titles are prompt_toolkit formatted text, not a terminal
        # stream: styling goes through a class, never through escape codes.
        target = choose(
            questionary,
            style,
            "What do you want to create?",
            [name for name, _ in NEW_TARGETS],
            lambda name: [
                ("", f"{name:<14}"),
                ("class:instruction", dict(NEW_TARGETS)[name]),
            ],
        )

    if target == "app":
        return run_new_app(context, questionary, style)
    if target == "host":
        return run_new_host(context, questionary, style)
    if target == "company-infra":
        return run_new_company(context, questionary, style)

    print()
    print(f"{DIM}→ scaffold '{target}' is not wired yet.{RESET}")
    return 0


def run_secrets(context: Context, argv: list) -> int:
    """platform secrets push [env] [--stale] [--stage] | pull <env>."""
    from .secrets import (
        SecretsError,
        candidate_age_keys,
        enable_hooks,
        pull_env,
        stage,
        staged_plaintext,
        sync,
    )

    if context.kind != "app":
        print(
            "secrets needs an application repository (deploy/platform.<env>.yml)",
            file=sys.stderr,
        )
        return 2
    action = argv[0] if argv else "push"
    flags = {a for a in argv[1:] if a.startswith("--")}
    names = [a for a in argv[1:] if not a.startswith("--")]
    root = context.root
    try:
        if action == "pull":
            if not names:
                print("platform secrets pull <environment>", file=sys.stderr)
                return 2
            path = pull_env(
                root,
                names[0],
                key_files=candidate_age_keys(context.host_for(names[0])),
            )
            print(
                f"{GREEN}written: {path.relative_to(root)}{RESET}  (mode 0600, ignored by git)"
            )
            return 0
        if action != "push":
            print(f"unknown secrets action: {action}", file=sys.stderr)
            return 2
        leaked = staged_plaintext(root)
        if leaked:
            print(
                f"{RED}refusing: staged plaintext {', '.join(leaked)} — .env.* never enters git{RESET}"
            )
            return 1
        results = sync(
            root, only=names[0] if names else None, stale_only="--stale" in flags
        )
        if not results:
            print("no environments found under deploy/", file=sys.stderr)
            return 1
        to_stage = []
        for result in results:
            mark = GREEN + "✓" + RESET if result.written else DIM + "–" + RESET
            note = (
                f" (dropped {', '.join(result.dropped)}: the platform provides it)"
                if result.dropped
                else ""
            )
            print(f" {mark} {result.environment:<12} {result.reason}{note}")
            if result.written:
                to_stage.append(f"deploy/secrets.{result.environment}.sops.yaml")
        if "--stage" in flags and to_stage:
            stage(root, to_stage)
            print(f"{DIM}  staged: {', '.join(to_stage)}{RESET}")
        enable_hooks(root)
        return 0
    except SecretsError as error:
        print(f"{RED}secrets error: {error}{RESET}", file=sys.stderr)
        return 1


def run_infra(argv: list) -> int:
    """platform infra list|add <path>|forget <path> — paths only, no secrets."""
    from .config import config_path, forget_infra, infras, register_infra

    action = argv[0] if argv else "list"
    if action == "list":
        known = infras()
        if not known:
            print(
                "No infrastructure registered yet. Run platform doctor inside one, or: platform infra add <path>"
            )
            return 0
        for infra in known:
            keys = f"  keys {infra.keys}" if infra.keys else ""
            print(f"{infra.name:<20} {infra.path}{keys}")
        print(f"{DIM}  {config_path()}{RESET}")
        return 0
    if len(argv) < 2:
        print(f"platform infra {action} needs a path", file=sys.stderr)
        return 2
    path = Path(argv[1]).expanduser()
    if action == "add":
        if not (path / "inventory/hosts.yml").is_file():
            print(
                f"{path} has no inventory/hosts.yml — not an infrastructure repository",
                file=sys.stderr,
            )
            return 1
        print("registered" if register_infra(path) else "already registered")
        return 0
    print("forgotten" if forget_infra(path) else "was not registered")
    return 0


def run_core_update(context: Context, argv: list) -> int:
    """Pin → install → converge twice → readiness, host by host, with versions shown."""
    from .context import read_collection_pin
    from .core_update import (
        CoreUpdateError,
        HostVersion,
        artifact_url,
        host_version,
        install_collection,
        latest_release,
        preselected,
        rewrite_pin,
    )
    from .doctor import default_collections_root, installed_collection

    root = context.root
    check_only = "--check" in argv
    installed = installed_collection(default_collections_root(Path.home()))
    have = f"v{installed['version']}" if installed else None
    pin = read_collection_pin(root)
    release = latest_release()
    print(
        f"{DIM}console v{__version__} · installed {have or '—'} · requirements.yml {pin or '—'}"
        f" · latest release {release.tag if release else '? (gh unavailable)'}{RESET}"
    )
    print()

    blocked = tailnet_gate(read_tailnet())
    versions = []
    for host in context.hosts:
        address, user, identity = host_connection(host)
        found = (
            HostVersion(address, None, blocked)
            if blocked
            else host_version(address, user, identity)
        )
        versions.append((host, found))
        mark = (
            f"{GREEN}{found.version}{RESET}"
            if found.version and found.version == pin
            else (
                f"{CYAN}{found.version}{RESET}"
                if found.version
                else f"{RED}? {found.error}{RESET}"
            )
        )
        print(f"  {host.name:<24} {mark}")
    print()

    behind = [h for h, v in versions if v.version != pin]
    if check_only:
        if behind:
            print(f"{len(behind)} host(s) do not run the pinned {pin}")
            return 1
        print(f"{GREEN}every host runs {pin}{RESET}")
        return 0

    questionary, style = load_prompts()
    text, select = make_prompts(questionary, style)
    from .wizard import BACK, CANCEL

    OTHER = "another tag…"
    candidates = []
    if release:
        candidates.append(release.tag)
    if pin and pin not in candidates:
        candidates.append(pin)
    candidates.append(OTHER)
    labels = {}
    if release:
        labels[release.tag] = f"{release.tag}  latest release"
    if pin:
        labels[pin] = f"{pin}  current pin — reinstall and converge only"
    labels[OTHER] = "type a release tag"
    target = select("Target core version", candidates, lambda v: labels.get(v, v))
    if target in (BACK, CANCEL):
        print("cancelled — nothing changed")
        return 130
    if target == OTHER:
        target = text(
            "Release tag", "", lambda v: v.startswith("v") or "a tag such as v0.16.1"
        )
        if target in (BACK, CANCEL):
            print("cancelled — nothing changed")
            return 130

    if release and target == release.tag and release.notes.strip():
        print()
        print(f"{BOLD}Release notes {release.tag}{RESET}")
        for line in release.notes.strip().splitlines()[:40]:
            print(f"  {line}")
        print()
    if target != f"v{__version__}":
        print(
            f"{DIM}this console is v{__version__}; after the hosts move to {target},"
            f" update the console too (git pull in the core checkout, or pipx upgrade){RESET}"
        )

    try:
        if target != pin:
            path = root / "requirements.yml"
            new_text = rewrite_pin(path.read_text(encoding="utf-8"), target)
            print(f"{DIM}→ requirements.yml: {pin or 'no pin'} → {target}{RESET}")
            if not questionary.confirm(
                "Move the pin? (not committed)", default=True, style=style
            ).ask():
                print("cancelled — nothing changed")
                return 130
            path.write_text(new_text, encoding="utf-8")
            print(
                f"{GREEN}pinned {target} in requirements.yml — commit it as its own change{RESET}"
            )

        print(
            f"{DIM}→ .venv/bin/ansible-galaxy collection install --force --requirement requirements.yml{RESET}"
        )
        print(
            f"{DIM}  (falls back to {artifact_url(target)} when Galaxy times out){RESET}"
        )
        if not questionary.confirm(
            "Install the collection?", default=True, style=style
        ).ask():
            print(
                "stopped after the pin — install and converge by hand or run update again"
            )
            return 0
        used = install_collection(root, target)
        print(f"{GREEN}installed: {used}{RESET}")
    except CoreUpdateError as error:
        print(f"{RED}{error}{RESET}")
        return 1

    if blocked:
        print(f"{RED}{blocked}{RESET}")
        print(
            f"{DIM}  converge needs the tailnet — handbook: {HANDBOOK}#/flow-incidents{RESET}"
        )
        return 1
    ticked = preselected({h.name: v.version for h, v in versions}, target)
    choices = [
        questionary.Choice(
            f"{h.name}  ({v.version or '?'})",
            value=h.name,
            checked=h.name in ticked,
        )
        for h, v in versions
    ]
    chosen = questionary.checkbox(
        "Converge which hosts?",
        choices=choices,
        style=style,
        instruction="(space to toggle, enter to confirm)",
    ).ask()
    if not chosen:
        print("no hosts chosen — the pin and the collection are updated, hosts are not")
        print(f"{DIM}  space ticks a host, Enter confirms the ticked ones{RESET}")
        return 0

    code = converge_hosts(
        root,
        chosen,
        confirm=lambda: questionary.confirm(
            "Run converge twice on these hosts?", default=True, style=style
        ).ask(),
    )
    if code != 0:
        return code

    print()
    print(
        f"{GREEN}{', '.join(chosen)}: {target}, second converge changed nothing, readiness passed{RESET}"
    )
    print(
        "Next: commit requirements.yml; in every application that deploys here: platform update"
    )
    print(f"{DIM}  handbook: {HANDBOOK}#/flow-core-update{RESET}")
    return 0


def lefthook_hint(root: Path, only_when_missing: bool = False) -> None:
    """Say how the hooks run here; with lefthook, what its file still has to run."""
    from .secrets import lefthook_config, lefthook_missing

    config = lefthook_config(root)
    if config is None:
        if not only_when_missing:
            print(
                f"{GREEN}hooks enabled: core.hooksPath=.githooks, push.followTags=true{RESET}"
            )
        return
    missing = lefthook_missing(root)
    if not missing:
        if not only_when_missing:
            print(f"{GREEN}hooks: {config.name} runs the platform's three hooks{RESET}")
        return
    print(
        f"{RED}{config.name} runs this repository's hooks, so core.hooksPath is left alone."
        f" Add a job to it under each hook:{RESET}"
    )
    for name in missing:
        print(f"  {name}: run .githooks/{name}")


def run_update(context: Context, argv: list) -> int:
    """Rewrite the platform-owned files from the console's templates, after a look."""
    from .update import (
        UpdateError,
        apply,
        console_ahead_of_hosts,
        gather_facts,
        plan,
        reencrypt_environments,
        render_managed,
    )

    assume_yes = "--yes" in argv
    check_only = "--check" in argv

    if context.kind == "infra":
        return run_core_update(context, argv)

    if context.kind != "app":
        print(
            "platform update works inside an application repository"
            " (one with deploy/platform.<environment>.yml)",
            file=sys.stderr,
        )
        return 2

    # --host staging=<tailnet name> moves one environment to another host;
    # deploy.yml remembers it, so it is said once.
    moves = {}
    for index, word in enumerate(argv):
        value = (
            word[len("--host=") :]
            if word.startswith("--host=")
            else argv[index + 1] if word == "--host" and index + 1 < len(argv) else None
        )
        if value is None:
            continue
        name, _, host = value.partition("=")
        if not name or not host:
            print("--host takes <environment>=<host>", file=sys.stderr)
            return 2
        moves[name] = host

    def option(name: str):
        for word in argv:
            if word.startswith(f"--{name}="):
                return word[len(name) + 3 :]
        return None

    try:
        facts = gather_facts(
            context,
            Path.home(),
            hosts=moves,
            version_file=option("version-file"),
            tag_prefix=option("tag-prefix"),
        )
    except UpdateError as error:
        print(f"{RED}{error}{RESET}")
        return 1

    if console_ahead_of_hosts(facts.core_pin):
        print(
            f"{RED}this console is v{__version__} but {facts.pin_source} pins {facts.core_pin}:"
            f" a workflow from a newer core may ask the host for what it lacks{RESET}"
        )
        print("update the hosts first — handbook #/flow-core-update")
        return 1

    changes = plan(context.root, render_managed(facts))
    print(
        f"{DIM}templates v{__version__} · core pin {facts.core_pin} from {facts.pin_source}"
        f" · recipients from {facts.recipients_source}{RESET}"
    )
    print()

    labels = {
        "same": f"{DIM}=  up to date{RESET}",
        "create": f"{GREEN}+  missing, will be created{RESET}",
        "update": f"{CYAN}~  will be rewritten{RESET}",
        "adopt": f"{CYAN}~  identical; will gain the platform-managed marker{RESET}",
        "merge": f"{CYAN}~  missing lines will be appended{RESET}",
        "owned": f"{RED}!  owned by the application (no marker) — differs, left alone{RESET}",
    }
    for change in changes:
        print(f"  {change.path:<36} {labels[change.kind]}")
    pending = [change for change in changes if change.writes]
    owned = [change for change in changes if change.kind == "owned"]
    print()

    for change in pending + owned:
        if change.kind in {"adopt"}:
            continue
        for line in change.diff().splitlines():
            colour = (
                GREEN if line.startswith("+") else RED if line.startswith("-") else DIM
            )
            print(f"{colour}{line}{RESET}")
        print()

    if owned:
        print(
            f"{DIM}owned files are yours: apply the diff by hand, or restore the"
            f" '# platform-managed' first line to hand them back{RESET}"
        )
    if not pending:
        print(f"{GREEN}nothing to update{RESET}")
        return 0
    if check_only:
        print(f"{len(pending)} file(s) behind the templates")
        return 1

    if not assume_yes:
        questionary, style = load_prompts()
        answer = questionary.confirm(
            f"Rewrite {len(pending)} file(s)? (nothing is committed)",
            default=True,
            style=style,
        ).ask()
        if not answer:
            print("cancelled — nothing written")
            return 130

    written = apply(context.root, changes)
    for relative in written:
        print(f"{GREEN}written: {relative}{RESET}")

    stale = reencrypt_environments(changes, facts.environments)
    if stale:
        from .secrets import SecretsError, encrypt_env, env_path

        for environment in stale:
            if not env_path(context.root, environment).is_file():
                print(
                    f"{DIM}deploy/secrets.{environment}.sops.yaml still carries the old"
                    f" recipients: no .env.{environment} here — platform secrets pull"
                    f" {environment} with a key, then platform secrets push{RESET}"
                )
                continue
            try:
                result = encrypt_env(context.root, environment)
            except SecretsError as error:
                print(f"{RED}{error}{RESET}")
                return 1
            print(
                f"{GREEN}re-encrypted for the new recipients: {result.written}{RESET}"
            )

    lefthook_hint(context.root, only_when_missing=True)
    print()
    print(
        "Review with git diff, then commit — the pin and the templates move as one reviewed change."
    )
    print(f"{DIM}  handbook: {HANDBOOK}#/flow-core-update{RESET}")
    return 0


def run_doctor(context: Context) -> int:
    """Non-interactive on purpose: it has to work from a script and over a pipe."""
    findings = diagnose(context, read_tailnet())
    marks = {
        "ok": f"{GREEN}✓{RESET}",
        "fail": f"{RED}✗{RESET}",
        "skip": f"{DIM}–{RESET}",
    }
    failed = 0

    for finding in findings:
        failed += finding.failed
        line = f" {marks[finding.status]} {finding.title:<40} {finding.detail}"
        if finding.failed and finding.anchor:
            line += f"  {DIM}→ {HANDBOOK}{finding.anchor}{RESET}"
        print(line)

    print()
    if failed:
        print(f"{RED}{failed} check(s) failed{RESET}")
        return 1
    print(f"{GREEN}all checks passed{RESET}")
    return 0


def run(argv: list, start: Optional[Path] = None) -> int:
    context = detect(start)

    if context.kind == "host":
        print(
            "This is a platform host. The operator console runs on your workstation;"
            " here, use: sudo -n platform <command>",
            file=sys.stderr,
        )
        return 2

    banner(context, stream=sys.stdout if sys.stdout.isatty() else sys.stderr)

    if context.kind == "infra":
        from .config import register_infra

        if register_infra(context.root):
            print(
                f"{DIM}registered this infrastructure for new app and doctor: {context.root}{RESET}\n"
            )

    if argv and argv[0] == "infra":
        return run_infra(argv[1:])

    if argv and argv[0] == "secrets":
        return run_secrets(context, argv[1:])

    if argv and argv[0] == "doctor":
        return run_doctor(context)

    if argv and argv[0] == "update":
        if ("--yes" in argv or "--check" in argv) or (
            sys.stdin.isatty() and sys.stdout.isatty()
        ):
            return run_update(context, argv[1:])
        print(
            "platform update asks before writing; pass --yes or --check without a terminal",
            file=sys.stderr,
        )
        return 2

    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("The console is interactive and needs a terminal.", file=sys.stderr)
        return 2

    try:
        if argv and argv[0] == "new":
            return run_new(context, argv[1] if len(argv) > 1 else None)
        return run_menu(context)
    except ConsoleUnavailable as error:
        print(f"platform: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print()
        return 130
