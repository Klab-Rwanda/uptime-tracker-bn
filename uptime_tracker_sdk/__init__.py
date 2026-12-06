"""Python client for sending application events to UpTimeTracker."""

from .client import UptimeTrackerClient
from .config import SDKConfig

__all__ = ["SDKConfig", "UptimeTrackerClient"]
