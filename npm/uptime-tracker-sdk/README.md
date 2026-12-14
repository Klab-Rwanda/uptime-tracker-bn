# UpTimeTracker SDK for Node.js

Send application errors, logs, and heartbeats from Node.js and TypeScript
services to the UpTimeTracker API. The SDK uses Node.js's built-in `fetch` and
includes TypeScript declarations.

## Requirements

- Node.js 18 or newer
- An UpTimeTracker API deployment reachable from your application
- An UpTimeTracker project ID
- An API key with the `sdk:write` scope

## Install

```sh
npm install uptime-tracker-sdk
```

## Automatic setup (recommended)

Setting `UPTIME_TRACKER_*` environment variables alone does not send errors or
heartbeats—call `initUptimeTracker()` once when your server/worker starts:

```js
import { initUptimeTracker } from "uptime-tracker-sdk";

// Reads UPTIME_TRACKER_API_KEY, UPTIME_TRACKER_PROJECT_ID, UPTIME_TRACKER_URL,
// and optional UPTIME_TRACKER_HEARTBEAT_URL from process.env:
const tracker = initUptimeTracker(undefined, {
  globalErrorHandlers: {
    captureConsoleErrors: true,
    sendDownHeartbeatOnError: true,
  },
  heartbeat: {
    intervalMs: 60_000, // sends an immediate + periodic heartbeat if heartbeatUrl is set
  },
});

// Later on shutdown:
// tracker.stop();
```

`initUptimeTracker()`:
- Captures unhandled `uncaughtException` and `unhandledRejection` errors automatically (and `console.error` when `captureConsoleErrors: true`).
- Starts a periodic heartbeat loop if `UPTIME_TRACKER_HEARTBEAT_URL` is configured (only for long-running Node.js servers/workers—for serverless functions like Vercel, call `sendHeartbeat()` at the end of a cron handler, or use an HTTP monitor instead).

## Manual client usage

Keep the API key in your server's environment or secret manager. Do not expose
it in browser code or commit it to source control.

```js
import { UptimeTrackerClient } from "uptime-tracker-sdk";

const uptimeTracker = UptimeTrackerClient.fromEnv();

try {
  await runApplicationTask();
} catch (error) {
  try {
    const result = await uptimeTracker.captureException(error, {
      feature: "background-task",
      context: { task: "daily-reconciliation" },
    });
    console.info("UpTimeTracker incident result:", result.action);
  } catch (reportingError) {
    // Keep an SDK/network failure from hiding the original exception.
    console.error("Could not report the error to UpTimeTracker:", reportingError);
  }

  throw error;
}
```

You can also capture structured logs with `captureLog`:

```js
await uptimeTracker.captureLog("warning", "Slow upstream response", {
  feature: "checkout",
  context: { latencyMs: 2400 },
});
```

## Configuration

| Option | Env variable | Required | Description |
| --- | --- | --- | --- |
| `apiKey` | `UPTIME_TRACKER_API_KEY` | Yes | API key with the `sdk:write` scope. |
| `projectId` | `UPTIME_TRACKER_PROJECT_ID` | Yes | UUID of the project that should receive logs and incidents. |
| `baseUrl` | `UPTIME_TRACKER_URL` (or `UPTIME_TRACKER_BASE_URL`) | Recommended | API origin, without `/v1`. Defaults to `http://localhost:8000`. |
| `heartbeatUrl` | `UPTIME_TRACKER_HEARTBEAT_URL` | Only for heartbeat monitors | Full `heartbeat_url` returned when a Push/SDK monitor is created. |
| `environment` | `UPTIME_TRACKER_ENV` (or `NODE_ENV`) | No | Environment label, such as `production` or `staging`. Defaults to `production`. |
| `appVersion` | `UPTIME_TRACKER_APP_VERSION` (or `APP_VERSION`) | No | Version of the application sending events. |

## Monitor scheduled jobs & services with a heartbeat

A Push/SDK monitor checks that a job or service is actively reporting. Adding
`UPTIME_TRACKER_HEARTBEAT_URL` to your environment is not enough by itself:
your code must send heartbeats to it.

1. In UpTimeTracker, create a monitor with type **SDK** (or **Push/Heartbeat**).
2. Copy `data.heartbeat_url` from the monitor response and store it in `UPTIME_TRACKER_HEARTBEAT_URL`.
3. Either:
   * For a **long-running service**, use `uptimeTracker.startHeartbeat({ intervalMs: 60_000, check: async () => isHealthy() })` (or `initUptimeTracker()`).
   * For a **scheduled cron job / serverless cron**, call `await uptimeTracker.sendHeartbeat({ status: "up" })` on success and `status: "down"` on failure:

```js
try {
  await runScheduledJob();
} catch (error) {
  try {
    await uptimeTracker.sendHeartbeat({
      status: "down",
      message: error instanceof Error ? error.message : String(error),
    });
  } catch (heartbeatError) {
    console.error("Could not report the failed job heartbeat:", heartbeatError);
  }
  throw error;
}

await uptimeTracker.sendHeartbeat({ status: "up" });
```

The **Test** button in the dashboard cannot probe a push monitor from outside;
sending a heartbeat request is the test. If you only need UpTimeTracker to
actively check whether a public website/API responds, use an **HTTP/HTTPS** monitor instead.

## Send custom events

Use `sendEvent` for one event or `sendEvents` for a batch of up to 100:

```js
await uptimeTracker.sendEvent({
  eventType: "error",
  level: "error",
  message: "Payment provider request failed",
  exceptionType: "PaymentProviderError",
  feature: "checkout",
  context: { provider: "example-payments" },
});
```

Events support `eventType` values `error`, `exception`, `critical`, `resolved`,
`warning`, and `log`; levels are `error`, `critical`, `warning`, and `info`.
Timestamps can be supplied as a `Date` or an ISO-8601 string.

## Incident and log behavior

- Every submitted SDK event (including `info`, `warning`, `error`, `critical`, stack traces, and `context`) is persisted and can be queried from `GET /v1/projects/{project_id}/logs` or `GET /v1/sdk/events`.
- `error`, `exception`, and `critical` events with level `error` or `critical` also open a project-level incident (`monitor_id: null`).
- Repeated errors while an incident is already open are still stored as logs linked to that incident, without creating duplicate incidents.
- A `resolved` event resolves the currently open SDK incident for that project.

## Errors and privacy

HTTP failures reject with `UptimeTrackerError`, which includes `statusCode` for
HTTP responses. Network failures also reject. Handle reporting errors so they
do not mask the application error being reported.

Error messages, stack traces, and context may contain sensitive data. Remove
passwords, tokens, personal data, and request payloads before sending events.
Use only server-side code to keep the API key private.

## Development

From this directory, install development dependencies and run the test suite:

```sh
npm install
npm test
```
