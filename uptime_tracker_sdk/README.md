# UpTimeTracker Python SDK

The UpTimeTracker Python SDK sends application error events to the
UpTimeTracker API.

## Install

Install the published package from PyPI:

```powershell
python -m pip install uptime-tracker-sdk
```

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
