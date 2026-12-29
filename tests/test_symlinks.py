import stat
from unittest.mock import Mock, call

import pytest
from conftest import FakeResponse

LINK_MODE = str(stat.S_IFLNK | 0o777)
FILE_MODE = str(stat.S_IFREG | 0o644)


def link(target, code=200):
    return FakeResponse(
        code=code, body=target, headers={"x-amz-meta-mode": LINK_MODE}
    )


def follow(credentials, monkeypatch, *responses):
    uriopen = Mock(side_effect=responses)
    monkeypatch.setattr(credentials, "_uriopen", uriopen)
    return uriopen


@pytest.mark.parametrize(
    "response",
    [
        FakeResponse(),
        FakeResponse(headers={"x-amz-meta-mode": FILE_MODE}),
        FakeResponse(headers={"x-amz-meta-mode": "invalid"}),
        FakeResponse(code=404, headers={"x-amz-meta-mode": LINK_MODE}),
    ],
)
def test_uriopen_returns_objects_that_are_not_symlinks(
    credentials, monkeypatch, response
):
    uriopen = follow(credentials, monkeypatch, response)

    assert credentials.uriopen("s3://bucket/key", 10, 1234) is response
    uriopen.assert_called_once_with("s3://bucket/key", 10, 1234)
    assert not response.closed


def test_uriopen_follows_relative_symlink(credentials, monkeypatch):
    symlink = link(b"../../pool/main/Release")
    response = FakeResponse(body=b"data")
    uriopen = follow(credentials, monkeypatch, symlink, response)

    result = credentials.uriopen("s3://bucket/dists/stable/Release", 10, 1234)

    assert result is response
    assert uriopen.call_args_list == [
        call("s3://bucket/dists/stable/Release", 10, 1234),
        call("s3://bucket/pool/main/Release", 10, 1234),
    ]
    assert symlink.closed


def test_uriopen_follows_chained_symlinks(credentials, monkeypatch):
    response = FakeResponse()
    uriopen = follow(
        credentials, monkeypatch, link(b"b"), link(b"c"), response
    )

    assert credentials.uriopen("s3://bucket/dir/a") is response
    assert [c.args[0] for c in uriopen.call_args_list] == [
        "s3://bucket/dir/a",
        "s3://bucket/dir/b",
        "s3://bucket/dir/c",
    ]


@pytest.mark.parametrize(
    "root, target",
    [
        ("/mnt/s3", b"/mnt/s3/pool/x.deb"),
        ("/mnt/s3/", b"/mnt/s3/pool/x.deb"),
        ("/", b"/pool/x.deb"),
    ],
)
def test_uriopen_maps_absolute_symlink_below_symlink_root(
    credentials, monkeypatch, root, target
):
    credentials.symlink_root = root
    response = FakeResponse()
    uriopen = follow(credentials, monkeypatch, link(target), response)

    assert credentials.uriopen("s3://bucket/dists/x.deb") is response
    assert uriopen.call_args.args[0] == "s3://bucket/pool/x.deb"


@pytest.mark.parametrize(
    "root, target",
    [
        (None, b"/mnt/s3/pool/x.deb"),
        ("", b"/mnt/s3/pool/x.deb"),
        ("/mnt/s3", b"/etc/passwd"),
        ("/mnt/s3", b"/mnt/s3-other/x.deb"),
    ],
)
def test_uriopen_rejects_absolute_symlink_outside_symlink_root(
    credentials, monkeypatch, root, target
):
    credentials.symlink_root = root
    symlink = link(target)
    follow(credentials, monkeypatch, symlink)

    with pytest.raises(Exception, match="points outside SymlinkRoot"):
        credentials.uriopen("s3://bucket/dists/x.deb")
    assert symlink.closed


def test_uriopen_keeps_relative_symlink_inside_bucket(
    credentials, monkeypatch
):
    uriopen = follow(
        credentials, monkeypatch, link(b"../../../../etc"), FakeResponse()
    )

    credentials.uriopen("s3://bucket/dists/Release")

    assert uriopen.call_args.args[0] == "s3://bucket/etc"


def test_uriopen_rereads_partially_requested_symlink(credentials, monkeypatch):
    partial = link(b"rget", code=206)
    full = link(b"target")
    response = FakeResponse(code=206)
    uriopen = follow(credentials, monkeypatch, partial, full, response)

    result = credentials.uriopen("s3://bucket/dir/link", 2, 1234)

    assert result is response
    assert uriopen.call_args_list == [
        call("s3://bucket/dir/link", 2, 1234),
        call("s3://bucket/dir/link"),
        call("s3://bucket/dir/target", 2, 1234),
    ]
    assert partial.closed
    assert full.closed


def test_uriopen_reports_failed_symlink_reread(credentials, monkeypatch):
    failed = FakeResponse(code=500, msg="Internal Error")
    follow(credentials, monkeypatch, link(b"target", code=206), failed)

    with pytest.raises(
        Exception,
        match="Failed to read symlink s3://bucket/link: 500 Internal Error",
    ):
        credentials.uriopen("s3://bucket/link", 2)
    assert failed.closed


def test_uriopen_rejects_too_long_symlink_target(s3, credentials, monkeypatch):
    symlink = link(b"a" * (s3.SYMLINK_MAX_SIZE + 1))
    follow(credentials, monkeypatch, symlink)

    with pytest.raises(Exception, match="Symlink target too long"):
        credentials.uriopen("s3://bucket/link")
    assert symlink.closed


def test_uriopen_limits_symlink_depth(s3, credentials, monkeypatch):
    uriopen = follow(
        credentials,
        monkeypatch,
        *[link(b"link") for _ in range(s3.MAX_SYMLINKS + 1)],
    )

    with pytest.raises(
        Exception, match="Too many levels of symbolic links for s3://bucket/"
    ):
        credentials.uriopen("s3://bucket/link")
    assert uriopen.call_count == s3.MAX_SYMLINKS + 1
