# Monitoring the monitor: Prometheus and Grafana

UpTimeTracker watches customers' sites. This watches UpTimeTracker itself: are
checks running, is the API healthy, are alerts getting out?

- **Prometheus** reads `/metrics` every 15 seconds and keeps the history.
- **Grafana** draws it (dashboard: *UpTimeTracker: system overview*) and alerts the team.

## The numbers

| Metric | What it tells you |
|---|---|
| `scheduler_last_run_timestamp_seconds` | When the scheduler last finished a round. `time() -` this over 300 s: **checks have stopped** |
| `monitor_checks_total{type, result}` | Checks stored, by monitor type and up/down/pending |
| `monitor_check_duration_seconds{type}` | How long checks take (retries included) |
| `incidents_total{event}` | Incidents opened / resolved |
| `push_heartbeats_total{result}` | Heartbeats from push monitors' jobs |
| `alert_deliveries_total{channel, outcome}` | Alerts sent / retry_scheduled / failed, per channel |
| `delivery_worker_last_run_timestamp_seconds` | When the alert sender last finished a round |
| `http_requests_total`, `http_request_duration_seconds` | API traffic, errors and speed per endpoint |
| `status_page_cache_lookups_total{result}` | How often the status page cache spares the database |

All of them are defined in `app/util/metrics.py`.

## Protecting /metrics

Set **`METRICS_TOKEN`** to a long random value wherever the API is public (Render):

```
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

`/metrics` then answers only to `Authorization: Bearer <token>`, or Basic auth with
the token as the password (any user name). Without it: 401. Leave it empty locally.

## On your computer

```
docker compose --profile worker --profile monitoring up -d
```

- Grafana: http://localhost:3001 (user `admin`, password `admin` or `GRAFANA_ADMIN_PASSWORD`),
  folder *UpTimeTracker*, dashboard *system overview*.
- Prometheus: http://localhost:9090, Status > Targets shows `api` and `worker` as UP.

The worker serves its own numbers on port 9101 inside Docker (`WORKER_METRICS_PORT`),
because it is a separate process from the API.

## Online, for $0: Grafana Cloud free tier

1. Create a free account at grafana.com and a stack.
2. In the stack: **Connections > Add new connection > Metrics Endpoint**.
   - URL: `https://<your-api>.onrender.com/metrics`
   - Authentication: **Bearer**, token = your `METRICS_TOKEN`
   - Scrape interval: 60 s (the free tier's limits stay comfortable)
3. **Dashboards > New > Import**, upload `monitoring/grafana/dashboards/uptimetracker-overview.json`,
   and pick the Grafana Cloud Prometheus data source when asked.

On Render's free plan the checks run inside the API (`RUN_WORKERS_IN_API=true`), so
the API's `/metrics` holds the worker numbers too: one endpoint is enough.

## Alerts worth creating (Grafana > Alerting > Alert rules)

| Alert | Query | Condition |
|---|---|---|
| **Checks stopped** | `time() - max(scheduler_last_run_timestamp_seconds)` | above 300 for 5 min |
| **Alerts not being sent** | `time() - max(delivery_worker_last_run_timestamp_seconds)` | above 300 for 5 min |
| **Alert provider failing** | `sum(increase(alert_deliveries_total{outcome="failed"}[15m]))` | above 10 |
| **API errors** | `100 * sum(rate(http_requests_total{status=~"5.."}[5m])) / sum(rate(http_requests_total[5m]))` | above 5 for 10 min |
| **API down** | `up{job="<your scrape job>"}` | below 1 for 5 min |

Send them to the team's email or Slack (Alerting > Contact points). "Checks
stopped" matters most: when it fires, no customer is being alerted.
