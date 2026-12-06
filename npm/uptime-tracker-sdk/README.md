# UpTimeTracker SDK for Node.js

Send application errors from Node.js and TypeScript services to the
UpTimeTracker API. The SDK uses Node.js's built-in `fetch` and includes
TypeScript declarations.

## Requirements

- Node.js 18 or newer
- An UpTimeTracker API deployment reachable from your application
- An UpTimeTracker project ID
- An API key with the `sdk:write` scope

## Install

```sh
npm install uptime-tracker-sdk
```

## Quick start

Keep the API key in your server's environment or secret manager. Do not expose
it in browser code or commit it to source control.

```js
import { UptimeTrackerClient } from "uptime-tracker-sdk";

const apiKey = process.env.UPTIME_TRACKER_API_KEY;
const projectId = process.env.UPTIME_TRACKER_PROJECT_ID;
const baseUrl = process.env.UPTIME_TRACKER_URL;

if (!apiKey || !projectId || !baseUrl) {
  throw new Error("UpTimeTracker configuration is missing");
}

const uptimeTracker = new UptimeTrackerClient({
  apiKey,
  projectId,
  baseUrl, // API origin only, for example https://uptime.example.com
  environment: process.env.NODE_ENV ?? "production",
  appVersion: process.env.APP_VERSION,
});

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
    // Keep an SDK/network failure from hiding the original application error.
    console.error("Could not report the error to UpTimeTracker:", reportingError);
  }

  throw error;
}
```

`captureException` accepts an `Error` or another thrown value. It sends the
exception message, type, stack trace, feature, context, environment, and app
version to the SDK events endpoint. The call is asynchronous; await it when you
need to know whether the API accepted the report.

## Configuration

| Option | Required | Description |
| --- | --- | --- |
| `apiKey` | Yes | API key with the `sdk:write` scope. |
| `projectId` | Yes | UUID of the project that should receive incidents. |
| `baseUrl` | Recommended | API origin, without `/v1`. Defaults to `http://localhost:8000`. |
| `environment` | No | Environment label, such as `production` or `staging`. Defaults to `production`. |
| `appVersion` | No | Version of the application sending events. |

Set `baseUrl` to your deployed API in production. The localhost default is
intended for local development.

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
and `warning`; levels are `error`, `critical`, `warning`, and `info`. Timestamps
can be supplied as a `Date` or an ISO-8601 string. The API accepts batches of
up to 100 events.

## Incident behavior

The API opens a project-level incident for `error`, `exception`, or `critical`
events with an `error` or `critical` level. A `resolved` event resolves the
currently open SDK incident for that project. The methods return a result with
an `action` (`opened`, `resolved`, or `none`), an `incidentId`, and a message.
Repeated qualifying errors while an incident is open do not open additional
incidents.

**Current backend limitation:** the API uses the event message and feature to
create the incident, but does not currently retain or display the submitted
stack trace or context in incident details. This SDK is therefore for incident
reporting, not a searchable, long-term application log store.

## Errors and privacy

HTTP failures reject with `UptimeTrackerError`, which includes `statusCode` for
HTTP responses. Network failures also reject. Handle reporting errors so they
do not mask the application error being reported.

Error messages, stack traces, and context may contain sensitive data. Remove
passwords, tokens, personal data, and request payloads before sending events.
Use only server-side code to keep the API key private.

## Troubleshooting

- **401 / 403:** check that the key is active and includes the `sdk:write` scope.
- **404:** check that the project exists and belongs to the API key's
  organization.
- **Connection error:** verify `baseUrl`, network access, and that the API is
  running.
- **No incident opened:** check that the event type is `error`, `exception`, or
  `critical` and the level is `error` or `critical`.

## Development

From this directory, install development dependencies and run the test suite:

```sh
npm install
npm test
```
