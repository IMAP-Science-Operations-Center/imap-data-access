"""Tests for the ``io`` module."""

from __future__ import annotations

import datetime
import os
import re
import urllib.parse
from http import HTTPStatus
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest
import requests
import urllib3

import imap_data_access
from imap_data_access.io import _get_base_url, _make_request

test_science_filename = "imap_swe_l1_test-description_20100101_v000.0001.cdf"
test_science_path = "imap/swe/l1/2010/01/" + test_science_filename


@pytest.fixture
def api_key(monkeypatch):
    """Set a dummy API key so release() doesn't raise on missing key."""
    monkeypatch.setitem(imap_data_access.config, "API_KEY", "test-api-key")


@pytest.fixture
def mock_urllib3_request():
    """Mock urllib3 beneath its retry loop, so requests go through the real retries.

    Yields
    ------
    mock_urllib3_request : unittest.mock.MagicMock
        Mock object for ``HTTPConnectionPool._make_request``, whose
        ``side_effect`` gives the responses to return in order
    """
    with (
        # Undo the autouse mock of requests.Session
        patch("requests.Session", requests.sessions.Session),
        patch("urllib3.connectionpool.HTTPConnectionPool._make_request") as mock,
        # Don't wait out the backoff between retries
        patch("time.sleep"),
    ):
        yield mock


def urllib3_response(status_code, body=b""):
    """Create a response like the ones the urllib3 connection pool returns."""
    return urllib3.HTTPResponse(
        body=BytesIO(body),
        status=status_code,
        reason=HTTPStatus(status_code).phrase,
        preload_content=False,
    )


@pytest.mark.parametrize(
    ("url", "api_key", "access_token", "expected"),
    [
        # Default return base url
        ("https://api.test.com", None, None, "https://api.test.com"),
        # API Key appends /api-key
        ("https://api.test.com", "test_key", None, "https://api.test.com/api-key"),
        # API Key with already specified /api-key doesn't double add it
        (
            "https://api.test.com/api-key",
            "test_key",
            None,
            "https://api.test.com/api-key",
        ),
        # Access token appends /authorized
        ("https://api.test.com", None, "test_token", "https://api.test.com/authorized"),
        # Access token with already specified /authorized doesn't double add it
        (
            "https://api.test.com/authorized",
            None,
            "test_token",
            "https://api.test.com/authorized",
        ),
        # API Key takes precedence over access token
        (
            "https://api.test.com",
            "test_key",
            "test_token",
            "https://api.test.com/api-key",
        ),
    ],
)
def test_base_url(url, api_key, access_token, expected, monkeypatch):
    """Test that the base URL is set correctly based on the config."""
    monkeypatch.setitem(imap_data_access.config, "DATA_ACCESS_URL", url)
    monkeypatch.setitem(imap_data_access.config, "API_KEY", api_key)
    monkeypatch.setitem(imap_data_access.config, "ACCESS_TOKEN", access_token)
    assert _get_base_url() == expected


def test_redirect(mock_send_request):
    """Verify that we follow a 307 redirect from newly created s3 buckets.

    Since we are mocking here, we just need to make sure that we are getting
    back the correct response and it doesn't raise for status. We could probably
    use mock_requests here to do something fancier in the future.
    """
    # Mocking the first response (307 Redirect)
    mock_redirect_response = MagicMock()
    mock_redirect_response.status_code = 307
    mock_redirect_response.headers = {"Location": "http://followed-redirect.com"}

    # Using side_effect to alternate between 307 and 200 responses
    mock_send_request.return_value = mock_redirect_response

    request = MagicMock()
    request.url = "http://test-example.com"
    with _make_request(request) as response:
        assert mock_send_request.call_count == 1
        assert response.status_code == 307


def test_request_errors(mock_send_request):
    """Test that invalid URLs raise an appropriate HTTPError or RequestException.

    Parameters
    ----------
    mock_send_request : unittest.mock.MagicMock
        Mock object for requests.Session
    """
    # Set up the mock to raise an HTTPError with a response
    mock_response = MagicMock()
    mock_response.status_code = 404
    mock_response.reason = "Not Found"
    mock_response.text = "The requested resource was not found."
    mock_send_request.side_effect = requests.exceptions.HTTPError(
        response=mock_response
    )
    with pytest.raises(imap_data_access.io.IMAPDataAccessError, match="404 Not Found"):
        imap_data_access.download(test_science_path)

    # Set up the mock to raise a RequestException with a response
    mock_send_request.side_effect = requests.exceptions.RequestException(
        "connection error"
    )
    with pytest.raises(
        imap_data_access.io.IMAPDataAccessError, match="connection error"
    ):
        imap_data_access.download(test_science_path)


@pytest.mark.parametrize("status_code", [429, 500, 502, 503, 504])
def test_download_retries_transient_errors(mock_urllib3_request, status_code, caplog):
    """Test that a transient error response is retried until the download succeeds."""
    mock_urllib3_request.side_effect = [
        urllib3_response(status_code),
        urllib3_response(200, b"Mock file content"),
    ]
    result = imap_data_access.download(test_science_path)

    assert result.read_bytes() == b"Mock file content"
    assert mock_urllib3_request.call_count == 2
    assert f"Retrying GET request after a {status_code} response" in caplog.text


def test_download_raises_after_retry_limit(mock_urllib3_request):
    """Test that repeated error responses are retried with backoff, then raised."""
    mock_urllib3_request.side_effect = lambda *args, **kwargs: urllib3_response(
        503, b"<Error><Code>SlowDown</Code></Error>"
    )
    with (
        # Record the waits, with the jitter fixed at 0.5 s
        patch("time.sleep") as mock_sleep,
        patch("random.random", return_value=0.5),
        pytest.raises(
            imap_data_access.io.IMAPDataAccessError,
            match="503 Service Unavailable: <Error><Code>SlowDown</Code></Error>",
        ),
    ):
        imap_data_access.download(test_science_path)

    # The first attempt plus 5 retries, the first of them right away
    assert mock_urllib3_request.call_count == 6
    assert mock_sleep.call_args_list == [call(2.5), call(4.5), call(8.5), call(16.5)]


def test_upload_put_error_response_is_not_retried(mock_urllib3_request, tmp_path):
    """Test that an error response to the S3 PUT is raised rather than resent."""
    file_to_upload = tmp_path / test_science_filename
    file_to_upload.write_bytes(b"test file content")
    mock_urllib3_request.side_effect = [
        # The upload API returns the presigned S3 URL to PUT the file to
        urllib3_response(200, b'"https://s3-test-bucket.com"'),
        urllib3_response(503, b"<Error><Code>SlowDown</Code></Error>"),
    ]
    with pytest.raises(
        imap_data_access.io.IMAPDataAccessError,
        match="503 Service Unavailable: <Error><Code>SlowDown</Code></Error>",
    ):
        imap_data_access.upload(file_to_upload)

    assert mock_urllib3_request.call_count == 2


def test_reprocess_error_response_is_not_retried(mock_urllib3_request):
    """Test that an error response to a reprocess POST is raised rather than resent."""
    mock_urllib3_request.side_effect = lambda *args, **kwargs: urllib3_response(503)
    with pytest.raises(
        imap_data_access.io.IMAPDataAccessError, match="503 Service Unavailable"
    ):
        imap_data_access.reprocess(start_date="20100101", end_date="20100102")

    assert mock_urllib3_request.call_count == 1


@pytest.mark.parametrize(
    ("file_path", "destination"),
    [
        # Directory structure inferred
        (
            test_science_filename,
            test_science_path,
        ),
        # Directory structure provided in the request
        (test_science_path, test_science_path),
        # Pathlib.Path object
        (Path(test_science_path), test_science_path),
        # Ancillary files
        (
            "imap_mag_test_20210101_v001.csv",
            "imap/ancillary/mag/imap_mag_test_20210101_v001.csv",
        ),
        (
            "imap_mag_test_20210101_v001.cdf",
            "imap/ancillary/mag/imap_mag_test_20210101_v001.cdf",
        ),
        # SPICE file
        (
            "imap_1000_100_1000_100_01.ap.bc",
            "imap/spice/ck/imap_1000_100_1000_100_01.ap.bc",
        ),
    ],
)
def test_download(mock_send_request, file_path: str | Path, destination: str):
    """Test that the download API works as expected.

    Parameters
    ----------
    mock_send_request : unittest.mock.MagicMock
        Mock object for requests.Session
    file_path : str or Path
        The path to the file to download
    destination : str
        The path to which the file is expected to be downloaded
    """
    # Mock the response to return binary content
    mock_response = MagicMock()
    mock_response.content = b"Mock file content"
    mock_response.status_code = 200
    mock_send_request.return_value = mock_response

    # Call the download function
    result = imap_data_access.download(file_path)

    # Assert that the file was created
    assert result.exists()
    # Test that the file was saved in the correct location
    expected_destination = imap_data_access.config["DATA_DIR"] / destination
    assert result == expected_destination

    # Assert that the file content matches the mock data
    assert result.read_bytes() == b"Mock file content"

    # Should have only been one call to send
    mock_send_request.assert_called_once()

    # Assert that the correct URL was used for the download
    sent_request = mock_send_request.call_args[0][0]
    called_url = sent_request.url
    expected_url_encoded = f"https://api.test.com/download/{destination}"
    assert called_url == expected_url_encoded
    assert sent_request.method == "GET"


def test_download_already_exists(mock_send_request):
    """Test that downloading a file that already exists does not result in any requests.

    Parameters
    ----------
    mock_send_request : unittest.mock.MagicMock
        Mock object for requests.Session
    """
    # Call the download function
    # set up the destination and create a file
    destination = imap_data_access.config["DATA_DIR"] / test_science_path
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.touch(exist_ok=True)
    result = imap_data_access.download(test_science_path)
    assert result == destination
    # Make sure we didn't make any requests
    assert mock_send_request.call_count == 0


@pytest.mark.parametrize(
    "query_params",
    [
        # All parameters should send full query
        {
            "table": "science",
            "instrument": "swe",
            "data_level": "l0",
            "descriptor": "test-description",
            "start_date": "20100101",
            "end_date": "20100102",
            "ingestion_start_date": "20100101",
            "ingestion_end_date": "20100102",
            "repointing": "repoint00001",
            "version": "v000.0001",
            "extension": "pkts",
        },
        # Make sure not all query params are sent if they are missing
        {"instrument": "swe", "data_level": "l0"},
        {"instrument": "glows", "data_level": "l1a", "repointing": 1},
        {"instrument": "glows", "data_level": "l1a", "repointing": "1"},
    ],
)
def test_query(mock_send_request, query_params: dict):
    """Test a basic call to the Query API.

    Parameters
    ----------
    mock_send_request : unittest.mock.MagicMock
        Mock object for requests.Session
    query_params : dict
        Dictionary of key/value pairs that set the query parameters
    """
    mock_response = MagicMock()
    mock_response.json.return_value = []
    mock_send_request.return_value = mock_response

    response = imap_data_access.query(**query_params)
    # No data found, and JSON decoding works as expected
    assert response == list()

    # Should have only been one call to send
    mock_send_request.assert_called_once()
    # Assert that the correct URL was used for the query
    sent_request = mock_send_request.call_args[0][0]
    called_url = sent_request.url
    fixed_query = query_params.copy()
    if "repointing" in fixed_query:
        fixed_query["repointing"] = 1
    if "table" not in fixed_query:
        fixed_query["table"] = "science"
    # Move 'table' to front if it exists
    if "table" in fixed_query:
        fixed_query = {
            "table": fixed_query["table"],
            **{k: v for k, v in fixed_query.items() if k != "table"},
        }
    str_params = "&".join(f"{k}={v}" for k, v in fixed_query.items())
    expected_url_encoded = f"https://api.test.com/query?{str_params}"
    assert called_url == expected_url_encoded


glows_l3e_hi_repoint1 = {
    "instrument": "glows",
    "data_level": "l3e",
    "descriptor": "survival-probability-hi-45",
    "version": "v001.0001",
    "minor_version": 1,
    "start_date": "20250101",
    "repointing": 1,
}

glows_l3e_hi_repoint2_v1 = {
    "instrument": "glows",
    "data_level": "l3e",
    "descriptor": "survival-probability-hi-45",
    "version": "v001.0001",
    "minor_version": 1,
    "start_date": "20250101",
    "repointing": 2,
}

glows_l3e_hi_repoint2_v2 = {
    "instrument": "glows",
    "data_level": "l3e",
    "descriptor": "survival-probability-hi-45",
    "version": "v000.0002",
    "minor_version": 2,
    "start_date": "20250101",
    "repointing": 2,
}

swapi_l3b_day1_v2 = {
    "instrument": "swapi",
    "data_level": "l3b",
    "descriptor": "combined",
    "version": "v001.0002",
    "minor_version": 2,
    "start_date": "20250101",
    "repointing": None,
}
swapi_l3b_day2_v2 = {
    "instrument": "swapi",
    "data_level": "l3b",
    "descriptor": "combined",
    "version": "v001.0002",
    "minor_version": 2,
    "start_date": "20250102",
    "repointing": None,
}
swapi_l3b_day2_v3 = {
    "instrument": "swapi",
    "data_level": "l3b",
    "descriptor": "combined",
    "version": "v002.0003",
    "minor_version": 3,
    "start_date": "20250102",
    "repointing": None,
}

hi_l1b_45_day1_v1 = {
    "instrument": "hi",
    "data_level": "l1b",
    "descriptor": "45pset",
    "version": "v001.0001",
    "minor_version": 1,
    "start_date": "20250101",
    "repointing": None,
}

lo_l1c_45_day1_v1 = {
    "instrument": "lo",
    "data_level": "l1c",
    "descriptor": "45pset",
    "version": "v001.0001",
    "minor_version": 1,
    "start_date": "20250101",
    "repointing": None,
}

hi_l1c_45_day1_v1 = {
    "instrument": "hi",
    "data_level": "l1c",
    "descriptor": "45pset",
    "version": "v001.0001",
    "minor_version": 1,
    "start_date": "20250101",
    "repointing": None,
}

hi_l1c_90_day1_v1 = {
    "instrument": "hi",
    "data_level": "l1c",
    "descriptor": "90pset",
    "version": "v001.0001",
    "minor_version": 1,
    "start_date": "20250101",
    "repointing": None,
}

codice_ancillary_day1_v1 = {
    "instrument": "codice",
    "descriptor": "geometric-factor",
    "version": "v001",
    "start_date": "20250101",
}

codice_ancillary_day1_v2 = {
    "instrument": "codice",
    "descriptor": "geometric-factor",
    "version": "v002",
    "start_date": "20250101",
}

codice_ancillary_day2_v1 = {
    "instrument": "codice",
    "descriptor": "geometric-factor",
    "version": "v001",
    "start_date": "20250102",
}


@pytest.mark.parametrize(
    ("query_params", "query_results"),
    [
        (
            {"instrument": "glows", "data_level": "l3e", "version": "latest"},
            [glows_l3e_hi_repoint1, glows_l3e_hi_repoint2_v1, glows_l3e_hi_repoint2_v2],
        ),
        (
            {"instrument": "swapi", "data_level": "l3b", "version": "latest"},
            [swapi_l3b_day1_v2, swapi_l3b_day2_v2, swapi_l3b_day2_v3],
        ),
        (
            {"start_date": "20250101", "end_date": "20250103", "version": "latest"},
            [
                hi_l1b_45_day1_v1,
                lo_l1c_45_day1_v1,
                hi_l1c_45_day1_v1,
                hi_l1c_90_day1_v1,
            ],
        ),
    ],
)
def test_query_science_latest_resolved_server_side(
    mock_send_request,
    query_params: dict,
    query_results: list[dict],
):
    """Science `version=latest` is resolved server-side, not client-side.

    The client must forward a ``latest=true`` flag (dropping the ``version``
    param) and return the server's results without any client-side filtering.

    Parameters
    ----------
    mock_send_request : unittest.mock.MagicMock
        Mock object for requests.Session
    query_params : dict
        Dictionary of key/value pairs that set the query parameters
    query_results : list[dict]
        Result returned by the query API call
    """
    mock_response = MagicMock()
    mock_response.json.return_value = query_results
    mock_send_request.return_value = mock_response

    response = imap_data_access.query(**query_params)
    # No client-side filtering: results pass through unchanged.
    assert response == query_results

    # The outgoing request carries latest=true and drops the version param.
    sent_request = mock_send_request.call_args[0][0]
    assert "latest=true" in sent_request.url
    assert "version=" not in sent_request.url


@pytest.mark.parametrize(
    ("query_params", "query_results", "expected_filtered_results"),
    [
        (
            {"table": "ancillary", "instrument": "codice", "version": "latest"},
            [
                codice_ancillary_day1_v1,
                codice_ancillary_day1_v2,
                codice_ancillary_day2_v1,
            ],
            [
                codice_ancillary_day1_v2,
                codice_ancillary_day2_v1,
            ],
        ),
    ],
)
def test_query_nonscience_latest_filtered_client_side(
    mock_send_request,
    query_params: dict,
    query_results: list[dict],
    expected_filtered_results: list[dict],
):
    """Non-science `version=latest` is still resolved client-side.

    The server only resolves latest for science, so for other tables the client
    keeps the highest-version file per dataset and does not send latest=true.

    Parameters
    ----------
    mock_send_request : unittest.mock.MagicMock
        Mock object for requests.Session
    query_params : dict
        Dictionary of key/value pairs that set the query parameters
    query_results : list[dict]
        Result returned by the query API call
    expected_filtered_results : list[dict]
        The expected results after latest version filtering
    """
    mock_response = MagicMock()
    mock_response.json.return_value = query_results
    mock_send_request.return_value = mock_response

    response = imap_data_access.query(**query_params)
    assert response == expected_filtered_results

    # The client does not delegate latest for non-science tables.
    sent_request = mock_send_request.call_args[0][0]
    assert "latest=true" not in sent_request.url


def test_query_no_params(mock_send_request):
    """Test a call to the Query API that has no parameters.
    Parameters
    ----------
    mock_send_request : unittest.mock.MagicMock
        Mock object for ``requests.session``
    """
    with pytest.raises(ValueError, match="At least one query"):
        imap_data_access.query()
    # Should not have made any calls to urlopen
    assert mock_send_request.call_count == 0


def test_query_bad_params(mock_send_request):
    """Test a call to the Query API that has invalid parameters.
    Parameters
    ----------
    mock_send_request : unittest.mock.MagicMock
        Mock object for ``requests.session``
    """
    with pytest.raises(TypeError, match="got an unexpected"):
        imap_data_access.query(bad_param="test")
    # Should not have made any calls to urlopen
    assert mock_send_request.call_count == 0


@pytest.mark.parametrize(
    "query_params",
    [
        # All parameters should send full query
        {
            "start_date": "20100101",
            "end_date": "20100102",
            "ingestion_start_date": "20100101",
            "ingestion_end_date": "20100102",
            "type": "ephemeris_predicted",
            "version": "v000",
        },
        # Make sure not all query params are sent if they are missing
        {"type": "ephemeris_predicted"},
        # Ingestion dates are remapped to /spice-query naming convention
        {
            "type": "ephemeris_predicted",
            "ingestion_start_date": "20100101",
            "ingestion_end_date": "20100102",
        },
        # version=latest maps to latest=true
        {"type": "ephemeris_predicted", "version": "latest"},
    ],
)
def test_spice_query(mock_send_request, query_params: dict):
    """Test a basic call to the SPICE Query API.

    Parameters
    ----------
    mock_send_request : unittest.mock.MagicMock
        Mock object for requests.Session
    query_params : dict
        Dictionary of key/value pairs that set the query parameters
    """
    mock_response = MagicMock()
    mock_response.json.return_value = []
    mock_send_request.return_value = mock_response

    response = imap_data_access.spice_query(**query_params)
    # No data found, and JSON decoding works as expected
    assert response == list()

    # Should have only been one call to send
    mock_send_request.assert_called_once()
    # Assert that the correct URL was used for the query
    sent_request = mock_send_request.call_args[0][0]
    called_url = sent_request.url
    # Mirror the remapping logic in spice_query
    fixed_query = query_params.copy()
    if fixed_query.get("version") == "latest":
        del fixed_query["version"]
        fixed_query["latest"] = "true"
    for cli_argument, spice_query_argument in [
        ("ingestion_start_date", "start_ingest_date"),
        ("ingestion_end_date", "end_ingest_date"),
        ("start_date", "start_time"),
        ("end_date", "end_time"),
    ]:
        if cli_argument in fixed_query:
            fixed_query[spice_query_argument] = fixed_query.pop(cli_argument)
    str_params = "&".join(f"{k}={v}" for k, v in fixed_query.items())
    expected_url_encoded = f"https://api.test.com/spice-query?{str_params}"
    assert called_url == expected_url_encoded


def test_spice_query_no_params(mock_send_request):
    """Test a call to the SPICE Query API that has no parameters.

    Parameters
    ----------
    mock_send_request : unittest.mock.MagicMock
        Mock object for ``requests.session``
    """
    with pytest.raises(ValueError, match="'type' parameter is required"):
        imap_data_access.spice_query()
    # Should not have made any calls to urlopen
    assert mock_send_request.call_count == 0


def test_spice_query_bad_params(mock_send_request):
    """Test a call to the SPICE Query API that has invalid parameters.

    Parameters
    ----------
    mock_send_request : unittest.mock.MagicMock
        Mock object for ``requests.session``
    """
    with pytest.raises(TypeError, match="got an unexpected"):
        imap_data_access.spice_query(bad_param="test")
    # Should not have made any calls to urlopen
    assert mock_send_request.call_count == 0


@pytest.mark.parametrize(
    ("query_flag", "query_input", "expected_output"),
    [
        # All parameters should  not send query
        (
            "instrument",
            "badInput",
            "Not a valid instrument, please choose from "
            + ", ".join(imap_data_access.VALID_INSTRUMENTS),
        ),
        (
            "data_level",
            "badInput",
            "Not a valid data level, choose from "
            + ", ".join(imap_data_access.VALID_DATALEVELS),
        ),
        ("start_date", "badInput", "Not a valid start date, use format 'YYYYMMDD'."),
        ("end_date", "badInput", "Not a valid end date, use format 'YYYYMMDD'."),
        (
            "ingestion_start_date",
            "badInput",
            "Not a valid ingestion start date, use format 'YYYYMMDD'.",
        ),
        (
            "ingestion_end_date",
            "badInput",
            "Not a valid ingestion end date, use format 'YYYYMMDD'.",
        ),
        (
            "repointing",
            "badInput",
            "Not a valid repointing, use format repoint<num>, "
            "where <num> is a 5 digit integer.",
        ),
        ("version", "badInput", "Not a valid version, use format 'vXXX"),
        (
            "extension",
            "badInput",
            r"Not a valid extension for 'science', "
            r"choose from \{'(cdf|pkts)', '(pkts|cdf)'\}.",
        ),
    ],
)
def test_bad_query_input(query_flag, query_input, expected_output):
    """Test a function call to query with correct params but bad values.
     Ensures correct error message is returned.
    Parameters
    ----------
    query_flag : str
        correct query flag.
    query_input : str
        incorrect query input.
    expected_output : str
        Output error expected to be given.
    """
    kwargs = {query_flag: query_input}

    # Check if the ValueError is raised and contains the correct message
    with pytest.raises(ValueError, match=expected_output):
        imap_data_access.query(**kwargs)


@pytest.mark.parametrize(
    "items",
    [
        [{"minor_version": 1}, {"minor_version": 1}, {"minor_version": 2}],
        [{"minor_version": 1}, {"minor_version": 100}],
    ],
)
def test_query_latest_version(mock_send_request, items: list):
    """Science `version=latest` is delegated to the server, not filtered here.

    The client sends ``latest=true`` (dropping ``version``) and returns the
    server's results unchanged; choosing the latest is the server's job.

    Parameters
    ----------
    mock_send_request : unittest.mock.MagicMock
        Mock object for requests.Session
    items : list
        List of query response items.
    """
    query_params = {
        "table": "science",
        "instrument": "swe",
        "data_level": "l0",
        "descriptor": "test-description",
        "start_date": "20100101",
        "end_date": "20100102",
        "ingestion_start_date": "20100101",
        "ingestion_end_date": "20100102",
        "repointing": "repoint00001",
        "version": "latest",
        "extension": "pkts",
    }
    mock_response = MagicMock()
    base_items = {
        "instrument": "swe",
        "data_level": "l0",
        "descriptor": "test-description",
        "start_date": "20100101",
    }
    expected_items = [i | base_items for i in items]
    mock_response.json.return_value = expected_items
    mock_send_request.return_value = mock_response

    response = imap_data_access.query(**query_params)
    # Results pass through unchanged: the server resolves 'latest'.
    assert response == expected_items

    # The request delegates via latest=true and drops the version param.
    sent_request = mock_send_request.call_args[0][0]
    assert "latest=true" in sent_request.url
    assert "version=" not in sent_request.url


def test_upload_rejects_legacy_science_file_format(mock_send_request):
    """Test that uploading a science file with the legacy vXXX format is rejected.

    Science files must use the new file format (version vMMM.mmmm). Uploads of
    science files using the legacy vXXX version format should be rejected before
    any request is made.

    Parameters
    ----------
    mock_send_request : unittest.mock.MagicMock
        Mock object for ``requests.session``
    """
    legacy_name = "imap_mag_l1a_test_20240101_v001.cdf"
    file_to_upload = imap_data_access.config["DATA_DIR"] / legacy_name
    file_to_upload.parent.mkdir(parents=True, exist_ok=True)
    file_to_upload.write_bytes(b"test file content")

    with pytest.raises(ValueError, match="Invalid science file"):
        imap_data_access.upload(file_to_upload)
    assert mock_send_request.call_count == 0


def test_upload_accepts_new_science_file_format(mock_send_request):
    """Test that uploading a science file with the new vMMM.mmmm format succeeds.

    Parameters
    ----------
    mock_send_request : unittest.mock.MagicMock
        Mock object for ``requests.session``
    """
    mock_send_request.return_value.json.return_value = "https://s3-test-bucket.com"
    new_name = "imap_mag_l1a_test_20240101_v001.0002.cdf"
    file_to_upload = imap_data_access.config["DATA_DIR"] / new_name
    file_to_upload.parent.mkdir(parents=True, exist_ok=True)
    file_to_upload.write_bytes(b"test file content")

    imap_data_access.upload(file_to_upload)
    # Two requests: get presigned URL, then PUT the file
    assert mock_send_request.call_count == 2


def test_upload_no_file(mock_send_request):
    """Test a call to the upload API that has no filename supplied.
    Parameters
    ----------
    mock_send_request : unittest.mock.MagicMock
        Mock object for ``requests.session``
    """
    path = Path("/non-existant/file.txt")
    assert not path.exists()
    with pytest.raises(FileNotFoundError):
        imap_data_access.upload(path)
    # Should not have made any calls to urlopen
    assert mock_send_request.call_count == 0


# ruff: noqa: PLR0917
@pytest.mark.parametrize(
    "upload_file_path", ["a/b/test-file.txt", Path("a/b/test-file.txt")]
)
@pytest.mark.parametrize(
    ("api_key", "access_token", "expected_header"),
    [
        (None, None, {}),
        ("test-api-key", None, {"x-api-key": "test-api-key"}),
        (None, "test-access-token", {"Authorization": "Bearer test-access-token"}),
        (
            "test-api-key-default",
            "test-access-token",
            {"x-api-key": "test-api-key-default"},
        ),
    ],
)
def test_upload(
    mock_send_request,
    upload_file_path: str | Path,
    api_key: str | None,
    access_token: str | None,
    expected_header: dict,
    monkeypatch,
):
    """Test a basic call to the upload API.
    Parameters
    ----------
    mock_send_request : unittest.mock.MagicMock
        Mock object for ``requests.session``
    upload_file_path : str or Path
        The upload file path to test with
    api_key : str or None
        The API key to use for the upload
    access_token : str or None
        The access token to use for the upload
    expected_header : dict
        The expected header to be sent with the request
    """
    monkeypatch.setitem(imap_data_access.config, "API_KEY", api_key)
    monkeypatch.setitem(imap_data_access.config, "ACCESS_TOKEN", access_token)
    mock_send_request.return_value.json.return_value = "https://s3-test-bucket.com"
    # Call the upload function
    file_to_upload = imap_data_access.config["DATA_DIR"] / upload_file_path
    file_to_upload.parent.mkdir(parents=True, exist_ok=True)
    file_to_upload.write_bytes(b"test file content")

    os.chdir(imap_data_access.config["DATA_DIR"])
    imap_data_access.upload(upload_file_path)

    # Should have been two calls to make a request
    # 1. To get the s3 upload url
    # 2. To upload the file to the url returned in 1.
    assert mock_send_request.call_count == 2

    # We get all returned calls, but we only need the calls
    # where we sent requests
    mock_calls = [
        call
        for call in mock_send_request.mock_calls
        if len(call.args) and isinstance(call.args[0], requests.PreparedRequest)
    ]

    # First urlopen call should be to get the s3 upload url
    auth_path = ""
    if api_key:
        auth_path = "/api-key"
    elif access_token:
        auth_path = "/authorized"
    request_sent = mock_calls[0].args[0]
    called_url = request_sent.url
    expected_url_encoded = f"https://api.test.com{auth_path}/upload/test-file.txt"
    assert called_url == expected_url_encoded
    assert request_sent.method == "GET"
    # An API key needs to be added to the header for uploads
    assert request_sent.headers == expected_header

    # Verify that we put that response into our second request
    request_sent = mock_calls[1].args[0]
    called_url = request_sent.url
    expected_url_encoded = "https://s3-test-bucket.com/"
    assert called_url == expected_url_encoded
    assert request_sent.method == "PUT"

    # Assert that the original data from the test file was sent
    assert request_sent.body == b"test file content"


@pytest.mark.parametrize(
    "reprocess_params",
    [
        {
            "start_date": "20100101",
            "end_date": "20100102",
            "instrument": "idex",
            "data_level": "l0",
            "descriptor": "sci",
        },
        {"start_date": "20100101", "end_date": "20100102"},
        {"start_date": "20100101", "end_date": "20100102", "instrument": "idex"},
    ],
)
def test_reprocess(mock_send_request, reprocess_params: dict):
    """Test a basic call to the reprocess API.

    Parameters
    ----------
    mock_send_request : unittest.mock.MagicMock
        Mock object for requests.Session
    reprocess_params : dict
        Dictionary of key/value pairs that set the reprocessing parameters
    """
    mock_response = MagicMock()
    mock_response.json.return_value = {
        "message": "Reprocess job queued",
        "reprocess_id": "test-id",
    }
    mock_send_request.return_value = mock_response

    assert imap_data_access.reprocess(**reprocess_params) == "test-id"

    # Should have only been one call to send
    mock_send_request.assert_called_once()
    # Assert that the correct URL was used for the query
    sent_request = mock_send_request.call_args[0][0]
    called_url = sent_request.url
    fixed_query = reprocess_params.copy()
    str_params = "&".join(f"{k}={v}" for k, v in fixed_query.items())
    expected_url_encoded = (
        f"https://api.test.com/reprocess?{str_params}&reprocessing=True"
    )
    assert called_url == expected_url_encoded


def test_reprocess_only_data_level(mock_send_request):
    """Test a call to the reprocess API that has only the data level.
    Parameters
    ----------
    mock_send_request : unittest.mock.MagicMock
        Mock object for ``requests.session``
    """
    with pytest.raises(
        ValueError,
        match="If data_level is provided, instrument and descriptor are required",
    ):
        imap_data_access.reprocess(
            start_date="20251017", end_date="20251017", data_level="l1a"
        )
    # Should not have made any calls to mock_send_request
    assert mock_send_request.call_count == 0


def test_reprocess_bad_instrument(mock_send_request):
    """Test a call to the reprocess API that has an invalid instrument.
    Parameters
    ----------
    mock_send_request : unittest.mock.MagicMock
        Mock object for ``requests.session``
    """
    with pytest.raises(ValueError, match="Not a valid instrument"):
        imap_data_access.reprocess(
            start_date="20251017", end_date="20251017", instrument="sdc"
        )
    # Should not have made any calls to urlopen
    assert mock_send_request.call_count == 0


@pytest.mark.parametrize(
    "release_params",
    [
        {
            "release_type": "release",
            "manifest_file": "imap_hit_release_20260101_20260131_v001.txt",
        },
    ],
)
def test_release(mock_send_request, api_key, release_params, tmp_path, monkeypatch):
    """Test a successful call to the release API with release type.

    Parameters
    ----------
    mock_send_request : unittest.mock.MagicMock
        Mock object for requests.Session
    api_key : fixture
        Sets a dummy API key in the config.
    release_params : dict
        Parameters passed to release().
    """
    monkeypatch.setattr("imap_data_access.io.sleep", lambda _seconds: None)

    manifest_name = release_params["manifest_file"]
    manifest_path = tmp_path / manifest_name
    manifest_path.write_text("hit, l0, hk, true\n")
    release_params = {**release_params, "manifest_file": str(manifest_path)}

    # release() does 3 requests:
    # 1) GET /upload/<manifest>
    # 2) PUT <presigned_s3_url>
    # 3) GET /release?... with manifest basename
    s3_response = MagicMock()
    s3_response.json.return_value = "https://s3-test-bucket.com/imap/release/"
    put_response = MagicMock()
    put_response.json.return_value = {}
    release_response = MagicMock()
    release_response.json.return_value = {}
    mock_send_request.side_effect = [s3_response, put_response, release_response]

    imap_data_access.release(**release_params)

    assert mock_send_request.call_count == 3

    upload_request = mock_send_request.mock_calls[0].args[0]
    assert upload_request.method == "GET"
    assert f"/upload/{manifest_name}" in upload_request.url

    put_request = mock_send_request.mock_calls[1].args[0]
    assert put_request.method == "PUT"

    release_request = mock_send_request.mock_calls[2].args[0]
    assert "/release" in release_request.url
    assert release_request.method == "GET"
    assert f"release_type={release_params['release_type']}" in release_request.url
    assert f"manifest_file={manifest_name}" in release_request.url


def test_release_no_api_key(mock_send_request):
    """Test that release() raises when no API key is set."""
    with pytest.raises(ValueError, match="API key is required"):
        imap_data_access.release(
            release_type="release",
            manifest_file="imap_hit_release_20260101_20260131_v001.txt",
        )
    assert mock_send_request.call_count == 0


def test_release_invalid_release_type(mock_send_request, api_key):
    """Test that release() raises on an unrecognised release_type."""
    with pytest.raises(ValueError, match="Not a valid release type"):
        imap_data_access.release(
            manifest_file="imap_hit_release_20260101_20260131_v001.txt",
            release_type="bad-type",
        )
    assert mock_send_request.call_count == 0


@pytest.mark.parametrize("release_type", ["release"])
def test_release_missing_manifest_file(mock_send_request, api_key, release_type):
    """Test that release require a manifest_file."""
    with pytest.raises(
        TypeError,
        match=r"release\(\) missing 1 required keyword-only argument: 'manifest_file'",
    ):
        imap_data_access.release(release_type=release_type)
    assert mock_send_request.call_count == 0


def _sent_query(mock_send_request) -> dict:
    """Return the query parameters of the one request that was sent."""
    mock_send_request.assert_called_once()
    query_string = urllib.parse.urlsplit(mock_send_request.call_args[0][0].url).query
    return dict(urllib.parse.parse_qsl(query_string))


@pytest.mark.parametrize(
    ("value", "sent"),
    [
        ("20251107", "2025-11-07T00:00:00Z"),
        ("2025-11-07", "2025-11-07T00:00:00Z"),
        ("2025-11-07T03:00:00Z", "2025-11-07T03:00:00Z"),
        ("2025-11-07T03:12:00.421900+00:00", "2025-11-07T03:12:00.421900Z"),
        ("2025-11-06T20:00:00-07:00", "2025-11-07T03:00:00Z"),
        ("2025-11-07T03:00", "2025-11-07T03:00:00Z"),
        (datetime.date(2025, 11, 7), "2025-11-07T00:00:00Z"),
        (datetime.datetime(2025, 11, 7, 3), "2025-11-07T03:00:00Z"),
        (
            datetime.datetime(
                2025, 11, 7, 5, tzinfo=datetime.timezone(datetime.timedelta(hours=2))
            ),
            "2025-11-07T03:00:00Z",
        ),
    ],
)
def test_query_overlap_formats(mock_send_request, value, sent):
    """Overlap times go to the server as ISO 8601 in UTC, whatever their form."""
    mock_send_request.return_value.json.return_value = []
    imap_data_access.query(instrument="swe", overlap_start=value)
    params = _sent_query(mock_send_request)
    assert params["overlap_start"] == sent
    assert "overlap_end" not in params


def test_query_overlap_both(mock_send_request):
    mock_send_request.return_value.json.return_value = []
    imap_data_access.query(
        instrument="hi", overlap_start="20251107", overlap_end="2025-11-08T12:00:00Z"
    )
    params = _sent_query(mock_send_request)
    assert params["overlap_start"] == "2025-11-07T00:00:00Z"
    assert params["overlap_end"] == "2025-11-08T12:00:00Z"
    # Other parameters are sent unchanged
    assert params["instrument"] == "hi"
    assert params["table"] == "science"


def test_query_overlap_alone_is_enough(mock_send_request):
    """An overlap time counts as the one parameter a query needs."""
    mock_send_request.return_value.json.return_value = []
    imap_data_access.query(overlap_end="20251108")
    assert _sent_query(mock_send_request)["overlap_end"] == "2025-11-08T00:00:00Z"


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        (
            {"overlap_start": "2025-13-01"},
            "Invalid overlap_start '2025-13-01'. Use a YYYYMMDD date or an ISO 8601",
        ),
        ({"overlap_end": "yesterday"}, "Invalid overlap_end 'yesterday'"),
        (
            {"overlap_start": "20251108", "overlap_end": "20251107"},
            "overlap_start must be before overlap_end.",
        ),
        (
            {"overlap_start": "20251107", "overlap_end": "2025-11-07T00:00:00Z"},
            "overlap_start must be before overlap_end.",
        ),
        (
            {"table": "spice", "overlap_start": "20251107"},
            "overlap_start doesn't apply to the spice table.",
        ),
    ],
)
def test_query_overlap_invalid(mock_send_request, kwargs, message):
    with pytest.raises(ValueError, match=re.escape(message)):
        imap_data_access.query(instrument="swe", **kwargs)
    mock_send_request.assert_not_called()
