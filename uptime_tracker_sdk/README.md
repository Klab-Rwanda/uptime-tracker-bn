# UpTimeTracker SDK for Python

Report application exceptions and custom events to the UpTimeTracker API from
Python applications. The client is asynchronous and uses `httpx`.

## Requirements

- Python 3.11 or newer
- An UpTimeTracker API deployment reachable from your application
- An UpTimeTracker project ID
- An API key with the `sdk:write` scope

## Install

After the package is published to PyPI:

```sh
python -m pip install uptime-tracker-sdk
```

To install from a source checkout, run from the repository root:

```powershell
python -m pip install .\uptime_tracker_sdk
```

## Quick start

Keep the API key in your server's environment or secret manager. Do not expose
it in browser code or commit it to source control.

```python
import asyncio
import logging
import os

from uptime_tracker_sdk import SDKConfig, UptimeTrackerClient

logger = logging.getLogger(__name__)


async def main() -> None:
    client = UptimeTrackerClient(
        SDKConfig(
            api_key=os.environ["UPTIME_TRACKER_API_KEY"],
            project_id=os.environ["UPTIME_TRACKER_PROJECT_ID"],
            base_url=os.environ["UPTIME_TRACKER_URL"],
            environment=os.getenv("APP_ENV", "production"),
            app_version=os.getenv("APP_VERSION"),
        )
    )

    try:
        await run_application_task()
    except Exception as error:
        try:
            await client.capture_exception(
                error,
                feature="background-task",
                context={"task": "daily-reconciliation"},
            )
        except Exception:
            # Keep an SDK/network failure from hiding the original exception.
            logger.exception("Could not report the error to UpTimeTracker")
        raise
    finally:
        await client.aclose()


asyncio.run(main())
```

`capture_exception` sends the exception message, type, traceback, feature,
context, environment, and app version. It is an async method and raises
transport or HTTP errors to the caller.

## Configuration

| Option | Required | Description |
| --- | --- | --- |
| `api_key` | Yes | API key with the `sdk:write` scope. |
| `project_id` | Yes | UUID of the project that should receive incidents. |
| `base_url` | Recommended | API origin, without `/v1`. Defaults to `http://localhost:8000`. |
| `environment` | No | Environment label, such as `production` or `staging`. Defaults to `production`. |
| `app_version` | No | Version of the application sending events. |

Set `base_url` to your deployed API in production. The localhost default is
intended for local development.

## Send custom events

Use `send_event` for one event or `send_events` for a batch of up to 100. Event
fields use `snake_case`:

```python
await client.send_event(
    {
        "event_type": "error",
        "level": "error",
        "message": "Payment provider request failed",
        "exception_type": "PaymentProviderError",
        "feature": "checkout",
        "context": {"provider": "example-payments"},
    }
)
```

Events support `event_type` values `error`, `exception`, `critical`,
`resolved`, and `warning`; levels are `error`, `critical`, `warning`, and
`info`. Timestamps can be `datetime` objects or ISO-8601 strings. The API
accepts batches of up to 100 events.

## Incident behavior

The API opens a project-level incident for `error`, `exception`, or `critical`
events with an `error` or `critical` level. A `resolved` event resolves the
currently open SDK incident for that project. Repeated qualifying errors while
an incident is open do not open additional incidents.

**Current backend limitation:** the API uses the event message and feature to
create the incident, but does not currently retain or display the submitted
stack trace or context in incident details. This SDK is therefore for incident
reporting, not a searchable, long-term application log store.

## Errors and privacy

HTTP and network failures are raised to the caller. Handle reporting errors so
they do not mask the application error being reported.

Error messages, tracebacks, and context may contain sensitive data. Remove
passwords, tokens, personal data, and request payloads before sending events.
Use only server-side code to keep the API key private.

## Development and release

For SDK development, install in editable mode from the repository root:

```powershell
python -m pip install -e .\uptime_tracker_sdk
```

To build a wheel and source distribution, run from this directory:

```sh
python -m pip install build
python -m build
```

The distributions are written to `dist/` and can be uploaded to PyPI using
your organization's release process.
