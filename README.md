# IPTV Stream Watch

A self-hosted IPTV endpoint comparison dashboard with a compact phone view and a detailed administration page. Supply your own account and endpoint list.

## Current status

This is a working Linux deployment being prepared for a provider-neutral public release. The monitoring engine uses Xtream-style `player_api.php` account/category/channel APIs and MPEG-TS streams. Arbitrary HLS, DASH, DRM, browser playback, and native Windows hosting are not implemented.

Some installation and provider assumptions still live in source. Follow the portability notes below before using a different provider or machine. Configuration examples in this README describe supported fields only; they are not an unattended installer.

## What it measures

Each routine run checks account API availability and chooses one eligible random live channel. Every selected endpoint receives a sequential test of that same channel; later runs choose another channel and shuffle endpoint order.

Current routine settings:

| Setting | Value |
| --- | --- |
| Automatic interval | Every 6 hours when enabled |
| Target sample | 30 seconds after first received data |
| Startup period reported separately | First 5 seconds of the sample |
| Independent connection watchdog | 75 seconds per stream worker |
| Media byte ceiling | None; routine streams are time-bounded |
| Whole-run budget | 30 minutes |
| Concurrent diagnostic streams | One |
| Fixed pause between servers | None; the previous worker must close first |
| Transient retries | Up to two, 20 seconds apart |
| Observation retention | 90 days; channel exclusions retained until restored |

Routine tests stop on their sample timer, provider end/error, connection watchdog or whole-run deadline. Media byte counts do not cut routine tests short. Historical byte-limited results remain marked incomplete; they are not evidence of a dead server. Authentication rejection, rate limiting, unreachable hosts, missing channels, and local cleanup problems are recorded separately.

The worker checks MPEG-TS packet synchronization and reads PCR media-clock progression where available. It reports startup, received bytes, sample duration, delivery gaps, post-startup delivery rate, and media pace. It does not decode video or audio. Delivery pauses are not confirmed player buffering events; a player may already have buffered media.

## Phone view and administration

- `/`: ranked endpoints, reply time, completed stream samples/checks, delivery gap, and letter grade. Tap a server to copy its URL.
- `/admin`: detailed samples, sortable tables, run history, endpoint inventory, channel history, scheduling, and manual controls.
- `/health`: local service health without opening a provider connection.

Phone scores use continuous scales for startup (20%), post-startup delivery gaps (25%), delivery-pause frequency (15%), and media pace (40%). Same-channel, same-run comparisons with other servers can reduce this quality score by up to 40%; peer comparisons also consider steady received media rate. Delivery reliability scales the result. A weak group is not guaranteed an A, and there is no forced grade distribution.

| Score | Grade |
| --- | --- |
| 90 or above | A |
| 75 to below 90 | B |
| 60 to below 75 | C |
| 45 to below 60 | D |
| Below 45 | F |

Scores use the last 24 hours of observations. Short historical samples receive a confidence discount, and repeat evidence affects the provisional indicator separately from the letter grade. Insufficient or entirely incomplete stream evidence is shown as a dash. A fast account API response alone does not establish playback quality. Admin's comparison score is relative to the reference endpoint; it is a different scale from the phone's letter-grade score.

## Requirements

- Linux with Python 3.9 or newer and systemd supporting `systemd-creds` and `LoadCredentialEncrypted=`.
- Python standard library only for the application and its tests.
- A dedicated unprivileged service account, write access to the runtime data directory, and read access to application files and non-secret configuration.
- An account authorized to access the endpoints being tested.
- A trusted local network, VPN, or SSH tunnel for dashboard access.

The server uses Linux process groups, advisory locks, signals, and systemd credentials. Other operating systems need adaptation.

## Credential storage

The current deployment stores credentials as host-key-encrypted ciphertext. The systemd service uses:

```ini
LoadCredentialEncrypted=iptv-login:/etc/credstore.encrypted/iptv-login.cred
```

At startup, systemd decrypts the named credential into its managed runtime credential directory. The application reads `CREDENTIALS_DIRECTORY/iptv-login` and retains the username/password in process memory while running. Worker URLs are passed through standard input rather than command-line arguments. Error output and saved observations suppress authenticated URLs and raw account responses.

Encryption at rest does not mean credentials are absent from runtime memory. Host-key-encrypted files also depend on that machine's key; copying ciphertext alone to another computer is not a portable credential backup. HTTP provider URLs send authentication over unencrypted transport; credential storage does not add network encryption.

### Existing installation

Use an interactive local/SSH terminal with sudo:

```bash
sudo python3 /srv/iptv-monitor/app/configure_credentials.py
sudo python3 /srv/iptv-monitor/app/configure_credentials.py --verify
sudo systemctl restart iptv-monitor.service
```

The setup utility hides both entries, confirms the password, verifies an encryption/decryption round trip, writes root-owned mode-0600 ciphertext, and copies ciphertext to systemd's encrypted credential store. Verification makes no provider request and displays no credentials.

The setup utility uses the invoking sudo user as the operator by default; override with `STREAM_WATCH_OPERATOR` if needed. The service account defaults to `iptvmonitor`, and deployments should adapt systemd paths, permissions and service identities. Its messages/settings that say scheduling is disabled are legacy bootstrap behavior: the running dashboard stores its authoritative scheduling state in SQLite. Pause scheduled checks in Admin before rotating credentials, restart the service, and verify the schedule state afterward.

## Setting up another installation

This is a manual installation of the current snapshot. Complete the portability changes below before enabling provider tests.

1. Copy the application source and static assets into `/srv/iptv-monitor/app`. Create private `config` and `data/monitor` directories plus the writable `data/single-test.lock` file. Keep runtime data separate from distributable source.
2. Create a dedicated `iptvmonitor` system account. Grant it read access to application/configuration files and write access to `data/monitor` and `data/single-test.lock`. Keep source code and encrypted credentials outside the service account's write permissions.
3. Create the local endpoint inventory and bootstrap settings shown below. Adapt provider/category/reference and network assumptions before starting tests.
4. Provision the encrypted `iptv-login` credential on the target machine. Adapt the existing hidden-entry setup utility for the local operator account, or use systemd's encrypted credential provisioning. The decrypted payload must be a JSON object with nonempty string fields `username` and `password`. Keep credential values out of shell arguments, source files, and documentation.
5. Install a systemd unit based on the example below. Review paths and permissions for the target machine, reload systemd, and start the service.
6. Check `/health`, load `/admin`, and run a single-endpoint manual comparison first. A fresh history database has automatic scheduling off. Enable six-hour checks only after checking the sample results and verified cleanup.

### Local endpoint inventory

Read from private `config/providers.json` on every report refresh/run start:

```json
{
  "entries": [
    {"url": "https://stream-one.example.com/", "groups": []},
    {"url": "https://stream-two.example.com/", "groups": []},
    {"url": "https://vpn-only.example.com/", "groups": ["VPN"]},
    {"url": "https://disabled.example.com/", "groups": [], "disabled": true}
  ]
}
```

These are illustrative domains, not working endpoints. Entries with exactly `["VPN"]` as their groups are excluded by the current eligibility logic. `disabled` and `requires_spelling_confirmation` also exclude entries. Provider-rejection holds are stored separately in the runtime database. Removing an endpoint hides it from the phone list while preserving its historical observations.

The optional updater `tools/update_providers.py` reads a private URL from `config/provider-feed.json`; no URL is bundled. It validates a newline-delimited list of HTTP(S) host URLs, preserves disabled entries and VPN classifications, deduplicates, and atomically updates `config/providers.json`. Copy `examples/provider-feed.example.json` to the private config directory and set the real feed URL. No updater is scheduled until explicitly configured. Preserve explicit disabled entries, holds, and VPN distinctions when importing lists.

### Bootstrap settings

Currently read from `config/settings.json`:

```json
{
  "initial_test_endpoint": "https://stream-one.example.com/"
}
```

The chosen reference must be an eligible endpoint. Set `reference_endpoint`, `endpoint_group`, `channel_category`, and optional `channel_category_prefix` in private settings; see `examples/settings.example.json`. Several other keys in existing settings files are legacy planning values: sample duration, watchdogs, run budget, retry delay, and automatic interval are currently implemented in application code. Do not assume changing a similarly named JSON field changes runtime behavior.

### Minimal systemd unit example

This example starts on loopback. Reach it with an SSH tunnel, or deliberately configure the bind address and the application's host/client allowlists for a trusted LAN.

```ini
[Unit]
Description=IPTV Stream Watch
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=iptvmonitor
Group=iptvmonitor
WorkingDirectory=/srv/iptv-monitor
ExecStart=/usr/bin/python3 /srv/iptv-monitor/app/monitor.py --bind 127.0.0.1 --port 8791
LoadCredentialEncrypted=iptv-login:/etc/credstore.encrypted/iptv-login.cred
Restart=on-failure
RestartSec=5
TimeoutStopSec=10
KillMode=control-group
UMask=0077
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths=/srv/iptv-monitor/data/monitor /srv/iptv-monitor/data/single-test.lock
LimitCORE=0
Environment=PYTHONDONTWRITEBYTECODE=1

[Install]
WantedBy=multi-user.target
```

Save the reviewed unit as `/etc/systemd/system/iptv-monitor.service`, then:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now iptv-monitor.service
curl --fail http://127.0.0.1:8791/health
```

For a loopback-only installation, tunnel the dashboard from your workstation:

```bash
ssh -L 8791:127.0.0.1:8791 your-user@your-server
```

Open `http://localhost:8791/` or `http://localhost:8791/admin` on that workstation. The bundled server has LAN/host checks and CSRF protection but no user login or TLS termination. It is intended for trusted access, not direct public Internet hosting. No router/firewall changes are part of these instructions.

## Remaining portability work

Before advertising a provider-neutral, ready-to-install release:

- Move category selection (`CATEGORY` and its prefix fallback in `Monitor.catalog`) into configuration or a category picker. Changing the category must also invalidate its cached catalog; current caches last up to 24 hours.
- Replace reference-address literals in `eligible()`, `rankings()`, and fallback values with one shared configurable reference.
- Replace the provider-specific `cf` scope and its group label with user-defined endpoint groups.
- Make bind addresses and `Handler.allowed()` host/client allowlists configurable. Replace machine-specific UI labels and the web manifest's deployment assumptions.
- Remove installer assumptions about operator accounts, ACLs, absolute paths, and local service files.
- Supply neutral example files. Keep the real endpoint inventory and host-feed URL in private local configuration.
- Update or clearly archive older operational/diagnostic documentation that describes superseded limits.

## Scheduling and manual checks

The schedule toggle in Admin persists in `data/monitor/history.sqlite3`. The next automatic deadline also persists across service restarts. Runs do not overlap; an occupied run slot does not start a second stream worker.

Manual checks have a two-hour cooldown after usable saved results. Admin provides one override per cooldown period, shared across tabs/browsers. Using it preserves the original expiry time and locks that period's override until expiry. This is separate from the six-hour automatic interval.

Pause automatic checks in Admin before changing credentials or undertaking maintenance. A cleanup failure blocks further testing and requires investigation; local worker exit does not prove provider-side session cleanup. Reported account connection counts are advisory in this deployment; use settings appropriate to your own provider's actual account rules.

## Validation

Run these from the application directory on a disposable local test installation:

```bash
cd /srv/iptv-monitor/app
python3 -m unittest test_monitor test_consumer test_full_coverage test_retry_inventory test_long_samples
python3 test_cooldown_override.py
```

These tests use synthetic credentials, local HTTP fixtures, and temporary databases. They do not contact the provider. The suite includes a real 30-second local sample, a simulated long delivery pause, explicit diagnostic byte limits and uncapped routine media reads, worker cleanup/watchdogs, deadline enforcement, same-channel relative scoring, six-hour scheduling, endpoint-list refreshes, and cooldown override semantics. Allow a few minutes for deliberate timeout and sample-duration cases.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| Health or dashboard cannot connect | Service state, bind address, local route, and whether the service has started listening |
| Dashboard returns 403 | Host-header/client-network allowlists; a provider 403 is a separate recorded test outcome |
| Credentials unavailable | `LoadCredentialEncrypted=`, the credential name, native encrypted-store file, and local encryption verification |
| Grade or Gap is a dash | No complete usable playback sample, entirely incomplete samples, or insufficient evidence; inspect Admin's sample outcome and reason |
| Historical `byte_cap` | A previous version exhausted its media budget; this incomplete observation is preserved. Current routine tests have no media byte ceiling. |
| Media pace unavailable | No sufficiently long, continuous usable PCR clock span; decoded playback is not being tested |
| No automatic checks | Admin scheduling state, next deadline, current run, provider pause, or cleanup block |

Useful local service commands:

```bash
sudo systemctl status iptv-monitor.service
sudo journalctl -u iptv-monitor.service --since today
```

## Public repository contents

Include application source, static assets, tests, this README, and neutral deployment/configuration examples. Keep real credentials (including encrypted copies), host lists, provider-feed configuration, runtime databases, catalogs, results, logs, local service units, and backups private.

Private configuration, data, historical backups, source-adjacent backups, and legacy endpoint inventory are ignored. Run `tools/publication_check.py` and inspect the final staged file list before publication. Git history must also be reviewed; ignore rules do not remove previously committed files. Repository creation and distribution license are still pending.

### Provider-neutral configuration (October 2026)

Copy `examples/providers.example.txt` to `config/providers.txt` and `examples/settings.example.json` to `config/settings.json`, substituting your own host addresses, reference, group, and channel category. The program never includes supplied credentials or server lists in source control. No feed URL is preconfigured. Use a private `config/provider-feed.json` when using `tools/update_providers.py`; the feed must be a text file with one full HTTP(S) host URL per line.

### Private network access configuration

The application binds to loopback by default. To allow LAN or VPN access, explicitly set the service bind address and supply `allowed_dashboard_hosts` and `allowed_client_networks` in private `config/settings.json`. No real workstation names, addresses, or private subnets belong in public source.
