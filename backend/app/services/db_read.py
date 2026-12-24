"""db_read.py - a database read that survives a slow moment or a dropped connection."""
import logging
import time
from typing import Callable

import httpx
from postgrest.exceptions import APIError

logger = logging.getLogger(__name__)

RETRIES = 2
RETRY_WAIT_S = 0.4
STATEMENT_TIMEOUT = "57014"  # the database stopped the query for taking too long; the next try finds it warm


def read_rows(build: Callable, what: str) -> list:
    """The rows of the query `build` makes. It is built anew for each try. Any other error is raised at once."""
    for attempt in range(RETRIES + 1):
        try:
            return build().execute().data or []
        except (httpx.TransportError, APIError) as e:
            lasting = isinstance(e, APIError) and str(getattr(e, "code", "")) != STATEMENT_TIMEOUT
            if lasting or attempt == RETRIES:
                raise
            logger.warning("reading %s failed, trying again (%s)", what, str(e)[:200])
            time.sleep(RETRY_WAIT_S * (attempt + 1))
