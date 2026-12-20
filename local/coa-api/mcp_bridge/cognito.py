"""Cognito ID tokens for the configured local user (USER_PASSWORD_AUTH), refreshed before expiry."""

from __future__ import annotations

import base64
import json
import os
import threading
import time

import boto3


class CognitoTokenProvider:
    """ID tokens of COA_MCP_USER for one app client (its id is the token's audience)."""

    def __init__(self, client_id: str) -> None:
        self._client_id = client_id
        self._idp = boto3.client("cognito-idp")
        self._lock = threading.Lock()
        self._token = ""
        self._exp = 0.0

    def get_id_token(self) -> str:
        with self._lock:
            if time.time() > self._exp - 120:
                result = self._idp.initiate_auth(
                    ClientId=self._client_id,
                    AuthFlow="USER_PASSWORD_AUTH",
                    AuthParameters={"USERNAME": os.environ["COA_MCP_USER"], "PASSWORD": os.environ["COA_MCP_PASSWORD"]},
                )["AuthenticationResult"]
                self._token = result["IdToken"]
                payload = self._token.split(".")[1]
                self._exp = float(json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["exp"])
            return self._token
