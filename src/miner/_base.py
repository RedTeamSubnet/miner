from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from typing import Any

import bittensor as bt
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
import requests


class CoreApiClient:
    def __init__(
        self,
        base_url: str,
        wallet: bt.Wallet,
        *,
        timeout: float = 10.0,
        session: requests.Session | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.wallet = wallet
        self.timeout = timeout
        self.session = session or requests.Session()
        self._access_token: str | None = None

    @staticmethod
    def _data(payload: Any) -> Any:
        if isinstance(payload, dict) and "data" in payload:
            return payload["data"]
        return payload

    def authenticate(self) -> None:
        hotkey = self.wallet.hotkey.ss58_address
        challenge_response = self.session.post(
            f"{self.base_url}/auth/wallet/challenge",
            json={"ss58_address": hotkey},
            timeout=self.timeout,
        )
        challenge_response.raise_for_status()
        challenge = self._data(challenge_response.json())
        nonce = challenge.get("nonce") if isinstance(challenge, dict) else None
        if not isinstance(nonce, str):
            raise ValueError("Core API wallet challenge did not contain a nonce")

        signature = self.wallet.hotkey.sign(nonce.encode()).hex()
        verify_response = self.session.post(
            f"{self.base_url}/auth/wallet/verify",
            json={
                "nonce": nonce,
                "signature": signature,
                "ss58_address": hotkey,
            },
            timeout=self.timeout,
        )
        verify_response.raise_for_status()
        tokens = self._data(verify_response.json())
        if not isinstance(tokens, dict) or not isinstance(
            tokens.get("access_token"), str
        ):
            raise ValueError("Core API wallet verification returned no access token")
        self._access_token = tokens["access_token"]

    def _request(
        self, method: str, path: str, *, retry_auth: bool = True, **kwargs: Any
    ) -> dict[str, Any]:
        if self._access_token is None:
            self.authenticate()
        headers = dict(kwargs.pop("headers", {}))
        headers["Authorization"] = f"Bearer {self._access_token}"
        response = self.session.request(
            method,
            f"{self.base_url}{path}",
            headers=headers,
            timeout=self.timeout,
            **kwargs,
        )
        if response.status_code == 401 and retry_auth:
            self._access_token = None
            self.authenticate()
            return self._request(method, path, retry_auth=False, **kwargs)
        response.raise_for_status()
        result = self._data(response.json())
        if not isinstance(result, dict):
            raise ValueError(f"Core API returned invalid data for {path}")
        return result

    def upsert_registry(self, username: str, pat: str) -> dict[str, Any]:
        response = self.session.get(
            f"{self.base_url}/miner-docker-registries/encryption-public-key",
            timeout=self.timeout,
        )
        response.raise_for_status()
        try:
            public_key = serialization.load_pem_public_key(response.content)
        except ValueError as err:
            raise ValueError(
                "Core API returned an invalid registry public key"
            ) from err
        if not isinstance(public_key, rsa.RSAPublicKey):
            raise ValueError("Core API registry public key is not RSA")
        ciphertext = public_key.encrypt(
            pat.encode(),
            padding.OAEP(
                mgf=padding.MGF1(algorithm=hashes.SHA256()),
                algorithm=hashes.SHA256(),
                label=None,
            ),
        )
        return self._request(
            "PUT",
            "/miner-docker-registries/me",
            json={
                "registry_url": "https://registry-1.docker.io",
                "username": username,
                "encrypted_pat": base64.b64encode(ciphertext).decode(),
            },
        )

    def submit_commit(
        self, challenge_name: str, cipher_commit: str, plain_commit: str
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/commits/submit",
            json={
                "challenge_name": challenge_name,
                "cipher_commit": cipher_commit,
                "plain_commit": plain_commit,
            },
        )


class SubmissionStore:
    """Local submission state. `path` is the state file itself."""

    def __init__(self, path: str):
        self.path = Path(path)
        self.entries: dict[str, dict[str, Any]] = {}
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except ValueError as err:
            raise self._invalid(f"not valid JSON ({err})") from err
        if not isinstance(payload, dict):
            raise self._invalid(f"expected a JSON object, got {type(payload).__name__}")
        if not isinstance(payload.get("submissions"), dict):
            raise self._invalid("'submissions' is missing or not an object")
        self.entries = payload["submissions"]

    def _invalid(self, reason: str) -> ValueError:
        return ValueError(
            f"Invalid submission state file {self.path}: {reason}. Repair the file, or "
            "delete it to submit all active commits again."
        )

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Replaced in one step, so that a crash cannot leave a half-written file.
        temporary = self.path.with_name(f"{self.path.name}.tmp")
        # State holds plain commits: owner-only, also when the file already exists.
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.chmod(temporary, 0o600)
            json.dump({"submissions": self.entries}, f, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, self.path)


__all__ = ["CoreApiClient", "SubmissionStore"]
