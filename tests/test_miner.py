"""The whole miner: real config, files and HTTP client on fake services."""

import logging
import runpy
import socket

import pytest
import requests
import yaml
from bittensor.result import RpcConnectionError
from cryptography.fernet import Fernet

from miner import _core

from .conftest import CORE_URL, HOTKEY, PAT, Reply, commit_for, core_error

DOCKER_AUTH_URL = (
    "https://auth.docker.io/token?service=registry.docker.io&scope=repository%3A"
)


def test_startup_opens_the_configured_wallet_and_subnet(
    make_miner, chain, monkeypatch, tmp_path
):
    monkeypatch.setenv("RT_MINER_WALLET_NAME", "cold")
    monkeypatch.setenv("RT_MINER_HOTKEY_NAME", "hot")
    monkeypatch.setenv("RT_BT_WALLETS_DIR", str(tmp_path / "wallets"))
    monkeypatch.setenv("RT_BT_SUBTENSOR_NETWORK", "ws://subtensor.local:9944")
    monkeypatch.setenv("RT_BT_SUBNET_NETUID", "7")

    miner = make_miner()

    assert chain.wallet_args == {
        "name": "cold",
        "hotkey": "hot",
        "path": str(tmp_path / "wallets"),
    }
    assert chain.networks == ["ws://subtensor.local:9944"]
    assert chain.netuids == [7]
    assert miner.my_subnet_uid == 1


def test_startup_resolves_the_network_when_it_is_unset(make_miner, chain, monkeypatch):
    monkeypatch.setenv("RT_BT_SUBTENSOR_HOST", "subtensor.local")
    make_miner()

    assert chain.networks == ["wss://subtensor.local:443"]


def test_startup_refuses_a_missing_network(make_miner, chain):
    miner = make_miner()
    miner.bittensor_config.SUBTENSOR_NETWORK = None

    with pytest.raises(AssertionError):
        miner.setup_bittensor_objects()
    assert len(chain.networks) == 1


def test_startup_requires_an_existing_subnet_and_registered_hotkey(make_miner, chain):
    chain.exists = False
    with pytest.raises(RuntimeError, match="Subnet 61 does not exist"):
        make_miner()

    chain.exists = True
    chain.hotkeys = ["other-hotkey"]
    with pytest.raises(RuntimeError, match=f"{HOTKEY.ss58_address} is not registered"):
        make_miner()


def test_log_level_applies_to_the_miner_and_bittensor(make_miner, monkeypatch):
    monkeypatch.setenv("RT_BT_LOGGING_LEVEL", "warning")
    make_miner()
    assert logging.getLogger("miner").level == logging.WARNING
    assert logging.getLogger("bittensor").level == logging.WARNING

    monkeypatch.setenv("RT_BT_LOGGING_LEVEL", "debug")
    make_miner()
    assert logging.getLogger("miner").level == logging.DEBUG


def test_run_submits_every_commit_once_and_exits(make_miner, core, docker, caplog):
    commits = [commit_for("first"), commit_for("second", "b", "alice/team/other")]
    make_miner.write_commits(*commits)
    caplog.set_level(logging.DEBUG)

    make_miner().run()

    assert [(c["challenge"], c["plain"]) for c in core.commits] == [
        ("first", commits[0]),
        ("second", commits[1]),
    ]
    assert core.registry is not None
    assert (core.registry["username"], core.registry["pat"]) == ("alice", PAT)
    assert make_miner.waits == []
    state = make_miner.state()
    assert state["first"]["commit_id"] == "com1"
    assert state["first"]["state"] == "COMMITTED"
    assert state["first"]["committed_at"] == "2026-01-01T00:00:00+00:00"
    assert state["second"]["commit_id"] == "com2"
    assert PAT not in caplog.text

    login, *checks = docker.calls
    assert login.json == {"username": "alice", "password": PAT}
    assert [call.url for call in checks] == [
        f"{DOCKER_AUTH_URL}alice%2Frepo%3Apull",
        "https://registry-1.docker.io/v2/alice/repo/tags/list",
        f"{DOCKER_AUTH_URL}alice%2Fteam%2Fother%3Apull",
        "https://registry-1.docker.io/v2/alice/team/other/tags/list",
    ]
    assert {call.timeout for call in docker.calls} == {10.0}


def test_restarted_miner_does_not_submit_again(make_miner, core):
    make_miner().run()
    make_miner().run()

    assert len(core.calls_to(core.SUBMIT)) == 1


def test_only_changed_commits_are_submitted_after_an_update(make_miner, core):
    make_miner.write_commits(commit_for("first"), commit_for("second"))
    make_miner().run()

    make_miner.write_commits(commit_for("first"), commit_for("second", "b"))
    make_miner().run()

    assert [c["plain"] for c in core.commits] == [
        commit_for("first"),
        commit_for("second"),
        commit_for("second", "b"),
    ]
    assert make_miner.state()["second"]["commit_id"] == "com3"


# Whether the stored entry is replaced. Same table for the condition before and
# after its rewrite (`pending.get(...) if pending else None` != plain commit).
@pytest.mark.parametrize(
    ("entry", "replaced", "submitted"),
    [
        (None, True, True),
        ({}, True, True),
        ({"cipher_commit": "old"}, True, True),
        ({"plain_commit": None, "cipher_commit": "old"}, True, True),
        ({"plain_commit": "stale", "cipher_commit": "old"}, True, True),
        ({"plain_commit": "stale", "commit_id": "com0"}, True, True),
        ({"plain_commit": commit_for("c1"), "cipher_commit": "old"}, False, True),
        ({"plain_commit": commit_for("c1"), "commit_id": "com0"}, False, False),
        ([], True, True),
        ([1], True, True),
    ],
)
def test_pending_entry_is_replaced_unless_it_matches(
    make_miner, core, entry, replaced, submitted
):
    miner = make_miner()
    miner.submissions.entries["c1"] = entry

    miner._submit_current({"c1": commit_for("c1")})

    stored = miner.submissions.entries["c1"]
    assert (stored is not entry) is replaced
    assert stored["plain_commit"] == commit_for("c1")
    assert len(core.commits) == int(submitted)
    if submitted:
        cipher = core.commits[0]["cipher"]
        assert cipher == stored["cipher_commit"]
        assert (cipher != "old") is replaced


def test_new_entry_without_history_is_submitted(make_miner, core):
    miner = make_miner()

    miner._submit_current({"c1": commit_for("c1")})

    assert core.commits[0]["plain"] == commit_for("c1")


def test_commit_is_encrypted_with_a_fresh_key(make_miner, monkeypatch):
    key = Fernet.generate_key()
    monkeypatch.setattr(_core.Fernet, "generate_key", lambda: key)

    pending = make_miner()._new_pending("c1", commit_for("c1"))

    assert Fernet(key).decrypt(pending["cipher_commit"]) == commit_for("c1").encode()


def test_lost_submit_reply_is_retried_with_the_same_cipher(make_miner, core):
    original = core.respond

    def lose_first_reply(call):
        reply = original(call)
        if call.path == core.SUBMIT and len(core.calls_to(core.SUBMIT)) == 1:
            raise requests.ReadTimeout("reply lost")
        return reply

    core.respond = lose_first_reply
    make_miner().run()

    first, second = core.calls_to(core.SUBMIT)
    assert first.json == second.json
    assert len(core.commits) == 1
    assert make_miner.state()["challenge"]["commit_id"] == "com1"


def test_unsubmitted_cipher_survives_a_crash(make_miner, core):
    core.queue("POST", core.SUBMIT, core_error(422, "Challenge is inactive!"))
    with pytest.raises(RuntimeError):
        make_miner().run()
    assert "commit_id" not in make_miner.state()["challenge"]

    make_miner().run()

    first, second = core.calls_to(core.SUBMIT)
    assert first.json["cipher_commit"] == second.json["cipher_commit"]


@pytest.mark.parametrize("missing", ["id", "state", "committed_at"])
def test_incomplete_submit_reply_is_not_saved_as_submitted(make_miner, core, missing):
    data = {"id": "com1", "state": "COMMITTED", "committed_at": "2026-01-01"}
    del data[missing]
    core.queue("POST", core.SUBMIT, Reply(200, {"data": data}))

    with pytest.raises((KeyError, ValueError)):
        make_miner().run()

    assert "commit_id" not in make_miner.state()["challenge"]


@pytest.mark.parametrize(
    "failure",
    [
        core_error(409, "A commit for this challenge is already queued!"),
        core_error(429, "Too Many Requests!"),
        core_error(500, "Internal Server Error!"),
        core_error(503, "Service Unavailable!"),
        Reply(502, "<html>bad gateway</html>"),
        Reply(200, "<html>maintenance</html>"),
        requests.ConnectTimeout("connect"),
        requests.ReadTimeout("read"),
        requests.ConnectionError("refused"),
    ],
    ids=lambda value: str(getattr(value, "status", type(value).__name__)),
)
def test_run_retries_transient_core_api_failures(
    make_miner, core, docker, monkeypatch, failure
):
    monkeypatch.setenv("RT_MINER_MAX_RETRY_DELAY", "42")
    core.queue("POST", core.SUBMIT, failure, failure)

    make_miner().run()

    assert make_miner.waits == [42, 42]
    assert len(core.commits) == 1
    # Credentials were already synced, so retries do not repeat that work.
    assert len(core.calls_to(core.REGISTRY)) == 1
    assert len(docker.calls_to(docker.LOGIN)) == 1


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_run_stops_when_the_core_api_rejects_the_request(make_miner, core, status):
    # A 401 is retried once with a new token before it counts as a rejection.
    core.queue("POST", core.SUBMIT, *[core_error(status, "Not allowed!")] * 2)

    with pytest.raises(RuntimeError, match=rf"rejected request \({status}\).*Not all"):
        make_miner().run()

    assert make_miner.waits == []


def test_run_retries_an_http_error_without_a_response(make_miner, core):
    core.queue("POST", core.SUBMIT, requests.HTTPError("no response"))

    make_miner().run()

    assert len(make_miner.waits) == 1
    assert len(core.commits) == 1


def test_failed_registry_sync_is_repeated_before_submitting(make_miner, core, docker):
    core.queue("PUT", core.REGISTRY, core_error(500, "Internal Server Error!"))

    make_miner().run()

    assert len(core.calls_to(core.REGISTRY)) == 2
    assert len(docker.calls_to(docker.LOGIN)) == 2
    paths = [call.path for call in core.calls]
    assert paths.index(core.SUBMIT) > len(paths) - 1 - paths[::-1].index(core.REGISTRY)


@pytest.mark.parametrize("change", ["pat", "username", "commit"])
def test_registry_is_synced_again_only_when_its_input_changes(
    make_miner, core, docker, change
):
    miner = make_miner()
    miner.sync_once()
    miner.sync_once()
    assert len(core.calls_to(core.REGISTRY)) == 1

    if change == "pat":
        docker.accounts["alice"] = "rotated-pat"
        make_miner.pat_file.write_text("rotated-pat", encoding="utf-8")
    elif change == "username":
        make_miner.write_commits(commit_for("challenge", repo="bob/repo"))
    else:
        make_miner.write_commits(commit_for("challenge", "b"))
    miner.sync_once()

    assert len(core.calls_to(core.REGISTRY)) == 2
    assert core.registry["username"] == ("bob" if change == "username" else "alice")
    assert core.registry["pat"] == ("rotated-pat" if change == "pat" else PAT)


def test_stopped_miner_does_nothing(make_miner, core):
    with make_miner() as miner:
        pass
    miner.run()

    assert core.calls == []


def test_stop_during_a_retry_delay_ends_the_loop(make_miner, core):
    miner = make_miner()
    make_miner.on_wait = miner.stop
    core.queue("POST", core.SUBMIT, core_error(500, "Internal Server Error!"))

    miner.run()

    assert len(make_miner.waits) == 1
    assert core.commits == []


def test_metagraph_is_refreshed_only_when_due(make_miner, core, chain, monkeypatch):
    monkeypatch.setenv("RT_MINER_METAGRAPH_SYNC_INTERVAL", "600")
    monkeypatch.setenv("RT_MINER_MAX_RETRY_DELAY", "300")
    core.queue("POST", core.SUBMIT, *[core_error(500, "Down!")] * 5)

    make_miner().run()

    # Startup, then after 600 and 1200 of the 1500 seconds spent retrying.
    assert len(make_miner.waits) == 5
    assert len(chain.netuids) == 3


def test_run_stops_when_the_hotkey_is_deregistered(make_miner, core, chain):
    miner = make_miner()
    chain.hotkeys = ["other-hotkey"]
    make_miner.now += 600

    with pytest.raises(RuntimeError, match="is not registered"):
        miner.run()
    assert core.calls == []


def test_refreshed_metagraph_updates_the_uid(make_miner, chain):
    miner = make_miner()
    chain.hotkeys = [HOTKEY.ss58_address]
    make_miner.now += 600

    miner.run()

    assert miner.my_subnet_uid == 0


@pytest.mark.parametrize(
    "error",
    [
        RpcConnectionError("could not connect to any endpoint"),
        ConnectionResetError("reset"),
        TimeoutError(),
        socket.gaierror("name not resolved"),
    ],
    ids=lambda error: type(error).__name__,
)
def test_run_retries_a_chain_outage(make_miner, core, chain, error):
    miner = make_miner()
    chain.errors = [error]
    make_miner.now += 600

    miner.run()

    assert len(make_miner.waits) == 1
    assert len(core.commits) == 1


def test_conflict_on_one_challenge_does_not_hold_back_the_others(make_miner, core):
    make_miner.write_commits(commit_for("busy"), commit_for("ready"))
    miner = make_miner()
    make_miner.on_wait = miner.stop
    core.queue("POST", core.SUBMIT, core_error(409, "Already queued!"))

    miner.run()

    assert [commit["challenge"] for commit in core.commits] == ["ready"]


def test_rejected_commit_does_not_hold_back_the_others(make_miner, core):
    make_miner.write_commits(commit_for("closed"), commit_for("ready"))
    core.queue("POST", core.SUBMIT, core_error(422, "Challenge is inactive!"))

    with pytest.raises(RuntimeError, match=r"rejected request \(422\)"):
        make_miner().run()

    assert [commit["challenge"] for commit in core.commits] == ["ready"]
    assert make_miner.waits == []


def test_run_retries_while_any_failure_is_temporary(make_miner, core):
    make_miner.write_commits(commit_for("closed"), commit_for("busy"))
    closed = core_error(422, "Challenge is inactive!")
    core.queue("POST", core.SUBMIT, closed, core_error(409, "Queued!"), closed)

    with pytest.raises(RuntimeError, match=r"rejected request \(422\)"):
        make_miner().run()

    assert len(make_miner.waits) == 1
    assert [commit["challenge"] for commit in core.commits] == ["busy"]


@pytest.mark.parametrize("status", [403, 429])
def test_failure_of_the_whole_miner_stops_the_round(make_miner, core, status):
    make_miner.write_commits(commit_for("first"), commit_for("second"))
    core.queue("POST", core.SUBMIT, core_error(status, "No!"))

    with pytest.raises(requests.HTTPError):
        make_miner().sync_once()

    assert len(core.calls_to(core.SUBMIT)) == 1


# --- Docker Hub ---


def test_rejected_pat_is_not_sent_to_the_core_api(make_miner, core):
    make_miner.pat_file.write_text("wrong-pat", encoding="utf-8")

    with pytest.raises(ValueError, match="PAT verification failed with status 401"):
        make_miner().run()
    assert core.calls == []


@pytest.mark.parametrize(
    ("status", "message"),
    [(200, "must be private: repo"), (404, "Could not verify .* status 404")],
)
def test_unverified_repository_is_not_submitted(
    make_miner, core, docker, status, message
):
    docker.queue("GET", "/v2/alice/repo/tags/list", Reply(status, {}))

    with pytest.raises(ValueError, match=message):
        make_miner().run()
    assert core.calls == []


def test_docker_connection_errors_are_retried(make_miner, core, docker):
    docker.queue("POST", docker.LOGIN, requests.ConnectTimeout("connect"))
    docker.queue("GET", "/v2/alice/repo/tags/list", requests.ReadTimeout("read"))

    make_miner().run()

    assert len(make_miner.waits) == 2
    assert len(core.commits) == 1


def test_public_repository_is_rejected(make_miner, docker):
    docker.public_repositories.add("alice/repo")

    with pytest.raises(ValueError, match="must be private"):
        make_miner().run()


@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/v2/users/login/"),
        ("GET", "/token"),
        ("GET", "/v2/alice/repo/tags/list"),
    ],
)
def test_temporary_docker_errors_are_retried(make_miner, docker, method, path, status):
    docker.queue(method, path, Reply(status, {}))

    make_miner().run()

    assert len(make_miner.waits) == 1


def test_refused_docker_token_stops_the_miner(make_miner, core, docker):
    docker.queue("GET", "/token", Reply(400, {}))

    with pytest.raises(ValueError, match="Could not verify .* token status 400"):
        make_miner().run()
    assert core.calls == []


# --- Local files ---


def test_commit_file_must_exist(make_miner):
    make_miner.commit_file.unlink()

    with pytest.raises(ValueError, match="Active commit file not found"):
        make_miner().run()


@pytest.mark.parametrize("text", ["", "[]", "# only a comment\n"])
def test_commit_file_needs_at_least_one_commit(make_miner, text):
    make_miner.commit_file.write_text(text, encoding="utf-8")

    with pytest.raises(ValueError, match="At least one active commit is required"):
        make_miner().run()


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("challenge: commit", "must contain a list"),
        ("- 5", "must be a string"),
        ("- {a: b}", "must be a string"),
        ("- challenge---alice/repo:latest", "Invalid commit format"),
        ("- c---alice/repo@sha256:" + "a" * 64, "Invalid commit format"),
        ("- challenge---alice@sha256:" + "a" * 64, "Invalid commit format"),
        ("- challenge---alice/repo@sha256:" + "a" * 63, "Invalid commit format"),
        ("- challenge---alice/repo@sha256:" + "g" * 64, "Invalid commit format"),
        (yaml.safe_dump([commit_for("c1"), commit_for("c1", "b")]), "Duplicate chall"),
        (
            yaml.safe_dump([commit_for("c1"), commit_for("c2", repo="bob/repo")]),
            "must use one Docker Hub username",
        ),
    ],
)
def test_invalid_commit_file_stops_before_any_request(
    make_miner, core, docker, text, message
):
    make_miner.commit_file.write_text(text, encoding="utf-8")

    with pytest.raises(ValueError, match=message):
        make_miner().run()
    assert core.calls == []
    assert docker.calls == []


def test_unparsable_commit_file_stops_the_miner(make_miner, core):
    make_miner.commit_file.write_text("- [unclosed", encoding="utf-8")

    with pytest.raises(yaml.YAMLError):
        make_miner().run()
    assert core.calls == []


def test_commit_strings_are_trimmed(make_miner):
    make_miner.write_commits(f"  {commit_for('c1')}\n")

    assert make_miner()._load_active_commits() == {"c1": commit_for("c1")}


def test_pat_file_must_exist_and_have_content(make_miner, docker):
    make_miner.pat_file.write_text(" \n", encoding="utf-8")
    with pytest.raises(ValueError, match="PAT is empty"):
        make_miner().run()

    make_miner.pat_file.unlink()
    with pytest.raises(ValueError, match="PAT file not found"):
        make_miner().run()
    assert docker.calls == []


# --- Entrypoint and test safety ---


@pytest.mark.parametrize("interrupted", [False, True])
def test_module_entrypoint_runs_and_stops_the_miner(
    make_miner, core, monkeypatch, interrupted
):
    miner = make_miner()
    if interrupted:

        def interrupt():
            raise KeyboardInterrupt

        monkeypatch.setattr(miner, "sync_once", interrupt)
    monkeypatch.setattr(_core, "Miner", lambda: miner)

    runpy.run_module("miner", run_name="__main__")

    assert miner._stop_event.is_set()
    assert len(core.commits) == (0 if interrupted else 1)


def test_real_network_access_is_blocked(network_attempts):
    with pytest.raises(requests.ConnectionError):
        requests.get(CORE_URL, timeout=1)

    assert "core.example" in network_attempts[0]
    network_attempts.clear()
