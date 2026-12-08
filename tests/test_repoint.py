"""Tests for looking up pointings in the SDC's pointing table."""

import urllib.parse
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
import requests

import imap_data_access
from imap_data_access import Repoint, repoint, repoint_query
from imap_data_access.io import IMAPDataAccessError

# A row as /pointing-table returns it, for repoint ID 100.
ROW = {
    "pointing_id": 100,
    "pointing_start_utc": "2026-02-10T12:15:00.421900+00:00",
    "pointing_end_utc": "2026-02-11T12:15:00+00:00",
    "repoint_start_utc": "2026-02-11T12:00:00+00:00",
    "repoint_end_utc": "2026-02-11T12:15:00+00:00",
}

# The latest pointing, which hasn't ended: the table doesn't know the next
# maneuver yet.
LATEST = {
    **ROW,
    "pointing_end_utc": None,
    "repoint_start_utc": None,
    "repoint_end_utc": None,
}


def utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _clear_repoint_cache():
    repoint._clear_cache()
    yield
    repoint._clear_cache()


def _respond(mock_send_request, body):
    """Make every request get a 200 response with this JSON body."""
    mock_send_request.side_effect = None
    mock_send_request.return_value.json.return_value = body


def _fail(mock_send_request, status_code, body):
    """Make every request fail with this status code and JSON body."""
    response = MagicMock()
    response.status_code = status_code
    response.reason = "Error"
    response.text = str(body)
    response.json.return_value = body
    mock_send_request.side_effect = requests.exceptions.HTTPError(response=response)


def test_repoint_query(mock_send_request):
    _respond(mock_send_request, ROW)
    assert repoint_query(100) == Repoint(
        repoint_id=100,
        pointing_start=utc(2026, 2, 10, 12, 15, 0, 421900),
        pointing_end=utc(2026, 2, 11, 12, 15),
        next_repoint_start=utc(2026, 2, 11, 12, 0),
        next_repoint_end=utc(2026, 2, 11, 12, 15),
    )
    sent = mock_send_request.call_args
    url = urllib.parse.urlsplit(sent.args[0].url)
    assert f"{url.scheme}://{url.netloc}{url.path}" == (
        f"{imap_data_access.config['DATA_ACCESS_URL']}/pointing-table"
    )
    assert urllib.parse.parse_qs(url.query) == {"repoint_id": ["100"]}
    # A timeout, so that an outage raises an error instead of hanging
    assert sent.kwargs["timeout"] == repoint._TIMEOUT


def test_repoint_query_reuses_ended_pointings(mock_send_request):
    """A pointing that has ended is looked up only once."""
    _respond(mock_send_request, ROW)
    first = repoint_query(100)
    assert repoint_query(100) is first
    mock_send_request.assert_called_once()


def test_repoint_query_rechecks_pointing_that_has_not_ended(mock_send_request):
    _respond(mock_send_request, LATEST)
    latest = repoint_query(100)
    assert latest.pointing_start == utc(2026, 2, 10, 12, 15, 0, 421900)
    assert latest.pointing_end is None
    assert latest.next_repoint_start is None

    # Once the next maneuver is known, the next lookup sees it, and keeps it.
    _respond(mock_send_request, ROW)
    assert repoint_query(100).pointing_end == utc(2026, 2, 11, 12, 15)
    repoint_query(100)
    assert mock_send_request.call_count == 2


def test_repoint_query_unknown(mock_send_request):
    """A repoint ID the table doesn't have is None, and is checked again later."""
    _fail(mock_send_request, 404, "No pointing found for repoint_id 999.")
    assert repoint_query(999) is None
    assert repoint_query(999) is None
    assert mock_send_request.call_count == 2


@pytest.mark.parametrize(
    ("status_code", "body"),
    [
        # API Gateway's answer for a route it doesn't have
        pytest.param(404, {"message": "Not Found"}, id="no such endpoint"),
        pytest.param(400, "Invalid value for repoint_id", id="bad request"),
        pytest.param(500, {"message": "Internal Server Error"}, id="server error"),
    ],
)
def test_repoint_query_errors(mock_send_request, status_code, body):
    _fail(mock_send_request, status_code, body)
    with pytest.raises(IMAPDataAccessError, match=str(status_code)):
        repoint_query(100)


def test_repoint_query_404_without_json(mock_send_request):
    _fail(mock_send_request, 404, None)
    mock_send_request.side_effect.response.json.side_effect = ValueError("not JSON")
    with pytest.raises(IMAPDataAccessError, match="404"):
        repoint_query(100)


def test_repoint_query_unreachable(mock_send_request):
    mock_send_request.side_effect = requests.exceptions.ConnectTimeout("timed out")
    with pytest.raises(IMAPDataAccessError, match="timed out"):
        repoint_query(100)


def test_repoint_query_with_api_key(mock_send_request, monkeypatch):
    """With an API key, the lookup goes through the API key route."""
    monkeypatch.setitem(imap_data_access.config, "API_KEY", "test-key")
    _respond(mock_send_request, ROW)
    repoint_query(100)
    request = mock_send_request.call_args.args[0]
    assert request.url.startswith(
        f"{imap_data_access.config['DATA_ACCESS_URL']}/api-key/pointing-table?"
    )
    assert request.headers["x-api-key"] == "test-key"
