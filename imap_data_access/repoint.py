"""Look up pointings in the SDC's pointing table.

A pointing is the time between two repointing maneuvers. File names refer to
it by the number of the maneuver that starts it, as in ``repoint00123``. The
SDC builds its pointing table from the repoint files, and this module reads
one row of it at a time through the ``/pointing-table`` endpoint.
"""

import datetime
import logging
from typing import NamedTuple

import requests

from imap_data_access.io import (
    IMAPDataAccessError,
    _get_base_url,
    _make_request,
    _parse_query_time,
)

logger = logging.getLogger(__name__)

# Seconds to wait for each try to connect to the SDC, and then to read its
# answer, so that an outage raises an error instead of hanging.
_TIMEOUT = (5, 10)


class Repoint(NamedTuple):
    """A pointing, and the repointing maneuver that ends it.

    This is one row of the SDC's pointing table. All times are in UTC. A time
    is None if the table doesn't have it yet: the latest pointing has only its
    start until the SDC learns of the next maneuver.

    Attributes
    ----------
    repoint_id : int
        The number of the maneuver that starts the pointing. Files from the
        pointing have it in their names, as in ``repoint00123``.
    pointing_start : datetime.datetime or None
        When the pointing starts, which is when maneuver ``repoint_id`` ends.
    pointing_end : datetime.datetime or None
        When the pointing ends, which is when the next maneuver ends.
    next_repoint_start : datetime.datetime or None
        When the next maneuver, the one that ends the pointing, starts.
    next_repoint_end : datetime.datetime or None
        When the next maneuver ends, which is the same as ``pointing_end``.
    """

    repoint_id: int
    pointing_start: datetime.datetime | None
    pointing_end: datetime.datetime | None
    next_repoint_start: datetime.datetime | None
    next_repoint_end: datetime.datetime | None


# Pointings that have ended, by repoint ID. Each is looked up once per process.
_cache: dict[int, Repoint] = {}


def repoint_query(repoint_id: int) -> Repoint | None:
    """Return a pointing from the SDC's pointing table, by its repoint ID.

    A pointing that has ended is looked up once, and then reused for the rest
    of the process. One that hasn't ended, or that the table doesn't have, is
    looked up again each time.

    Parameters
    ----------
    repoint_id : int
        The number of the repointing maneuver that starts the pointing, which
        is also the number in the names of the files from the pointing.

    Returns
    -------
    Repoint or None
        The pointing, or None if the pointing table doesn't have it yet.

    Raises
    ------
    IMAPDataAccessError
        If the SDC can't be reached in time, or rejects the request.
    """
    if repoint_id in _cache:
        return _cache[repoint_id]
    row = _pointing_table_row(repoint_id)
    if row is None:
        return None
    repoint = Repoint(
        repoint_id=row["pointing_id"],
        pointing_start=_parse_time(row["pointing_start_utc"]),
        pointing_end=_parse_time(row["pointing_end_utc"]),
        next_repoint_start=_parse_time(row["repoint_start_utc"]),
        next_repoint_end=_parse_time(row["repoint_end_utc"]),
    )
    if repoint.pointing_end is not None:
        _cache[repoint_id] = repoint
    return repoint


def _clear_cache() -> None:
    """Forget the pointings looked up so far."""
    _cache.clear()


def _pointing_table_row(repoint_id: int) -> dict | None:
    """Return the pointing table's row for a repoint ID, or None if it has none."""
    url = f"{_get_base_url()}/pointing-table"
    request = requests.Request(
        method="GET", url=url, params={"repoint_id": repoint_id}
    ).prepare()
    try:
        with _make_request(request, timeout=_TIMEOUT) as response:
            return response.json()
    except IMAPDataAccessError as error:
        if _is_missing_pointing(error.__cause__):
            logger.info("The pointing table has no repoint ID %s", repoint_id)
            return None
        raise


def _is_missing_pointing(error: BaseException | None) -> bool:
    """Return whether an error is the pointing table's "no such pointing" answer.

    The endpoint answers a repoint ID it doesn't have with a 404 whose body is
    a JSON string. API Gateway answers a request for a route that doesn't
    exist, such as on an SDC that doesn't have this endpoint yet, with a 404
    whose body is a JSON object. That one mustn't look like a missing pointing.
    """
    response = getattr(error, "response", None)
    if response is None or response.status_code != requests.codes.not_found:
        return False
    try:
        return isinstance(response.json(), str)
    except ValueError:
        return False


def _parse_time(value: str | None) -> datetime.datetime | None:
    """Return a pointing table time in UTC, or None if the table has none."""
    return None if value is None else _parse_query_time(value, "pointing time")
