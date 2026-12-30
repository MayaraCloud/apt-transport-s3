import io
import urllib.error
import urllib.parse
from unittest.mock import Mock

import pytest
from conftest import MODULE, make_http_error, make_url_error

ROLE_ARN = "arn:aws:iam::123456789012:role/apt-repo-reader"
RESPONSE = b"""<AssumeRoleWithWebIdentityResponse
    xmlns="https://sts.amazonaws.com/doc/2011-06-15/">
  <AssumeRoleWithWebIdentityResult>
    <Credentials>
      <SessionToken>sts-session-token</SessionToken>
      <SecretAccessKey>sts/secret/key</SecretAccessKey>
      <Expiration>2026-12-29T23:00:23Z</Expiration>
      <AccessKeyId>ASIASTSEXAMPLE</AccessKeyId>
    </Credentials>
  </AssumeRoleWithWebIdentityResult>
</AssumeRoleWithWebIdentityResponse>
"""
ERROR = b"""<ErrorResponse xmlns="https://sts.amazonaws.com/doc/2011-06-15/">
  <Error>
    <Type>Sender</Type>
    <Code>InvalidIdentityToken</Code>
    <Message>Couldn't retrieve verification key</Message>
  </Error>
</ErrorResponse>
"""


@pytest.fixture
def web_identity(s3, tmp_path, monkeypatch):
    for name in (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_ROLE_SESSION_NAME",
    ):
        monkeypatch.delenv(name, raising=False)
    token_file = tmp_path / "token"
    token_file.write_text("web-identity-token\n")
    monkeypatch.setenv("AWS_ROLE_ARN", ROLE_ARN)
    monkeypatch.setenv("AWS_WEB_IDENTITY_TOKEN_FILE", str(token_file))
    monkeypatch.setenv("AWS_REGION", "eu-west-2")
    config = tmp_path / "s3auth.conf"
    config.write_text("")
    return s3.AWSCredentials(str(config))


def get_credentials(credentials, monkeypatch, *responses):
    urlopen = Mock(side_effect=responses)
    monkeypatch.setattr(MODULE.urllib.request, "urlopen", urlopen)
    credentials.get_credentials()
    return urlopen


def form(urlopen):
    return urllib.parse.parse_qs(urlopen.call_args.args[0].data.decode())


def test_get_credentials_assumes_role_with_web_identity(
    web_identity, monkeypatch
):
    urlopen = get_credentials(web_identity, monkeypatch, io.BytesIO(RESPONSE))

    assert web_identity.access_key == "ASIASTSEXAMPLE"
    assert web_identity.secret_key == "sts/secret/key"
    assert web_identity.token == "sts-session-token"
    urlopen.assert_called_once()
    request = urlopen.call_args.args[0]
    assert request.full_url == "https://sts.eu-west-2.amazonaws.com/"
    assert request.get_method() == "POST"
    assert not request.has_header("Authorization")
    fields = form(urlopen)
    session_name = fields.pop("RoleSessionName")
    assert fields == {
        "Action": ["AssumeRoleWithWebIdentity"],
        "Version": ["2011-06-15"],
        "RoleArn": [ROLE_ARN],
        "WebIdentityToken": ["web-identity-token"],
    }
    assert session_name[0].startswith("apt-transport-s3-")


def test_web_identity_uses_session_name_from_environment(
    web_identity, monkeypatch
):
    monkeypatch.setenv("AWS_ROLE_SESSION_NAME", "image-build")

    urlopen = get_credentials(web_identity, monkeypatch, io.BytesIO(RESPONSE))

    assert form(urlopen)["RoleSessionName"] == ["image-build"]


@pytest.mark.parametrize(
    "region, url",
    [
        ("cn-north-1", "https://sts.cn-north-1.amazonaws.com.cn/"),
        (None, "https://sts.amazonaws.com/"),
    ],
)
def test_web_identity_sts_endpoint(web_identity, monkeypatch, region, url):
    urlopen = Mock(return_value=io.BytesIO(RESPONSE))
    monkeypatch.setattr(MODULE.urllib.request, "urlopen", urlopen)

    web_identity._AWSCredentials__assume_role_with_web_identity(region)

    assert urlopen.call_args.args[0].full_url == url


def test_config_credentials_take_precedence_over_web_identity(
    web_identity, monkeypatch
):
    with open(web_identity.conf_file, "w") as config:
        config.write("AccessKeyId = key\nSecretAccessKey = secret\n")

    urlopen = get_credentials(web_identity, monkeypatch)

    assert web_identity.access_key == "key"
    urlopen.assert_not_called()


@pytest.mark.parametrize(
    "error, message",
    [
        (
            make_http_error(400, ERROR),
            r"AssumeRoleWithWebIdentity failed: \[InvalidIdentityToken\] "
            "Couldn't retrieve verification key",
        ),
        (
            make_http_error(503, b"unavailable"),
            "AssumeRoleWithWebIdentity failed: HTTP Error 503",
        ),
        (make_url_error("offline"), "STS URL error reason: offline"),
        (
            io.BytesIO(b"<AssumeRoleWithWebIdentityResponse/>"),
            "No credentials in AssumeRoleWithWebIdentity response",
        ),
    ],
)
def test_web_identity_reports_sts_errors(
    web_identity, monkeypatch, error, message
):
    with pytest.raises(Exception, match=message):
        get_credentials(web_identity, monkeypatch, error)


def test_web_identity_needs_role_and_token_file(web_identity, monkeypatch):
    monkeypatch.delenv("AWS_WEB_IDENTITY_TOKEN_FILE")

    with pytest.raises(Exception, match="IMDSv2"):
        get_credentials(
            web_identity, monkeypatch, urllib.error.URLError("no IMDS")
        )
