import logging
from contextlib import contextmanager

import sentry_sdk
from sentry_sdk.utils import BadDsn

from app.util.config import get_settings

logger = logging.getLogger(__name__)


def init_sentry(component: str) -> None:
    settings = get_settings()
    if not settings.sentry_dsn:
        return
    try:
        sentry_sdk.init(
            dsn=settings.sentry_dsn,
            environment=settings.sentry_environment,
            traces_sample_rate=0.2,
        )
    except BadDsn:
        logger.warning("SENTRY_DSN is not valid, Sentry is off")
        return
    sentry_sdk.set_tag("component", component)


@contextmanager
def monitor_scope(monitor_type: str, monitor_id: object):
    with sentry_sdk.new_scope() as scope:
        scope.set_tag("monitor_type", monitor_type)
        scope.set_tag("monitor_id", str(monitor_id))
        yield
