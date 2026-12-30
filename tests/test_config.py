from pathlib import Path

import pytest
from pydantic import ValidationError

from miner.config import BittensorConfig, MinerMainConfig


def test_miner_defaults_resolve_every_path_to_a_string():
    config = MinerMainConfig()

    assert config.COMMIT_STORAGE_DIR == "/var/lib/agent-miner/commits"
    assert config.COMMIT_FILE_PATH == "/etc/agent-miner/active_commit.yaml"
    assert config.PAT_FILE_PATH == "/etc/agent-miner/personal_access_token.txt"


def test_miner_paths_follow_the_configured_directories(monkeypatch, tmp_path):
    monkeypatch.setenv("RT_MINER_CONFIG_DIR", "~/config")
    monkeypatch.setenv("RT_MINER_DATA_DIR", "~/data")
    monkeypatch.setenv("RT_MINER_LOGS_DIR", "~/logs")
    config = MinerMainConfig()

    home = tmp_path / "home"
    assert config.COMMIT_FILE_PATH == str(home / "config/active_commit.yaml")
    assert config.PAT_FILE_PATH == str(home / "config/personal_access_token.txt")
    assert config.COMMIT_STORAGE_DIR == str(home / "data/commits")
    assert config.LOGS_DIR == str(home / "logs")


def test_explicit_miner_file_paths_ignore_the_directories(monkeypatch, tmp_path):
    monkeypatch.setenv("RT_MINER_CONFIG_DIR", "/unused")
    monkeypatch.setenv("RT_MINER_DATA_DIR", "/unused")
    monkeypatch.setenv("RT_MINER_COMMIT_FILE_PATH", "~/commits.yaml")
    monkeypatch.setenv("RT_MINER_PAT_FILE_PATH", "/run/secrets/pat")
    monkeypatch.setenv("RT_MINER_COMMIT_STORAGE_DIR", "/srv/state")
    config = MinerMainConfig()

    assert config.COMMIT_FILE_PATH == str(tmp_path / "home/commits.yaml")
    assert config.PAT_FILE_PATH == "/run/secrets/pat"
    assert config.COMMIT_STORAGE_DIR == "/srv/state"


@pytest.mark.parametrize("name", ["COMMIT_FILE_PATH", "PAT_FILE_PATH"])
def test_file_paths_must_be_non_empty_strings(monkeypatch, name):
    with pytest.raises(ValidationError, match=name):
        MinerMainConfig.model_validate({name: None})

    monkeypatch.setenv(f"RT_MINER_{name}", "")
    with pytest.raises(ValidationError, match=name):
        MinerMainConfig()


def test_core_api_url_is_read_without_the_miner_prefix(monkeypatch):
    monkeypatch.setenv("RT_MINER_CORE_API_URL", "https://ignored.example")
    monkeypatch.setenv("RT_CORE_API_URL", "https://core.example/api/v1//")

    assert MinerMainConfig().CORE_API_URL == "https://core.example/api/v1"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("CORE_API_TIMEOUT", "0"),
        ("CORE_API_TIMEOUT", "121"),
        ("METAGRAPH_SYNC_INTERVAL", "0"),
        ("MAX_RETRY_DELAY", "3601"),
        ("MAX_RETRY_DELAY", "soon"),
        ("WALLET_NAME", ""),
    ],
)
def test_invalid_miner_settings_are_rejected(monkeypatch, name, value):
    monkeypatch.setenv(f"RT_MINER_{name}", value)

    with pytest.raises(ValidationError, match=name):
        MinerMainConfig()


def test_settings_precedence_is_dotenv_then_environment_then_arguments(monkeypatch):
    assert MinerMainConfig(WALLET_NAME="argument").WALLET_NAME == "argument"

    monkeypatch.setenv("RT_MINER_WALLET_NAME", "environment")
    assert MinerMainConfig(WALLET_NAME="argument").WALLET_NAME == "environment"

    Path(".env").write_text("RT_MINER_WALLET_NAME=dotenv\n", encoding="utf-8")
    assert MinerMainConfig(WALLET_NAME="argument").WALLET_NAME == "dotenv"


def test_subtensor_network_defaults_to_the_finney_entrypoint():
    config = BittensorConfig()

    assert config.SUBTENSOR_NETWORK == "wss://entrypoint-finney.opentensor.ai:443"
    assert config.SUBNET_NETUID == 61


def test_subtensor_network_is_built_from_its_parts(monkeypatch):
    monkeypatch.setenv("RT_BT_SUBTENSOR_WS_SCHEME", "ws")
    monkeypatch.setenv("RT_BT_SUBTENSOR_HOST", "subtensor.local")
    monkeypatch.setenv("RT_BT_SUBTENSOR_WS_PORT", "9944")

    assert BittensorConfig().SUBTENSOR_NETWORK == "ws://subtensor.local:9944"


def test_explicit_subtensor_network_wins_over_its_parts(monkeypatch):
    monkeypatch.setenv("RT_BT_SUBTENSOR_HOST", "ignored.local")
    monkeypatch.setenv("RT_BT_SUBTENSOR_NETWORK", "test")

    assert BittensorConfig().SUBTENSOR_NETWORK == "test"


def test_bittensor_wallet_dir_and_log_level_are_normalized(monkeypatch, tmp_path):
    monkeypatch.setenv("RT_BT_WALLETS_DIR", "~/wallets")
    monkeypatch.setenv("RT_BT_LOGGING_LEVEL", "debug")
    config = BittensorConfig()

    assert config.WALLETS_DIR == str(tmp_path / "home/wallets")
    assert config.LOGGING_LEVEL == "DEBUG"


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("LOGGING_LEVEL", "verbose", "Log level must be one of"),
        ("SUBNET_NETUID", "0", "SUBNET_NETUID"),
        ("SUBNET_NETUID", "256", "SUBNET_NETUID"),
        ("SUBTENSOR_WS_PORT", "65536", "SUBTENSOR_WS_PORT"),
    ],
)
def test_invalid_bittensor_settings_are_rejected(monkeypatch, name, value, message):
    monkeypatch.setenv(f"RT_BT_{name}", value)

    with pytest.raises(ValidationError, match=message):
        BittensorConfig()


def test_bittensor_settings_are_read_from_the_dotenv_file():
    Path(".env").write_text(
        "RT_BT_SUBTENSOR_NETWORK=test\nRT_BT_SUBNET_NETUID=12\n"
        "RT_MINER_WALLET_NAME=cold\n",
        encoding="utf-8",
    )
    config = BittensorConfig()

    assert config.SUBTENSOR_NETWORK == "test"
    assert config.SUBNET_NETUID == 12
