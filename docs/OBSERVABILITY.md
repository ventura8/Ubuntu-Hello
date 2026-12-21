# Better Stack observability

Ubuntu Hello v1.2.9 enables error reporting and structured analytics by default.
Installation starts an isolated exporter; administrators can opt out immediately
and persistently with `sudo systemctl mask --now ubuntu-hello-telemetry.service`.
Packages contain public ingestion-only project keys, never management API tokens.
These keys cannot read telemetry or manage the account; they are public write
capabilities and can be abused to submit fake events. Analytics are not audit evidence.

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
operational data. Reporting is disclosed here and in the installation documentation;
opt out before installation by masking the service on machines that must not report.

The local socket is restricted to root and the `ubuntu-hello-telemetry` group
(0660 socket, 0750 runtime directory). Authentication and administrative Settings
report by default. To include an unelevated user, an administrator can run
`sudo usermod -aG ubuntu-hello-telemetry USERNAME`, followed by a new login.
Other users cannot access or replace the socket. It accepts bounded, untrusted events; analytics are not
a trusted security audit or an authentication decision input. The exporter
limits repeated exception reports for 60 seconds by component/class/location.
Logs remain useful for event counts even when duplicate Errors are suppressed.
Native crashes and SIGKILL cannot run Python hooks and are not captured.

## Default setup and opt-out

Source installs and all native packages install and start the exporter automatically.
AppImage, Flatpak and Snap do so during their explicit host installation, never
merely by downloading or opening a sandboxed package. Configuration is created at
`/etc/ubuntu-hello/telemetry.ini` (root-owned, 0600) from the shipped project defaults.
No SDK installation or account setup is required: when Sentry SDK is unavailable,
the exporter sends the same sanitized Errors envelope directly with the standard
library, a three-second timeout and no retry. If an SDK is installed, its automatic
integrations and sensitive context remain disabled.

**Opt out immediately, and keep it off across upgrades and reinstalls:**

```sh
sudo systemctl mask --now ubuntu-hello-telemetry.service
```

Alternatively set `enabled = false` in `/etc/ubuntu-hello/telemetry.ini` and
`sudo systemctl restart ubuntu-hello-telemetry.service`; the exporter exits without
opening a socket or making a network request. Existing configuration and disabled
services are preserved during upgrades. Removal stops the exporter; a mask remains
in place for a later reinstall.

To re-enable a masked service, run
`sudo systemctl unmask ubuntu-hello-telemetry.service` and then
`sudo systemctl enable --now ubuntu-hello-telemetry.service`.
If the private config also has `enabled = false`, change it to `true` first.
Custom deployments can replace the ingestion endpoint, token and Errors DSN in
the private config, then restart the service. Never use a management API token.
The exporter reads the fixed `telemetry.ini` credential from systemd, or the
`/etc/ubuntu-hello` directory when run directly.

Check `systemctl status ubuntu-hello-telemetry.service`, then verify `app.started`
in Logs and a controlled exception in Errors independently. No telemetry on an
opted-out machine is expected. An unavailable service never changes authentication.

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
production outcome and latency charts only after real production data exists.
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
