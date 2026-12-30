import email.utils
import io
import os
from datetime import datetime
from unittest.mock import Mock

import pytest
from conftest import FakeResponse


def test_apt_message_encodes_code_headers_and_blank_line(s3):
    message = s3.APTMessage(
        201,
        {
            "URI": "s3://bucket/key",
            "Size": 42,
            "Ignored": None,
        },
    )

    assert message.encode() == (
        "201 URI Done\nURI: s3://bucket/key\nSize: 42\n\n"
    )


def test_apt_message_flattens_newlines_in_values(s3):
    message = s3.APTMessage(
        400,
        {
            "URI": "s3://bucket/key",
            "Message": "S3ResponseError: 403 Forbidden\n",
            "FailReason": "first\r\nsecond\n\nthird",
        },
    )

    assert message.encode() == (
        "400 URI Failure\nURI: s3://bucket/key\n"
        "Message: S3ResponseError: 403 Forbidden\n"
        "FailReason: first second third\n\n"
    )


def test_method_initialises_credentials_and_sends_capabilities(
    s3, monkeypatch, capsys
):
    iam = Mock()
    credentials_class = Mock(return_value=iam)
    monkeypatch.setattr(s3, "AWSCredentials", credentials_class)

    method = s3.S3_method("config-file")

    assert method.iam is iam
    credentials_class.assert_called_once_with("config-file")
    iam.get_credentials.assert_called_once_with()
    assert capsys.readouterr().out == (
        "100 Capabilities\n"
        "Version: 1.1\n"
        "Single-Instance: true\n"
        "Send-Config: true\n"
        "\n"
    )


def test_fail_sends_uri_failure(method, capsys):
    method.fail("broken")

    assert capsys.readouterr().out == (
        "400 URI Failure\nURI: s3://bucket/path\nMessage: broken\n\n"
    )


def test_read_message_skips_blank_lines_and_combines_duplicate_headers(
    s3, method, monkeypatch
):
    monkeypatch.setattr(
        s3.sys,
        "stdin",
        io.StringIO(
            "\n"
            "600 URI Acquire\n"
            "URI: s3://bucket/key\n"
            "Config-Item: one=1\n"
            "Config-Item: two=2\n"
            "\n"
        ),
    )

    message = method._read_message()

    assert message == {
        "_number": 600,
        "_text": "URI Acquire",
        "URI": ["s3://bucket/key"],
        "Config-Item": ["one=1", "two=2"],
    }


def test_read_message_returns_none_at_initial_eof(s3, method, monkeypatch):
    monkeypatch.setattr(s3.sys, "stdin", io.StringIO(""))

    assert method._read_message() is None
    assert method._read_message() is None


def test_read_message_returns_partial_message_at_eof(s3, method, monkeypatch):
    monkeypatch.setattr(
        s3.sys, "stdin", io.StringIO("601 Configuration\nConfig-Item: one=1\n")
    )

    assert method._read_message() == {
        "_number": 601,
        "_text": "Configuration",
        "Config-Item": ["one=1"],
    }
    assert method._read_message() is None


@pytest.mark.parametrize(
    "sender, code",
    [
        ("send_status", 102),
        ("send_uri_start", 200),
        ("send_uri_done", 201),
        ("send_uri_failure", 400),
    ],
)
def test_protocol_senders_use_expected_message_code(
    method, capsys, sender, code
):
    getattr(method, sender)({"URI": "s3://bucket/key"})

    output = capsys.readouterr().out
    assert output.startswith(f"{code} ")
    assert "URI: s3://bucket/key\n" in output


def test_run_processes_configuration_and_acquisition_messages(method):
    method._read_message = Mock(
        side_effect=[
            {"_number": 601, "_text": "Configuration"},
            {"_number": 600, "_text": "URI Acquire"},
            None,
        ]
    )
    method.configure = Mock()
    method.fetch = Mock()

    assert method.run() == 0
    method.configure.assert_called_once_with(
        {
            "_number": 601,
            "_text": "Configuration",
        }
    )
    method.fetch.assert_called_once_with(
        {
            "_number": 600,
            "_text": "URI Acquire",
        }
    )


@pytest.mark.parametrize("number", [601, 600])
def test_run_turns_handler_exceptions_into_failures(method, number):
    message = {"_number": number, "_text": "request"}
    method._read_message = Mock(side_effect=[message, None])
    handler = Mock(side_effect=ValueError("invalid request"))
    if number == 601:
        method.configure = handler
    else:
        method.fetch = handler
    method.fail = Mock()

    assert method.run() == 0
    method.fail.assert_called_once_with("ValueError: invalid request")


def test_run_reports_multiline_exception_as_one_message(method, capsys):
    method._read_message = Mock(
        side_effect=[{"_number": 600, "_text": "URI Acquire"}, None]
    )
    method.fetch = Mock(side_effect=Exception("something went wrong\n\n"))

    assert method.run() == 0
    assert capsys.readouterr().out == (
        "400 URI Failure\nURI: s3://bucket/path\n"
        "Message: Exception: something went wrong\n\n"
    )


def test_run_rejects_unknown_message(method):
    method._read_message = Mock(
        side_effect=[
            {"_number": 999, "_text": "Unknown"},
            None,
        ]
    )
    method.fail = Mock()

    assert method.run() == 0
    method.fail.assert_called_once_with("Unknown")


def test_configure_sets_proxy_environment(method, monkeypatch):
    monkeypatch.delenv("http_proxy", raising=False)
    monkeypatch.delenv("https_proxy", raising=False)

    method.configure(
        {
            "Config-Item": [
                "Unrelated=value",
                "Acquire::http::ProxyExtra=ignored",
                "Acquire::http::Proxy=http://proxy.example:3128",
            ]
        }
    )

    assert os.environ["http_proxy"] == "http://proxy.example:3128"
    assert os.environ["https_proxy"] == "http://proxy.example:3128"


def test_discard_partial_removes_file_and_ignores_missing_file(
    method, tmp_path
):
    partial = tmp_path / "partial"
    partial.write_bytes(b"data")
    method.filename = str(partial)

    method._discard_partial()
    assert not partial.exists()

    method._discard_partial()


def test_set_mtime_ignores_missing_header(method):
    method.filename = "unused"

    assert method._set_mtime_from_header(None) is None
    assert method._set_mtime_from_header("") is None


def test_set_mtime_uses_remote_timestamp(method, tmp_path):
    target = tmp_path / "target"
    target.touch()
    method.filename = str(target)
    header = "Wed, 21 Oct 2015 07:28:00 GMT"

    method._set_mtime_from_header(header)

    expected = email.utils.parsedate_to_datetime(header).timestamp()
    assert target.stat().st_mtime == expected


def test_set_mtime_treats_naive_timestamp_as_utc(
    s3, method, tmp_path, monkeypatch
):
    target = tmp_path / "target"
    target.touch()
    method.filename = str(target)
    naive = datetime(2020, 1, 2, 3, 4, 5)
    monkeypatch.setattr(
        s3.email.utils, "parsedate_to_datetime", Mock(return_value=naive)
    )

    method._set_mtime_from_header("naive")

    assert target.stat().st_mtime == naive.timestamp()


@pytest.mark.parametrize(
    "value",
    [None, "invalid"],
)
def test_set_mtime_ignores_unparseable_timestamp(
    s3, method, monkeypatch, value
):
    if value == "invalid":
        parsed = Mock(side_effect=ValueError("invalid"))
    else:
        parsed = Mock(return_value=None)
    monkeypatch.setattr(s3.email.utils, "parsedate_to_datetime", parsed)

    method._set_mtime_from_header("header")


@pytest.mark.parametrize("error", [TypeError(), OverflowError(), OSError()])
def test_set_mtime_ignores_timestamp_errors(s3, method, monkeypatch, error):
    monkeypatch.setattr(
        s3.email.utils, "parsedate_to_datetime", Mock(side_effect=error)
    )

    method._set_mtime_from_header("header")


@pytest.mark.parametrize(
    "value, expected",
    [("42", 42), (42, 42), ("invalid", None), (None, None)],
)
def test_parse_int(method, value, expected):
    assert method._parse_int(value) == expected


@pytest.mark.parametrize(
    "content_range, content_length, partial_size, expected_size, expected",
    [
        (None, None, 0, 0, False),
        ("invalid", None, 0, 0, False),
        ("bytes 0-0/1", None, -1, -1, False),
        ("bytes 1-1/2", None, 0, 0, False),
        ("bytes 0-0/1", None, 0, 1, False),
        ("bytes 2-1/2", None, 2, 2, False),
        ("bytes 0-2/3", "bad", 0, 0, False),
        ("bytes 0-2/3", "2", 0, 0, False),
        ("bytes 0-2/*", "3", 0, 0, False),
        ("bytes 0-2/*", "3", 0, 0, False),
        ("bytes 0-2/4", "3", 0, 0, False),
        ("bytes 0-2/3", "3", 0, 0, True),
        ("bytes 0-2/3", None, 0, 0, True),
    ],
)
def test_valid_content_range(
    method,
    content_range,
    content_length,
    partial_size,
    expected_size,
    expected,
):
    assert (
        method._valid_content_range(
            content_range, content_length, partial_size, expected_size
        )
        is expected
    )


def test_valid_content_range_accepts_star_for_nonempty_resume(method):
    assert method._valid_content_range("bytes 5-6/*", "2", 5, 5) is True


@pytest.mark.parametrize(
    "response_headers, partial_size, expected",
    [
        ({"content-range": "bytes 2-5/6"}, 2, "6"),
        ({"content-range": "bytes 2-5/*", "content-length": "4"}, 2, "6"),
        ({"content-range": "invalid", "content-length": "4"}, 2, "6"),
        ({"content-range": "bytes 2-5/*"}, 2, None),
        ({}, 2, None),
    ],
)
def test_resumed_total_size(method, response_headers, partial_size, expected):
    response = FakeResponse(headers=response_headers)

    assert method._resumed_total_size(response, partial_size) == expected


def test_format_error_response_extracts_code_and_message(method):
    response = FakeResponse(
        body=b"<Error><Code>Denied</Code><Message>No access</Message></Error>"
    )

    assert method.format_error_response(response) == "[Denied] No access"


def test_format_error_response_handles_invalid_xml(method):
    response = FakeResponse(body=b"not xml")

    assert method.format_error_response(response) == ""


@pytest.mark.parametrize(
    "body",
    [
        b"<Error><Code>Denied</Code></Error>",
        b"<Error><Message>No access</Message></Error>",
    ],
)
def test_format_error_response_requires_code_and_message(method, body):
    assert method.format_error_response(FakeResponse(body=body)) == ""
