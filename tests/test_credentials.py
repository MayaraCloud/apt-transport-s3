import hashlib
import hmac
import json
import os
import socket
import traceback
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from conftest import MODULE, FakeResponse, make_ssl_error, make_url_error


def clear_aws_environment(monkeypatch):
    for name in (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_REGION",
        "AWS_PROFILE",
    ):
        monkeypatch.delenv(name, raising=False)


def write_aws_files(monkeypatch, tmp_path, credentials_text, config_text):
    credentials_file = tmp_path / "aws-credentials"
    config_file = tmp_path / "aws-config"
    credentials_file.write_text(credentials_text)
    config_file.write_text(config_text)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials_file))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config_file))


def test_wait_time_uses_exponential_backoff(s3):
    assert [s3.wait_time(value) for value in range(5)] == [0, 1, 3, 7, 15]


def test_resume_info_handles_missing_empty_and_non_regular_files(s3, tmp_path):
    empty = tmp_path / "empty"
    empty.touch()

    assert s3.resume_info(None) == (0, None)
    assert s3.resume_info(str(tmp_path / "missing")) == (0, None)
    assert s3.resume_info(str(empty)) == (0, None)
    assert s3.resume_info(str(tmp_path)) == (0, None)


def test_resume_info_returns_size_and_mtime_for_partial_file(s3, tmp_path):
    partial = tmp_path / "partial"
    partial.write_bytes(b"abc")
    os.utime(partial, (1234, 1234))

    assert s3.resume_info(str(partial)) == (3, 1234)


def test_credentials_initialises_metadata_urls(s3):
    credentials = s3.AWSCredentials("config")

    assert credentials.conf_file == "config"
    assert credentials.session_token_metadata == (
        "http://169.254.169.254/latest/api/token"
    )
    assert credentials.credentials_metadata == (
        "http://169.254.169.254/latest/meta-data/iam/security-credentials/"
    )
    assert credentials.instance_metadata == (
        "http://169.254.169.254/latest/dynamic/instance-identity/document"
    )
    assert credentials.bucket_regions == {}
    assert credentials.default_region is None
    assert credentials.default_endpoint is None
    assert credentials.path_style is False


def test_region_cache_returns_cached_and_default_regions(credentials):
    region_for_bucket = credentials._AWSCredentials__get_region_for_bucket

    assert region_for_bucket("one") == "eu-west-1"
    credentials.bucket_regions["one"] = "us-east-1"
    assert region_for_bucket("one") == "us-east-1"
    assert region_for_bucket("two") == "eu-west-1"


def test_imds_token_request_uses_put_and_closes_response(
    credentials, monkeypatch
):
    response = FakeResponse(body=b"token")
    urlopen = Mock(return_value=response)
    monkeypatch.setattr(MODULE.urllib.request, "urlopen", urlopen)

    credentials._AWSCredentials__imdsv2_ensure_token()

    assert credentials.session_token == b"token"
    assert response.closed
    request = urlopen.call_args.args[0]
    assert request.get_method() == "PUT"
    headers = {key.lower(): value for key, value in request.header_items()}
    assert headers["x-aws-ec2-metadata-token-ttl-seconds"] == 21600
    assert urlopen.call_args.args[1:] == (None, 10)


def test_imds_token_retries_timeout_and_closes_each_response(
    credentials, monkeypatch
):
    response = FakeResponse(body=b"token")
    urlopen = Mock(side_effect=[make_ssl_error("IMDSv2 timed out"), response])
    sleep = Mock()
    monkeypatch.setattr(MODULE.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(MODULE.time, "sleep", sleep)

    credentials._AWSCredentials__imdsv2_ensure_token()

    assert credentials.session_token == b"token"
    sleep.assert_called_once_with(1)


def test_imds_token_reraises_non_timeout_ssl_error(credentials, monkeypatch):
    error = make_ssl_error("certificate failure")
    monkeypatch.setattr(
        MODULE.urllib.request, "urlopen", Mock(side_effect=error)
    )

    with pytest.raises(type(error)) as raised:
        credentials._AWSCredentials__imdsv2_ensure_token()

    assert raised.value is error


def test_imds_token_exhausts_socket_timeouts(credentials, monkeypatch):
    monkeypatch.setattr(s3_module(credentials), "RETRIES", 2)
    monkeypatch.setattr(
        MODULE.urllib.request,
        "urlopen",
        Mock(side_effect=socket.timeout),
    )
    sleep = Mock()
    monkeypatch.setattr(MODULE.time, "sleep", sleep)

    with pytest.raises(Exception, match="session token request timed out"):
        credentials._AWSCredentials__imdsv2_ensure_token()

    assert [call.args[0] for call in sleep.call_args_list] == [1, 3]


@pytest.mark.parametrize(
    "error, message",
    [
        (make_url_error("no role"), "IMDSv2 URL error reason: no role"),
        (
            make_url_error(code=503, without_reason=True),
            "Server error code: 503",
        ),
    ],
)
def test_imds_token_formats_url_errors(
    credentials, monkeypatch, error, message
):
    monkeypatch.setattr(
        MODULE.urllib.request, "urlopen", Mock(side_effect=error)
    )

    with pytest.raises(Exception, match=message):
        credentials._AWSCredentials__imdsv2_ensure_token()


def test_get_role_requests_token_and_decodes_role(credentials, monkeypatch):
    response = FakeResponse(body=b"apt-role")
    urlopen = Mock(return_value=response)
    monkeypatch.setattr(MODULE.urllib.request, "urlopen", urlopen)
    ensure_token = Mock()
    monkeypatch.setattr(
        credentials, "_AWSCredentials__imdsv2_ensure_token", ensure_token
    )

    credentials._AWSCredentials__get_role()

    ensure_token.assert_called_once_with()
    assert credentials.iamrole == "apt-role"
    assert response.closed
    request = urlopen.call_args.args[0]
    headers = {key.lower(): value for key, value in request.header_items()}
    assert headers["x-aws-ec2-metadata-token"] is None


def test_get_role_reuses_existing_token(credentials, monkeypatch):
    credentials.session_token = b"token"
    response = FakeResponse(body=b"role")
    urlopen = Mock(return_value=response)
    ensure_token = Mock()
    monkeypatch.setattr(MODULE.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(
        credentials, "_AWSCredentials__imdsv2_ensure_token", ensure_token
    )

    credentials._AWSCredentials__get_role()

    ensure_token.assert_not_called()
    request = urlopen.call_args.args[0]
    headers = {key.lower(): value for key, value in request.header_items()}
    assert headers["x-aws-ec2-metadata-token"] == b"token"


@pytest.mark.parametrize(
    "errors, expected_message",
    [
        ([socket.timeout(), socket.timeout()], "GetRole request timed out"),
        ([make_url_error("offline")], "URL error reason: offline"),
        (
            [make_url_error(code=500, without_reason=True)],
            "Server error code: 500",
        ),
    ],
)
def test_get_role_handles_retry_errors(
    credentials, monkeypatch, errors, expected_message
):
    credentials.session_token = b"token"
    monkeypatch.setattr(s3_module(credentials), "RETRIES", len(errors))
    monkeypatch.setattr(
        MODULE.urllib.request, "urlopen", Mock(side_effect=errors)
    )
    monkeypatch.setattr(MODULE.time, "sleep", Mock())

    with pytest.raises(Exception, match=expected_message):
        credentials._AWSCredentials__get_role()


def test_get_role_retries_ssl_timeout(credentials, monkeypatch):
    credentials.session_token = b"token"
    response = FakeResponse(body=b"role")
    monkeypatch.setattr(
        MODULE.urllib.request,
        "urlopen",
        Mock(side_effect=[make_ssl_error("timed out"), response]),
    )
    sleep = Mock()
    monkeypatch.setattr(MODULE.time, "sleep", sleep)

    credentials._AWSCredentials__get_role()

    assert credentials.iamrole == "role"
    sleep.assert_called_once_with(1)


def test_get_role_reraises_other_ssl_errors(credentials, monkeypatch):
    credentials.session_token = b"token"
    error = make_ssl_error("bad certificate")
    monkeypatch.setattr(
        MODULE.urllib.request, "urlopen", Mock(side_effect=error)
    )

    with pytest.raises(type(error)) as raised:
        credentials._AWSCredentials__get_role()

    assert raised.value is error


def test_load_config_reads_existing_file(credentials, tmp_path):
    config = tmp_path / "s3auth.conf"
    config.write_text("AccessKeyId = key\n")
    credentials.conf_file = str(config)

    loaded = credentials._AWSCredentials__load_config()

    assert loaded["AccessKeyId"] == "key"


def test_load_config_rejects_missing_file(credentials, tmp_path):
    credentials.conf_file = str(tmp_path / "missing")

    with pytest.raises(Exception, match="doesn't exist"):
        credentials._AWSCredentials__load_config()


def test_request_json_loads_document_and_closes_response(
    credentials, monkeypatch
):
    credentials.session_token = b"token"
    response = FakeResponse(body=json.dumps({"region": "eu-west-2"}).encode())
    monkeypatch.setattr(
        MODULE.urllib.request, "urlopen", Mock(return_value=response)
    )

    result = credentials._AWSCredentials__request_json("http://metadata")

    assert result == {"region": "eu-west-2"}
    assert response.closed


def test_request_json_ensures_token(credentials, monkeypatch):
    response = FakeResponse(body=b"{}")
    ensure_token = Mock()
    monkeypatch.setattr(
        credentials, "_AWSCredentials__imdsv2_ensure_token", ensure_token
    )
    monkeypatch.setattr(
        MODULE.urllib.request, "urlopen", Mock(return_value=response)
    )

    assert credentials._AWSCredentials__request_json("http://metadata") == {}
    ensure_token.assert_called_once_with()


@pytest.mark.parametrize(
    "errors, expected_message",
    [
        ([socket.timeout(), socket.timeout()], "request for .* timed out"),
        ([make_url_error("offline")], "URL error reason: offline"),
        (
            [make_url_error(code=500, without_reason=True)],
            "Server error code: 500",
        ),
    ],
)
def test_request_json_handles_errors(
    credentials, monkeypatch, errors, expected_message
):
    credentials.session_token = b"token"
    monkeypatch.setattr(s3_module(credentials), "RETRIES", len(errors))
    monkeypatch.setattr(
        MODULE.urllib.request, "urlopen", Mock(side_effect=errors)
    )
    monkeypatch.setattr(MODULE.time, "sleep", Mock())

    with pytest.raises(Exception, match=expected_message):
        credentials._AWSCredentials__request_json("http://metadata")


def test_request_json_retries_and_reraises_ssl_errors(
    credentials, monkeypatch
):
    credentials.session_token = b"token"
    response = FakeResponse(body=b"{}")
    monkeypatch.setattr(
        MODULE.urllib.request,
        "urlopen",
        Mock(side_effect=[make_ssl_error("timed out"), response]),
    )
    sleep = Mock()
    monkeypatch.setattr(MODULE.time, "sleep", sleep)

    assert credentials._AWSCredentials__request_json("http://metadata") == {}
    sleep.assert_called_once_with(1)

    error = make_ssl_error("bad certificate")
    monkeypatch.setattr(
        MODULE.urllib.request, "urlopen", Mock(side_effect=error)
    )
    with pytest.raises(type(error)) as raised:
        credentials._AWSCredentials__request_json("http://metadata")
    assert raised.value is error


@pytest.mark.parametrize("configured", ["eu-central-1", "", None])
def test_get_region_prefers_config_or_falls_back_to_metadata(
    credentials, configured
):
    config = {}
    if configured is not None:
        config["Region"] = configured
    request_json = Mock(return_value={"region": "metadata-region"})
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(
        credentials, "_AWSCredentials__request_json", request_json
    )
    try:
        result = credentials._AWSCredentials__get_region(config)
    finally:
        monkeypatch.undo()

    if configured:
        assert result == configured
        request_json.assert_not_called()
    else:
        assert result == "metadata-region"
        request_json.assert_called_once_with(credentials.instance_metadata)


def test_endpoint_selection(credentials):
    get_endpoint = credentials._AWSCredentials__get_endpoint_for_region

    assert get_endpoint("eu-west-1") == "s3.eu-west-1.amazonaws.com"
    assert get_endpoint("cn-north-1") == "s3.cn-north-1.amazonaws.com.cn"
    credentials.default_endpoint = "objects.example.test"
    assert get_endpoint("eu-west-1") == "objects.example.test"


@pytest.mark.parametrize(
    "config, expected",
    [
        (SimpleNamespace(as_bool=Mock(return_value=True)), True),
        (SimpleNamespace(as_bool=Mock(return_value=False)), False),
        (SimpleNamespace(as_bool=Mock(side_effect=KeyError)), False),
        (SimpleNamespace(as_bool=Mock(side_effect=AttributeError)), False),
    ],
)
def test_path_style_configuration(credentials, config, expected):
    assert credentials._AWSCredentials__get_path_style(config) is expected
    assert credentials.path_style is expected


def test_path_style_rejects_non_boolean(credentials):
    config = SimpleNamespace(as_bool=Mock(return_value="yes"))

    with pytest.raises(TypeError, match="PathStyle must be a boolean"):
        credentials._AWSCredentials__get_path_style(config)


def test_get_credentials_reads_complete_config(s3, tmp_path, monkeypatch):
    config = tmp_path / "s3auth.conf"
    config.write_text(
        "AccessKeyId = config-key\n"
        "SecretAccessKey = config-secret\n"
        "Token = config-token\n"
        "Region = us-east-2\n"
        "Endpoint = s3.example.test\n"
        "PathStyle = True\n"
        "SymlinkRoot = /mnt/s3\n"
    )
    request_json = Mock()
    monkeypatch.setattr(
        s3.AWSCredentials, "_AWSCredentials__request_json", request_json
    )
    credentials = s3.AWSCredentials(str(config))

    credentials.get_credentials()

    assert credentials.access_key == "config-key"
    assert credentials.secret_key == "config-secret"
    assert credentials.token == "config-token"
    assert credentials.default_region == "us-east-2"
    assert credentials.default_endpoint == "s3.example.test"
    assert credentials.path_style is True
    assert credentials.symlink_root == "/mnt/s3"
    request_json.assert_not_called()


def test_get_credentials_static_config_does_not_require_token(
    s3, tmp_path, monkeypatch
):
    config = tmp_path / "s3auth.conf"
    config.write_text(
        "AccessKeyId = config-key\n"
        "SecretAccessKey = config-secret\n"
        "Region = us-west-2\n"
    )
    request_json = Mock()
    monkeypatch.setattr(
        s3.AWSCredentials, "_AWSCredentials__request_json", request_json
    )
    credentials = s3.AWSCredentials(str(config))

    credentials.get_credentials()
    request = credentials._request("s3://bucket/key")

    assert credentials.token is None
    headers = {key.lower(): value for key, value in request.header_items()}
    assert "x-amz-security-token" not in headers
    assert "x-amz-security-token" not in headers["authorization"]
    request_json.assert_not_called()


def test_get_credentials_uses_environment(s3, monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "env-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "env-secret")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "env-token")
    monkeypatch.setenv("AWS_REGION", "ap-south-1")
    credentials = s3.AWSCredentials("/definitely/missing")

    credentials.get_credentials()

    assert credentials.access_key == "env-key"
    assert credentials.secret_key == "env-secret"
    assert credentials.token == "env-token"
    assert credentials.default_region == "ap-south-1"


def test_get_credentials_uses_default_aws_files(s3, tmp_path, monkeypatch):
    clear_aws_environment(monkeypatch)
    monkeypatch.delenv("AWS_SHARED_CREDENTIALS_FILE")
    monkeypatch.delenv("AWS_CONFIG_FILE")
    monkeypatch.setenv("HOME", str(tmp_path))
    aws_directory = tmp_path / ".aws"
    aws_directory.mkdir()
    (aws_directory / "credentials").write_text(
        "[default]\n"
        "aws_access_key_id=file-key\n"
        "aws_secret_access_key=file-secret\n"
        "aws_session_token=token%with%interpolation-characters\n"
    )
    (aws_directory / "config").write_text("[default]\nregion=eu-central-1\n")
    credentials = s3.AWSCredentials("/definitely/missing")
    get_role = Mock()
    monkeypatch.setattr(credentials, "_AWSCredentials__get_role", get_role)

    credentials.get_credentials()

    assert credentials.access_key == "file-key"
    assert credentials.secret_key == "file-secret"
    assert credentials.token == "token%with%interpolation-characters"
    assert credentials.default_region == "eu-central-1"
    get_role.assert_not_called()


def test_get_credentials_uses_named_aws_profile(s3, tmp_path, monkeypatch):
    clear_aws_environment(monkeypatch)
    write_aws_files(
        monkeypatch,
        tmp_path,
        "[default]\n"
        "aws_access_key_id=default-key\n"
        "aws_secret_access_key=default-secret\n"
        "[rotated]\n"
        "aws_access_key_id=profile-key\n"
        "aws_secret_access_key=profile-secret\n"
        "aws_session_token=profile-token\n",
        "[default]\nregion=us-east-1\n[profile rotated]\nregion=ap-south-1\n",
    )
    monkeypatch.setenv("AWS_PROFILE", "rotated")
    credentials = s3.AWSCredentials("/definitely/missing")

    credentials.get_credentials()

    assert credentials.access_key == "profile-key"
    assert credentials.secret_key == "profile-secret"
    assert credentials.token == "profile-token"
    assert credentials.default_region == "ap-south-1"


def test_environment_overrides_aws_files(s3, tmp_path, monkeypatch):
    clear_aws_environment(monkeypatch)
    write_aws_files(
        monkeypatch,
        tmp_path,
        "[default]\n"
        "aws_access_key_id=file-key\n"
        "aws_secret_access_key=file-secret\n",
        "[default]\nregion=eu-central-1\n",
    )
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "env-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "env-secret")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "env-token")
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    credentials = s3.AWSCredentials("/definitely/missing")

    credentials.get_credentials()

    assert credentials.access_key == "env-key"
    assert credentials.secret_key == "env-secret"
    assert credentials.token == "env-token"
    assert credentials.default_region == "us-west-2"


def test_missing_aws_profile_falls_back_to_imds(s3, tmp_path, monkeypatch):
    clear_aws_environment(monkeypatch)
    write_aws_files(
        monkeypatch,
        tmp_path,
        "[default]\n"
        "aws_access_key_id=file-key\n"
        "aws_secret_access_key=file-secret\n",
        "[default]\nregion=eu-central-1\n",
    )
    monkeypatch.setenv("AWS_PROFILE", "missing")
    credentials = s3.AWSCredentials("/definitely/missing")
    get_role = Mock()

    def set_role():
        credentials.iamrole = "apt-role"

    get_role.side_effect = set_role
    request_json = Mock(
        side_effect=[
            {"region": "metadata-region"},
            {
                "AccessKeyId": "role-key",
                "SecretAccessKey": "role-secret",
                "Token": "role-token",
            },
        ]
    )
    monkeypatch.setattr(credentials, "_AWSCredentials__get_role", get_role)
    monkeypatch.setattr(
        credentials, "_AWSCredentials__request_json", request_json
    )

    credentials.get_credentials()

    assert credentials.access_key == "role-key"
    assert credentials.secret_key == "role-secret"
    assert credentials.token == "role-token"
    assert credentials.default_region == "metadata-region"
    get_role.assert_called_once_with()


@pytest.mark.parametrize(
    "credential_entry",
    [
        "aws_access_key_id=file-key\n",
        "aws_secret_access_key=file-secret\n",
    ],
)
def test_incomplete_aws_credentials_fall_back_to_imds(
    s3, tmp_path, monkeypatch, credential_entry
):
    clear_aws_environment(monkeypatch)
    write_aws_files(
        monkeypatch, tmp_path, f"[default]\n{credential_entry}", ""
    )
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    credentials = s3.AWSCredentials("/definitely/missing")
    get_role = Mock()

    def set_role():
        credentials.iamrole = "apt-role"

    get_role.side_effect = set_role
    request_json = Mock(
        return_value={
            "AccessKeyId": "role-key",
            "SecretAccessKey": "role-secret",
            "Token": "role-token",
        }
    )
    monkeypatch.setattr(credentials, "_AWSCredentials__get_role", get_role)
    monkeypatch.setattr(
        credentials, "_AWSCredentials__request_json", request_json
    )

    credentials.get_credentials()

    assert credentials.access_key == "role-key"
    assert credentials.secret_key == "role-secret"
    get_role.assert_called_once_with()


@pytest.mark.parametrize(
    "credentials_text, message",
    [
        (
            "aws_access_key_id=\naws_secret_access_key=secret\n",
            "AccessKeyId required",
        ),
        (
            "aws_access_key_id=key\naws_secret_access_key=\n",
            "SecretAccessKey required",
        ),
    ],
)
def test_aws_file_rejects_empty_credentials(
    s3, tmp_path, monkeypatch, credentials_text, message
):
    clear_aws_environment(monkeypatch)
    write_aws_files(
        monkeypatch, tmp_path, f"[default]\n{credentials_text}", ""
    )
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    credentials = s3.AWSCredentials("/definitely/missing")

    with pytest.raises(Exception, match=message):
        credentials.get_credentials()


@pytest.mark.parametrize("file_kind", ["credentials", "config"])
def test_malformed_aws_file_fails_without_exposing_contents(
    s3, tmp_path, monkeypatch, file_kind
):
    clear_aws_environment(monkeypatch)
    valid_credentials = (
        "[default]\n"
        "aws_access_key_id=file-key\n"
        "aws_secret_access_key=file-secret\n"
    )
    write_aws_files(
        monkeypatch,
        tmp_path,
        valid_credentials if file_kind == "config" else "not INI top-secret\n",
        "[default]\nregion=eu-central-1\n"
        if file_kind == "credentials"
        else "not INI top-secret\n",
    )
    if file_kind == "credentials":
        monkeypatch.setenv("AWS_REGION", "eu-west-1")
    else:
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "env-key")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "env-secret")
    credentials = s3.AWSCredentials("/definitely/missing")

    with pytest.raises(Exception, match="Unable to parse AWS file") as raised:
        credentials.get_credentials()

    formatted_exception = "".join(
        traceback.format_exception(
            raised.type, raised.value, raised.value.__traceback__
        )
    )
    assert "top-secret" not in formatted_exception


def test_aws_file_read_error_is_reported(s3, tmp_path, monkeypatch):
    clear_aws_environment(monkeypatch)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path))
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    credentials = s3.AWSCredentials("/definitely/missing")

    with pytest.raises(Exception, match="Unable to read AWS file"):
        credentials.get_credentials()


def test_empty_aws_file_region_falls_back_to_metadata(
    s3, tmp_path, monkeypatch
):
    clear_aws_environment(monkeypatch)
    write_aws_files(
        monkeypatch,
        tmp_path,
        "[default]\n"
        "aws_access_key_id=file-key\n"
        "aws_secret_access_key=file-secret\n",
        "[default]\nregion=\n",
    )
    credentials = s3.AWSCredentials("/definitely/missing")
    request_json = Mock(return_value={"region": "metadata-region"})
    monkeypatch.setattr(
        credentials, "_AWSCredentials__request_json", request_json
    )

    credentials.get_credentials()

    assert credentials.default_region == "metadata-region"
    request_json.assert_called_once_with(credentials.instance_metadata)


def test_get_credentials_loads_region_from_metadata(s3, monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "env-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "env-secret")
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
    monkeypatch.delenv("AWS_REGION", raising=False)
    credentials = s3.AWSCredentials("/definitely/missing")
    request_json = Mock(return_value={"region": "metadata-region"})
    monkeypatch.setattr(
        credentials, "_AWSCredentials__request_json", request_json
    )

    credentials.get_credentials()

    assert credentials.default_region == "metadata-region"
    assert credentials.token is None


def test_get_credentials_loads_role_credentials(s3, monkeypatch):
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    credentials = s3.AWSCredentials("/definitely/missing")
    get_role = Mock()

    def set_role():
        credentials.iamrole = "apt-role"

    get_role.side_effect = set_role
    request_json = Mock(
        return_value={
            "AccessKeyId": "role-key",
            "SecretAccessKey": "role-secret",
            "Token": "role-token",
        }
    )
    monkeypatch.setattr(credentials, "_AWSCredentials__get_role", get_role)
    monkeypatch.setattr(
        credentials, "_AWSCredentials__request_json", request_json
    )

    credentials.get_credentials()

    get_role.assert_called_once_with()
    request_json.assert_called_once_with(
        credentials.credentials_metadata + "apt-role"
    )
    assert credentials.access_key == "role-key"
    assert credentials.secret_key == "role-secret"
    assert credentials.token == "role-token"


@pytest.mark.parametrize(
    "contents, message",
    [
        (
            "Region=eu-west-1\nAccessKeyId=''\nSecretAccessKey=secret\n",
            "AccessKeyId required",
        ),
        (
            "Region=eu-west-1\nAccessKeyId=key\nSecretAccessKey=''\n",
            "SecretAccessKey required",
        ),
    ],
)
def test_get_credentials_validates_required_values(
    s3, tmp_path, monkeypatch, contents, message
):
    config = tmp_path / "s3auth.conf"
    config.write_text(contents)
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    credentials = s3.AWSCredentials(str(config))

    with pytest.raises(Exception, match=message):
        credentials.get_credentials()


def test_signature_key_uses_aws_hmac_chain(credentials):
    date = "20260101"

    result = credentials.getSignatureKey(date, "s3", "eu-west-1")

    date_key = hmac.new(
        b"AWS4secret-key", date.encode(), hashlib.sha256
    ).digest()
    region_key = hmac.new(date_key, b"eu-west-1", hashlib.sha256).digest()
    service_key = hmac.new(region_key, b"s3", hashlib.sha256).digest()
    expected = hmac.new(service_key, b"aws4_request", hashlib.sha256).digest()
    assert result == expected


def s3_module(credentials):
    return MODULE
