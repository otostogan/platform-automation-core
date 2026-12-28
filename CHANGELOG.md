# Changelog

All notable changes to Platform Automation Core are documented here.

The project follows Semantic Versioning after the initial private migration
release.

## [Unreleased]

## [0.39.3] - 2026-12-28

- Nothing installs through Ansible Galaxy any more. `community.general`
  8.6.0 is taken from its source repository on GitHub, pinned by the commit
  of the tag, in the core's own `requirements.yml`, in the template
  `platform new company-infra` writes and in the consumer example. Galaxy was
  down for days: every check and release of the core, and every installation
  on a clean machine, stopped on a service that holds none of our code. The
  content is the same; the installation builds it from source and needs
  `git`.
- The consumer converge workflow installs `requirements.yml` before the
  collection artifact. In the old order the artifact's declared dependency
  sent `ansible-galaxy` to Galaxy on a clean runner.
- `platform update` in an infrastructure installs the core without resolving
  dependencies when the requirements file cannot be installed, so an
  infrastructure that still names Galaxy can move its pin during an outage.
- `Deploy without GitHub` accepts the release tag of an application in a
  monorepo. The tag pattern was fixed at `vX.Y.Z`, so a checkout at
  `crm-v0.1.0` was refused with "HEAD is not at a release tag". The console
  now reads the application's prefix from its `release.yml`, as the ordinary
  Deploy does, and asks git only for tags with that prefix — one commit may
  carry the tag of another application too.

## [0.39.2] - 2026-12-04

- A deployment of an application whose first domain is closed by `auth` no
  longer ends in a failed workflow on its first run. The last step asked the
  proxy for the healthcheck path with `curl --fail`, and before the host has
  its certificate a closed host answers 401 — after the release was already
  serving. The step now reads the answer: on a closed host 401 is expected
  and anything else fails, an open door included.
- The same step no longer takes the proxy's redirect to HTTPS for an answer.
  Once a host has its certificate, every deployment was verified by a 301
  alone, which proves neither the application nor a password. The redirect
  is followed to the same address over HTTPS on the host; a closed host must
  answer 401 there and an open one 2xx or 3xx.

## [0.39.1] - 2026-12-04

- `Grafana: issue a read-only token` in the console: a Viewer service
  account `platform-read` and a thirty-day token, written beside the admin
  password with mode 0600. It reads dashboards and queries Loki and
  Prometheus, and cannot edit, administer or reach the host. The console
  prints ready queries that read the token and the tunnel's address from
  files.
- A tunnel takes the next free local port when its usual one is busy, so the
  Grafanas of two hosts — or two database tunnels — are open at once. An
  open Grafana tunnel writes its address to `<host>-grafana.url` and removes
  the file when it closes.

## [0.39.0] - 2026-12-04

- `database.diagnostics` in the manifest, for a database the platform runs:
  `slow_query_ms` logs statements slower than the threshold with their text
  and never with their parameter values, and `statement_statistics: true`
  loads `pg_stat_statements` and creates the extension. The settings go to
  PostgreSQL on its command line rather than into the data volume, so they
  are visible in the manifest, identical on every stand, and applied by a
  restart of the database on the next deployment.
- A third standard dashboard, Database: whether the database answers, its
  size, connections against `max_connections`, the oldest open transaction,
  cache use, transactions, rows and blocks for every platform database with
  no declaration, and — with `statement_statistics` — the statements the
  database spends its time on, with calls, mean time and rows, next to the
  slow-statement log. The platform asks each database from inside its
  container every thirty seconds; no exporter, credential or network is
  added.
- A password rotation switches statement logging off for its own session, so
  the statement that carries the new password cannot reach the log through a
  slow-statement threshold or a failure.

## [0.38.2] - 2026-11-26

- `platform update` in an application no longer refuses when the console is
  only a patch release ahead of the hosts: it compares major and minor. A
  patch never changes what the workflows ask of a host, so a console-only
  fix no longer costs a round of converges that change nothing.

## [0.38.1] - 2026-11-26

- `platform new app` asks for the version file and the release tag prefix in
  a monorepo, and writes the workflows and hooks for them at once. It offers
  the root `package.json` and every workspace package that carries a
  version, and suggests the prefix from the directory name (`apps/crm`
  gives `crm-v`). A repository that is the application is asked nothing new.

## [0.38.0] - 2026-11-26

- An application inside a monorepo: `platform update --version-file <path>
  --tag-prefix <prefix>` says where the project's version lives and how its
  release tag starts (`crm-v` gives `crm-v1.2.3`). The build, release and
  deploy workflows and the three hooks follow both; later updates read them
  back from `release.yml`. The defaults, `package.json` and `v`, render the
  templates exactly as before.
- A repository whose hooks lefthook runs keeps them: the console no longer
  points `core.hooksPath` at `.githooks` there, which switched the
  repository's own checks off. The platform's scripts stay in `.githooks/`
  and are run from the lefthook file; `platform doctor` names the hook it
  does not run yet.
- The pre-commit hook asks for the console only when there is something to
  encrypt: without a local `.env.<environment>` it passes, so a contributor
  who never touches secrets needs no `platform` binary.

## [0.37.1] - 2026-11-23

- `platform update --host <environment>=<host>` is accepted on the command
  line: 0.37.0 documented the option and never registered it, so the command
  refused it as an unrecognised argument.

## [0.37.0] - 2026-11-23

- Environments of one application may live on different hosts.
  `platform update --host <environment>=<host>` moves one of them:
  `target_host` in `deploy.yml` becomes a lookup by the dispatched
  environment, and `.sops.yaml` gets a rule per environment, so each secrets
  file is encrypted for the host it is deployed to and for that
  infrastructure's recovery key. Only the moved environment is re-encrypted.
  Later updates read the hosts back from `deploy.yml`. The console's menu,
  `platform doctor` and `platform secrets pull` address the host of the
  chosen environment; the workflow's core pin follows the oldest of the
  hosts. An application on one host is rendered exactly as before.

## [0.36.1] - 2026-11-04

- `platform secrets pull` finds the private key itself: the console offers
  sops the host key named by the infrastructure's `local-secrets.yml` or its
  key directory, then every recovery key it knows, and names the files it
  tried when none opens the ciphertext. `SOPS_AGE_KEY_FILE` is only needed
  for a key outside the registered infrastructures.

## [0.36.0] - 2026-11-03

- Scheduled SQL exports by e-mail: a manifest with `database.mode: docker`
  may declare `exports` — an SMTP relay (password named by `password_env`
  and read from the release's secrets) and up to twenty jobs, each a name,
  a systemd calendar `schedule`, recipients and a query. The host runs the
  query in the database container as the application's role, in a
  read-only transaction limited to ten minutes, and mails the CSV (gzip
  with `compress: true`, 20 MB at most) over TLS. A deploy writes one
  `platform-export@<project>-<environment>-<name>.timer` per job after
  `systemd-analyze calendar` accepts the schedule and removes the timers
  of jobs that left the manifest; `retire` and `purge` remove them all.
  `platform export` runs a job now, `platform exports` and `platform
  status` show each job's last run from its card under
  `/var/lib/platform/exports`, the metrics export publishes
  `platform_export_scheduled`, `platform_export_last_succeeded` and
  `platform_export_last_run_timestamp_seconds`, and the new **Export
  failed** alert fires when a scheduled job's last run did not send. The
  console gains "Exports: list and last runs" and "Exports: send one now".

## [0.35.0] - 2026-11-03

- `platform exec --stdin` passes the caller's standard input to the one-off
  command, up to 1 MiB, through `compose run -T` so the bytes arrive
  untouched and the end of input reaches the command; without the flag the
  input stays closed. The console's "Run a script inside the application"
  asks for an input file on the workstation after the command and
  redirects it into ssh (`ssh -T … < file`). Nothing of the input is
  written on the host or logged. For scripts that read JSON from stdin.

## [0.34.1] - 2026-11-03

- Two alert rules watch the host itself: **Host memory low** (free memory
  below `observability_alert_host_memory_free_percent`, 10, for ten
  minutes) and **Host CPU busy** (above `observability_alert_host_cpu_percent`,
  90, for fifteen minutes). Until now only disk space was watched at the
  host level; everything else was per container.

## [0.34.0] - 2026-11-02

- Grafana gains a **Host** dashboard beside **Application**: the whole
  server — CPU, memory, disk space and I/O, network, load — with the
  containers' share split by project, and container restarts per project.
  The Application dashboard showed one project at a time and nothing of
  the machine around it.

## [0.33.2] - 2026-11-02

- A deployment waits up to a minute for the nginx fragment lock instead of
  failing at once with `another nginx fragment transaction is in progress`.
  The reconcile timer takes that lock for about a second every ten seconds,
  and a deployment landing in that second was refused for no reason.

- The restore choice shows each dump's local time and age next to the
  stamp, as the backup list does; sizes read as `810 KB` or `1.2 MB` in
  both.

## [0.33.1] - 2026-11-02

- A bucket-only dump in the restore choice shows its time, reason and size
  like the host's own dumps; `platform backups` lists `offsite_only` entries
  with their size from the bucket listing. The release stays unknown until
  the dump is fetched: the host can list the bucket but not read a card.

## [0.33.0] - 2026-11-02

- A dump that retention already removed from the host but the bucket still
  keeps can be restored from the console. `platform backups` reports such
  stamps as `offsite_only`; the console's "Database: restore" lists them as
  "in the bucket only", asks for the operator's reader credentials file
  (defaulting to `reader-s3.env` in the infrastructure's key directory),
  fetches and proves the dump with `platform verify-backup --from-offsite`
  — the key streamed on stdin, never on the host's disk — and continues with
  the usual safety dump, typed name and restore. `verify-backup` learns
  `--from-offsite` for this.

## [0.32.0] - 2026-11-02

- A backup can move from one host to another. `platform backup-import`
  (host, ops only) takes a dump re-encrypted to this host's recipients on
  standard input, proves with its own identity that the envelope opens,
  takes the card from inside the envelope and stores both under the given
  project and environment with the original stamp and `imported_from`; a
  dump this host cannot open leaves nothing behind. The console's
  application menu gains "Backups: move one here from another host": it
  lists the dumps of a host from any registered infrastructure, fetches the
  chosen one, re-keys it on the workstation with the source host's identity
  (`age -d | age -r …`, plaintext only in the pipe) to the recipients in the
  application's `.sops.yaml`, hands it to the target host and offers the
  ordinary restore. Handbook card: Команды → `backup-import`.

- The backup tables — `platform backups` on the host and the console's
  "Backups: list" — show when each dump was taken as a clock time and an
  age (`2026-11-02 12:51`, `1h ago`) next to the stamp; the console shows
  the operator's local time, the host its own. The stamp alone was UTC to
  the second and read by nobody.

- `platform new host` works in a repository whose only host is retired: it
  opens an empty `hosts: {}` group instead of refusing with `inventory has
  no all → children → platform_hosts → hosts mapping`, and takes its
  defaults — key directory, operator key, tailnet suffix, interface — from
  a retired host when no active one is left.

- A host can be retired without being deleted: moved from `platform_hosts`
  to a `retired_hosts` group in the inventory it stays described, with its
  `host_vars` and its age key, while no playbook or console action targets
  it. `platform doctor` lists such a host as one dim line and distinguishes
  an inventory of only retired hosts from an empty one. Handbook card:
  Раскладка → «Вывести хост из эксплуатации, не удаляя».

- The console can deploy without GitHub: the application menu gains
  "Deploy without GitHub (break-glass)", which does the Deploy workflow's
  three steps by hand — builds and pushes the image for the Build
  workflow's platforms, tagged by commit and by release tag; builds the
  bundle with `platform-prepare-bundle` and the recipient count from
  `deploy.yml`; transfers it to the host, verifies its digest and runs
  `platform deploy` as `ops` with the operator's own registry login on
  standard input. It refuses a dirty tree or a HEAD off a release tag,
  points at Deploy while GitHub answers unless the operator types
  `break-glass`, labels the release `<env>-<tag>-manual-<stamp>` so the
  registry of releases says a hand did it, and never prints the registry
  token. Handbook card: Команды → «deploy без GitHub».

- `platform secrets push` lets a staged `.env.example` through as well. The
  pre-commit hook already did since v0.31.1, but the console repeated the
  check without the exception, so the commit was still refused.

## [0.31.1] - 2026-10-29

- The console no longer crashes with a `subprocess.TimeoutExpired` traceback
  when the tailnet's ssh policy has `action: check`. Every remote call that
  captures ssh output — `platform … --json` over ssh, the Grafana inspect,
  `docker ps` for the logs menu, the host version read, the bootstrap
  probes — now watches stderr: when Tailscale SSH asks for the browser
  check, the console prints the link and a one-line explanation (the check
  is per session and lasts the policy's `checkPeriod`), waits up to fifteen
  minutes for the confirmation without counting it against the command's
  own patience, and continues once stderr reports
  `# Authentication checked with Tailscale SSH.`. An unconfirmed check is
  reported in one line, like any other refusal. Interactive actions (logs,
  exec, psql) show the same link in the terminal as before.

- The application pre-commit hook lets `.env.example` through. It refused
  every staged `.env.*`, including the example file that the scaffold's own
  `.gitignore` un-ignores on purpose; only the real `.env.<environment>`
  files are plaintext secrets.

## [0.31.0] - 2026-10-27

- `database.mode: none` for a static site or an application without a
  database. The block then carries only `mode` and `backup_enabled: false`;
  `postgres_major`, `backup`, `resources` and the top-level
  `restore_validation` are refused. `platform secrets push` neither requires
  nor drops `DATABASE_URL`, no backup timer is reconciled, `platform backup`,
  `restore` and `verify-backup` refuse with the reason (`restore` and
  `verify-backup` now refuse an external database up front too, instead of
  failing on a credential that does not exist), and the Compose check
  forbids `PLATFORM_DB_NETWORK` as it does for an external database.
  `platform new app` offers "none — a static site or an app without a
  database" and writes the manifest from `database_none.yml`. A placeholder
  `DATABASE_URL` and a `restore_validation` nobody can run are no longer
  needed in such a manifest.

- `platform new app` writes a Compose file without the `db` network when
  the database is external or absent. It used to name
  `PLATFORM_DB_NETWORK` regardless, which the deployment check refuses for
  anything but a platform-owned database.

- `platform new app` lowercases the ghcr.io owner, whether it is derived
  from the git remote or typed into the wizard, and `validate_answers`
  rejects a mixed-case one. An org named `ParadigmaDev` used to produce
  `ghcr.io/ParadigmaDev/<project>`, which the manifest schema refuses and
  GHCR would have lowercased anyway.

## [0.30.1] - 2026-10-22

- A `compose run` container — a migration, a one-off command — is labelled
  `<service> · one-off` in metrics and logs instead of borrowing the
  service's plain name, so the dashboards no longer show a second `web`
  that lived for seconds.

## [0.30.0] - 2026-10-22

- `platform exec --project … --environment … [--service …] -- <command>`
  runs one command in a fresh container of the serving release, the way its
  migration runs: the release's image, secrets and networks, a container of
  its own, the command's exit code. The console offers it as "Run a one-off
  command in the release" with live output over SSH. `ops` only.

- Console Deploy: when the chosen tag is the release serving the environment
  now, the console says a plain dispatch would be a no-op on the host and
  offers to run the whole flow again — migrations, seeds, restart — under a
  new label, `<environment>-<tag>-again-<timestamp>`.
  Without the host's answer the console asks for a label instead, and the
  reusable deploy workflow warns in Actions when a dispatch was such a no-op.

## [0.29.0] - 2026-10-19

- `domains[].auth.paths` puts only the listed paths of a domain behind the
  basic auth, each with everything under it; the rest of the host stays
  open. The hash file is `htpasswd/<host>_paths`, read only by the
  locations the platform renders into the host's vhost fragment.

## [0.28.0] - 2026-10-14

- `database.resources` in the manifest limits the platform-owned database:
  `memory` becomes the container's `mem_limit`, and PostgreSQL learns of it
  through `shared_buffers` (the manifest's value, or a quarter of the limit)
  and `effective_cache_size` (two thirds). Shared memory grows with the
  buffers. Without the block the database stays unlimited, as before.

## [0.27.0] - 2026-10-14

- The build workflow takes a list of platforms: `PLATFORMS: linux/amd64`
  by default, `linux/amd64,linux/arm64` for an image that a host on ARM can
  run. The value is read back by `platform update`, so an edit to the
  platform-managed file survives it. Seen live: an image built for amd64
  alone refused to pull on an ARM stand.
- Handbook: the subject of a Tailscale trust credential may arrive from
  GitHub with numeric ids; the exact one is read off the credential after a
  failed attempt rather than guessed.
- `platform new company-infra` builds the controller venv on a Python that
  ansible-core 2.15 runs on (3.9–3.11), passing over a newer `python3`
  first in PATH; `platform doctor` reports the venv's Python and fails on
  one ansible-core cannot use. Seen live: Homebrew's Python 3.14 made the
  first play fail with `module 'ast' has no attribute 'Str'`.

## [0.26.1] - 2026-10-05

- Fix every domain-filtered panel of the standard dashboard answering
  "parse error". Since v0.23.0 "All" domains expands to the application's
  own domains, which Grafana writes with escaped dots, and LogQL does not
  accept `\.` inside a double-quoted string. The filter is now a raw string.
  The integration test substituted `.*` for the variable and so never saw
  it; it now substitutes what Grafana does.

- The build workflow template writes its tag pattern without quotes. An
  application's formatter with single quotes rewrote `"v*.*.*"` in a commit
  hook, and `platform doctor` then reported the file behind its template
  after every `platform update`.

## [0.26.0] - 2026-10-04

- The standard dashboard ranks paths for every application: the most
  requested, the slowest by p95, and those answering 4xx and 5xx, over the
  selected time range. Numbers and UUIDs in a path are folded into `:id`.
  Nothing is asked of the application.
- The proxy access log carries `path` — the path alone, without the query
  string — beside `request`. Lines written before this have no `path` and
  are not ranked. The convergence restarts the proxy once.

## [0.25.0] - 2026-10-03

- Applications ship their own dashboards. A manifest may declare
  `observability.dashboards`, a directory of Grafana `*.json` files; the
  bundle builder folds it into one verified bundle file, and the host shows
  the serving release's dashboards in a Grafana folder named
  `<project>-<environment>`. A rollback shows the dashboards of the release
  rolled back to; a retired application's folder goes away. A dashboard may
  read only `platform-prometheus` and `platform-loki`, its `uid` is set by
  the platform, and it is not editable in the UI. `platform doctor` and the
  console's validation check the dashboards before a deploy.
- The deployment bundle may now carry a fourth file. A host on an older core
  refuses such a bundle; a bundle without dashboards is unchanged, byte for
  byte.

## [0.24.0] - 2026-10-03

- Applications can publish their own metrics. A manifest may declare
  `service.metrics` with a `path` and a `port`; the platform scrapes that
  endpoint every thirty seconds on each web container of the serving
  release, over the proxy's network, and labels the series itself — host,
  project, environment, service, container. The port must be in the web
  service's `expose`. When it is the proxied port, the proxy answers 404 for
  that path on the web service's domains, so metrics are never public.
  Series named `platform_*` or `node_*` are dropped and a scrape of more
  than 10 000 samples is refused. A new alert, "Application metrics not
  collected", fires when a release declares metrics that cannot be read.
  The collector joins the proxy's network to reach the endpoints.

- Handbook: a page for the operator console — what it promises, how to
  install it, where it runs, each command, and both menus item by item.

- Console, on a host: `Bootstrap: first run on a new host`. It checks what
  is cheap to check first — the host is in `inventory/bootstrap.yml`, the
  one-off tailnet key is where the inventory says, root accepts the key —
  then runs bootstrap over the provider's SSH, proves `ops` over the tailnet,
  and goes on to preflight, converge twice and readiness, stopping at the
  first step that does not pass. A host that never joins the tailnet is not
  converged: that would close the public SSH still in hand. A host already
  on the tailnet skips bootstrap. `Converge (twice)`, `Readiness` and
  `Bootstrap` now sit in one menu group.

## [0.23.0] - 2026-10-02

- Console, in an application's menu: `Database: restore from a dump` and
  `Database: rotate the password`. Restore keeps the handbook's order and
  does not let it be shortened: pick a dump by stamp, prove that very dump
  if it is not proven yet, take a dump of the current state (optional),
  type `project/environment`, restore. A dump taken on another release is
  named before the confirmation. Rotation asks once, defaulting to no.
- Observability no longer mistakes the internet's noise for the application.
  On the dashboard "All" domains now means the application's own domains;
  it used to match every `Host` header sent at the proxy, so scanners asking
  for the bare address or a made-up name appeared as domains. The "HTTP 5xx
  rate" alert counts only requests that reached an application: the 503 the
  proxy's default server gives a scanner could raise it.

## [0.22.1] - 2026-10-02

- Fix a race in `verify-backup`: the readiness probe asked over the Unix
  socket, which answers while a fresh PostgreSQL container is still running
  its temporary initialisation server. The restore then met that server's
  shutdown and the proof failed with "database restore failed" on a good
  dump — seen live, the same dump passing eighty seconds later. The probe
  now asks over TCP, which only the real server answers. The same probe in
  the database's Compose healthcheck is fixed too: on a brand-new volume a
  deploy could run migrations against the temporary server. The next deploy
  of each application recreates its database container once to pick the
  healthcheck up.

## [0.22.0] - 2026-10-02

- Prove restores on a calendar. `platform verify-backup --all` restores the
  newest dump of every application that has one and is not retired;
  `platform-verify-backups.timer` runs it weekly (Sunday 04:00 UTC by
  default, `platform_cli_verify_schedule`; off with
  `platform_cli_verify_enabled: false`). Until now nothing ran the proof, so
  "Restore is not proven" would come back thirty days after the last manual
  run.

## [0.21.2] - 2026-10-02

- Fix the metrics exporter rounding every value to six significant digits.
  A Unix timestamp lost its last four digits — up to 2.7 hours — so
  "Platform metrics stopped" fired for most of each such window while
  metrics were arriving, and the age of the newest dump, of the proven
  restore and of the deploy were wrong by the same amount. Present since
  v0.20.0.

## [0.21.1] - 2026-10-02

- Fix `platform_backup_restore_proven`: the exporter waited for the outcome
  `passed` while `verify-backup` records `succeeded`, so the metric stayed 0
  after a proven restore, the dashboard said "not proven" and the
  "Restore is not proven" alert could never clear. Both now use one constant.
- Console: `Backups: take one now`, `Backups: prove restorable`,
  `Converge (twice)` and `Readiness` on a host now run instead of printing
  the command; the two backup actions are also in an application's menu.

- `platform update` in an infrastructure repository: when every host already
  runs the target version, all hosts start ticked in "Converge which hosts?".
  Before, none did, and plain Enter ended with "no hosts chosen" — exactly
  when converging again to apply an inventory change.

## [0.21.0] - 2026-10-02

- Add alert rules to the `observability` role: stopped containers, a serving
  release with nothing running, restart loops, memory near the limit, low
  disk, stale dumps, unproven restores, the 5xx share per domain, and a
  platform that stopped reporting. Thresholds are inventory variables
  (`observability_alert_*`). Rules are always installed; they are delivered
  to Telegram once `observability_alerts_telegram_token_source` and
  `observability_alerts_telegram_chat_id` are set. The token stays in a
  controller-local file and reaches Grafana only through its environment.
- Console: `Observability → Alerts: set up Telegram` on a host asks for the
  bot token (hidden) and the chat, proves both against the Bot API, sends a
  test message, then writes the 0600 token file beside the host's keys and
  the two keys in its `local-secrets.yml`. The token is never printed.

## [0.20.1] - 2026-10-02

- `platform new host` generates the Grafana administrator password next to
  the host's age key (`<host>-grafana.password`, mode 0600, never printed)
  and writes `observability_grafana_admin_password_source` into the host's
  `local-secrets.yml`. Switching observability on for a new host is now one
  inventory line.
- A proxy restart no longer fails when the certificate companion writes its
  files in the same second the first reconciliation renders the config. The
  reconciliation run from the proxy unit retries that one failure —
  transient by definition — up to five times; the timer keeps relying on its
  next tick. Seen live: one lost race failed `platform-proxy.service` and
  the convergence with it, while the proxy itself kept serving.

## [0.20.0] - 2026-10-02

- Add the `observability` role, off by default (`observability_enabled`).
  It installs two halves that can later live on different machines: a
  collector (Alloy behind a read-only Docker socket proxy) and a backend
  (Loki, Prometheus, Grafana). The collector writes by URL from the
  inventory. Logs and metrics carry the platform's own labels — host,
  project, environment, service. Per-container figures and the platform's
  state (serving release, newest dump, proven restore, domains) are written
  by a new host module, `metrics_export`, from a 30-second timer into a text
  file the collector reads, so the collector never needs the container
  runtime's socket. Nothing is published on the host: Grafana is reached
  through the console's «Grafana: open through a tunnel». One provisioned
  dashboard, «Application», serves every application. Retention and memory
  limits are inventory variables. A real-Docker test in CI starts the stack
  from the role's files and proves logs, metrics, provisioning and every
  dashboard expression.

- The proxy's JSON access log now names the virtual host. nginx-proxy's
  built-in JSON format has no such field, so requests of different
  applications on one host could not be told apart; the format keeps every
  field it had and adds `vhost` and `method`. The console's «Logs → nginx»
  entry filters on that field — it matched nothing before, because it
  expected the plain-text format the proxy was never configured to write.
  Takes effect on a host after convergence restarts the proxy.

- The console's action menu is grouped: Deploy, Roll back, Status and Logs
  stay at the top level; «Database & backups», «Secrets & config» and
  «Retire or purge» open as sub-menus, each with its own ← Back.

- The console gains «Logs». In an application it lists what runs for that
  environment — every service together, each service, the database, nginx
  narrowed to the application's own domains, docker-gen and the certificate
  companion — follows the chosen one from its last 200 lines, and Ctrl-C
  returns to the list. In an infrastructure the host menu offers every
  container. Only `docker ps` and `docker logs` reach the host: nothing is
  installed there, nothing can be removed, and container environments are
  never printed.

## [0.19.0] - 2026-09-25

- Add `platform database-session`: a throwaway login for an operator's own
  client — a role `tunnel_<hex>`, member of `app`, valid for `--minutes`
  (default 30, at most 240) — printed with the container's address; expired
  session roles are swept on every open, `--close <role>` drops one at once.
  The application's credential never leaves the host. The console gains
  «Database: tunnel», which opens a session, runs `ssh -L 127.0.0.1:15432`,
  shows the fields for pgAdmin or TablePlus and closes both the tunnel and
  the role on Enter, on timeout or on Ctrl-C; and «Database: psql on the
  host», which opens psql in the database container after the handbook's
  full-rights warning.

## [0.18.0] - 2026-09-24

- Add `platform retire` and `platform purge`. `retire` takes an application
  off a host and keeps every byte: containers of the application and its
  database stopped, the backup timer disabled, the domains released through
  the same nginx transaction a deployment uses, and a `retired.json` marker
  next to the ledger. `status` and `projects` say `retired`, reboot recovery
  leaves it down, `rollback` refuses, and a `deploy` clears the marker and
  brings it back. `purge` is the irreversible half: only after `retire` and
  only with `--confirm-destructive`, it removes the database volume, the
  release bundles, the local dumps, the database credentials, the tmpfs
  secrets, the nginx ownership record and, last, the ledger — never the
  offsite copies, which the host cannot delete. The console offers both
  (purge asks for `project/environment` to be typed); the handbook gains
  «Вывод приложения».

## [0.17.0] - 2026-09-20

- A domain can be closed with basic auth: `domains[].auth` names a user
  and the *name* of the environment-secret variable holding the password.
  At deploy the host reads the value from the release's decrypted secrets,
  writes only its sha512-crypt hash to `htpasswd/<host>` and switches nginx
  in the same transaction as the vhost fragments — snapshot, atomic write,
  restore on any error, ownership by project and environment, never a
  foreign or unmanaged file. Removing the block or the domain removes the
  file with the same deployment; a rollback restores the previous one. A
  missing or empty variable refuses the deployment before anything is
  switched, and the value never appears in a message, a log or the ledger.
  The helper service the domain belongs to is not told about the password.

- A manifest domain may belong to a Compose service other than `web`:
  `domains[].service` names it. `PLATFORM_VIRTUAL_HOSTS` and
  `PLATFORM_TLS_HOSTS` now carry only the web service's domains; a helper
  service receives its own through `PLATFORM_VIRTUAL_HOSTS_<SERVICE>` and
  `PLATFORM_TLS_HOSTS_<SERVICE>`, so a Compose file never holds a hostname
  as a literal. Validation refuses a domain whose service is not in the
  Compose file or not on the `edge` network — the proxy would accept it and
  never answer — and a manifest that leaves the web service without a
  domain. The host healthcheck addresses the first web domain. Manifests
  without the field behave exactly as before.

- `platform status --json` gains `history`: every ledger record summarised
  (tag, status, healthcheck, migration, time), newest first. Read-only; it is
  the list a rollback target is chosen from.
- The console's application menu gains «Roll back». It reads the history
  from the host, refuses while a release is `deploying`, offers only the
  targets the host would accept (deployed, healthcheck passed, not current),
  names the migrations that ran after the chosen target — a rollback moves
  the application, not the data — and then takes one of two routes: a
  redeploy through GitHub with `ref` set to the target's version, or the
  emergency `platform rollback --to <tag>` on the host after the tag is
  typed back. Registry credentials are never passed by the console.

- The console's application menu replaces the printed-only «Re-key secrets»
  (`sops updatekeys`, the pre-`.env` path) with two actions that run:
  «Secrets: push» encrypts `.env.<environment>` into the ciphertext the way
  the hook does, «Secrets: pull» reads it back for a key holder.

- `platform update` inside an infrastructure repository moves the core the
  handbook's way: it shows the console, installed, pinned and latest
  versions and, per host, the runtime version read over SSH; offers the
  latest release with its notes (or the current pin, or a typed tag);
  rewrites the one pin line in `requirements.yml` after a confirmation
  (nothing committed); installs the collection, falling back to the release
  artifact URL when Galaxy times out; lets the operator pick hosts — those
  behind are pre-selected — and converges them twice, reading `PLAY RECAP`
  so an unreachable host, a failed task or a second run that still changes
  something is named; then runs readiness. `--check` prints the table only
  and exits 1 when a host is behind.

## [0.16.1] - 2026-09-14

- The host now checks `service.healthcheck.path` itself. After
  `compose up --wait`, `platform deploy` requests the path on the new web
  container's edge-network address with the first domain as `Host`, until
  it answers 2xx or 3xx or `timeout_seconds` runs out — before nginx is
  switched and before the release is recorded as deployed. A release that
  starts but answers 404 is now refused and rolled back like one that never
  started; previously only the workflow's final check noticed, after the
  ledger already said `deployed`. The same probe guards `rollback` and
  reboot recovery, which start releases through the same path.

- The console's Deploy action now runs: it offers the latest release or a
  version tag (or a typed ref), asks the branch to run the workflow from —
  the tailnet credential is bound to one — shows the exact `gh workflow run`
  it will issue with only the inputs `deploy.yml` declares, dispatches it,
  finds the run that appeared, streams `gh run watch` to the end and then
  shows `platform status` from the host. Production asks for the environment
  name to be typed. The console still never reaches the host for a
  deployment itself; only the CI identity the tailnet policy grants does.

- `platform update` reads the image name from any `env:` mapping in the
  build or deploy workflow — a step's as well as a job's — and falls back to
  the GitHub remote for the owner, so applications written before the
  templates can be updated. The `tailscale_tag` already in `deploy.yml` is
  kept instead of being replaced by the template's `tag:ci-<project>`: the
  tag is the tailnet policy's business.

## [0.16.0] - 2026-09-11

- Add `platform new company-infra`: from an empty directory it asks the
  company, the ACME contact, the ACME directory, the operator's name and key
  path, an optional second operator key, and the first host; generates the
  operator's ed25519 key when it is missing and both age keys; writes
  `requirements.yml` pinned to this console's version, `ansible.cfg`,
  `.gitignore`, both inventories with the first host, the group policy with
  every operator key, the `local-secrets.yml` files and their examples,
  `README.md`, `docs/TAILNET.md` and `docs/RECIPIENTS.md`; runs `git init`,
  registers the repository for `doctor` and `new app`, and offers to build
  the controller venv with the pinned collection. Nothing is committed; a
  directory that already holds an inventory is refused. The host questions
  are shared with `new host`.

- Add `platform new host`: inside an infrastructure repository it asks for
  the host name, the provider address, the tailnet name, the interface, the
  operator SSH key and the key directory — defaults come from the host that
  is already there — generates the host's age key with `age-keygen` under
  `umask 077` (and the recovery key when `docs/RECIPIENTS.md` publishes
  none), appends the host to both inventories as text so their comments
  survive, proves the result parses back to the same hosts plus one, writes
  `host_vars/<host>/local-secrets.yml` and its example, adds the offsite
  prefix and credentials path when offsite is enabled, and publishes the
  recipient in `docs/RECIPIENTS.md`. Nothing is committed; existing files
  and keys are never overwritten.

- Handbook: the «Шифрование секретов» step of «Новое приложение» now describes
  the path the console implements — edit `.env.<environment>`, commit, the
  `pre-commit` hook writes the ciphertext — with `platform secrets pull` as
  the way to read a file back, the `DATABASE_URL` rule for both database
  modes, and the refusals the hook and `doctor` print. Recipient rotation in
  «Новый хост», «Операторы» and the inventory card goes through
  `platform update`; `sops updatekeys` stays for a key holder without the
  `.env`. The application layout shows `.env.*`, `.gitignore` and
  `pre-commit`, and the SOPS glossary card says when an operator still calls
  `sops` directly. The template test matches handbook blocks by content, not
  by position.

- Add `platform update`: inside an application it renders the platform-owned
  files — the three workflows, the three hooks, `.sops.yaml` — again from the
  console's templates and from what the repository already says about itself,
  takes the core pin and the recipients from the registered infrastructure
  that lists the target host, shows a diff per file and rewrites after a
  confirmation (`--yes`, or `--check` to only report). Nothing is committed.
  The files `new app` writes now carry a first-line `# platform-managed`
  marker; a file without it belongs to the application and is left alone, a
  file that still equals the template is adopted. Manifests, the Compose file
  and `.env.*` are never touched. `update` refuses when the console is newer
  than the infrastructure pin, so hosts move first. When the recipients
  changed it re-encrypts every environment whose `.env` is present. `doctor`
  reports files that are behind. The deploy workflow now offers exactly the
  environments the application was created with instead of always `lab` and
  `production`.

- Secrets are edited as plain `.env.<environment>` files and never as SOPS
  documents. `new app` writes one per environment (ignored by git), a
  `pre-commit` hook calls `platform secrets push`, which encrypts the file
  into the committed `deploy/secrets.<environment>.sops.yaml` with the rules
  the host applies — variable names checked, dotenv quotes stripped,
  `DATABASE_URL` dropped when the platform runs the database and required
  when it does not — and stages the ciphertext; staging a `.env.*` file is
  refused. `platform secrets pull <environment>` decrypts the ciphertext back
  for a key holder. `new app` enables the hooks itself (`core.hooksPath`,
  `push.followTags`) and `doctor` checks that they are active, that `.env.*`
  is ignored, and that no ciphertext is older than its `.env`. Nothing in the
  runtime, the roles or the contracts changes: the committed artifact is the
  same file the host has always decrypted.

- The console keeps a registry of infrastructure repositories on the
  workstation (`~/.config/platform/config.yml`, paths only). It fills itself:
  running the console or `doctor` inside an infrastructure registers it, and
  `platform infra list|add|forget` manages it by hand. `new app` then offers
  the infrastructure and its hosts, and takes the target host from the
  inventory, both age recipients from the infrastructure's
  `docs/RECIPIENTS.md`, and the core pin from its `requirements.yml` — so a
  new application deploys with the version its hosts actually run. `doctor`
  in an application finds its infrastructure by the host it deploys to and
  compares both the pin and the recipients.

- Add `platform new app`: writes the manifest per environment, the Compose
  file, `.sops.yaml`, the encrypted secrets file, the three workflows and the
  two hooks from the handbook's own templates — a test keeps the two identical.
  Project and organisation are read from the repository, host and recipients
  from the infrastructure when `~/.config/platform/config.yml` names it, and
  only the rest is asked. Secrets are created by name with placeholder values
  and encrypted at once; real values go in through `sops`. Existing files are
  never overwritten — except `.gitignore`, which every real repository already
  has: the missing ignore lines are appended to it — and the result is
  validated the way a deployment would.

- The operator console stays open after an action: it returns to the first
  question — host or environment — instead of exiting, so several actions in a
  row do not mean re-entering the context each time. `Exit` on the first menu
  and `← Back` on the action menu; Esc and Ctrl-C still leave.

## [0.15.1] - 2026-09-04

- Fix bare `platform` (and `platform doctor` / `platform new`) on a host.
  Convergence ships the runtime as an explicit file list and the operator
  console is deliberately not part of it, so `0.15.0` imported a module that
  does not exist on the host and fell over with a traceback instead of the
  intended refusal. The refusal now happens in the CLI itself, before the
  console is imported, and without privilege: `ops` cannot look inside the
  root-owned `/var/lib/platform`, and a denied look counts as a host. On a
  host, bare `platform` says it is a host and points at the subcommands. `projects`, `status` and every other server command were
  unaffected.


## [0.15.0] - 2026-09-04

- Add `platform projects`: one line per project and environment that has a
  release ledger on the host — the current deployed release, its status and
  health, and the record count. Every other command needs `--project` and
  `--environment`; this is the first way to learn them without reading
  `/var/lib/platform/projects` by hand. A stray entry under the projects root
  is reported, not skipped: reboot recovery walks the same tree.
- Add the operator console: `platform` with no arguments on a workstation
  detects whether it stands in an infrastructure or an application repository
  and offers the matching actions with arrow-key selection; `platform doctor`
  checks tailnet access, key files and their modes, the installed collection
  against `requirements.yml`, `ansible-core` against the collection's
  requirement, and — in an application — the manifest, the Compose contract,
  the encrypted secrets and the core pin. Prompts come from the optional
  `[operator]` extra; hosts install the wheel without it. The console holds no
  credentials and adds no server capability beyond `projects`: every action
  runs `platform … --json` over the operator's own SSH and prints the command
  before running it.


## [0.14.0] - 2026-09-02

- Add `docs/handbook.html`: an interactive operator handbook in Russian, in a
  single self-contained file with no build step and no network access. Guided
  flows for each routine task — new host, new application, deploy, rollback,
  backups, database work, domains, operators, core update, reboot acceptance,
  incidents — where every step that gives a command also states how to tell it
  worked and what the known failures look like. Alongside them, a reference for
  the manifest, the Compose contract, inventory variables, keys, the release
  ledger, host layout and the CLI, a glossary, and a register of the claims
  that have not been verified in practice yet.
- Rewrite `README.md` around what the platform does and the rules that enforce
  it, rather than around the contents of the repository.
- Fix `docs/qa-digest.md`, which named the server tag `tag:platform-server`.
  No such tag exists: the inventory advertises `tag:server-platform`. An
  operator following the digest would have issued an auth key carrying a tag
  that no access rule matches, and the host would have joined the tailnet
  without the access it needs. Real endpoints and bucket names in the same file
  were replaced with placeholders so it passes the repository boundary check.


## [0.13.3] - 2026-08-31

- Fix `platform rotate-database-password`: psql interpolates variables for
  input it reads and not for `--command`, so the placeholder reached the
  server as literal SQL and every rotation failed. The statement now arrives
  on stdin, which also keeps the new password out of `argv` and therefore out
  of `ps`.
- Check the generated password against a conservative alphabet before it
  reaches SQL.

## [0.13.2] - 2026-08-31

- Fix `platform backup` raising `ValueError: flush of closed file`: writing the
  envelope means feeding age's stdin directly, and `communicate()` flushes a
  stdin that is already closed. Scheduled backups have failed since `0.13.0`;
  skip `0.13.0` and `0.13.1`.
- Derive the metadata sidecar's name instead of substituting a substring, so a
  path not ending in the dump suffix cannot resolve to the dump itself.
- Test the dump pipeline with real processes; three defects in a row hid
  behind doubles that did not model process semantics.

## [0.13.1] - 2026-08-31

- Fix `pg_restore` receiving an empty stream. A buffered reader's `seek`
  restores the Python-level position but not the file descriptor a child
  inherits, so every restore and verification in `0.13.0` failed. The envelope
  is now an offset and the caller seeks a raw descriptor. Skip `0.13.0`.
- Test the handover with a real subprocess rather than a fake runner.

## [0.13.0] - 2026-08-31

- Carry the metadata card inside the encrypted dump as well as beside it, in a
  streamable envelope that opens with one readable line. `0.8.0` claimed this
  and did not do it.
- Read both dump formats on restore; the embedded card wins over the sidecar.
- Add `platform rotate-database-password`: database first, stored credential
  second, application restart third, all under the project lock.

## [0.12.0] - 2026-08-31

- Report the loss window in `platform status`: the age of the newest dump
  against the configured cadence, and a plain statement when the schedule has
  stopped producing dumps at all.
- Add `platform backups`, listing each dump with its release, size, offsite state
  and whether a restore from it has been proven.
- Reorder the runbook for the moment it is opened: emergencies first, setup
  last, and the two things worth knowing stated up front.

## [0.11.0] - 2026-08-31

- Upload encrypted dumps to object storage, reconciling rather than pushing:
  each run sends whatever is missing remotely, so enabling offsite carries
  existing dumps up and a failed upload is retried next run. A failed upload
  fails the command; the dump still stays on disk.
- Add `platform restore --from-offsite`, taking reader credentials on stdin.
- Report offsite state in `platform status`: current, behind, or not
  configured.
- Install `python3-boto3` from apt rather than adding a bundled CLI.
- Narrow the `aws_secret_access_key` boundary rule from the name to a
  realistic value; the name is a boto3 keyword argument.

## [0.10.2] - 2026-08-30

- Fix the interval drop-in resetting the timer list twice. An empty assignment
  resets every monotonic timer, not the option it names, so the second reset
  discarded the interval and left a timer that fired once and never computed a
  next elapse. Skip `0.10.0` and `0.10.1` for scheduled backups.
- Remove `Persistent=true`, which only affects calendar timers and was inert
  here while the documentation claimed otherwise.

## [0.10.1] - 2026-08-30

- Fix the scheduled backup unit: it split the systemd instance with shell
  parameter expansion, but systemd resolves `${...}` in `ExecStart` before a
  shell sees it, so every scheduled run reached the CLI with an empty
  environment and exited 2. `platform backup` now accepts `--instance` and the
  unit runs without a shell. Skip `0.10.0` for scheduled backups.
- Refuse shell parameter expansion in unit `Exec*` lines in tests.

## [0.10.0] - 2026-08-30

- Reconcile a systemd backup timer on every deploy from
  `database.backup.interval_minutes`, and remove it when an application stops
  asking for backups. Units come from convergence; a deploy supplies only the
  cadence. A timer that cannot be written warns rather than failing a release
  that already serves traffic.
- Take a dump immediately before any migration, regardless of schedule. Unlike
  retention and scheduling this failure does stop the deploy: it is the safety
  net for a destructive step, not housekeeping.

## [0.9.0] - 2026-08-29

- Add `platform verify-backup`: restore a dump into a networkless throwaway
  container, run the declared `restore_validation` query, tear it down either
  way, and record the outcome. `platform status` now reports when a restore
  was last proven, not just when a dump was last taken.
- Add `platform restore`: replaces the live database from a dump, requires
  `--confirm-destructive`, refuses while a deployment holds the lock, and
  names a revision gap without refusing it.

## [0.8.1] - 2026-08-29

- Fix the age install: `unarchive` does not accept `checksum`, so every
  convergence to `0.8.0` failed. Fetch with `get_url` and verify before
  extracting, run only when the pinned version is absent, and clean up in an
  `always` block so a converged host reports no change. Skip `0.8.0`.

## [0.8.0] - 2026-08-29

- Add `platform backup`: `pg_dump` piped straight through age, encrypted to
  the application's own recipients with escrow, described by a metadata card
  written beside the dump and inside it, retained by `database.backup.retain`.
- Install a pinned `age` binary beside SOPS; a dump is an opaque stream, not a
  structured document.
- Refuse a `postgres_major` change on an existing volume, and refuse a deploy
  whose volume exists but whose credential has gone missing. Both would
  otherwise report success while leaving the application broken or the data
  ignored.

## [0.7.0] - 2026-08-29

- **Breaking:** `reusable-deploy.yml` requires `application_commit`, and
  builds the bundle from that commit. It previously used the calling
  workflow's branch while the image came from the requested revision, so a
  deployment could pair a new image with an older manifest and still report
  success.

## [0.6.0] - 2026-08-29

- Run the database a `mode: docker` application declares: a generated
  per-project Compose model, an image pinned by digest until the major
  changes, an internal-only network, a volume that survives everything, and
  a credential encrypted to the application's own recipient set with
  `DATABASE_URL` injected at deploy time.
- Order deploys database-first: unhealthy database, no migrations, no swap,
  no ledger record.
- Restore the database's tmpfs material during boot recovery without Docker.

## [0.5.0] - 2026-08-29

- Widen `database.postgres_major` from exactly 17 to the supported set 16-18.
- Add the `database.backup` contract object: `interval_minutes` (15-1440) and
  `retain` (1-100), required exactly when `backup_enabled` is true. Nothing
  implements it yet; the shape lands first so later phases stay additive.

## [0.4.2] - 2026-08-29

- Fetch a container image only when the host does not already hold that
  digest. `platform rollback` pulled unconditionally, so the path meant for an
  unreachable registry could not run without registry credentials.

## [0.4.1] - 2026-08-29

- Install `release_retention.py` on the host. The `platform_cli` role copies a
  named list of modules and this one was missing, so converging to `0.4.0`
  installed a CLI that cannot start. Skip `0.4.0`.
- Stop installing `bundle_action.py` on the host. It is a CI entry point that
  imports a module the host does not have; nothing on the host imported it.
- Add a structural test that keeps the role's module list, the runtime package,
  and the contract list in agreement.

## [0.4.0] - 2026-08-29

- Deploying a release tag that already had a record skipped starting
  containers while reporting that it had started them, so redeploying an
  earlier revision to roll back silently left the newer release running. The
  shortcut now applies only to the release that is already current, and every
  other deploy of a known tag becomes a new record that actually starts.
- Reclaim superseded releases after a successful deploy or rollback. Retention
  counts distinct image digests, never removes a digest another ledger on the
  host still wants, keeps decrypted secrets only for the running release, and
  can only warn.
- Add the optional `deployment.retained_releases` manifest field, defaulting
  to 5.
- Record release timestamps with millisecond precision so two deployments in
  the same second have a defined order.

## [0.3.4] - 2026-08-28

- Stop reporting a change when a task only refreshes the APT package index.
  Three roles did, so any convergence past the cache lifetime looked
  non-idempotent — the one signal the acceptance sequence depends on.

## [0.3.3] - 2026-08-28

- Document the readiness role: every variable, both phases, and the fact that
  the default phase reports success having skipped every post-convergence
  check. The parameter was previously undocumented.
- Name the phase in the runbook's acceptance sequence.
- Assert in tests that documented defaults match the role.

## [0.3.2] - 2026-08-28

- Validate the reboot recovery entrypoint by its installed path rather than by
  the module invocation systemd uses, which is not a path and made the role
  fail on every convergence.

## [0.3.1] - 2026-08-28

- Make the core release token optional now that the repository is public, so a
  consuming application needs no credential to fetch the runtime.
- Stop failing repository and release boundary scans when no private marker
  list is supplied; the generic patterns run regardless, and fork pull requests
  are never given secrets.
- Exclude build metadata from the collection artifact.

## [0.3.0] - 2026-08-28

- Keep sanitized consumer workflow fixtures pinned to the current core release.
- Enforce a configurable minimum of unique SOPS age recipients across bundle
  build, `platform deploy`, `platform rollback`, and boot secret recovery, so
  key escrow cannot lapse silently.
- Reject caller arguments that would lower the host recipient policy and
  non-positive policy values.
- Enroll hosts in Tailscale non-interactively from a controller-local
  pre-authorized key that never reaches inventory, the process list, or disk
  outside a transient root-owned runtime file.
- Add an operations runbook covering deployment, rollback, stuck `deploying`
  releases, `access_guard` recovery, reboot acceptance, and the recovery
  material a second operator needs.

## [0.2.0] - 2026-08-28

- Replace source-stored customer marker lists with a generic repository and
  release boundary policy.
- Remove legacy migration provenance and sanitize test-only SOPS metadata.
- Keep encrypted consumer SOPS files trackable while ignoring controller-local
  identities and plaintext files.
- Reject non-allowlisted FQDNs and global IPv6 addresses in the repository and
  built release artifacts.
- Accept private forbidden-marker lists from a CI secret or an untracked local
  file without committing customer identifiers to the core.
- Fail CI and release scans when the private marker list is missing, reject the
  fixed Tailscale IPv6 range even though it is ULA, and keep Markdown filenames
  outside FQDN detection.
- Derive release artifact and notes paths from the validated tag version so
  future stable releases do not require workflow edits.

## [0.1.0] - 2026-08-27

- Establish the private proprietary automation core with clean Git history.
- Publish the `platform-automation-runtime` wheel and
  `otostogan.platform` Ansible Collection.
- Preserve the `platform/v1`, bundle v1, and release v1 contracts, server CLI,
  nginx activation transaction, rollback, reboot recovery, and access guards.
- Add sanitized external consumer fixtures, centralized deployment automation,
  artifact boundary scanning, and reproducible checksums.
