# Integrating with UpTimeTracker: SDK (heartbeat) monitors

Most monitors check your site from the outside (HTTP, TCP, DNS). An **SDK
monitor** works the other way round: **your code calls UpTimeTracker** to say
"I ran" or "I failed". If those calls stop arriving, UpTimeTracker opens an
incident and alerts your team.

Use it for anything that can't be checked from outside:

- cron jobs and scheduled tasks (backups, reports, invoices)
- queue workers and background services
- apps behind a firewall or on a private network
- jobs that must report their own failure ("the backup ran but the disk was full")

In the API an SDK monitor is a monitor of type `push` ("sdk" is accepted as the
same thing when creating it).

---

## 1. Create the monitor

An SDK monitor belongs to a project, like every monitor. The project needs a URL.

**In the app:** Monitor > Create monitor > select the project > tick **SDK**.

**With the API** (a login token, or an API key with the `monitors:write` scope):

```http
POST /v1/monitors/batch
Authorization: Bearer <token>
Content-Type: application/json

{
  "organization_id": "<organization id>",
  "project_id": "<project id>",
  "monitors": [
    {"type": "sdk", "name": "Nightly backup", "interval_seconds": 86400}
  ]
}
```

The answer contains the monitor's secret URL:

```json
{
  "data": [
    {
      "id": "…",
      "type": "push",
      "name": "Nightly backup",
      "interval_seconds": 86400,
      "push_token": "kD3…43 characters…",
      "push_path": "/v1/push/kD3…"
    }
  ]
}
```

Your heartbeat URL is the API address followed by `push_path`, for example:

```
https://uptime-tracker-api.onrender.com/v1/push/kD3...
```

**Choose `interval_seconds` as how often your code runs**: 60 for every minute,
3600 for hourly, 86400 for daily.
If no heartbeat arrives, the monitor is marked down after the configured
interval plus a grace period (20% of the interval, with a 60-second minimum
and 1-hour maximum). The scheduler checks for late heartbeats every 10 seconds,
so detection can occur up to about 10 seconds after that deadline. Repeated
failed checks are still required before an incident opens.

> **Keep the token secret.** Anyone with the URL can report heartbeats for this
> monitor. Store it like a password: in an environment variable or a secret
> manager, never in public code or a browser. If it leaks, delete the monitor
> and create a new one (you get a new token).

---

## 2. Report from your code

One request when the work is done. `POST` and `GET` do the same thing, so use
whichever is easiest.

| Parameter | Value | Meaning |
|---|---|---|
| `status` | `up` (also `success`, `ok`) or `down` (also `fail`, `failed`, `error`) | Optional, default `up` |
| `msg` | text, up to 1000 characters | Optional. Why it failed: shown on the incident and in alerts |
| `duration_ms` | whole number, 0 to 86 400 000 | Optional. How long the work took: shown in charts and uptime reports |

Everything goes in the query string. No login is needed: the token in the URL is
the proof.

### Shell / cron

```sh
# crontab: run the backup at 02:00, then report how it went
0 2 * * * /opt/backup.sh && curl -fsS -m 10 --retry 3 "$UPTIME_URL" \
          || curl -fsS -m 10 --retry 3 "$UPTIME_URL?status=fail&msg=backup%20script%20failed"
```

### Python

```python
import os
import time
import httpx

UPTIME_URL = os.environ["UPTIME_URL"]  # the full heartbeat URL


def report(status: str = "up", msg: str | None = None, duration_ms: int | None = None) -> None:
    """Never let monitoring break the job itself."""
    params = {"status": status}
    if msg:
        params["msg"] = msg[:1000]
    if duration_ms is not None:
        params["duration_ms"] = duration_ms
    try:
        httpx.post(UPTIME_URL, params=params, timeout=10)
    except httpx.HTTPError:
        pass  # a missed heartbeat is reported by UpTimeTracker anyway


started = time.monotonic()
try:
    run_backup()
except Exception as exc:
    report("fail", msg=f"{type(exc).__name__}: {exc}", duration_ms=int((time.monotonic() - started) * 1000))
    raise
report("up", duration_ms=int((time.monotonic() - started) * 1000))
```

### Node.js (18 or newer)

```js
const UPTIME_URL = process.env.UPTIME_URL;

async function report(status = "up", { msg, durationMs } = {}) {
  const url = new URL(UPTIME_URL);
  url.searchParams.set("status", status);
  if (msg) url.searchParams.set("msg", String(msg).slice(0, 1000));
  if (durationMs !== undefined) url.searchParams.set("duration_ms", String(durationMs));
  try {
    await fetch(url, { method: "POST", signal: AbortSignal.timeout(10_000) });
  } catch {
    // never let monitoring break the job itself
  }
}

const started = Date.now();
try {
  await runJob();
  await report("up", { durationMs: Date.now() - started });
} catch (err) {
  await report("fail", { msg: err.message, durationMs: Date.now() - started });
  throw err;
}
```

### PowerShell (Windows Task Scheduler)

```powershell
try {
    & C:\jobs\export.ps1
    Invoke-RestMethod -Method Post -Uri $env:UPTIME_URL -TimeoutSec 10
} catch {
    $msg = [uri]::EscapeDataString($_.Exception.Message)
    Invoke-RestMethod -Method Post -Uri "$($env:UPTIME_URL)?status=fail&msg=$msg" -TimeoutSec 10
    throw
}
```

### GitHub Actions (a scheduled workflow)

```yaml
      - name: Report success to UpTimeTracker
        if: success()
        run: curl -fsS -m 10 --retry 3 "${{ secrets.UPTIME_URL }}"
      - name: Report failure to UpTimeTracker
        if: failure()
        run: curl -fsS -m 10 --retry 3 "${{ secrets.UPTIME_URL }}?status=fail&msg=workflow%20failed"
```

### A long-running service

Report on a timer, for example every 60 seconds with `interval_seconds: 60`,
from a loop that only runs while the service is healthy.

---

## 3. What happens next

| Situation | Result |
|---|---|
| A heartbeat with `status=up` arrives | Monitor is **up**; an open incident is resolved and a "back up" alert is sent |
| A heartbeat with `status=fail` arrives | Recorded as a failed check; after repeated failures an **incident opens** and alerts go out (email, webhook, Slack) with your `msg` |
| **No heartbeat in time** | Recorded as down: "No heartbeat received for 2h". Repeated, it opens an incident. Never received one yet: "No heartbeat received yet" |

**"In time" means** `interval_seconds` plus a grace period, which absorbs a slow
job or a slow network: 20% of the interval, at least 1 minute, at most 1 hour.

| interval_seconds | Late after |
|---|---|
| 60 (every minute) | 2 minutes |
| 3600 (hourly) | 1 hour 12 minutes |
| 86400 (daily) | 25 hours |

During a **maintenance window** that covers the monitor, alerts are silenced and
the status page shows "maintenance". See the monitor's heartbeats under
`GET /v1/monitors/{id}/heartbeats` and its uptime under `GET /v1/monitors/{id}/uptime`.

---

## 4. Answers and errors

A successful heartbeat answers `200`:

```json
{"data": {"ok": true, "monitor_id": "…", "status": "up", "received_at": "2026-12-07T02:00:04+00:00"}}
```

| Code | `error.code` | Meaning and what to do |
|---|---|---|
| 404 | `push_monitor_not_found` | Wrong or deleted token: check the URL |
| 409 | `monitor_paused` | The monitor is paused in the app: resume it, or stop reporting |
| 403 | `organization_suspended` | The organization is suspended: contact support |
| 422 | `validation_error` | Unknown `status` word, or `duration_ms` out of range |
| 429 | `rate_limit_exceeded` | More than one heartbeat per second: wait `Retry-After` seconds |

**Don't retry forever.** A heartbeat that doesn't arrive is exactly what
UpTimeTracker is there to notice: a few retries (like `curl --retry 3`) are enough.

---

## 5. Checklist

- [ ] The project has a URL, and the SDK monitor is created in it
- [ ] `interval_seconds` matches how often the code really runs
- [ ] The heartbeat URL is stored as a secret (`UPTIME_URL`), not in the code
- [ ] Success **and** failure are both reported, with a useful `msg` on failure
- [ ] The heartbeat call has a timeout and can never crash or block the job
- [ ] A notification channel (email, Slack, webhook) is attached to the monitor
- [ ] Tested once: run the job, then check the monitor turns **up** in the app

---

## About the error-reporting package (`uptime_tracker_sdk`)

The Python package in `uptime_tracker_sdk/` (on `main`) is meant to report an
application's **errors and crashes**, a different feature from the heartbeats
above. **It can't be used yet:**

1. it sends to `/v1/sdk/events`, which the API doesn't have yet;
2. it needs an API key scope `sdk:write`, which the API doesn't accept yet;
3. `install_exception_hook()` never installs its hook, so crashes aren't captured.

Until those are done, use the heartbeat integration above and report failures
with `status=fail&msg=…`.
