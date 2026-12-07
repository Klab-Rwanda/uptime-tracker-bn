import json
from datetime import UTC, datetime

import httpx
import pytest

from uptime_tracker_sdk import SDKConfig, UptimeTrackerClient


@pytest.mark.asyncio
async def test_send_events_adds_project_defaults_and_serializes_timestamps():
    requests = []

    async def handle_request(request):
        requests.append(
            {
                "url": str(request.url),
                "authorization": request.headers["Authorization"],
                "body": json.loads(await request.aread()),
            }
        )
        return httpx.Response(200, json={"data": []})

    config = SDKConfig(
        api_key="sk_live_test",
        project_id="project-id",
        environment="staging",
        app_version="2.1",
        base_url="https://api.example.com",
    )
    sdk = UptimeTrackerClient(config)
    sdk._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handle_request),
        base_url=config.base_url,
        headers={"Authorization": f"Bearer {config.api_key}"},
    )
    timestamp = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)

    await sdk.send_events(
        [
            {
                "event_type": "error",
                "level": "error",
                "message": "failed",
                "timestamp": timestamp,
            }
        ]
    )
    await sdk.aclose()

    assert requests == [
        {
            "url": "https://api.example.com/v1/sdk/events",
            "authorization": "Bearer sk_live_test",
            "body": {
                "events": [
                    {
                        "event_type": "error",
                        "level": "error",
                        "message": "failed",
                        "timestamp": "2026-12-06T12:00:00+00:00",
                        "project_id": "project-id",
                        "environment": "staging",
                        "app_version": "2.1",
                    }
                ]
            },
        }
    ]


@pytest.mark.asyncio
async def test_capture_exception_sends_exception_metadata():
    captured = []

    async def handle_request(request):
        captured.append(json.loads(await request.aread())["events"][0])
        return httpx.Response(200, json={"data": []})

    sdk = UptimeTrackerClient(SDKConfig("sk_live_test", "project-id"))
    sdk._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handle_request),
        base_url="http://test",
    )

    try:
        raise ValueError("bad input")
    except ValueError as error:
        await sdk.capture_exception(error, feature="signup")
    finally:
        await sdk.aclose()

    assert captured[0]["event_type"] == "error"
    assert captured[0]["level"] == "error"
    assert captured[0]["message"] == "bad input"
    assert captured[0]["exception_type"] == "builtins.ValueError"
    assert "ValueError: bad input" in captured[0]["stack_trace"]
    assert captured[0]["feature"] == "signup"
