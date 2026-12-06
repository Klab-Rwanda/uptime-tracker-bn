# UpTimeTracker Node.js SDK

After the package is published to npm, install it with:

```sh
npm install uptime-tracker-sdk
```

Create an API key with the `sdk:write` scope and send application events:

```js
import { UptimeTrackerClient } from "uptime-tracker-sdk";

const uptimeTracker = new UptimeTrackerClient({
  apiKey: process.env.UPTIME_TRACKER_API_KEY,
  projectId: process.env.UPTIME_TRACKER_PROJECT_ID,
  baseUrl: process.env.UPTIME_TRACKER_URL,
  environment: process.env.NODE_ENV ?? "production",
});

try {
  await runApplicationTask();
} catch (error) {
  await uptimeTracker.captureException(error, { feature: "background-task" });
  throw error;
}
```

`sendEvent` and `sendEvents` are also available for custom events. The SDK
requires Node.js 18 or newer and uses the built-in `fetch`. HTTP and network
errors reject the returned promise.

## Install from this repository

From the consuming Node.js project, run:

```sh
npm install <path-to-repository>/npm/uptime-tracker-sdk
```

## Build and test

From this directory:

```sh
npm install
npm test
```
