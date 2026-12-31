import importlib.machinery
import importlib.util
import io
import ssl
import urllib.error
from pathlib import Path
from unittest.mock import Mock

import pytest

S3_PATH = Path(__file__).resolve().parents[1] / "s3"
LOADER = importlib.machinery.SourceFileLoader("apt_transport_s3", str(S3_PATH))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
MODULE = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(MODULE)


class FakeResponse:
    def __init__(
        self, code=200, body=b"", headers=None, msg="OK", read_side_effect=None
    ):
        self.code = code
        self.msg = msg
        self.headers = headers or {}
        self.body = io.BytesIO(body)
        self.read_side_effect = list(read_side_effect or [])
        self.closed = False

    def read(self, size=-1):
        if self.read_side_effect:
            item = self.read_side_effect.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
        return self.body.read(size)

    def close(self):
        self.closed = True


def make_http_error(code, body=b"", headers=None, msg="Error"):
    return urllib.error.HTTPError(
        "https://example.test", code, msg, headers or {}, io.BytesIO(body)
    )


def make_ssl_error(message):
    error = ssl.SSLError(message)
    error.message = message
    return error


def make_url_error(reason=None, code=None, without_reason=False):
    error = urllib.error.URLError(reason)
    if without_reason:
        del error.reason
    if code is not None:
        error.code = code
    return error


@pytest.fixture(autouse=True)
def block_unexpected_network(monkeypatch):
    urlopen = Mock(side_effect=AssertionError("Unexpected network access"))
    monkeypatch.setattr(MODULE.urllib.request, "urlopen", urlopen)


@pytest.fixture(autouse=True)
def isolate_aws_files(monkeypatch, tmp_path):
    monkeypatch.setenv(
        "AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "missing-credentials")
    )
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "missing-config"))
    monkeypatch.delenv("AWS_PROFILE", raising=False)


@pytest.fixture
def s3():
    return MODULE


@pytest.fixture
def credentials(s3):
    result = s3.AWSCredentials()
    result.access_key = "access-key"
    result.secret_key = "secret-key"
    result.token = "session-token"
    result.default_region = "eu-west-1"
    return result


@pytest.fixture
def method(s3):
    result = s3.S3_method.__new__(s3.S3_method)
    result.iam = Mock()
    result.uri = "s3://bucket/path"
    result.filename = "output"
    return result
