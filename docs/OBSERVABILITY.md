# Better Stack observability

Ubuntu Hello v1.2.9 supports optional error reporting and structured analytics.
Collection is **off until an administrator configures and starts the exporter**.
No shared ingestion token or team API token is shipped in a package.

## Authentication isolation and privacy

CLI, Settings, overlay and comparison processes send nonblocking Unix datagrams
only. They do not initialize an SDK, resolve DNS, perform HTTP requests, wait for
retries, or flush telemetry on exit. A missing, full or failed socket drops the
event without changing authentication. SIGTERM remains on the existing cleanup
path. No PAM conversation or password-watching behavior changes.

The separate exporter runs as a dynamic, unprivileged systemd user, with a
read-only filesystem and a private credential supplied by `LoadCredential`.
It revalidates every packet. The queue holds at most 256 events of 8 KiB each;
network batches contain at most 32 events. An admission token bucket allows
120 events initially and refills at two per second, limiting local floods. HTTP requests have a three-second
socket timeout, at most three attempts, bounded exponential backoff and capped
numeric Retry-After handling for 429 responses. Permanent HTTP failures are not
retried; redirects and environment proxies are disabled for Logs. DNS delays
remain possible in the exporter, never in authentication. A stop drops queued
work rather than delaying login or persisting authentication activity to disk.
This is best-effort delivery, not a durable audit trail; outages can lose events
and retries after ambiguous network failures can produce duplicates.

Allowed fields are schema version, application, component, release, fixed event
and outcome names, allowlisted command and PAM service, numeric duration/frame
counts, and built-in exception class with at most 16 project source basenames
and line numbers. Unknown exception classes become `Exception`. Both sender and
exporter discard all other fields. The final SDK hook rebuilds the safe event
again after SDK processing. SDK automatic integrations and tracing are disabled;
SDK 1, 2 and 3 privacy options are selected from the installed SDK's supported
options; real clients from all three generations are checked.

Never collect passwords, tokens, wallet data, face images/descriptors/scores,
model labels, usernames, stable device/user IDs, command arguments, exception
messages, source lines, frame locals, arbitrary logs, URLs or full paths.
There is no session replay. Better Stack still sees the exporter's public IP
as part of the network connection. Authentication times and outcomes are
operational data, so enable only with the machine owner's consent.

The local socket is writable only by root and members of the administrator-created
`ubuntu-hello-telemetry` group (0660 socket, 0750 runtime directory). It accepts
bounded events from those processes; analytics are not
a trusted security audit or an authentication decision input. The exporter
limits repeated exception reports for 60 seconds by component/class/location.
Logs remain useful for event counts even when duplicate Errors are suppressed.
Native crashes and SIGKILL cannot run Python hooks and are not captured.

## Enable on an installed system

1. Install the optional error SDK using your distribution's package manager:
   `sudo apt install python3-sentry-sdk` on Ubuntu. Logs alone need no SDK.
2. Copy `/usr/share/ubuntu-hello/telemetry.ini.example` to
   `/etc/ubuntu-hello/telemetry.ini`, owned by root with mode **0600**.
3. Set `enabled = true`, your Logs source HTTPS ingestion endpoint and token,
   and the separate Errors application DSN. Leave `errors_dsn` blank for Logs
   only. Do not use the management/team API token as an ingestion credential.
4. Install and start the optional service:

   ```sh
   sudo groupadd --system --force ubuntu-hello-telemetry
   sudo install -m 0644 /usr/share/ubuntu-hello/ubuntu-hello-telemetry.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now ubuntu-hello-telemetry.service
   sudo systemctl status ubuntu-hello-telemetry.service
   ```

   Root-run authentication and administrative Settings can now report. To also
   allow unelevated CLI/Settings events for a consenting user, add that user to
   the group with `sudo usermod -aG ubuntu-hello-telemetry USERNAME`, then have
   them log out and back in. Other users' events are silently dropped. The
   exporter reads the fixed `telemetry.ini` filename from systemd's
   `CREDENTIALS_DIRECTORY`, or `/etc/ubuntu-hello` when run directly; it accepts
   no arbitrary configuration filename on the command line.

5. Open Settings or run a normal CLI command and verify `app.started` in Logs.
   Verify Errors separately with a controlled exception in a test deployment;
   a successful HTTP upload is not proof of readable, correctly grouped Errors.

The source installer and all package formats ship the example and configured
service template in the core data directory. AppImage/Flatpak/Snap require their
normal host installation before enabling this host service. The template uses
the Python interpreter and installed source path selected by Meson.

Disable immediately with `sudo systemctl disable --now ubuntu-hello-telemetry`.
For removal, disable the service, remove its copied unit and private config,
and run `sudo systemctl daemon-reload`. Packages never opt machines in or
replace an existing private telemetry configuration.

## Event interpretation

| Event | Meaning | Destination |
|---|---|---|
| `app.started` | Python component startup | Logs |
| `cli.command` | Allowlisted CLI command name, never arguments | Logs |
| `auth.completed` | Final scan result; after liveness, never preliminary face match | Logs |
| `exception` | Unhandled Python/thread exception or detector initialization failure | Logs and Errors |
| `telemetry.probe` | Explicit synthetic verification only | Logs |

`auth.completed` outcomes: `success`, `no_model`, `timeout`, `cancelled`,
`too_dark`, `camera_unavailable`, `liveness_rejected`, `error`.
Expected timeouts, no model, cancellation and poor lighting are **not exceptions**.
Duration is elapsed milliseconds; normal terminal durations include camera/UI
cleanup. Frame counts remain numbers. Installed `v`-prefixed versions are
normalized to `N.N.N` (or `N.N.N-dev`) for Logs and Errors. Authentication
success rates must use only `auth.completed`, not all startup/log events.
Exclude component `exporter` from production analysis. Synthetic Errors use the
`verification` environment; production exceptions use `production`.

## This project's Better Stack setup

- European Logs source **3006555**, `ubuntu-hello`.
- Correlated European Errors application **3006556**, `ubuntu-hello`.
- [Dashboard](https://telemetry.betterstack.com/team/t657889/dashboards/1259627).
- [Errors](https://errors.betterstack.com/team/t657889/errors?s=3006556).
- [Metric extraction](https://telemetry.betterstack.com/team/t657889/sources/3006555/metrics).
- Extracted labels: `event`, `component`, `outcome`, `release`, `pam_service`,
  `command`, `exception_type`.
- Extracted `duration_ms`: average, maximum and histogram. `pam_service` is the
  metric label for the event's `service` field because Better Stack reserves
  the label name `service`.
- Extracted `frames` and `dark_frames`: average, maximum and sum.

Only synthetic events were used for initial delivery verification. Do not infer
real usage, reliability, or biometric performance from those events. Configure
production outcome and latency charts only after real opted-in data exists.
No alert should fire on the synthetic exporter component. Absence of telemetry
from a desktop does not prove an outage: the machine may be off or opted out.

Example metrics query for production authentication outcome counts:

```sql
SELECT {{time}} AS time, label('outcome') AS series, sum(logs_count) AS "Attempts"
FROM {{source}}
WHERE dt >= {{start_time}} AND dt < {{end_time}}
  AND label('event') = 'auth.completed' AND label('component') = 'compare'
GROUP BY time, series
ORDER BY time
```

Latency uses `name = 'duration_ms'`, the same event/component filters and
`avgMerge(value_avg)` or `histogramQuantile(0.95)`. Avoid `countMerge(events_count)`
for attempt counts: extracted metric rows can double-count a single log event.
Use a minimum attempt count when alerting on failure ratios; cancellation is
not a recognition failure. Evaluate per release and PAM service.

## Learnings reused from sibling projects

Whisper Pro ASR, [PR 85](https://github.com/ventura8/Whisper-Pro-ASR/pull/85):
keep routine events out of Errors, use a separate Logs token, preserve numeric
timings, limit repeated handled exceptions, scrub paths/locals/input, and prove
delivery to both destinations. Relevant modules: `modules/core/betterstack_logs.py`,
`modules/monitoring/error_reporting.py`, `modules/monitoring/handled.py`.
Its deployment had not yet verified Logs delivery because its token was missing.

RORadio's agent: dedicated European Errors destination, fixed safe service error
messages, sampled activity logs with explicit sampling fields, bounded repeat
reporting, and separate ingestion versus release-management credentials.
Its synthetic Logs check passed but Android source-line attribution, dashboards
and alerts were not fully verified. Ubuntu Hello does not claim those gaps are
solved by copying its setup. No sampling is currently used here; dropped events
are counted locally instead of pretending they represent complete usage.

Sources: [Better Stack HTTP ingestion](https://betterstack.com/docs/logs/ingesting-data/http/logs/),
[Errors setup](https://betterstack.com/agent-setup/errors.md),
[Sentry Python options](https://docs.sentry.io/platforms/python/configuration/options/).
