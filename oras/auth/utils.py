__author__ = "Vanessa Sochat"
__copyright__ = "Copyright The ORAS Authors."
__license__ = "Apache-2.0"

import base64
import os
import re
from typing import List, Optional

import oras.utils
from oras.logger import logger


def load_configs(configs: Optional[List[str]] = None):
    """
    Load one or more configs with credentials from the filesystem.

    :param configs: list of configuration paths to load, defaults to None
    :type configs: optional list
    """
    configs = configs or []
    default_config = oras.utils.find_docker_config()

    # Add the default docker config
    if default_config:
        configs.append(default_config)
    configs = set(configs)  # type: ignore

    # Load configs
    auths = {}
    creds_store = None
    cred_helpers = {}
    for config in configs:
        if not os.path.exists(config):
            logger.warning(f"{config} does not exist.")
            continue
        cfg = oras.utils.read_json(config)
        auths.update(cfg.get("auths", {}))
        creds_store = cfg.get("credsStore")
        cred_helpers.update(cfg.get("credHelpers", {}))

    return {
        "auths": auths,
        "credsStore": creds_store,
        "credHelpers": cred_helpers,
    }


def get_basic_auth(username: str, password: str):
    """
    Prepare basic auth from a username and password.

    :param username: the user account name
    :type username: str
    :param password: the user account password
    :type password: str
    """
    auth_str = "%s:%s" % (username, password)
    return base64.b64encode(auth_str.encode("utf-8")).decode("utf-8")


class authHeader:
    def __init__(self, lookup: dict):
        """
        Given a dictionary of values, match them to class attributes

        :param lookup : dictionary of key,value pairs to parse into auth header
        :type lookup: dict
        """
        self.service: Optional[str] = None
        self.realm: Optional[str] = None
        self.scope: Optional[str] = None
        for key, value in lookup.items():
            key_lower = key.lower()
            if key_lower in ["realm", "service", "scope"]:
                setattr(self, key_lower, value)

    def __repr__(self):
        return f"authHeader(lookup={{'service': {repr(self.service)}, 'realm': {repr(self.realm)}, 'scope': {repr(self.scope)}}})"


_AUTH_PARAM_RE = re.compile(
    r'([!#$%&\'*+\-.^_`|~0-9A-Za-z]+)\s*=\s*(?:"((?:\\.|[^"\\])*)"|([^,\s]+))'
)


def parse_auth_header(authHeaderRaw: str) -> authHeader:
    """
    Parse authentication header into pieces per RFC 9110 Section 11.2.

    :param authHeaderRaw: raw Www-Authenticate header value
    :type authHeaderRaw: str
    """
    lookup = {}
    for match in _AUTH_PARAM_RE.finditer(authHeaderRaw):
        key = match.group(1).lower()
        quoted = match.group(2)
        if quoted is not None:
            value = re.sub(r"\\(.)", r"\1", quoted)
        else:
            value = match.group(3)
        lookup[key] = value
    return authHeader(lookup)
