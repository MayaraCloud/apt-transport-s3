import email.utils
import hashlib
import os
import socket
from unittest.mock import Mock, call

import pytest
from conftest import MODULE, FakeResponse, make_ssl_error, make_url_error

LAST_MODIFIED = "Wed, 21 Oct 2015 07:28:00 GMT"


def acquire(filename):
    return {
        "URI": ["s3://bucket/path"],
        "Filename": [str(filename)],
    }


def success_response(body=b"abcdef", **kwargs):
    headers = kwargs.pop("headers", {})
    headers.setdefault("content-length", str(len(body)))
    headers.setdefault("last-modified", LAST_MODIFIED)
    return FakeResponse(body=body, headers=headers, **kwargs)


def test_fetch_downloads_file_and_reports_hashes(method, tmp_path, capsys):
    target = tmp_path / "Packages"
    response = success_response()
    method.iam.uriopen = Mock(return_value=response)

    method.fetch(acquire(target))

    assert target.read_bytes() == b"abcdef"
    assert response.closed
    method.iam.uriopen.assert_called_once_with(
        "s3://bucket/path", resumeSize=0, ifUnmodifiedSince=None
    )
    output = capsys.readouterr().out
    assert output.count("102 Status") == 2
    assert "200 URI Start\n" in output
    assert "Size: 6\n" in output
    assert "201 URI Done\n" in output
    assert f"Filename: {target}\n" in output
    assert f"MD5-Hash: {hashlib.md5(b'abcdef').hexdigest()}\n" in output
    assert f"MD5Sum-Hash: {hashlib.md5(b'abcdef').hexdigest()}\n" in output
    assert f"SHA256-Hash: {hashlib.sha256(b'abcdef').hexdigest()}\n" in output
    assert f"SHA512-Hash: {hashlib.sha512(b'abcdef').hexdigest()}\n" in output
    expected_mtime = email.utils.parsedate_to_datetime(
        LAST_MODIFIED
    ).timestamp()
    assert target.stat().st_mtime == expected_mtime


def test_fetch_resumes_valid_partial_download(method, tmp_path, capsys):
    target = tmp_path / "Packages"
    target.write_bytes(b"abc")
    os.utime(target, (1234, 1234))
    response = success_response(
        body=b"def",
        headers={
            "content-range": "bytes 3-5/6",
            "content-length": "3",
        },
        code=206,
    )
    method.iam.uriopen = Mock(return_value=response)

    method.fetch(acquire(target))

    assert target.read_bytes() == b"abcdef"
    method.iam.uriopen.assert_called_once_with(
        "s3://bucket/path", resumeSize=3, ifUnmodifiedSince=1234
    )
    output = capsys.readouterr().out
    assert "Size: 6\n" in output
    assert f"SHA256-Hash: {hashlib.sha256(b'abcdef').hexdigest()}\n" in output


def test_fetch_resumes_with_unknown_total_and_uses_content_length(
    method, tmp_path, capsys
):
    target = tmp_path / "Packages"
    target.write_bytes(b"abc")
    response = success_response(
        body=b"def",
        headers={
            "content-range": "bytes 3-5/*",
            "content-length": "3",
        },
        code=206,
    )
    method.iam.uriopen = Mock(return_value=response)

    method.fetch(acquire(target))

    assert target.read_bytes() == b"abcdef"
    assert "Size: 6\n" in capsys.readouterr().out


def test_fetch_accepts_complete_206_without_resume(method, tmp_path, capsys):
    target = tmp_path / "Packages"
    response = success_response(
        headers={"content-range": "bytes 0-5/6"}, code=206
    )
    method.iam.uriopen = Mock(return_value=response)

    method.fetch(acquire(target))

    assert target.read_bytes() == b"abcdef"
    assert "201 URI Done" in capsys.readouterr().out


def test_fetch_rejects_invalid_206_without_resume(method, tmp_path, capsys):
    target = tmp_path / "Packages"
    response = success_response(code=206)
    method.iam.uriopen = Mock(return_value=response)

    method.fetch(acquire(target))

    assert response.closed
    assert not target.exists()
    output = capsys.readouterr().out
    assert "400 URI Failure" in output
    assert "Invalid 206 response" in output
    assert "FailReason: HttpError206" in output


@pytest.mark.parametrize("code", [412, 416])
def test_fetch_discards_partial_after_failed_range_request(
    method, tmp_path, code
):
    target = tmp_path / "Packages"
    target.write_bytes(b"stale")
    original_mtime = target.stat().st_mtime
    rejected = FakeResponse(code=code)
    response = success_response(body=b"fresh")
    method.iam.uriopen = Mock(side_effect=[rejected, response])

    method.fetch(acquire(target))

    assert rejected.closed
    assert target.read_bytes() == b"fresh"
    assert method.iam.uriopen.call_args_list == [
        call(
            "s3://bucket/path",
            resumeSize=5,
            ifUnmodifiedSince=original_mtime,
        ),
        call("s3://bucket/path", resumeSize=0, ifUnmodifiedSince=None),
    ]


def test_fetch_discards_partial_after_invalid_content_range(method, tmp_path):
    target = tmp_path / "Packages"
    target.write_bytes(b"stale")
    invalid = success_response(
        body=b"wrong",
        code=206,
        headers={"content-range": "bytes 0-4/5"},
    )
    response = success_response(body=b"fresh")
    method.iam.uriopen = Mock(side_effect=[invalid, response])

    method.fetch(acquire(target))

    assert invalid.closed
    assert target.read_bytes() == b"fresh"
    assert method.iam.uriopen.call_args_list[1] == call(
        "s3://bucket/path", resumeSize=0, ifUnmodifiedSince=None
    )


def test_fetch_reports_and_drains_http_error(method, tmp_path, capsys):
    target = tmp_path / "Packages"
    response = FakeResponse(
        code=403,
        msg="Forbidden",
        body=b"<Error><Code>Denied</Code><Message>No access</Message></Error>",
    )
    method.iam.uriopen = Mock(return_value=response)

    method.fetch(acquire(target))

    assert response.closed
    assert not target.exists()
    output = capsys.readouterr().out
    assert "400 URI Failure" in output
    assert "403  Forbidden  [Denied] No access" in output
    assert "FailReason: HttpError403" in output


@pytest.mark.parametrize(
    "error",
    [make_ssl_error("timed out"), socket.timeout()],
)
def test_fetch_ignores_timeout_while_draining_http_error(
    method, tmp_path, error
):
    response = FakeResponse(
        code=403,
        read_side_effect=[
            b"<Error><Code>Denied</Code><Message>No</Message></Error>",
            error,
        ],
    )
    method.iam.uriopen = Mock(return_value=response)

    method.fetch(acquire(tmp_path / "Packages"))

    assert response.closed


def test_fetch_reraises_ssl_error_while_draining_http_error(method, tmp_path):
    error = make_ssl_error("bad certificate")
    response = FakeResponse(
        code=403,
        read_side_effect=[
            b"<Error><Code>Denied</Code><Message>No</Message></Error>",
            error,
        ],
    )
    method.iam.uriopen = Mock(return_value=response)

    with pytest.raises(type(error)) as raised:
        method.fetch(acquire(tmp_path / "Packages"))

    assert raised.value is error
    assert response.closed


@pytest.mark.parametrize(
    "error",
    [make_ssl_error("timed out"), socket.timeout()],
)
def test_fetch_retries_request_timeouts(method, tmp_path, monkeypatch, error):
    response = success_response(body=b"data")
    method.iam.uriopen = Mock(side_effect=[error, response])
    sleep = Mock()
    monkeypatch.setattr(MODULE.time, "sleep", sleep)

    method.fetch(acquire(tmp_path / "Packages"))

    sleep.assert_called_once_with(1)
    assert method.iam.uriopen.call_count == 2


def test_fetch_retries_connect_timeouts_from_uriopen(
    method, credentials, tmp_path, monkeypatch
):
    error = make_url_error(socket.timeout())
    urlopen = Mock(side_effect=[error, success_response(body=b"data")])
    monkeypatch.setattr(MODULE.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(credentials, "_request", Mock(return_value=Mock()))
    monkeypatch.setattr(MODULE.time, "sleep", Mock())
    method.iam = credentials

    target = tmp_path / "Packages"
    method.fetch(acquire(target))

    assert target.read_bytes() == b"data"
    assert urlopen.call_count == 2


def test_fetch_does_not_retry_connection_errors(
    method, credentials, tmp_path, monkeypatch
):
    error = make_url_error(ConnectionRefusedError(111, "refused"))
    urlopen = Mock(side_effect=error)
    monkeypatch.setattr(MODULE.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(credentials, "_request", Mock(return_value=Mock()))
    method.iam = credentials

    with pytest.raises(Exception, match="refused"):
        method.fetch(acquire(tmp_path / "Packages"))

    assert urlopen.call_count == 1


def test_fetch_reraises_non_timeout_request_ssl_error(method, tmp_path):
    error = make_ssl_error("bad certificate")
    method.iam.uriopen = Mock(side_effect=error)

    with pytest.raises(type(error)) as raised:
        method.fetch(acquire(tmp_path / "Packages"))

    assert raised.value is error


def test_fetch_fails_after_exhausting_request_timeouts(
    s3, method, tmp_path, monkeypatch
):
    monkeypatch.setattr(s3, "RETRIES", 2)
    method.iam.uriopen = Mock(side_effect=socket.timeout)
    sleep = Mock()
    monkeypatch.setattr(s3.time, "sleep", sleep)

    with pytest.raises(Exception, match="Fetch request timed out"):
        method.fetch(acquire(tmp_path / "Packages"))

    assert method.iam.uriopen.call_count == 2
    assert [item.args[0] for item in sleep.call_args_list] == [1, 3]


@pytest.mark.parametrize(
    "error",
    [make_ssl_error("timed out"), socket.timeout()],
)
def test_fetch_retries_response_read_timeouts(
    method, tmp_path, monkeypatch, error
):
    interrupted = success_response(read_side_effect=[error])
    response = success_response(body=b"data")
    method.iam.uriopen = Mock(side_effect=[interrupted, response])
    sleep = Mock()
    monkeypatch.setattr(MODULE.time, "sleep", sleep)

    target = tmp_path / "Packages"
    method.fetch(acquire(target))

    assert target.read_bytes() == b"data"
    assert interrupted.closed
    assert response.closed
    sleep.assert_called_once_with(1)


def test_fetch_reraises_non_timeout_response_ssl_error(method, tmp_path):
    error = make_ssl_error("bad certificate")
    response = success_response(read_side_effect=[error])
    method.iam.uriopen = Mock(return_value=response)

    with pytest.raises(type(error)) as raised:
        method.fetch(acquire(tmp_path / "Packages"))

    assert raised.value is error
    assert response.closed


def test_fetch_hashes_existing_data_before_interrupted_resume(
    method, tmp_path, monkeypatch, capsys
):
    target = tmp_path / "Packages"
    interrupted = success_response(
        body=b"ignored",
        read_side_effect=[b"abc", socket.timeout()],
    )
    resumed = success_response(
        body=b"def",
        code=206,
        headers={
            "content-range": "bytes 3-5/6",
            "content-length": "3",
        },
    )
    method.iam.uriopen = Mock(side_effect=[interrupted, resumed])
    monkeypatch.setattr(MODULE.time, "sleep", Mock())

    method.fetch(acquire(target))

    assert target.read_bytes() == b"abcdef"
    output = capsys.readouterr().out
    assert f"SHA256-Hash: {hashlib.sha256(b'abcdef').hexdigest()}\n" in output
