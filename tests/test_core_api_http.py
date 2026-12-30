"""CoreApiClient against the in-memory core API, asserted at the HTTP boundary."""

import json
from types import SimpleNamespace
from typing import Any, cast

import pytest
import requests
from cryptography.hazmat.primitives.asymmetric import ec

from miner._base import CoreApiClient, SubmissionStore

from .conftest import (
    CORE_URL,
    HOTKEY,
    PAT,
    FakeCoreApi,
    Reply,
    commit_for,
    core_error,
    public_pem,
)

CIPHER = "cipher-commit-value"
PLAIN = commit_for("challenge")


@pytest.fixture
def client(core) -> CoreApiClient:
    wallet = cast(Any, SimpleNamespace(hotkey=HOTKEY))
    return CoreApiClient(f"{CORE_URL}/", wallet, timeout=3)


def _status(error: pytest.ExceptionInfo[requests.HTTPError]) -> int:
    assert error.value.response is not None
    return error.value.response.status_code


def _submit(client: CoreApiClient) -> dict[str, Any]:
    return client.submit_commit("challenge", CIPHER, PLAIN)


def test_first_request_authenticates_with_a_signed_nonce(client, core):
    result = _submit(client)

    assert result["id"] == "com1"
    assert result["state"] == "COMMITTED"
    challenge, verify, submit = core.calls
    assert (challenge.method, challenge.url) == (
        "POST",
        "https://core.example/api/v1/auth/wallet/challenge",
    )
    assert challenge.json == {"ss58_address": HOTKEY.ss58_address}
    assert (verify.method, verify.url) == (
        "POST",
        "https://core.example/api/v1/auth/wallet/verify",
    )
    assert set(verify.json) == {"nonce", "signature", "ss58_address"}
    assert (submit.method, submit.url) == (
        "POST",
        "https://core.example/api/v1/commits/submit",
    )
    assert submit.headers["Authorization"] == "Bearer jwt-1"
    assert submit.json == {
        "challenge_name": "challenge",
        "cipher_commit": CIPHER,
        "plain_commit": PLAIN,
    }
    assert {call.timeout for call in core.calls} == {3}


def test_access_token_is_reused_between_requests(client, core):
    _submit(client)
    client.upsert_registry("alice", PAT)

    assert len(core.calls_to(core.VERIFY)) == 1
    assert core.calls_to(core.REGISTRY)[0].headers["Authorization"] == "Bearer jwt-1"


def test_expired_token_is_refreshed_and_the_request_repeated(client, core):
    _submit(client)
    core.expire_tokens()

    assert client.submit_commit("other", "cipher-other", PLAIN)["id"] == "com2"

    rejected, repeated = core.calls_to(core.SUBMIT)[1:]
    assert rejected.headers["Authorization"] == "Bearer jwt-1"
    assert repeated.headers["Authorization"] == "Bearer jwt-2"
    assert repeated.json == rejected.json


def test_repeated_401_is_raised_after_one_token_refresh(client, core):
    denied = core_error(401, "Unauthorized!")
    core.queue("POST", core.SUBMIT, denied, denied)

    with pytest.raises(requests.HTTPError) as error:
        _submit(client)

    assert _status(error) == 401
    assert len(core.calls_to(core.SUBMIT)) == 2
    assert len(core.calls_to(core.VERIFY)) == 2


@pytest.mark.xfail(
    strict=True,
    reason="_base.py _request pops caller headers, so the retry after a 401 drops them",
)
def test_token_refresh_keeps_the_callers_headers(client, core):
    core.queue("POST", core.SUBMIT, core_error(401, "Access token has expired!"))
    payload = {"challenge_name": "c", "cipher_commit": CIPHER, "plain_commit": PLAIN}

    client._request("POST", core.SUBMIT, json=payload, headers={"X-Request-Id": "1"})

    sent = [call.headers.get("X-Request-Id") for call in core.calls_to(core.SUBMIT)]
    assert sent == ["1", "1"]


@pytest.mark.parametrize("status", [403, 404, 409, 422, 429, 500, 503])
def test_http_errors_are_raised_without_a_token_refresh(client, core, status):
    core.queue("POST", core.SUBMIT, core_error(status, "Rejected!"))

    with pytest.raises(requests.HTTPError) as error:
        _submit(client)

    assert _status(error) == status
    assert len(core.calls_to(core.SUBMIT)) == 1
    assert len(core.calls_to(core.VERIFY)) == 1


@pytest.mark.parametrize("path", [FakeCoreApi.CHALLENGE, FakeCoreApi.VERIFY])
@pytest.mark.parametrize("status", [401, 500])
def test_failed_authentication_stops_the_request(client, core, path, status):
    core.queue("POST", path, core_error(status, "Rejected!"))

    with pytest.raises(requests.HTTPError) as error:
        _submit(client)

    assert _status(error) == status
    assert core.calls_to(core.SUBMIT) == []
    # Nothing half-authenticated is kept: the next request logs in again.
    assert _submit(client)["id"] == "com1"


@pytest.mark.parametrize("failure", [requests.ConnectTimeout, requests.ConnectionError])
def test_network_failures_reach_the_caller(client, core, failure):
    core.queue("POST", core.SUBMIT, failure("down"))

    with pytest.raises(failure):
        _submit(client)


@pytest.mark.parametrize("body", [{}, {"nonce": None}, {"nonce": 5}, ["nonce"]])
def test_wallet_challenge_without_a_nonce_is_rejected(client, core, body):
    core.queue("POST", core.CHALLENGE, Reply(200, body))

    with pytest.raises(ValueError, match="did not contain a nonce"):
        client.authenticate()
    assert core.calls_to(core.VERIFY) == []


@pytest.mark.parametrize(
    "body",
    [{}, {"access_token": None}, ["jwt"], None],  # nosec B105 - no token at all
)
def test_wallet_verification_without_a_token_is_rejected(client, core, body):
    core.queue("POST", core.VERIFY, Reply(200, body))

    with pytest.raises(ValueError, match="returned no access token"):
        client.authenticate()


def test_authentication_accepts_enveloped_replies(client, core):
    nonce = "n" * 64
    core.queue("POST", core.CHALLENGE, Reply(200, {"data": {"nonce": nonce}}))
    token = "jwt-x"  # nosec B105 - dummy token
    core.queue("POST", core.VERIFY, Reply(200, {"data": {"access_token": token}}))
    core.tokens.add(token)

    _submit(client)

    verify = core.calls_to(core.VERIFY)[0].json
    assert verify["nonce"] == nonce
    assert HOTKEY.verify(nonce.encode(), bytes.fromhex(verify["signature"]))
    assert core.calls_to(core.SUBMIT)[0].headers["Authorization"] == "Bearer jwt-x"


@pytest.mark.parametrize("body", [{"data": None}, {"data": []}, "null", "[]"])
def test_reply_without_a_data_object_is_rejected(client, core, body):
    core.queue("POST", core.SUBMIT, Reply(200, body))

    with pytest.raises(ValueError, match="invalid data for /commits/submit"):
        _submit(client)


def test_non_json_reply_is_a_request_error(client, core):
    core.queue("POST", core.SUBMIT, Reply(200, "<html>gateway</html>"))

    with pytest.raises(requests.exceptions.JSONDecodeError):
        _submit(client)


def test_registry_upsert_sends_an_encrypted_pat(client, core):
    result = client.upsert_registry("alice", PAT)

    assert result["id"] == "mdr1"
    key_call = core.calls[0]
    assert (key_call.method, key_call.path, key_call.timeout) == (
        "GET",
        core.PUBLIC_KEY,
        3,
    )
    assert "Authorization" not in key_call.headers
    call = core.calls_to(core.REGISTRY)[0]
    assert call.method == "PUT"
    assert set(call.json) == {"registry_url", "username", "encrypted_pat"}
    # The fake decrypts it with the private key, as the core API does.
    assert core.registry == {
        "registry_url": "https://registry-1.docker.io",
        "username": "alice",
        "pat": PAT,
    }
    assert PAT not in json.dumps([sent.json for sent in core.calls])


def test_registry_upsert_stops_when_the_public_key_is_unavailable(client, core):
    core.queue("GET", core.PUBLIC_KEY, core_error(503, "Key is unavailable."))

    with pytest.raises(requests.HTTPError) as error:
        client.upsert_registry("alice", PAT)

    assert _status(error) == 503
    assert core.calls_to(core.REGISTRY) == []


def test_registry_upsert_rejects_unusable_public_keys(client, core):
    core.queue("GET", core.PUBLIC_KEY, Reply(200, "not a pem"))
    with pytest.raises(ValueError, match="invalid registry public key"):
        client.upsert_registry("alice", PAT)

    elliptic = public_pem(ec.generate_private_key(ec.SECP256R1()))
    core.queue("GET", core.PUBLIC_KEY, Reply(200, elliptic))
    with pytest.raises(ValueError, match="not RSA"):
        client.upsert_registry("alice", PAT)

    assert core.calls_to(core.REGISTRY) == []


def test_store_starts_empty_and_creates_its_directory(tmp_path):
    path = tmp_path / "missing" / "state.json"
    store = SubmissionStore(str(path))
    assert store.entries == {}

    store.save()

    assert json.loads(path.read_text(encoding="utf-8")) == {"submissions": {}}


def test_store_tightens_permissions_of_an_existing_file(tmp_path):
    path = tmp_path / "state.json"
    path.write_text('{"submissions": {}}', encoding="utf-8")
    path.chmod(0o644)

    SubmissionStore(str(path)).save()

    assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("text", ["", "{", "{}", '{"submissions": []}'])
def test_store_rejects_an_invalid_state_file(tmp_path, text):
    path = tmp_path / "state.json"
    path.write_text(text, encoding="utf-8")

    with pytest.raises(ValueError, match="Invalid submission state file") as error:
        SubmissionStore(str(path))
    assert str(path) in str(error.value)
    assert path.read_text(encoding="utf-8") == text


def test_interrupted_save_keeps_the_previous_state(tmp_path):
    path = tmp_path / "state.json"
    store = SubmissionStore(str(path))
    store.entries = {"c1": {"commit_id": "com1"}}
    store.save()

    store.entries = {"c1": {"commit_id": object()}}  # Fails halfway through writing.
    with pytest.raises(TypeError):
        store.save()

    assert SubmissionStore(str(path)).entries == {"c1": {"commit_id": "com1"}}


def test_store_reports_a_state_file_that_is_not_an_object(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("[]", encoding="utf-8")

    with pytest.raises(ValueError, match="expected a JSON object, got list"):
        SubmissionStore(str(path))
