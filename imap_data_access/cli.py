#!/usr/bin/env python3

"""Command line interface to the IMAP Data Access API.

This module serves as a command line utility to invoke the IMAP Data Access API.
It provides the ability to interact with the Science Data Center (SDC)
by querying, downloading, and uploading files to the data center.

Use
---
    imap-data-access <command> [<args>]
    imap-data-access --help
    imap-data-access download <file_path>
    imap-data-access query <query-parameters> [--download]
    imap-data-access upload <file_path>
    imap-data-access reprocess <reprocessing parameters>
"""

import argparse
import csv
import datetime
import json
import logging
import os
import sys
from argparse import ArgumentParser
from pathlib import Path

import imap_data_access
from imap_data_access.file_validation import (
    AncillaryFilePath,
    ScienceFilePath,
    SPICEFilePath,
    Version,
    generate_imap_file_path,
)
from imap_data_access.io import _parse_query_time, query, release, spice_query
from imap_data_access.utils import ReleaseType
from imap_data_access.webpoda import (
    download_daily_data,
    download_repointing_data,
    get_repoint_file,
)


def _download_parser(args: argparse.Namespace):
    """Download a file from the IMAP SDC.

    Parameters
    ----------
    args : argparse.Namespace
        An object containing the parsed arguments and their values
    """
    output_path = imap_data_access.download(args.file_path)
    print(f"Successfully downloaded the file to: {output_path}")


# ruff: noqa: PLR0912, PLR0915
def _format_science_version(item: dict) -> str:
    """Build a combined version display string for a science result.

    Science responses carry separate ``major_version`` / ``minor_version``
    columns; render them as a single ``vMMM.mmmm`` string. Falls back to a
    legacy ``version`` value if present.
    """
    minor = item.get("minor_version")
    if minor is None:
        return str(item.get("version", ""))
    return str(Version(item.get("major_version"), minor))


def _format_coverage_time(value) -> str:
    """Return a nominal coverage time from a query result, as UTC to the second."""
    try:
        return _parse_query_time(value, "coverage").strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return str(value)


def _coverage_cells(item: dict) -> list[str]:
    """Return the Coverage Start and Coverage End cells for one query result."""
    start, end = item.get("nominal_coverage_start"), item.get("nominal_coverage_end")
    if not start:
        return ["", ""]
    return [
        _format_coverage_time(start),
        _format_coverage_time(end) if end else "no end",
    ]


def _print_query_results_table(query_results: list[dict]):
    """Print the query results in a table.

    Parameters
    ----------
    query_results : list
        A list of dictionaries containing the query results
    """
    num_files = len(query_results)

    if num_files == 0:
        print(f"Found [{num_files}] matching files")
        return

    # Get the database table
    query_table = ""
    if "kernel_type" in query_results[0]:
        query_table = "spice"
    elif "end_date" in query_results[0]:
        query_table = "ancillary"
    elif "repointing" in query_results[0]:
        query_table = "science"

    print(f"Found [{num_files}] matching files in {query_table} table")

    # Science responses split version into major/minor; synthesize a combined
    # 'version' value so the width calc and printing can treat it as one column.
    if query_table == "science":
        for item in query_results:
            item["version"] = _format_science_version(item)

    # Use the query_results for the header
    headers_science = [
        "Instrument",
        "Data Level",
        "Descriptor",
        "Start Date",
        "Ingestion Date",
        "Version",
        "Filename",
    ]
    headers_ancillary = [
        "Instrument",
        "Descriptor",
        "Start Date",
        "End Date",
        "Ingestion Date",
        "Version",
        "Filename",
    ]
    spice_header_keys = {
        "Kernel Type": "kernel_type",
        "Min Date": "min_date_datetime",
        "Max Date": "max_date_datetime",
        "Ingestion Date": "ingestion_date",
        "Version": "version",
    }
    headers_spice = [*spice_header_keys.keys(), "Filename"]
    # Boolean to check if CR is present in any science files
    cr_flag = query_table == "science" and any(
        item.get("cr") not in (None, "", []) for item in query_results
    )
    # Add CR to science header
    if query_table == "science" and cr_flag:
        headers_science.insert(-1, "CR")
    # Boolean to check if repointing values are present
    repointing_flag = query_table == "science" and any(
        item.get("repointing") not in (None, "", []) for item in query_results
    )
    # Add Repointing to Science header
    if query_table == "science" and repointing_flag:
        headers_science.insert(-1, "Repointing")
    # Add the nominal coverage after the dates, once any file has it
    coverage_flag = query_table in ("science", "ancillary") and any(
        item.get("nominal_coverage_start") for item in query_results
    )
    if coverage_flag:
        headers_science[4:4] = ["Coverage Start", "Coverage End"]
        headers_ancillary[4:4] = ["Coverage Start", "Coverage End"]

    # Set appropriate headers for desired table
    if query_table == "science":
        headers = headers_science
    elif query_table == "spice":
        headers = headers_spice
    else:
        headers = headers_ancillary

    # Calculate the maximum width for each column based on the header and the data
    # have to adjust Ingestion Date, Filename, and CR to properly align
    column_widths = {}
    for header in headers[:-1]:
        if query_table == "spice":
            data_key = spice_header_keys[header]
        else:
            data_key = header.lower()
        column_widths[header] = max(
            len(header),
            *(len(str(item.get(data_key, ""))) for item in query_results),
        )

        column_widths["Ingestion Date"] = max(
            len("Ingestion Date"),
            *(
                len(os.path.basename(item.get("ingestion_date", "")))
                for item in query_results
            ),
        )
        if cr_flag:
            column_widths["CR"] = max(
                len("CR"), *(len(str(item.get("cr", ""))) for item in query_results)
            )

        file_key = "file_name" if query_table == "spice" else "file_path"
        column_widths["Filename"] = max(
            len("Filename"),
            *(len(os.path.basename(item.get(file_key, ""))) for item in query_results),
        )

    if coverage_flag:
        coverage_cells = [_coverage_cells(item) for item in query_results]
        for i, header in enumerate(["Coverage Start", "Coverage End"]):
            column_widths[header] = max(
                len(header), *(len(cells[i]) for cells in coverage_cells)
            )

    # Create the format string dynamically based on the number of columns
    format_string = (
        "| "
        + " | ".join([f"{{:<{column_widths[header]}}}" for header in headers])
        + " |"
    )

    # Add hyphens for a separator between header and data
    hyphens = "|" + "-" * (sum(column_widths.values()) + 3 * len(headers) - 1) + "|"

    print(hyphens)
    # Print header
    print(format_string.format(*headers))
    print(hyphens)

    # Print data
    for item in query_results:
        if query_table == "spice":
            values = [
                str(item.get(spice_header_keys[header], "")) for header in headers[:-1]
            ] + [os.path.basename(item.get("file_name", ""))]
        elif query_table == "ancillary":
            values = [
                str(item.get("instrument", "")),
                str(item.get("descriptor", "")),
                str(item.get("start_date", "")),
                str(item.get("end_date", "")),
                str(item.get("ingestion_date", "")),
                str(item.get("version", "")),
                os.path.basename(item.get("file_path", "")),
            ]
        # Science table print
        else:
            values = [
                str(item.get("instrument", "")),
                str(item.get("data_level", "")),
                str(item.get("descriptor", "")),
                str(item.get("start_date", "")),
                str(item.get("ingestion_date", "")),
                str(item.get("version", "")),
                os.path.basename(item.get("file_path", "")),
            ]
            if cr_flag:
                # add CR to values
                values.insert(-1, str(item.get("cr", "")))
            if repointing_flag:
                # add repointing values
                values.insert(-1, str(item.get("repointing", "")))
        if coverage_flag:
            # after the start date (science) or end date (ancillary)
            values[4:4] = _coverage_cells(item)
        print(format_string.format(*values))

    # Close the table
    print(hyphens)


def _query_parser(args: argparse.Namespace):
    """Query the IMAP SDC.

    Parameters
    ----------
    args : argparse.Namespace
        An object containing the parsed arguments and their values
    """
    # Sets table parameter to science if not provided.
    args.table = getattr(args, "table", None) or "science"

    valid_args = [
        "table",
        "instrument",
        "data_level",
        "descriptor",
        "start_date",
        "end_date",
        "ingestion_start_date",
        "ingestion_end_date",
        "overlap_start",
        "overlap_end",
        "repointing",
        "version",
        "major_version",
        "minor_version",
        "extension",
        "filename",
        "type",
    ]

    # Filter to get the arguments of interest from the namespace
    query_params = {
        key: value
        for key, value in vars(args).items()
        if key in valid_args and value is not None
    }

    # Checking to see if a filename was passed.
    if args.filename is not None:
        file_path = generate_imap_file_path(args.filename)
        # ancillary file query
        if isinstance(file_path, AncillaryFilePath):
            # set end_date param in case none is provided
            if file_path.end_date is None:
                file_path.end_date = file_path.start_date
            query_params = {
                "table": "ancillary",
                "instrument": file_path.instrument,
                "descriptor": file_path.descriptor,
                "start_date": file_path.start_date,
                "end_date": file_path.end_date,
                "repointing": file_path.repointing,
                "version": file_path.version,
                "extension": file_path.extension,
            }
            query_results = query(**query_params)
        # science table query
        elif isinstance(file_path, ScienceFilePath):
            query_params = {
                "table": "science",
                "instrument": file_path.instrument,
                "data_level": file_path.data_level,
                "descriptor": file_path.descriptor,
                "start_date": file_path.start_date,
                "end_date": file_path.start_date,
                "repointing": file_path.repointing,
                "major_version": file_path.major_version,
                "minor_version": file_path.minor_version,
                "extension": file_path.extension,
            }
            query_results = query(**query_params)
        # SPICE table query
        elif isinstance(file_path, SPICEFilePath):
            query_results = spice_query(type=file_path.spice_metadata["type"])
        else:
            raise ValueError("Unrecognized file path type.")

        # Only keep the result matching the requested filename
        filename = Path(args.filename).name
        query_results = [
            item
            for item in query_results
            if Path(item.get("file_name") or item.get("file_path", "")).name == filename
        ]

    # SPICE query table
    elif args.table == "spice":
        if (
            getattr(args, "overlap_start", None) is not None
            or getattr(args, "overlap_end", None) is not None
        ):
            raise ValueError(
                "--overlap-start and --overlap-end don't apply to --table spice."
            )
        spice_valid_args = [
            "start_date",
            "end_date",
            "ingestion_start_date",
            "ingestion_end_date",
            "type",
            "version",
        ]
        query_params = {
            key: value for key, value in query_params.items() if key in spice_valid_args
        }
        query_results = spice_query(**query_params)

    else:
        query_results = query(**query_params)

    if args.output_format == "table":
        _print_query_results_table(query_results)
    elif args.output_format == "json":
        print(json.dumps(query_results))

    if args.download and query_results:
        print(f"Downloading {len(query_results)} matching files", file=sys.stderr)
        for result in query_results:
            filepath = result.get("file_name") or result["file_path"]
            output_path = imap_data_access.download(filepath)
            # Report to stderr so stdout keeps the requested output format
            print(
                f"Successfully downloaded the file to: {output_path}", file=sys.stderr
            )


def _upload_parser(args: argparse.Namespace):
    """Upload a file to the IMAP SDC.

    Parameters
    ----------
    args : argparse.Namespace
        An object containing the parsed arguments and their values
    """
    imap_data_access.upload(args.file_path)
    print("Successfully uploaded the file to the IMAP SDC")


def _webpoda_parser(args: argparse.Namespace):
    """Download raw packet data from IMAP.

    Parameters
    ----------
    args : argparse.Namespace
        An object containing the parsed arguments and their values
    """
    end_time = args.end_date if args.end_date else args.start_date
    # Now push that out to 23:59:59
    end_time = datetime.datetime.combine(end_time, datetime.time.max)

    query_by_ert = args.query_mode == "ert"
    if args.instrument in imap_data_access.REPOINT_DEPENDENT_INSTRUMENTS:
        repoint_file_path = get_repoint_file()
        if repoint_file_path is None:
            raise ValueError("No repoint files found.")
        with open(repoint_file_path) as f:
            repoint_data = list(csv.DictReader(f))
        download_repointing_data(
            instrument=args.instrument,
            start_time=args.start_date,
            end_time=end_time,
            repoint_data=repoint_data,
            query_by_ert=query_by_ert,
            upload_to_sdc=args.upload_to_sdc,
        )
    else:
        download_daily_data(
            instrument=args.instrument,
            start_time=args.start_date,
            end_time=end_time,
            query_by_ert=query_by_ert,
            upload_to_sdc=args.upload_to_sdc,
        )
    print("Successfully downloaded the data from webpoda.")


def _release_parser(args: argparse.Namespace):
    """Submit a release request to the IMAP SDC.

    Parameters
    ----------
    args : argparse.Namespace
        An object containing the parsed arguments and their values
    """
    # All validation is now handled in io.py
    release(
        release_type=args.release_type,
        manifest_file=args.manifest_file,
    )
    print("Successfully submitted release request to the IMAP SDC.")


def add_query_args(subparser: ArgumentParser) -> None:
    """Add query arguments to subparser.

    Parameters
    ----------
    subparser : argparse.ArgumentParser
        A subparser to which the shared query arguments are added to.
    """
    subparser.add_argument(
        "--table",
        type=str,
        required=False,
        help="Query a specific table within the IMAP SDC storage bucket. "
        "This subcommand is optional, with the Science table being the default.",
        choices=["science", "ancillary", "spice"],
    )
    subparser.add_argument(
        "--instrument",
        type=str,
        required=False,
        help="Name of the instrument",
        choices=imap_data_access.VALID_INSTRUMENTS,
    )
    subparser.add_argument(
        "--data-level",
        type=str,
        required=False,
        help="Data level of the product (l0, l1a, l2, etc.)",
    )
    subparser.add_argument(
        "--descriptor",
        type=str,
        required=False,
        help="Descriptor of the product (raw, burst, etc.)",
    )
    subparser.add_argument(
        "--start-date",
        type=str,
        required=False,
        help="Start date for files in YYYYMMDD format",
    )
    subparser.add_argument(
        "--end-date",
        type=str,
        required=False,
        help="End date for a range of file timestamps in YYYYMMDD format",
    )
    subparser.add_argument(
        "--ingestion-start-date",
        type=str,
        required=False,
        help="Ingestion start date for a range of file timestamps in YYYYMMDD format",
    )
    subparser.add_argument(
        "--ingestion-end-date",
        type=str,
        required=False,
        help="Ingestion end date for a range of file timestamps in YYYYMMDD format",
    )
    subparser.add_argument(
        "--overlap-start",
        type=str,
        required=False,
        help="Find files whose nominal coverage, the time span a file is made to "
        "cover, ends after this time. A YYYYMMDD date (midnight UTC) or an ISO "
        "8601 timestamp, e.g. 2025-11-07T03:00:00Z. Not for --table spice.",
    )
    subparser.add_argument(
        "--overlap-end",
        type=str,
        required=False,
        help="Find files whose nominal coverage starts before this time. Same "
        "formats as --overlap-start. Files whose coverage the SDC hasn't worked "
        "out yet don't match either option.",
    )
    subparser.add_argument(
        "--repointing",
        type=str,
        required=False,
        help="Repointing number (repoint00000)",
    )
    subparser.add_argument(
        "--version",
        type=str,
        required=False,
        help="Version of the product. Use 'v000' for a minor version or "
        "'v000.0000' for a full major.minor version."
        " Must have one other parameter to run."
        " Passing 'latest' will return latest version of a file "
        "per dataset (instrument, data_level, descriptor) and day or repointing",
    )
    subparser.add_argument(
        "--major-version",
        type=str,
        required=False,
        help="Science major version to filter on (e.g. '1'). When omitted, "
        "science queries default to the latest major version.",
    )
    subparser.add_argument(
        "--minor-version",
        type=str,
        required=False,
        help="Science minor version to filter on (e.g. '2').",
    )
    subparser.add_argument(
        "--extension", type=str, required=False, help="File extension (cdf, pkts)"
    )
    subparser.add_argument(
        "--output-format",
        type=str,
        required=False,
        help="How to format the output, default is 'table'",
        choices=["table", "json"],
        default="table",
    )
    subparser.add_argument(
        "filename",
        nargs="?",
        metavar="FILENAME",
        help="Name of a file to be searched for. "
        "E.g., imap/mag/l0/2025/01/imap_mag_l0_raw_20250101_v001.pkts",
    )
    subparser.add_argument(
        "--type",
        type=str,
        required=False,
        help="SPICE kernel type. Only used with --table spice. "
        "Valid types: attitude_history, attitude_predict, spin, repoint, "
        "ephemeris_reconstructed, ephemeris_nominal, ephemeris_predicted, "
        "ephemeris_90days, ephemeris_long, ephemeris_launch, planetary_ephemeris, "
        "planetary_constants, leapseconds, pointing_attitude, lo_pivot_attitude, "
        "spacecraft_clock, imap_frames, science_frames, metakernel, thruster, "
        "lagrange_point, earth_attitude.",
    )
    subparser.add_argument(
        "--download",
        required=False,
        action="store_true",
        help="Download all files in query result",
    )
    subparser.set_defaults(func=_query_parser)


def _reprocess_parser(args: argparse.Namespace):
    """Trigger reprocessing of data for a specific time range.

    Instrument, data level, and descriptor are optional.

    Parameters
    ----------
    args : argparse.Namespace
        An object containing the parsed arguments and their values
    """
    if not args.start_date:
        raise ValueError("The 'start_date' argument is required.")
    if not args.end_date:
        raise ValueError("The 'end_date' argument is required.")
        # Filter to get the arguments of interest from the namespace
    valid_args = ["start_date", "end_date", "instrument", "data_level", "descriptor"]
    reprocess_params = {
        key: value
        for key, value in vars(args).items()
        if key in valid_args and value is not None
    }
    reprocess_id = imap_data_access.reprocess(**reprocess_params)
    print("Successfully triggered reprocessing for the given parameters.")
    if reprocess_id:
        print(
            f"Reprocess ID: {reprocess_id} "
            f"(filter Dagster runs by tag imap/reprocess_id={reprocess_id})"
        )


# PLR0915: too many statements
def main():
    """Parse the command line arguments.

    Run the command line interface to the IMAP Data Access API.
    """
    api_key_help = (
        "API key to authenticate with the IMAP SDC. "
        "This can also be set using the IMAP_API_KEY environment variable. "
        "It is only necessary for uploading files."
    )
    webpoda_token_help = (
        "Used to authenticate with the IMAP Project. "  # noqa: S105
        "This can also be set using the IMAP_WEBPODA_TOKEN environment variable. "
        "It is only necessary for downloading binary packet data."
    )
    data_dir_help = (
        "Directory to use for reading and writing IMAP data. "
        "The default is a 'data/' folder in the "
        "current working directory. This can also be "
        "set using the IMAP_DATA_DIR environment variable."
    )
    description = (
        "This command line program accesses the IMAP SDC APIs to query, download, "
        "and upload data files."
    )
    download_help = (
        "Download a file from the IMAP SDC to the locally configured data directory. "
        "Run 'download -h' for more information. "
    )
    help_menu_for_download = (
        "Download a file from the IMAP SDC to the locally configured data directory. "
    )
    file_path_help = (
        "This must be the full path to the file."
        "\nE.g. imap/mag/l0/2025/01/imap_mag_l0_raw_20250101_v001.pkts"
    )
    query_help = (
        "Query the IMAP SDC for files matching the query parameters. "
        "The query parameters are optional, but at least one must be provided. "
        "Run 'query -h' for more information."
    )
    help_menu_for_query = (
        "Query the IMAP SDC for files matching the query parameters. "
        "The query parameters are optional, but at least one must be provided. "
    )
    reprocess_help = (
        "Trigger reprocessing for files matching the parameters in the range of the "
        "given start and end date. Instrument, data-level, and descriptor are optional."
        " Start date and end date are required. If no instrument is specified, "
        "reprocessing will be triggered for all instruments. If no data-level is "
        "specified, reprocessing will be triggered for all data-levels."
        "Run 'reprocess -h' for more information."
    )
    help_menu_for_reprocess = (
        "Trigger reprocessing for files matching the parameters in the range of the "
        "given start and end date. Instrument, data-level, and descriptor are optional."
        " Start date and end date are required."
    )
    upload_help = (
        "Upload a file to the IMAP SDC. This must be the full path to the file."
        "\nE.g. imap/mag/l0/2025/01/imap_mag_l0_raw_20250101_v001.pkts. "
        "Run 'upload -h' for more information."
    )
    help_menu_for_upload = (
        "Upload a file to the IMAP SDC. This must be the full path to the file."
        "\nE.g. imap/mag/l0/2025/01/imap_mag_l0_raw_20250101_v001.pkts. "
    )
    url_help = (
        "URL of the IMAP SDC API. "
        "The default is https://api.dev.imap-mission.com. This can also be "
        "set using the IMAP_DATA_ACCESS_URL environment variable."
    )

    parser = argparse.ArgumentParser(prog="imap-data-access", description=description)
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {imap_data_access.__version__}",
        help="Show programs version number and exit. No other parameters needed.",
    )
    parser.add_argument("--api-key", type=str, required=False, help=api_key_help)
    parser.add_argument(
        "--webpoda-token", type=str, required=False, help=webpoda_token_help
    )
    parser.add_argument("--data-dir", type=Path, required=False, help=data_dir_help)
    parser.add_argument("--url", type=str, required=False, help=url_help)
    # Logging level
    parser.add_argument(
        "--debug",
        help="Print lots of debugging statements.",
        action="store_const",
        dest="loglevel",
        const=logging.DEBUG,
        default=logging.WARNING,
    )
    parser.add_argument(
        "-v",
        "--verbose",
        help="Add verbose output",
        action="store_const",
        dest="loglevel",
        const=logging.INFO,
    )

    # Download command
    subparsers = parser.add_subparsers(required=True)
    parser_download = subparsers.add_parser(
        "download", help=download_help, description=help_menu_for_download
    )
    parser_download.add_argument("file_path", type=Path, help=file_path_help)
    parser_download.set_defaults(func=_download_parser)

    # Query command (with optional arguments)
    query_parser = subparsers.add_parser(
        "query",
        help=query_help,
        description=help_menu_for_query,
        usage="%(prog)s [-h] FILENAME\n       %(prog)s [-h] [options]",
    )
    add_query_args(query_parser)

    # Upload command
    parser_upload = subparsers.add_parser(
        "upload", help=upload_help, description=help_menu_for_upload
    )
    parser_upload.add_argument("file_path", type=Path, help=file_path_help)
    parser_upload.set_defaults(func=_upload_parser)

    # Webpoda command
    parser_webpoda = subparsers.add_parser(
        "webpoda",
        help="Raw packet data download per instrument",
        description="Download raw packet data from IMAP webpoda.\n\n"
        "Two query modes are supported:\n"
        "  ERT mode (ert):  Queries all data for all APIDs using\n"
        "                        Earth Received Time (ERT) date range\n"
        "  SCT mode (sct):    Queries all data for all APIDs with\n"
        "                        Spacecraft Time (SCT) within the date range\n\n"
        "Use --query-mode ert for ERT mode (default), or sct for SCT mode\n"
        ".",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser_webpoda.add_argument(
        "--instrument",
        type=str,
        required=True,
        help="Name of the instrument",
        choices=imap_data_access.VALID_INSTRUMENTS,
    )
    parser_webpoda.add_argument(
        "--start-date",
        type=lambda d: datetime.datetime.strptime(d, "%Y%m%d"),
        required=True,
        help="Start date for the query in YYYYMMDD format.",
    )
    parser_webpoda.add_argument(
        "--end-date",
        type=lambda d: datetime.datetime.strptime(d, "%Y%m%d"),
        required=False,
        help="End date for the query in YYYYMMDD format. If not "
        "provided, the query will be for the start date only.",
    )
    parser_webpoda.add_argument(
        "--query-mode",
        type=str,
        default="ert",
        choices=["ert", "sct"],
        help="Query mode: 'ert' to query by Earth Received Time "
        "(ERT, default) or 'sct' to query all data with Spacecraft Time "
        "(SCT) within the date range.",
    )
    parser_webpoda.add_argument(
        "--upload-to-sdc",
        action="store_true",
        help="Upload any new or changed data to the IMAP SDC. "
        "By default, data is only downloaded locally.",
    )
    parser_webpoda.set_defaults(func=_webpoda_parser)

    # Reprocess command (with optional arguments)
    reprocess_parser = subparsers.add_parser(
        "reprocess", help=reprocess_help, description=help_menu_for_reprocess
    )
    reprocess_parser.add_argument(
        "--start-date",
        type=str,
        required=True,
        help="Start date for reprocessing in YYYYMMDD format",
    )
    reprocess_parser.add_argument(
        "--end-date",
        type=str,
        required=True,
        help="End date for reprocessing in YYYYMMDD format",
    )
    reprocess_parser.add_argument(
        "--instrument",
        type=str,
        required=False,
        help="Name of the instrument to reprocess",
        choices=imap_data_access.VALID_INSTRUMENTS,
    )
    reprocess_parser.add_argument(
        "--data-level",
        type=str,
        required=False,
        help="Data level of the product to reprocess (l0, l1a, l2, etc.)",
    )
    reprocess_parser.add_argument(
        "--descriptor",
        type=str,
        required=False,
        help="Descriptor of the product to reprocess (raw, burst, etc.)",
    )
    reprocess_parser.set_defaults(func=_reprocess_parser)

    # Release command
    release_help = (
        "Make a release or unrelease file for IMAP data with specified release type. "
        "Run 'release -h' for more information."
    )

    parser_release = subparsers.add_parser(
        "release",
        help=release_help,
        formatter_class=argparse.RawTextHelpFormatter,
    )
    parser_release.add_argument(
        "--release-type",
        type=str,
        required=True,
        metavar="ReleaseType",
        help=(
            "Type of release:\n"
            "- 'release': IMAP mission-wide public release. Use --manifest-file to\n"
            "  specify which data to release.\n"
            "[NOT SUPPORTED YET] - 'early-release': Early release approved by\n"
            "  both instrument and project. Use --manifest-file to specify\n"
            "  data to release early.\n"
            "[NOT SUPPORTED YET] - 'unrelease': Unrelease previously released "
            "data due to\n"
            "  various causes and reasons. Use --manifest-file to specify\n"
            "  data to unrelease.\n"
        ),
        choices=[e.value for e in ReleaseType],
    )

    parser_release.add_argument(
        "--manifest-file",
        type=str,
        required=False,
        metavar="PATH",
        default=None,
        help=(
            "File containing list of specification for each release type. "
            "File name should follow:\n"
            "imap_<instrument>_data-release-<release-number>_<start_date>_<end_date>_<version>.txt\n"
            "Eg. imap_hit_data-release-001_20260101_20260131_v001.txt\n"
        ),
    )
    parser_release.set_defaults(func=_release_parser)

    # Parse the arguments and set the values
    try:
        args = parser.parse_args()
    except TypeError:
        parser.exit(
            status=1,
            message="Please provide input parameters, "
            "or use '-h' for more information.",
        )

    # FILENAME queries a single file, so it cannot be combined with query options.
    # Query options default to None, so this also catches explicitly passed options
    # whose value matches what the default would be (e.g. '--table science').
    if getattr(args, "filename", None) is not None:
        query_defaults = vars(query_parser.parse_args([]))
        if any(
            getattr(args, key) != value
            for key, value in query_defaults.items()
            if key not in ("filename", "output_format", "download")
        ):
            query_parser.error(
                "FILENAME cannot be combined with other query options. "
                "Use either 'query FILENAME' or 'query [options]'."
            )

    logging.basicConfig(level=args.loglevel)

    if args.data_dir:
        # We got an explicit data directory from the command line
        data_path = args.data_dir.resolve()
        if not data_path.exists():
            parser.error(f"Data directory {args.data_dir} does not exist")
        # Set the data directory to the user-supplied value
        imap_data_access.config["DATA_DIR"] = data_path

    if args.url:
        # We got an explicit url from the command line
        imap_data_access.config["DATA_ACCESS_URL"] = args.url

    if args.api_key:
        # We got an explicit api key from the command line
        imap_data_access.config["API_KEY"] = args.api_key

    if args.webpoda_token:
        # We got an explicit webpoda token from the command line
        imap_data_access.config["WEBPODA_TOKEN"] = args.webpoda_token

    # Now process through the respective function for the invoked command
    # (set with set_defaults on the subparsers above)
    try:
        args.func(args)
    except Exception as e:
        # Make sure we are exiting with non-zero exit code and printing the message
        parser.exit(status=1, message=f"{e!r}\n")


if __name__ == "__main__":
    main()
