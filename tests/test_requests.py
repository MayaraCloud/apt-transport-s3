import email.utils
import hashlib
import hmac
import socket
import urllib.request
from datetime import datetime, timezone
from unittest.mock import Mock, call

import pytest
from conftest import MODULE, FakeResponse, make_http_error, make_url_error


def freeze_time(s3, monkeypatch):
    class FixedDateTime:
        @staticmethod
        def now(tz):
            assert tz is timezone.utc
            return datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)

    monkeypatch.setattr(s3, "datetime", FixedDateTime)


def headers(request):
    return {key.lower(): value for key, value in request.header_items()}


def test_virtual_host_request_signs_and_quotes_uri(
    s3, credentials, monkeypatch
):
    freeze_time(s3, monkeypatch)

    request = credentials._request("s3://bucket/base/a file+name")

    assert request.full_url == (
        "https://bucket.s3.eu-west-1.amazonaws.com/base/a%20file%2Bname"
    )
    request_headers = headers(request)
    assert request_headers["x-amz-date"] == "20260102T030405Z"
    assert (
        request_headers["x-amz-content-sha256"]
        == hashlib.sha256(b"").hexdigest()
    )
    assert request_headers["x-amz-security-token"] == "session-token"
    assert request_headers["authorization"].startswith(
        "AWS4-HMAC-SHA256 Credential=access-key/"
        "20260102/eu-west-1/s3/aws4_request, "
        "SignedHeaders=host;x-amz-content-sha256;x-amz-date;"
        "x-amz-security-token, Signature="
    )


def test_path_style_request_uses_custom_endpoint(s3, credentials, monkeypatch):
    freeze_time(s3, monkeypatch)
    credentials.default_endpoint = "objects.example.test"
    credentials.path_style = True
    credentials.token = ""

    request = credentials._request("s3://bucket/dists/stable/Packages")

    assert request.full_url == (
        "https://objects.example.test/bucket/dists/stable/Packages"
    )
    request_headers = headers(request)
    assert "x-amz-security-token" not in request_headers
    assert "x-amz-security-token" not in request_headers["authorization"]


def test_anonymous_request_is_unsigned(credentials):
    credentials.anonymous = True

    request = credentials._request("s3://bucket/dists/stable/Packages", 10)

    assert request.full_url == (
        "https://bucket.s3.eu-west-1.amazonaws.com/dists/stable/Packages"
    )
    assert headers(request) == {"range": "bytes=10-"}


def test_request_uses_cached_region(s3, credentials, monkeypatch):
    freeze_time(s3, monkeypatch)
    credentials.bucket_regions["bucket"] = "us-west-2"

    request = credentials._request("s3://bucket/key")

    assert request.host == "bucket.s3.us-west-2.amazonaws.com"
    assert (
        "20260102/us-west-2/s3/aws4_request"
        in headers(request)["authorization"]
    )


def test_request_can_override_and_cache_region(s3, credentials, monkeypatch):
    freeze_time(s3, monkeypatch)

    request = credentials._request(
        "s3://bucket/key", new_region="ap-southeast-2"
    )

    assert request.host == "bucket.s3.ap-southeast-2.amazonaws.com"
    assert credentials.bucket_regions["bucket"] == "ap-southeast-2"


def test_request_rejects_bucket_names_containing_dots(credentials):
    with pytest.raises(Exception, match="fully qualified domain"):
        credentials._request("s3://bucket.example/key")


def test_resume_request_adds_range_and_precondition(
    s3, credentials, monkeypatch
):
    freeze_time(s3, monkeypatch)

    request = credentials._request(
        "s3://bucket/key", resumeSize=42, ifUnmodifiedSince=0
    )

    request_headers = headers(request)
    assert request_headers["range"] == "bytes=42-"
    assert request_headers["if-unmodified-since"] == email.utils.formatdate(
        0, usegmt=True
    )


def test_resume_request_omits_precondition_without_mtime(
    s3, credentials, monkeypatch
):
    freeze_time(s3, monkeypatch)

    request = credentials._request("s3://bucket/key", resumeSize=42)

    assert "if-unmodified-since" not in headers(request)


def test_payload_hash_handles_empty_and_binary_payloads(credentials):
    empty_request = urllib.request.Request("https://example.test")
    data_request = urllib.request.Request("https://example.test", data=b"abc")

    assert (
        credentials._payload_hash(empty_request)
        == hashlib.sha256(b"").hexdigest()
    )
    assert (
        credentials._payload_hash(data_request)
        == hashlib.sha256(b"abc").hexdigest()
    )


@pytest.mark.parametrize("token", [None, "", "token"])
def test_signed_headers_include_only_nonempty_tokens(credentials, token):
    credentials.token = token

    result = credentials._signed_headers()

    expected = "host;x-amz-content-sha256;x-amz-date"
    if token:
        expected += ";x-amz-security-token"
    assert result == expected


def test_canonical_request_matches_sigv4_layout(credentials):
    request = urllib.request.Request(
        "https://bucket.example.test/path", data=b"payload"
    )

    result = credentials._canonical_request(
        request, "bucket.example.test", "20260102T030405Z"
    )

    canonical = (
        "POST\n"
        "/path\n"
        "\n"
        "host:bucket.example.test\n"
        "x-amz-content-sha256:{payload_hash}\n"
        "x-amz-date:20260102T030405Z\n"
        "x-amz-security-token:session-token\n"
        "\n"
        "host;x-amz-content-sha256;x-amz-date;x-amz-security-token\n"
        "{payload_hash}"
    ).format(payload_hash=hashlib.sha256(b"payload").hexdigest())
    assert result == hashlib.sha256(canonical.encode()).hexdigest()


def test_authorization_header_matches_independent_signature(credentials):
    amzdate = "20260102T030405Z"
    canonical_hash = hashlib.sha256(b"canonical").hexdigest()

    result = credentials._authorization_header(
        canonical_hash, amzdate, "eu-west-1"
    )

    scope = "20260102/eu-west-1/s3/aws4_request"
    string_to_sign = f"AWS4-HMAC-SHA256\n{amzdate}\n{scope}\n{canonical_hash}"
    signature = hmac.new(
        credentials.getSignatureKey("20260102", "s3", "eu-west-1"),
        string_to_sign.encode(),
        hashlib.sha256,
    ).hexdigest()
    assert result == (
        "AWS4-HMAC-SHA256 "
        f"Credential=access-key/{scope}, "
        "SignedHeaders=host;x-amz-content-sha256;x-amz-date;"
        f"x-amz-security-token, Signature={signature}"
    )


def test_uriopen_returns_successful_response(credentials, monkeypatch):
    response = FakeResponse()
    urlopen = Mock(return_value=response)
    request = urllib.request.Request("https://example.test")
    request_builder = Mock(return_value=request)
    monkeypatch.setattr(MODULE.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(credentials, "_request", request_builder)

    result = credentials.uriopen("s3://bucket/key", 10, 1234)

    assert result is response
    request_builder.assert_called_once_with("s3://bucket/key", 10, 1234, None)
    assert urlopen.call_args.args == (request, None, 30)


def test_uriopen_exposes_s3_error_message(credentials, monkeypatch):
    error = make_http_error(
        400, b"<Error><Message>Bad token</Message></Error>"
    )
    monkeypatch.setattr(
        MODULE.urllib.request, "urlopen", Mock(side_effect=error)
    )
    monkeypatch.setattr(credentials, "_request", Mock(return_value=Mock()))

    result = credentials.uriopen("s3://bucket/key")

    assert result is error
    assert result.msg == "HTTP Error 400: Error - Bad token"


def test_uriopen_follows_regional_redirect_and_caches_region(
    credentials, monkeypatch
):
    redirect = make_http_error(
        301, headers={"x-amz-bucket-region": "us-east-2"}
    )
    response = FakeResponse()
    urlopen = Mock(side_effect=[redirect, response])
    request_builder = Mock(side_effect=[Mock(), Mock()])
    monkeypatch.setattr(MODULE.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(credentials, "_request", request_builder)

    result = credentials.uriopen("s3://bucket/key")

    assert result is response
    assert redirect.closed
    assert request_builder.call_args_list == [
        call("s3://bucket/key", 0, None, None),
        call("s3://bucket/key", 0, None, "us-east-2"),
    ]


def test_uriopen_reports_region_on_final_redirect(
    s3, credentials, monkeypatch
):
    monkeypatch.setattr(s3, "RETRIES", 1)
    error = make_http_error(301, headers={"x-amz-bucket-region": "us-east-2"})
    monkeypatch.setattr(
        MODULE.urllib.request, "urlopen", Mock(side_effect=error)
    )
    monkeypatch.setattr(credentials, "_request", Mock(return_value=Mock()))

    result = credentials.uriopen("s3://bucket/key")

    assert result is error
    assert result.msg.endswith(
        "Set s3auth.conf region to match bucket: us-east-2"
    )


@pytest.mark.parametrize("region", ["INVALID", "", None])
def test_uriopen_rejects_invalid_redirect_regions(
    credentials, monkeypatch, region
):
    error = make_http_error(301, headers={"x-amz-bucket-region": region})
    monkeypatch.setattr(
        MODULE.urllib.request, "urlopen", Mock(side_effect=error)
    )
    monkeypatch.setattr(credentials, "_request", Mock(return_value=Mock()))

    result = credentials.uriopen("s3://bucket/key")

    assert result.msg.endswith(
        "Bucket is in a different region; set Region in s3auth.conf"
    )


def test_uriopen_disables_redirect_for_custom_endpoint(
    credentials, monkeypatch
):
    credentials.default_endpoint = "objects.example.test"
    error = make_http_error(301, headers={"x-amz-bucket-region": "us-east-2"})
    monkeypatch.setattr(
        MODULE.urllib.request, "urlopen", Mock(side_effect=error)
    )
    monkeypatch.setattr(credentials, "_request", Mock(return_value=Mock()))

    result = credentials.uriopen("s3://bucket/key")

    assert result.msg.endswith("set Region in s3auth.conf")


def test_uriopen_returns_other_http_errors(credentials, monkeypatch):
    error = make_http_error(403)
    monkeypatch.setattr(
        MODULE.urllib.request, "urlopen", Mock(side_effect=error)
    )
    monkeypatch.setattr(credentials, "_request", Mock(return_value=Mock()))

    assert credentials.uriopen("s3://bucket/key") is error
    assert error.msg == "Error"


@pytest.mark.parametrize(
    "error, message",
    [
        (make_url_error("offline"), "URL error reason: gc offline"),
        (
            make_url_error(code=500, without_reason=True),
            "Server error code: gc 500",
        ),
    ],
)
def test_uriopen_formats_url_errors(credentials, monkeypatch, error, message):
    monkeypatch.setattr(
        MODULE.urllib.request, "urlopen", Mock(side_effect=error)
    )
    monkeypatch.setattr(credentials, "_request", Mock(return_value=Mock()))

    with pytest.raises(Exception, match=message):
        credentials.uriopen("s3://bucket/key")


def test_uriopen_formats_socket_timeout(credentials, monkeypatch):
    monkeypatch.setattr(
        MODULE.urllib.request,
        "urlopen",
        Mock(side_effect=socket.timeout),
    )
    monkeypatch.setattr(credentials, "_request", Mock(return_value=Mock()))

    with pytest.raises(Exception, match="Socket timeout"):
        credentials.uriopen("s3://bucket/key")


def test_uriopen_handles_disabled_retry_loop(s3, credentials, monkeypatch):
    monkeypatch.setattr(s3, "RETRIES", 0)

    with pytest.raises(Exception, match="Too many redirects"):
        credentials.uriopen("s3://bucket/key")
