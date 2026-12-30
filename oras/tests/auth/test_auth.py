import json
from types import SimpleNamespace
from unittest.mock import Mock

import boto3
import pytest

import oras.auth.utils as auth_utils
import oras.client
import oras.utils
from oras.auth.basic import BasicAuth
from oras.auth.ecr import EcrAuth
from oras.auth.token import TokenAuth
from oras.logger import logger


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


def test_logout_removes_credentials_from_docker_config(tmp_path, monkeypatch):
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "auths": {
                    "localhost:5000": {"auth": "dXNlcjpwYXNz"},
                    "other.example.com": {"auth": "b3RoZXI6cGFzcw=="},
                }
            }
        )
    )
    monkeypatch.setattr(
        oras.utils, "find_docker_config", lambda exists=True: str(config_path)
    )

    auth = BasicAuth()
    auth._auth_config = auth_utils.load_configs()
    auth.logout("localhost:5000")

    assert "localhost:5000" not in auth._auth_config["auths"]
    saved = json.loads(config_path.read_text())
    assert saved["auths"] == {"other.example.com": {"auth": "b3RoZXI6cGFzcw=="}}


def test_logout_without_loaded_configs_still_updates_docker_config(
    tmp_path, monkeypatch
):
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"auths": {"127.0.0.1:5000": {"auth": "x"}}}))
    monkeypatch.setattr(
        oras.utils, "find_docker_config", lambda exists=True: str(config_path)
    )

    BasicAuth().logout("localhost:5000")

    assert json.loads(config_path.read_text())["auths"] == {}


def test_logout_explicit_config_leaves_default_untouched(tmp_path, monkeypatch):
    default_path = tmp_path / "default.json"
    custom_path = tmp_path / "custom.json"
    default_contents = json.dumps({"auths": {"localhost:5000": {"auth": "default"}}})
    default_path.write_text(default_contents)
    custom_path.write_text(
        json.dumps(
            {
                "auths": {
                    "localhost:5000": {"auth": "custom"},
                    "127.0.0.1:5000": {"auth": "alias"},
                    "other.example.com": {"auth": "other"},
                }
            }
        )
    )
    find_default = Mock(return_value=str(default_path))
    monkeypatch.setattr(oras.utils, "find_docker_config", find_default)

    client = oras.client.OrasClient(auth_backend="basic")
    client.logout("localhost:5000", config_path=str(custom_path))

    assert default_path.read_text() == default_contents
    find_default.assert_not_called()
    assert json.loads(custom_path.read_text())["auths"] == {
        "other.example.com": {"auth": "other"}
    }


def test_logout_missing_explicit_config_does_not_use_default(tmp_path, monkeypatch):
    default_path = tmp_path / "default.json"
    default_contents = json.dumps({"auths": {"localhost:5000": {"auth": "default"}}})
    default_path.write_text(default_contents)
    find_default = Mock(return_value=str(default_path))
    monkeypatch.setattr(oras.utils, "find_docker_config", find_default)

    missing_path = tmp_path / "missing.json"
    BasicAuth().logout("localhost:5000", config_path=str(missing_path))

    assert default_path.read_text() == default_contents
    assert not missing_path.exists()
    find_default.assert_not_called()


@pytest.mark.parametrize(
    "store_config",
    [
        {"credsStore": "test-store"},
        {"credHelpers": {"localhost:5000": "test-helper"}},
        {"credHelpers": {"127.0.0.1:5000": "test-helper"}},
    ],
)
@pytest.mark.parametrize("with_inline_auth", [False, True])
@pytest.mark.parametrize("explicit_config", [False, True])
def test_logout_warns_when_external_credentials_are_not_removed(
    tmp_path, monkeypatch, store_config, with_inline_auth, explicit_config
):
    config_path = tmp_path / "config.json"
    auths = {"localhost:5000": {"auth": "synthetic"}} if with_inline_auth else {}
    config_path.write_text(json.dumps({"auths": auths, **store_config}))
    warning, info = Mock(), Mock()
    monkeypatch.setattr(logger, "warning", warning)
    monkeypatch.setattr(logger, "info", info)
    # The credential helper must not be invoked as part of this limited fix.
    helper = Mock(side_effect=AssertionError("unexpected credential helper call"))
    monkeypatch.setattr("oras.auth.base.subprocess.run", helper)
    find_default = Mock(return_value=str(config_path))
    monkeypatch.setattr(oras.utils, "find_docker_config", find_default)
    auth = BasicAuth()
    auth._auth_config = {"auths": auths.copy()}
    if explicit_config:
        auth.logout("localhost:5000", config_path=str(config_path))
        find_default.assert_not_called()
    else:
        auth.logout("localhost:5000")
        find_default.assert_called_once()

    warning.assert_called_once()
    assert "credential" in warning.call_args[0][0].lower()
    assert "localhost:5000" in warning.call_args[0][0]
    info.assert_not_called()
    helper.assert_not_called()
    assert json.loads(config_path.read_text()) == {"auths": {}, **store_config}


def test_logout_unrelated_helper_does_not_block_success(tmp_path, monkeypatch):
    config_path = tmp_path / "config.json"
    helpers = {"other.example.com": "test-helper"}
    config_path.write_text(
        json.dumps({"auths": {"localhost:5000": {"auth": "x"}}, "credHelpers": helpers})
    )
    warning, info = Mock(), Mock()
    monkeypatch.setattr(logger, "warning", warning)
    monkeypatch.setattr(logger, "info", info)
    BasicAuth().logout("localhost:5000", config_path=str(config_path))

    assert json.loads(config_path.read_text()) == {"auths": {}, "credHelpers": helpers}
    warning.assert_not_called()
    info.assert_called_once_with("You have successfully logged out of localhost:5000")
