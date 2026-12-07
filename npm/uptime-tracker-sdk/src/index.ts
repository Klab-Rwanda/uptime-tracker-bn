export type SDKEventType =
  | "error"
  | "exception"
  | "critical"
  | "resolved"
  | "warning";

export type SDKEventLevel = "error" | "critical" | "warning" | "info";

export interface SDKConfig {
  apiKey: string;
  projectId: string;
  baseUrl?: string;
  heartbeatUrl?: string;
  environment?: string;
  appVersion?: string;
}

export interface SDKHeartbeatOptions {
  status?: "up" | "down";
  message?: string;
  durationMs?: number;
}

export interface SDKEvent {
  eventType: SDKEventType;
  level: SDKEventLevel;
  message: string;
  exceptionType?: string | null;
  stackTrace?: string | null;
  feature?: string | null;
  context?: Record<string, unknown> | null;
  timestamp?: string | Date;
}

export interface SDKEventResult {
  action: "opened" | "resolved" | "none";
  incidentId: string | null;
  message: string;
}

interface SerializedSDKEvent {
  project_id: string;
  environment: string;
  app_version: string | null;
  event_type: SDKEventType;
  level: SDKEventLevel;
  message: string;
  exception_type: string | null;
  stack_trace: string | null;
  feature: string | null;
  context: Record<string, unknown> | null;
  timestamp: string;
}

interface SDKEventResponseEnvelope {
  data: Array<{
    action: SDKEventResult["action"];
    incident_id: string | null;
    message: string;
  }>;
}

const MAX_BATCH_SIZE = 100;

export class UptimeTrackerError extends Error {
  constructor(
    message: string,
    public readonly statusCode?: number,
  ) {
    super(message);
    this.name = "UptimeTrackerError";
  }
}

export class UptimeTrackerClient {
  private readonly config: Required<SDKConfig>;

  constructor(
    config: SDKConfig,
    private readonly fetchImpl: typeof fetch = globalThis.fetch,
  ) {
    if (!config.apiKey.trim()) {
      throw new TypeError("apiKey must not be empty");
    }
    if (!config.projectId.trim()) {
      throw new TypeError("projectId must not be empty");
    }

    const baseUrl = config.baseUrl ?? "http://localhost:8000";
    let parsedBaseUrl: URL;
    try {
      parsedBaseUrl = new URL(baseUrl);
    } catch {
      throw new TypeError("baseUrl must be a valid HTTP or HTTPS URL");
    }
    if (!["http:", "https:"].includes(parsedBaseUrl.protocol)) {
      throw new TypeError("baseUrl must use HTTP or HTTPS");
    }
    const heartbeatUrl = config.heartbeatUrl ?? "";
    if (heartbeatUrl) {
      let parsedHeartbeatUrl: URL;
      try {
        parsedHeartbeatUrl = new URL(heartbeatUrl);
      } catch {
        throw new TypeError("heartbeatUrl must be a valid HTTP or HTTPS URL");
      }
      if (!["http:", "https:"].includes(parsedHeartbeatUrl.protocol)) {
        throw new TypeError("heartbeatUrl must use HTTP or HTTPS");
      }
    }
    if (typeof fetchImpl !== "function") {
      throw new TypeError("A fetch implementation is required");
    }

    this.config = {
      apiKey: config.apiKey,
      projectId: config.projectId,
      baseUrl: baseUrl.replace(/\/+$/, ""),
      heartbeatUrl,
      environment: config.environment ?? "production",
      appVersion: config.appVersion ?? "",
    };
  }

  async sendEvent(event: SDKEvent): Promise<SDKEventResult> {
    const [result] = await this.sendEvents([event]);
    if (!result) {
      throw new UptimeTrackerError("The API returned no result for the event");
    }
    return result;
  }

  async sendEvents(events: SDKEvent[]): Promise<SDKEventResult[]> {
    if (events.length === 0) {
      return [];
    }
    if (events.length > MAX_BATCH_SIZE) {
      throw new RangeError(`At most ${MAX_BATCH_SIZE} events can be sent at once`);
    }

    const serializedEvents = events.map((event) =>
      this.serializeEvent(event),
    );
    const response = await this.fetchImpl(
      `${this.config.baseUrl}/v1/sdk/events`,
      {
        method: "POST",
        headers: {
          Authorization: `Bearer ${this.config.apiKey}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ events: serializedEvents }),
      },
    );

    if (!response.ok) {
      const body = (await response.text()).slice(0, 500);
      throw new UptimeTrackerError(
        `SDK event request failed with HTTP ${response.status}${body ? `: ${body}` : ""}`,
        response.status,
      );
    }

    const payload: unknown = await response.json();
    if (!isSDKEventResponseEnvelope(payload, events.length)) {
      throw new UptimeTrackerError("The API returned an invalid SDK event response");
    }

    return payload.data.map((result) => ({
      action: result.action,
      incidentId: result.incident_id,
      message: result.message,
    }));
  }

  async sendHeartbeat(options: SDKHeartbeatOptions = {}): Promise<void> {
    if (!this.config.heartbeatUrl) {
      throw new TypeError("heartbeatUrl is required to send a heartbeat");
    }

    const status = options.status ?? "up";
    if (status !== "up" && status !== "down") {
      throw new TypeError("Heartbeat status must be 'up' or 'down'");
    }
    if (options.message !== undefined && options.message.length > 1000) {
      throw new RangeError("Heartbeat message must be at most 1000 characters");
    }
    if (
      options.durationMs !== undefined &&
      (!Number.isInteger(options.durationMs) ||
        options.durationMs < 0 ||
        options.durationMs > 86_400_000)
    ) {
      throw new RangeError("durationMs must be an integer from 0 to 86400000");
    }

    const url = new URL(this.config.heartbeatUrl);
    url.searchParams.set("status", status);
    if (options.message !== undefined) {
      url.searchParams.set("msg", options.message);
    }
    if (options.durationMs !== undefined) {
      url.searchParams.set("duration_ms", String(options.durationMs));
    }

    const response = await this.fetchImpl(url, { method: "POST" });
    if (!response.ok) {
      const body = (await response.text()).slice(0, 500);
      throw new UptimeTrackerError(
        `Heartbeat request failed with HTTP ${response.status}${body ? `: ${body}` : ""}`,
        response.status,
      );
    }
  }

  async captureException(
    exception: unknown,
    options: {
      feature?: string;
      context?: Record<string, unknown>;
    } = {},
  ): Promise<SDKEventResult> {
    const error =
      exception instanceof Error ? exception : new Error(String(exception));

    return this.sendEvent({
      eventType: "error",
      level: "error",
      message: error.message || error.name,
      exceptionType: error.name,
      stackTrace: error.stack ?? null,
      feature: options.feature ?? null,
      context: options.context ?? null,
    });
  }

  private serializeEvent(event: SDKEvent): SerializedSDKEvent {
    return {
      project_id: this.config.projectId,
      environment: this.config.environment,
      app_version: this.config.appVersion || null,
      event_type: event.eventType,
      level: event.level,
      message: event.message,
      exception_type: event.exceptionType ?? null,
      stack_trace: event.stackTrace ?? null,
      feature: event.feature ?? null,
      context: event.context ?? null,
      timestamp:
        event.timestamp instanceof Date
          ? event.timestamp.toISOString()
          : (event.timestamp ?? new Date().toISOString()),
    };
  }
}

function isSDKEventResponseEnvelope(
  value: unknown,
  expectedResults: number,
): value is SDKEventResponseEnvelope {
  if (!isRecord(value) || !Array.isArray(value.data)) {
    return false;
  }
  return (
    value.data.length === expectedResults &&
    value.data.every(
      (item) =>
        isRecord(item) &&
        ["opened", "resolved", "none"].includes(String(item.action)) &&
        (typeof item.incident_id === "string" || item.incident_id === null) &&
        typeof item.message === "string",
    )
  );
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}
