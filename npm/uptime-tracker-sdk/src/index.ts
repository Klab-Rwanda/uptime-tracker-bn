export type SDKEventType =
  | "error"
  | "exception"
  | "critical"
  | "resolved"
  | "warning"
  | "log";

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

export interface SDKLogOptions {
  feature?: string;
  context?: Record<string, unknown>;
  timestamp?: string | Date;
}

export interface SDKEventResult {
  action: "opened" | "resolved" | "none";
  incidentId: string | null;
  eventId?: string | null;
  message: string;
}

export interface GlobalErrorHandlerOptions {
  captureUncaughtExceptions?: boolean;
  captureUnhandledRejections?: boolean;
  captureConsoleErrors?: boolean;
  sendDownHeartbeatOnError?: boolean;
  feature?: string;
  onError?: (error: unknown) => void;
}

export interface GlobalErrorHandlerHandle {
  uninstall: () => void;
}

export interface HeartbeatLoopOptions {
  intervalMs?: number;
  status?: "up" | "down";
  message?: string;
  runImmediately?: boolean;
  unref?: boolean;
  check?: () => boolean | Promise<boolean>;
  onError?: (error: unknown) => void;
}

export interface HeartbeatLoopHandle {
  stop: () => void;
  trigger: () => Promise<void>;
}

export interface InitUptimeTrackerOptions {
  env?: Record<string, string | undefined>;
  fetchImpl?: typeof fetch;
  globalErrorHandlers?: GlobalErrorHandlerOptions | false;
  heartbeat?: HeartbeatLoopOptions | false;
}

export interface UptimeTrackerSession {
  client: UptimeTrackerClient;
  stop: () => void;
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
    event_id?: string | null;
    message: string;
  }>;
}

const MAX_BATCH_SIZE = 100;
const MIN_HEARTBEAT_INTERVAL_MS = 1_500;
const DEFAULT_HEARTBEAT_INTERVAL_MS = 60_000;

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

  static fromEnv(
    env: Record<string, string | undefined> = typeof process !== "undefined"
      ? process.env
      : {},
    fetchImpl: typeof fetch = globalThis.fetch,
  ): UptimeTrackerClient {
    const apiKey = env["UPTIME_TRACKER_API_KEY"]?.trim() ?? "";
    const projectId = env["UPTIME_TRACKER_PROJECT_ID"]?.trim() ?? "";
    const baseUrl =
      env["UPTIME_TRACKER_URL"]?.trim() ||
      env["UPTIME_TRACKER_BASE_URL"]?.trim();
    const heartbeatUrl = env["UPTIME_TRACKER_HEARTBEAT_URL"]?.trim();
    const environment =
      env["UPTIME_TRACKER_ENV"]?.trim() || env["NODE_ENV"]?.trim();
    const appVersion =
      env["UPTIME_TRACKER_APP_VERSION"]?.trim() || env["APP_VERSION"]?.trim();

    if (!apiKey) {
      throw new TypeError("UPTIME_TRACKER_API_KEY must be set");
    }
    if (!projectId) {
      throw new TypeError("UPTIME_TRACKER_PROJECT_ID must be set");
    }

    const config: SDKConfig = {
      apiKey,
      projectId,
      ...(baseUrl ? { baseUrl } : {}),
      ...(heartbeatUrl ? { heartbeatUrl } : {}),
      ...(environment ? { environment } : {}),
      ...(appVersion ? { appVersion } : {}),
    };
    return new UptimeTrackerClient(config, fetchImpl);
  }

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

  get hasHeartbeatUrl(): boolean {
    return this.config.heartbeatUrl.length > 0;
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
      ...(result.event_id !== undefined ? { eventId: result.event_id } : {}),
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
      level?: "error" | "critical";
      eventType?: "error" | "exception" | "critical";
    } = {},
  ): Promise<SDKEventResult> {
    const error =
      exception instanceof Error ? exception : new Error(String(exception));

    return this.sendEvent({
      eventType: options.eventType ?? "error",
      level: options.level ?? "error",
      message: error.message || error.name,
      exceptionType: error.name,
      stackTrace: error.stack ?? null,
      feature: options.feature ?? null,
      context: options.context ?? null,
    });
  }

  async captureLog(
    level: SDKEventLevel,
    message: string,
    options: SDKLogOptions = {},
  ): Promise<SDKEventResult> {
    const eventType: SDKEventType =
      level === "critical"
        ? "critical"
        : level === "error"
          ? "error"
          : level === "warning"
            ? "warning"
            : "log";

    return this.sendEvent({
      eventType,
      level,
      message,
      feature: options.feature ?? null,
      context: options.context ?? null,
      ...(options.timestamp !== undefined ? { timestamp: options.timestamp } : {}),
    });
  }

  installGlobalErrorHandlers(
    options: GlobalErrorHandlerOptions = {},
  ): GlobalErrorHandlerHandle {
    const captureUncaught = options.captureUncaughtExceptions ?? true;
    const captureRejections = options.captureUnhandledRejections ?? true;
    const captureConsole = options.captureConsoleErrors ?? false;
    const sendDownHeartbeat = options.sendDownHeartbeatOnError ?? false;
    const feature = options.feature;

    let reportingConsoleError = false;

    const reportFailure = (
      err: unknown,
      source: string,
      level: "error" | "critical",
      eventType: "error" | "exception",
      extraContext?: Record<string, unknown>,
    ): void => {
      const eventOptions = {
        level,
        eventType,
        context: { source, ...extraContext },
        ...(feature !== undefined ? { feature } : {}),
      };
      void this.captureException(err, eventOptions).catch((reportErr) => {
        options.onError?.(reportErr);
      });

      if (sendDownHeartbeat && this.hasHeartbeatUrl) {
        const msg =
          err instanceof Error ? err.message || err.name : String(err);
        void this.sendHeartbeat({
          status: "down",
          message: msg.slice(0, 1000),
        }).catch((hbErr) => {
          options.onError?.(hbErr);
        });
      }
    };

    const onUncaughtException = (error: Error): void => {
      reportFailure(error, "uncaughtException", "critical", "exception");
    };

    const onUnhandledRejection = (reason: unknown): void => {
      reportFailure(reason, "unhandledRejection", "error", "exception");
    };

    const hasProcess =
      typeof process !== "undefined" &&
      typeof process.on === "function" &&
      typeof process.off === "function";

    if (hasProcess && captureUncaught) {
      process.on("uncaughtException", onUncaughtException);
    }
    if (hasProcess && captureRejections) {
      process.on("unhandledRejection", onUnhandledRejection);
    }

    const originalConsoleError = console.error;
    if (captureConsole) {
      console.error = (...args: unknown[]): void => {
        originalConsoleError.apply(console, args);
        if (reportingConsoleError) {
          return;
        }
        reportingConsoleError = true;
        try {
          const errorArg = args.find((arg) => arg instanceof Error);
          const messageText = args
            .map((arg) =>
              arg instanceof Error ? arg.message : formatLogArg(arg),
            )
            .join(" ")
            .trim();
          const payload =
            errorArg ?? new Error(messageText || "console.error");
          reportFailure(
            payload,
            "console.error",
            "error",
            "error",
            messageText ? { renderedMessage: messageText } : undefined,
          );
        } finally {
          reportingConsoleError = false;
        }
      };
    }

    return {
      uninstall: (): void => {
        if (hasProcess && captureUncaught) {
          process.off("uncaughtException", onUncaughtException);
        }
        if (hasProcess && captureRejections) {
          process.off("unhandledRejection", onUnhandledRejection);
        }
        if (captureConsole) {
          console.error = originalConsoleError;
        }
      },
    };
  }

  startHeartbeat(options: HeartbeatLoopOptions = {}): HeartbeatLoopHandle {
    if (!this.config.heartbeatUrl) {
      throw new TypeError("heartbeatUrl is required to start heartbeats");
    }

    const intervalMs = options.intervalMs ?? DEFAULT_HEARTBEAT_INTERVAL_MS;
    if (!Number.isInteger(intervalMs) || intervalMs < MIN_HEARTBEAT_INTERVAL_MS) {
      throw new RangeError(
        `intervalMs must be an integer of at least ${MIN_HEARTBEAT_INTERVAL_MS}`,
      );
    }

    let stopped = false;
    let inFlight = false;

    const trigger = async (): Promise<void> => {
      if (stopped || inFlight) {
        return;
      }
      inFlight = true;
      try {
        if (options.check) {
          const started = Date.now();
          try {
            const healthy = await options.check();
            const durationMs = Date.now() - started;
            await this.sendHeartbeat({
              status: healthy ? "up" : "down",
              durationMs,
              ...(healthy
                ? options.message !== undefined
                  ? { message: options.message }
                  : {}
                : { message: options.message ?? "Health check returned false" }),
            });
          } catch (checkError) {
            const durationMs = Date.now() - started;
            const message =
              checkError instanceof Error
                ? checkError.message || checkError.name
                : String(checkError);
            await this.sendHeartbeat({
              status: "down",
              durationMs,
              message: message.slice(0, 1000),
            });
          }
        } else {
          await this.sendHeartbeat({
            status: options.status ?? "up",
            ...(options.message !== undefined
              ? { message: options.message }
              : {}),
          });
        }
      } catch (err) {
        options.onError?.(err);
      } finally {
        inFlight = false;
      }
    };

    const timer = setInterval(() => {
      void trigger();
    }, intervalMs);
    if (options.unref !== false && typeof timer.unref === "function") {
      timer.unref();
    }

    if (options.runImmediately !== false) {
      void trigger();
    }

    return {
      stop: (): void => {
        if (!stopped) {
          stopped = true;
          clearInterval(timer);
        }
      },
      trigger,
    };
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

export function initUptimeTracker(
  config?: SDKConfig,
  options: InitUptimeTrackerOptions = {},
): UptimeTrackerSession {
  const client = config
    ? new UptimeTrackerClient(config, options.fetchImpl)
    : UptimeTrackerClient.fromEnv(options.env, options.fetchImpl);

  const errorHandle =
    options.globalErrorHandlers === false
      ? null
      : client.installGlobalErrorHandlers(options.globalErrorHandlers);

  const heartbeatHandle =
    options.heartbeat !== false && client.hasHeartbeatUrl
      ? client.startHeartbeat(options.heartbeat)
      : null;

  return {
    client,
    stop: (): void => {
      heartbeatHandle?.stop();
      errorHandle?.uninstall();
    },
  };
}

function formatLogArg(value: unknown): string {
  if (typeof value === "string") {
    return value;
  }
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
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
        (item.event_id === undefined ||
          typeof item.event_id === "string" ||
          item.event_id === null) &&
        typeof item.message === "string",
    )
  );
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}
