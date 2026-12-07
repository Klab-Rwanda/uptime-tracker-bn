import assert from "node:assert/strict";
import { test } from "node:test";

import {
  UptimeTrackerClient,
  UptimeTrackerError,
} from "../dist/index.js";

test("sends event batches using the shared API payload", async () => {
  let requestUrl;
  let requestOptions;
  const client = new UptimeTrackerClient(
    {
      apiKey: "sk_live_test",
      projectId: "project-id",
      baseUrl: "https://api.example.com/",
      environment: "staging",
      appVersion: "2.1",
    },
    async (url, options) => {
      requestUrl = url;
      requestOptions = options;
      return new Response(
        JSON.stringify({
          data: [{ action: "opened", incident_id: "incident-id", message: "Opened" }],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    },
  );

  const [result] = await client.sendEvents([
    {
      eventType: "error",
      level: "error",
      message: "checkout failed",
      timestamp: new Date("2026-12-06T12:00:00.000Z"),
    },
  ]);

  assert.equal(requestUrl, "https://api.example.com/v1/sdk/events");
  assert.equal(requestOptions.headers.Authorization, "Bearer sk_live_test");
  assert.deepEqual(JSON.parse(requestOptions.body), {
    events: [
      {
        project_id: "project-id",
        environment: "staging",
        app_version: "2.1",
        event_type: "error",
        level: "error",
        message: "checkout failed",
        exception_type: null,
        stack_trace: null,
        feature: null,
        context: null,
        timestamp: "2026-12-06T12:00:00.000Z",
      },
    ],
  });
  assert.deepEqual(result, {
    action: "opened",
    incidentId: "incident-id",
    message: "Opened",
  });
});

test("captureException sends exception details", async () => {
  let event;
  const client = new UptimeTrackerClient(
    { apiKey: "sk_live_test", projectId: "project-id" },
    async (_url, options) => {
      event = JSON.parse(options.body).events[0];
      return new Response(
        JSON.stringify({
          data: [{ action: "opened", incident_id: "incident-id", message: "Opened" }],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    },
  );

  await client.captureException(new TypeError("invalid input"), {
    feature: "signup",
  });

  assert.equal(event.event_type, "error");
  assert.equal(event.level, "error");
  assert.equal(event.message, "invalid input");
  assert.equal(event.exception_type, "TypeError");
  assert.equal(event.feature, "signup");
  assert.match(event.stack_trace, /TypeError: invalid input/);
});

test("sends heartbeat status to the configured monitor URL", async () => {
  let requestUrl;
  let requestOptions;
  const client = new UptimeTrackerClient(
    {
      apiKey: "sk_live_test",
      projectId: "project-id",
      heartbeatUrl: "https://api.example.com/v1/push/secret-token",
    },
    async (url, options) => {
      requestUrl = url.toString();
      requestOptions = options;
      return new Response(null, { status: 200 });
    },
  );

  await client.sendHeartbeat({
    status: "down",
    message: "Worker failed",
    durationMs: 125,
  });

  const url = new URL(requestUrl);
  assert.equal(url.origin, "https://api.example.com");
  assert.equal(url.pathname, "/v1/push/secret-token");
  assert.equal(url.searchParams.get("status"), "down");
  assert.equal(url.searchParams.get("msg"), "Worker failed");
  assert.equal(url.searchParams.get("duration_ms"), "125");
  assert.deepEqual(requestOptions, { method: "POST" });
});

test("requires a configured heartbeat URL and surfaces heartbeat HTTP errors", async () => {
  const clientWithoutHeartbeatUrl = new UptimeTrackerClient({
    apiKey: "sk_live_test",
    projectId: "project-id",
  });
  await assert.rejects(clientWithoutHeartbeatUrl.sendHeartbeat(), TypeError);

  const client = new UptimeTrackerClient(
    {
      apiKey: "sk_live_test",
      projectId: "project-id",
      heartbeatUrl: "https://api.example.com/v1/push/secret-token",
    },
    async () => new Response("monitor paused", { status: 409 }),
  );
  await assert.rejects(client.sendHeartbeat(), (error) =>
    error instanceof UptimeTrackerError &&
    error.statusCode === 409 &&
    error.message.includes("monitor paused"),
  );
});

test("HTTP errors are returned to the caller", async () => {
  const client = new UptimeTrackerClient(
    { apiKey: "sk_live_test", projectId: "project-id" },
    async () => new Response("insufficient scope", { status: 403 }),
  );

  await assert.rejects(
    client.sendEvent({
      eventType: "error",
      level: "error",
      message: "failure",
    }),
    (error) =>
      error instanceof UptimeTrackerError &&
      error.statusCode === 403 &&
      error.message.includes("insufficient scope"),
  );
});

test("rejects event batches larger than the server limit", async () => {
  const client = new UptimeTrackerClient(
    { apiKey: "sk_live_test", projectId: "project-id" },
    async () => {
      throw new Error("fetch should not be called");
    },
  );
  const event = { eventType: "error", level: "error", message: "failure" };

  await assert.rejects(
    client.sendEvents(Array.from({ length: 101 }, () => event)),
    RangeError,
  );
});
