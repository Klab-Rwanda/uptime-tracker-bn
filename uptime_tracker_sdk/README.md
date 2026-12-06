# UpTimeTracker Python SDK

The UpTimeTracker Python SDK sends application error events to the
UpTimeTracker API.

## Install

After the package is published to PyPI, install it with:

```powershell
python -m pip install uptime-tracker-sdk
```

Create an API key with the `sdk:write` scope and initialize the client:

```python
from uptime_tracker_sdk import SDKConfig, UptimeTrackerClient

client = UptimeTrackerClient(
    SDKConfig(
        api_key="sk_live_...",
        project_id="your-project-uuid",
        base_url="https://api.example.com",
    )
)
```

Inside an async application, report a caught exception and close the client
during shutdown:

```python
try:
    run_application_code()
except Exception as error:
    await client.capture_exception(error, feature="checkout")
    raise
finally:
    await client.aclose()
```

`send_event` and `send_events` are also available for custom events. Transport
and HTTP errors are raised to the caller.

To install from a source checkout, run this from the repository root:

```powershell
python -m pip install .\uptime_tracker_sdk
```

For SDK development, install it in editable mode instead:

```powershell
python -m pip install -e .\uptime_tracker_sdk
```

## Build a release

From this directory, build the source distribution and wheel with:

```powershell
python -m pip install build
python -m build
```

The distributions are written to `dist/` and can be uploaded to PyPI using
your organization's release process.
