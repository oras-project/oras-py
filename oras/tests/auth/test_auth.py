import json
import logging
import subprocess
from types import SimpleNamespace

import boto3
import pytest

import oras.auth.base
import oras.auth.utils as auth_utils
import oras.container
import oras.utils
from oras.auth.ecr import EcrAuth
from oras.auth.token import TokenAuth


class DummyResponse:
    """Bare-minimum imitation of requests.Response for testing."""

    def __init__(self, headers):
        self.headers = headers


def test_no_auth_header(monkeypatch):
    auth = EcrAuth()
    original = DummyResponse(headers={})

    out_headers, retry = auth.authenticate_request(original, {})

    assert retry is False
    assert out_headers == {}
    assert auth._tokens == {}


def test_fallback_to_super(monkeypatch):
    monkeypatch.setattr(
        auth_utils,
        "parse_auth_header",
        lambda _: SimpleNamespace(service="not-ecr", realm="https://foo/"),
    )

    called = {}

    def fake_super(self, original, headers, refresh):
        called["yes"] = True
        return {}, True

    monkeypatch.setattr(TokenAuth, "authenticate_request", fake_super)

    auth = EcrAuth()
    resp = DummyResponse({"Www-Authenticate": 'Bearer realm="https://foo/"'})
    result = auth.authenticate_request(resp, {})

    assert called == {"yes": True}
    assert result == ({}, True)


def test_ecr_token_flow(monkeypatch):
    region = "eu-west-1"
    account = "123456789012"
    realm = f"https://{account}.dkr.ecr.{region}.amazonaws.com/"
    ww_auth = f'Bearer realm="{realm}",service="ecr.amazonaws.com"'

    monkeypatch.setattr(
        auth_utils,
        "parse_auth_header",
        lambda _: SimpleNamespace(service="ecr.amazonaws.com", realm=realm),
    )

    tokens_given = []

    def fake_boto3_client(service, region_name):
        assert service == "ecr"
        assert region_name == region

        token = f"token{len(tokens_given)+1}"
        tokens_given.append(token)

        class FakeEcr:
            def get_authorization_token(self):
                return {"authorizationData": [{"authorizationToken": token}]}

        return FakeEcr()

    monkeypatch.setattr(boto3, "client", fake_boto3_client)

    auth = EcrAuth()
    resp = DummyResponse({"Www-Authenticate": ww_auth})

    # 1st call – always triggers AWS client
    hdrs1, retry1 = auth.authenticate_request(resp, {})
    assert retry1 is True
    assert hdrs1["Authorization"] == "Basic token1"
    assert tokens_given == ["token1"]

    # 2nd call
    hdrs2, retry2 = auth.authenticate_request(resp, {}, refresh=False)

    assert len(tokens_given) == 1
    assert hdrs2["Authorization"] == "Basic token1"

    # 3rd call
    hdrs3, retry3 = auth.authenticate_request(resp, {}, refresh=True)

    assert len(tokens_given) == 2
    assert hdrs3["Authorization"] == "Basic token2"

    # Cache should contain the most recent token for the realm
    assert auth._tokens[realm] == "token2"


@pytest.fixture
def no_default_docker_config(monkeypatch):
    # load_configs always adds ~/.docker/config.json; keep this machine's out of the tests.
    monkeypatch.setattr(oras.utils, "find_docker_config", lambda *args, **kwargs: None)


def write_docker_config(tmp_path, config):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    return str(path)


def fake_credential_helper(
    monkeypatch, store, binary="docker-credential-secretservice"
):
    """
    Stand in for docker-credential-* binaries. store maps a server to its
    credentials, for binary, or maps (binary, server) to credentials.
    """
    queried = []

    def run(args, input, **kwargs):
        server = input.decode()
        queried.append(server)
        creds = store.get((args[0], server)) or (
            args[0] == binary and store.get(server)
        )
        if not creds:
            raise subprocess.CalledProcessError(
                1, args, output=b"credentials not found in native keychain", stderr=b""
            )
        username, secret = creds
        payload = json.dumps(
            {"ServerURL": server, "Username": username, "Secret": secret}
        )
        return SimpleNamespace(stdout=payload.encode())

    monkeypatch.setattr(oras.auth.base.subprocess, "run", run)
    return queried


@pytest.mark.parametrize(
    "name",
    [
        "docker.io/library/busybox",
        "busybox",
        "index.docker.io/library/busybox",
        "registry-1.docker.io/library/busybox",
        "Docker.io/library/busybox",
    ],
)
def test_creds_store_uses_docker_hub_key(
    monkeypatch, tmp_path, name, no_default_docker_config
):
    # docker login stores Docker Hub credentials under https://index.docker.io/v1/
    queried = fake_credential_helper(
        monkeypatch, {"https://index.docker.io/v1/": ("hubuser", "hubsecret")}
    )
    config = write_docker_config(
        tmp_path,
        {"auths": {"https://index.docker.io/v1/": {}}, "credsStore": "secretservice"},
    )

    auth = TokenAuth()
    auth.load_configs(oras.container.Container(name), configs=[config])

    assert getattr(auth, "_basic_auth", None) == auth_utils.get_basic_auth(
        "hubuser", "hubsecret"
    )
    assert queried[0] == "https://index.docker.io/v1/"


def test_inline_auth_uses_docker_hub_key(tmp_path, no_default_docker_config):
    basic = auth_utils.get_basic_auth("hubuser", "hubsecret")
    config = write_docker_config(
        tmp_path, {"auths": {"https://index.docker.io/v1/": {"auth": basic}}}
    )

    auth = TokenAuth()
    auth.load_configs(
        oras.container.Container("docker.io/library/busybox"), configs=[config]
    )

    assert getattr(auth, "_basic_auth", None) == basic


def test_creds_store_falls_back_to_docker_hub_hostname(
    monkeypatch, tmp_path, no_default_docker_config
):
    # Credentials stored under the hostname, as some setups did to work around this, still work.
    fake_credential_helper(monkeypatch, {"docker.io": ("hubuser", "hubsecret")})
    config = write_docker_config(tmp_path, {"credsStore": "secretservice"})

    auth = TokenAuth()
    auth.load_configs(
        oras.container.Container("docker.io/library/busybox"), configs=[config]
    )

    assert getattr(auth, "_basic_auth", None) == auth_utils.get_basic_auth(
        "hubuser", "hubsecret"
    )


def test_creds_store_other_registry_uses_hostname(
    monkeypatch, tmp_path, no_default_docker_config
):
    queried = fake_credential_helper(monkeypatch, {"ghcr.io": ("user", "secret")})
    config = write_docker_config(tmp_path, {"credsStore": "secretservice"})

    auth = TokenAuth()
    auth.load_configs(oras.container.Container("ghcr.io/org/repo"), configs=[config])

    assert getattr(auth, "_basic_auth", None) == auth_utils.get_basic_auth(
        "user", "secret"
    )
    assert queried == ["ghcr.io"]


def test_explicit_docker_hub_hostname_beats_creds_store(
    monkeypatch, tmp_path, no_default_docker_config
):
    # An entry for docker.io (as oras-py's login writes it) or a credHelper for
    # it is used before credsStore is asked for the index server URL.
    stale = ("stale", "x")
    fake_credential_helper(
        monkeypatch,
        {
            ("docker-credential-desktop", "https://index.docker.io/v1/"): stale,
            ("docker-credential-pass", "docker.io"): ("helper", "secret"),
        },
    )
    helper = write_docker_config(
        tmp_path, {"credsStore": "desktop", "credHelpers": {"docker.io": "pass"}}
    )
    auth = TokenAuth()
    auth.load_configs(
        oras.container.Container("docker.io/library/busybox"), configs=[helper]
    )
    assert getattr(auth, "_basic_auth", None) == auth_utils.get_basic_auth(
        "helper", "secret"
    )

    inline = auth_utils.get_basic_auth("orasuser", "orassecret")
    (tmp_path / "inline").mkdir()
    config = write_docker_config(
        tmp_path / "inline",
        {"credsStore": "desktop", "auths": {"docker.io": {"auth": inline}}},
    )
    auth = TokenAuth()
    auth.load_configs(
        oras.container.Container("docker.io/library/busybox"), configs=[config]
    )
    assert getattr(auth, "_basic_auth", None) == inline


def test_logout_removes_docker_hub_index_server_entry(
    tmp_path, no_default_docker_config
):
    basic = auth_utils.get_basic_auth("hubuser", "hubsecret")
    config = write_docker_config(
        tmp_path, {"auths": {"https://index.docker.io/v1/": {"auth": basic}}}
    )
    auth = TokenAuth()
    auth.load_configs(
        oras.container.Container("docker.io/library/busybox"), configs=[config]
    )

    auth.logout("docker.io")

    assert "https://index.docker.io/v1/" not in auth._auth_config["auths"]
    assert "docker.io" not in auth._auth_config["auths"]


def test_logout_of_an_entry_without_inline_auth(
    tmp_path, caplog, no_default_docker_config
):
    # With a credsStore, docker login leaves an empty entry in auths. Removing
    # it doesn't log anyone out of the store, so don't say it did.
    config = write_docker_config(
        tmp_path, {"auths": {"https://index.docker.io/v1/": {}}}
    )
    auth = TokenAuth()
    auth.load_configs(
        oras.container.Container("docker.io/library/busybox"), configs=[config]
    )

    with caplog.at_level(logging.INFO):
        auth.logout("docker.io")

    assert "https://index.docker.io/v1/" not in auth._auth_config["auths"]
    assert any("not logged in" in r.getMessage() for r in caplog.records)


def test_docker_hub_hostname_entry_beats_index_server_entry(
    tmp_path, no_default_docker_config
):
    # oras-py's login writes docker.io; an older docker login wrote the index server URL.
    old = auth_utils.get_basic_auth("old", "x")
    new = auth_utils.get_basic_auth("new", "y")
    config = write_docker_config(
        tmp_path,
        {
            "auths": {
                "https://index.docker.io/v1/": {"auth": old},
                "docker.io": {"auth": new},
            }
        },
    )
    auth = TokenAuth()
    auth.load_configs(
        oras.container.Container("docker.io/library/busybox"), configs=[config]
    )

    assert getattr(auth, "_basic_auth", None) == new


@pytest.mark.parametrize(
    "name", ["index.docker.io/library/busybox", "Registry-1.Docker.io/library/busybox"]
)
def test_docker_hub_aliases_find_the_docker_io_entry(
    tmp_path, name, no_default_docker_config
):
    basic = auth_utils.get_basic_auth("orasuser", "orassecret")
    config = write_docker_config(tmp_path, {"auths": {"docker.io": {"auth": basic}}})
    auth = TokenAuth()
    auth.load_configs(oras.container.Container(name), configs=[config])

    assert getattr(auth, "_basic_auth", None) == basic


def test_credentials_not_found_is_not_a_warning(
    monkeypatch, tmp_path, caplog, no_default_docker_config
):
    fake_credential_helper(monkeypatch, {})
    config = write_docker_config(tmp_path, {"credsStore": "secretservice"})

    with caplog.at_level(logging.DEBUG):
        auth = TokenAuth()
        auth.load_configs(
            oras.container.Container("docker.io/library/busybox"), configs=[config]
        )

    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("credentials not found" in r.getMessage() for r in caplog.records)
