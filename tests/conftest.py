"""Shared fixtures and in-memory stand-ins for everything the miner talks to.

HTTP is intercepted below ``requests``, so the real client code (URLs, headers,
payloads, error handling) runs in the tests. No network access is needed.

    FakeCoreApi     rest-core-api: wallet auth, registry upsert, commit submit
    FakeDockerHub   Docker Hub login and registry
    FakeHttp        routes each request to one of the above by base URL
    FakeChain       bittensor wallet and subtensor
"""

from __future__ import annotations

import base64
import json
import logging
import os
import socket
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, cast

import bittensor as bt
import pytest
import requests
import yaml
from bittensor.sp_core import Keypair
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from requests.adapters import HTTPAdapter

from miner import _core
from miner._core import Miner

logger = logging.getLogger(__name__)

CORE_URL = "https://core.example/api/v1"
PAT = "dummy-docker-pat"
# Well-known public development account, not a real wallet.
HOTKEY = Keypair.create_from_uri("//Alice")


def commit_for(challenge: str, digest: str = "a", repo: str = "alice/repo") -> str:
    return f"{challenge}---{repo}@sha256:{digest * 64}"


@pytest.fixture(scope="session", autouse=True)
def setup_and_teardown():
    # Equivalent of setUp
    logger.info("Setting up...")

    yield  # This is where the testing happens!

    # Equivalent of tearDown
    logger.info("Tearing down!")


@pytest.fixture(autouse=True)
def network_attempts(monkeypatch) -> Iterator[list[str]]:
    """Block sockets. Also fail at teardown, as the miner catches network errors."""
    attempts: list[str] = []

    def blocked(name: str) -> Callable[..., Any]:
        def _blocked(*args: Any, **_kwargs: Any) -> Any:
            target = args[1:] if name.startswith("connect") else args
            attempts.append(f"{name}{target}")
            raise OSError(f"Real network access is blocked in tests: {name}{target}")

        return _blocked

    monkeypatch.setattr(socket.socket, "connect", blocked("connect"))
    monkeypatch.setattr(socket.socket, "connect_ex", blocked("connect_ex"))
    monkeypatch.setattr(socket, "create_connection", blocked("create_connection"))
    monkeypatch.setattr(socket, "getaddrinfo", blocked("getaddrinfo"))
    yield attempts
    if attempts:
        pytest.fail(f"Test attempted real network access: {attempts}")


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch, tmp_path) -> None:
    """Hide the developer's ``RT_*`` variables, ``.env`` and home directory."""
    for name in list(os.environ):
        if name.upper().startswith("RT_"):
            monkeypatch.delenv(name)
    workdir = tmp_path / "cwd"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


@dataclass(frozen=True)
class Call:
    """One HTTP request made by the code under test."""

    method: str
    url: str
    path: str
    headers: dict[str, str]
    json: Any
    timeout: Any


@dataclass(frozen=True)
class Reply:
    status: int
    body: Any = None
    headers: tuple[tuple[str, str], ...] = ()


class FakeService:
    """Base service. Tests can queue one-off replies in front of the normal ones."""

    def __init__(self) -> None:
        self.calls: list[Call] = []
        self._queued: dict[tuple[str, str], list[Reply | Exception]] = {}

    def queue(self, method: str, path: str, *replies: Reply | Exception) -> None:
        self._queued.setdefault((method, path), []).extend(replies)

    def calls_to(self, path: str) -> list[Call]:
        return [call for call in self.calls if call.path == path]

    def handle(self, call: Call) -> Reply:
        self.calls.append(call)
        queued = self._queued.get((call.method, call.path))
        if queued:
            reply = queued.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply
        return self.respond(call)

    def respond(self, call: Call) -> Reply:
        raise KeyError(call.path)


def core_error(status: int, message: str) -> Reply:
    """Error in the envelope of rest-core-api's ``BaseResponse``."""
    body = {
        "message": message,
        "data": None,
        "links": {},
        "meta": {},
        "error": {"code": f"{status}_00000"},
    }
    return Reply(status, body)


class FakeCoreApi(FakeService):
    """Small in-memory rest-core-api with the rules the miner depends on."""

    CHALLENGE = "/auth/wallet/challenge"
    VERIFY = "/auth/wallet/verify"
    PUBLIC_KEY = "/miner-docker-registries/encryption-public-key"
    REGISTRY = "/miner-docker-registries/me"
    SUBMIT = "/commits/submit"

    def __init__(self, private_key: rsa.RSAPrivateKey) -> None:
        super().__init__()
        self.private_key = private_key
        self.nonces: set[str] = set()
        self.tokens: set[str] = set()
        self.registry: dict[str, Any] | None = None
        self.commits: list[dict[str, Any]] = []
        self._issued = 0

    def expire_tokens(self) -> None:
        self.tokens.clear()

    def respond(self, call: Call) -> Reply:
        routes: dict[tuple[str, str], Callable[[Call], Reply]] = {
            ("POST", self.CHALLENGE): self._challenge,
            ("POST", self.VERIFY): self._verify,
            ("GET", self.PUBLIC_KEY): self._public_key,
            ("PUT", self.REGISTRY): self._upsert_registry,
            ("POST", self.SUBMIT): self._submit,
        }
        route = routes[(call.method, call.path)]
        if call.path in {self.REGISTRY, self.SUBMIT}:
            scheme, _, token = call.headers.get("Authorization", "").partition(" ")
            if scheme != "Bearer" or token not in self.tokens:
                return core_error(401, "Access token has expired!")
        return route(call)

    def _challenge(self, call: Call) -> Reply:
        if call.json != {"ss58_address": HOTKEY.ss58_address}:
            return core_error(401, "Invalid hotkey address!")
        self._issued += 1
        nonce = f"{self._issued:064d}"
        self.nonces.add(nonce)
        return Reply(
            200, {"id": "wac1", "nonce": nonce, "hotkey_address": HOTKEY.ss58_address}
        )

    def _verify(self, call: Call) -> Reply:
        nonce = call.json["nonce"]
        keypair = Keypair(ss58_address=call.json["ss58_address"])
        signature = bytes.fromhex(call.json["signature"])
        if nonce not in self.nonces or not keypair.verify(nonce.encode(), signature):
            return core_error(401, "Invalid wallet challenge!")
        self.nonces.remove(nonce)
        token = f"jwt-{self._issued}"
        self.tokens.add(token)
        body = {"access_token": token, "expires_in": 900, "scopes": ["commits:submit"]}
        return Reply(200, body)

    def _public_key(self, _call: Call) -> Reply:
        return Reply(200, public_pem(self.private_key))

    def _upsert_registry(self, call: Call) -> Reply:
        created = self.registry is None
        pat = self.private_key.decrypt(
            base64.b64decode(call.json["encrypted_pat"], validate=True),
            padding.OAEP(
                mgf=padding.MGF1(algorithm=hashes.SHA256()),
                algorithm=hashes.SHA256(),
                label=None,
            ),
        ).decode()
        self.registry = {
            "registry_url": call.json["registry_url"],
            "username": call.json["username"],
            "pat": pat,
        }
        data = {"id": "mdr1", "username": call.json["username"], "is_active": True}
        return Reply(201 if created else 200, {"message": "ok", "data": data})

    def _submit(self, call: Call) -> Reply:
        same = [c for c in self.commits if c["cipher"] == call.json["cipher_commit"]]
        if same:
            return self._committed(same[0], created=False)
        commit = {
            "id": f"com{len(self.commits) + 1}",
            "cipher": call.json["cipher_commit"],
            "plain": call.json["plain_commit"],
            "challenge": call.json["challenge_name"],
        }
        self.commits.append(commit)
        return self._committed(commit, created=True)

    @staticmethod
    def _committed(commit: dict[str, Any], *, created: bool) -> Reply:
        data = {
            "id": commit["id"],
            "state": "COMMITTED",
            "committed_at": "2026-01-01T00:00:00+00:00",
            "created": created,
        }
        return Reply(201 if created else 200, {"message": "ok", "data": data})


class FakeDockerHub(FakeService):
    """Docker Hub login (hub.docker.com) and registry (registry-1.docker.io).

    The registry answers 401 to every request without a token, also for public
    repositories; only the token service and Hub API reveal the visibility.
    """

    LOGIN = "/v2/users/login/"

    def __init__(self) -> None:
        super().__init__()
        self.accounts = {"alice": PAT, "bob": PAT}
        self.public_repositories: set[str] = set()

    def respond(self, call: Call) -> Reply:
        if (call.method, call.path) == ("POST", self.LOGIN):
            valid = self.accounts.get(call.json["username"]) == call.json["password"]
            return Reply(200 if valid else 401, {})
        if call.path == "/token":
            return Reply(200, {"token": "anonymous"})  # nosec B105 - dummy token
        name = call.path.removeprefix("/v2/repositories/").strip("/")
        if call.path.startswith("/v2/repositories/"):
            return Reply(200 if name in self.public_repositories else 404, {})
        if call.path.endswith("/tags/list"):
            name = call.path.removeprefix("/v2/").removesuffix("/tags/list")
            if "Authorization" in call.headers and name in self.public_repositories:
                return Reply(200, {"name": name, "tags": ["latest"]})
            challenge = 'Bearer realm="https://auth.docker.io/token"'
            return Reply(401, {}, (("WWW-Authenticate", challenge),))
        raise KeyError(call.path)


class FakeHttp:
    """Replacement for ``HTTPAdapter.send`` that routes by base URL."""

    def __init__(self) -> None:
        self.services: dict[str, FakeService] = {}
        self.unexpected: list[str] = []

    def mount(self, base_url: str, service: FakeService) -> None:
        self.services[base_url] = service

    def send(self, request: requests.PreparedRequest, timeout: Any):
        url = request.url or ""
        for base_url, service in self.services.items():
            if not url.startswith(f"{base_url}/"):
                continue
            call = Call(
                method=request.method or "",
                url=url,
                path=url.removeprefix(base_url).partition("?")[0],
                headers={key: str(value) for key, value in request.headers.items()},
                json=json.loads(cast(bytes, request.body)) if request.body else None,
                timeout=timeout,
            )
            try:
                return self._response(request, service.handle(call))
            except KeyError:
                break
        # The miner retries on connection errors, so the fixture reports these later.
        self.unexpected.append(f"{request.method} {url}")
        raise requests.ConnectionError(f"No fake reply for {url}")

    @staticmethod
    def _response(request: requests.PreparedRequest, reply: Reply):
        response = requests.Response()
        response.status_code = reply.status
        response.url = request.url or ""
        response.request = request
        response.encoding = "utf-8"
        response.headers.update(dict(reply.headers))
        body = reply.body if isinstance(reply.body, str) else json.dumps(reply.body)
        response._content = body.encode()
        return response


class FakeChain:
    """Records how the wallet and subtensor are opened and serves the metagraph."""

    def __init__(self) -> None:
        self.wallet_args: dict[str, Any] = {}
        self.networks: list[str] = []
        self.netuids: list[int] = []
        self.hotkeys = ["other-hotkey", HOTKEY.ss58_address]
        self.exists = True
        self.errors: list[Exception] = []

    def wallet(self, **kwargs: Any) -> SimpleNamespace:
        self.wallet_args = kwargs
        return SimpleNamespace(hotkey=HOTKEY)

    def subtensor(self, *, network: str) -> SimpleNamespace:
        self.networks.append(network)
        return SimpleNamespace(subnets=SimpleNamespace(metagraph=self.metagraph))

    def metagraph(self, *, netuid: int) -> SimpleNamespace | None:
        self.netuids.append(netuid)
        if self.errors:
            raise self.errors.pop(0)
        return SimpleNamespace(hotkeys=list(self.hotkeys)) if self.exists else None


def public_pem(private_key: Any) -> str:
    return (
        private_key.public_key()
        .public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
    )


@pytest.fixture(scope="session")
def rsa_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def http(monkeypatch) -> Iterator[FakeHttp]:
    """Route all HTTP traffic to fakes and fail on any request nobody expected."""
    fake = FakeHttp()
    monkeypatch.setattr(
        HTTPAdapter,
        "send",
        lambda _adapter, request, timeout=None, **_kwargs: fake.send(request, timeout),
    )
    yield fake
    assert fake.unexpected == []


@pytest.fixture
def core(http, rsa_key) -> FakeCoreApi:
    service = FakeCoreApi(rsa_key)
    http.mount(CORE_URL, service)
    return service


@pytest.fixture
def docker(http) -> FakeDockerHub:
    service = FakeDockerHub()
    http.mount("https://hub.docker.com", service)
    http.mount("https://registry-1.docker.io", service)
    http.mount("https://auth.docker.io", service)
    return service


@pytest.fixture
def chain(monkeypatch) -> FakeChain:
    fake = FakeChain()
    monkeypatch.setattr(bt, "Wallet", fake.wallet)
    monkeypatch.setattr(bt, "Subtensor", fake.subtensor)
    return fake


class MinerFactory:
    """Builds real ``Miner`` objects on fake services, a fake clock and tmp files."""

    MAX_WAITS = 10

    def __init__(self, tmp_path, monkeypatch) -> None:
        self.config_dir = tmp_path / "config"
        self.config_dir.mkdir()
        self.commit_file = self.config_dir / "active_commit.yaml"
        self.pat_file = self.config_dir / "personal_access_token.txt"
        self.state_file = tmp_path / "data" / "commits.submissions.json"
        self.now = 1000.0
        self.waits: list[float | None] = []
        self.on_wait: Callable[[], None] = lambda: None

        monkeypatch.setenv("RT_CORE_API_URL", CORE_URL)
        monkeypatch.setenv("RT_MINER_CONFIG_DIR", str(self.config_dir))
        monkeypatch.setenv("RT_MINER_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setattr(
            _core, "time", SimpleNamespace(monotonic=lambda: self.now), raising=True
        )
        self._monkeypatch = monkeypatch
        self.write_commits(commit_for("challenge"))
        self.pat_file.write_text(f"{PAT}\n", encoding="utf-8")

    def write_commits(self, *commits: str) -> None:
        self.commit_file.write_text(yaml.safe_dump(list(commits)), encoding="utf-8")

    def state(self) -> dict[str, Any]:
        """Submissions as a restarted miner would read them."""
        return json.loads(self.state_file.read_text(encoding="utf-8"))["submissions"]

    def __call__(self) -> Miner:
        miner = Miner()

        def wait(timeout: float | None = None) -> bool:
            self.waits.append(timeout)
            assert len(self.waits) <= self.MAX_WAITS, "Miner keeps retrying"
            self.now += timeout or 0
            self.on_wait()
            return miner._stop_event.is_set()

        self._monkeypatch.setattr(miner._stop_event, "wait", wait)
        return miner


@pytest.fixture
def make_miner(chain, core, docker, tmp_path, monkeypatch) -> Iterator[MinerFactory]:
    loggers = [logging.getLogger(name) for name in ("bittensor", "miner")]
    levels = [item.level for item in loggers]
    yield MinerFactory(tmp_path, monkeypatch)
    for item, level in zip(loggers, levels, strict=True):
        item.setLevel(level)
