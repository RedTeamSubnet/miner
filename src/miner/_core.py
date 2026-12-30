from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time

import bittensor as bt
from cryptography.fernet import Fernet
import requests
import yaml

from ._base import CoreApiClient, SubmissionStore
from .config import BittensorConfig, MinerMainConfig

logger = logging.getLogger(__name__)

_COMMIT_RE = re.compile(
    r"^(?P<challenge>.{2,64})---(?P<username>[A-Za-z0-9][A-Za-z0-9_.-]{0,127})/"
    r"(?P<repository>[A-Za-z0-9][A-Za-z0-9_./-]{0,191})@sha256:"
    r"(?P<digest>[0-9a-fA-F]{64})$"
)


def _is_temporary(status: int | None) -> bool:
    """Whether a request that failed with this HTTP status may succeed later."""
    return status is None or status >= 500 or status in {409, 429}


class Miner:
    def __init__(self):
        self.bittensor_config = BittensorConfig()
        self.miner_config = MinerMainConfig()
        self._stop_event = threading.Event()
        self.setup_logging()
        self.setup_bittensor_objects()
        self.core_api = CoreApiClient(
            self.miner_config.CORE_API_URL,
            self.wallet,
            timeout=self.miner_config.CORE_API_TIMEOUT,
        )
        self.submissions = SubmissionStore(
            f"{self.miner_config.COMMIT_STORAGE_DIR}.submissions.json"
        )
        self._registry_fingerprint: str | None = None
        self._last_metagraph_sync = time.monotonic()

    def setup_logging(self) -> None:
        # bittensor v11 removed bt.logging; use stdlib logging under the 'bittensor' namespace.
        level_name = self.bittensor_config.LOGGING_LEVEL
        level = (
            logging.DEBUG
            if level_name in ("DEBUG", "TRACE")
            else getattr(logging, level_name, logging.INFO)
        )
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        )
        logging.getLogger("bittensor").setLevel(level)
        logging.getLogger(__name__.split(".")[0]).setLevel(level)

    def setup_bittensor_objects(self) -> None:
        logger.info(
            f"Using Bittensor config: wallet={self.bittensor_config.WALLETS_DIR}/"
            f"{self.miner_config.WALLET_NAME}/{self.miner_config.HOTKEY_NAME}, "
            f"network={self.bittensor_config.SUBTENSOR_NETWORK}, "
            f"netuid={self.bittensor_config.SUBNET_NETUID}"
        )
        self.wallet = bt.Wallet(
            name=self.miner_config.WALLET_NAME,
            hotkey=self.miner_config.HOTKEY_NAME,
            path=self.bittensor_config.WALLETS_DIR,
        )
        network = self.bittensor_config.SUBTENSOR_NETWORK
        assert network is not None  # always resolved by BittensorConfig
        self.subtensor = bt.Subtensor(network=network)
        self.metagraph = self._fetch_metagraph()
        self._check_registration()

    def _fetch_metagraph(self):
        metagraph = self.subtensor.subnets.metagraph(
            netuid=self.bittensor_config.SUBNET_NETUID
        )
        if metagraph is None:
            raise RuntimeError(
                f"Subnet {self.bittensor_config.SUBNET_NETUID} does not exist"
            )
        return metagraph

    def _check_registration(self) -> None:
        hotkey = self.wallet.hotkey.ss58_address
        if hotkey not in self.metagraph.hotkeys:
            raise RuntimeError(
                f"Miner hotkey {hotkey} is not registered on subnet "
                f"{self.bittensor_config.SUBNET_NETUID}"
            )
        self.my_subnet_uid = self.metagraph.hotkeys.index(hotkey)

    def stop(self) -> None:
        self._stop_event.set()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.stop()

    def _load_active_commits(self) -> dict[str, str]:
        path = self.miner_config.COMMIT_FILE_PATH
        if not os.path.isfile(path):
            raise ValueError(f"Active commit file not found: {path}")
        with open(path, encoding="utf-8") as stream:
            raw = yaml.safe_load(stream)
        if raw is None:
            return {}
        if not isinstance(raw, list):
            raise ValueError("active_commit.yaml must contain a list of commit strings")

        commits: dict[str, str] = {}
        for value in raw:
            if not isinstance(value, str):
                raise ValueError("Every active commit must be a string")
            match = _COMMIT_RE.fullmatch(value.strip())
            if match is None:
                raise ValueError(f"Invalid commit format: {value}")
            challenge = match.group("challenge")
            if challenge in commits:
                raise ValueError(f"Duplicate challenge in active commits: {challenge}")
            commits[challenge] = value.strip()
        return commits

    def _load_pat(self) -> str:
        path = self.miner_config.PAT_FILE_PATH
        if not os.path.isfile(path):
            raise ValueError(f"PAT file not found: {path}")
        with open(path, encoding="utf-8") as stream:
            pat = stream.read().strip()
        if not pat:
            raise ValueError("Docker Hub PAT is empty")
        return pat

    @staticmethod
    def _docker_username(commits: dict[str, str]) -> str:
        usernames = {
            _COMMIT_RE.fullmatch(commit).group("username")  # type: ignore[union-attr]
            for commit in commits.values()
        }
        if not usernames:
            raise ValueError("At least one active commit is required")
        if len(usernames) != 1:
            raise ValueError("All active commits must use one Docker Hub username")
        return next(iter(usernames))

    def _verify_docker_access(
        self, username: str, pat: str, commits: dict[str, str]
    ) -> None:
        response = requests.post(
            "https://hub.docker.com/v2/users/login/",
            json={"username": username, "password": pat},
            timeout=self.miner_config.CORE_API_TIMEOUT,
        )
        self._check_docker_available(response)
        if response.status_code != 200:
            raise ValueError(
                f"Docker Hub PAT verification failed with status {response.status_code}"
            )
        for commit in commits.values():
            match = _COMMIT_RE.fullmatch(commit)
            assert match is not None
            repository = match.group("repository")
            visibility = requests.get(
                f"https://registry-1.docker.io/v2/{username}/{repository}/tags/list",
                headers={
                    "Authorization": f"Bearer {self._anonymous_token(username, repository)}"
                },
                timeout=self.miner_config.CORE_API_TIMEOUT,
            )
            self._check_docker_available(visibility)
            if visibility.status_code == 200:
                raise ValueError(f"Docker repository must be private: {repository}")
            if visibility.status_code != 401:
                raise ValueError(
                    f"Could not verify Docker repository {repository}: "
                    f"status {visibility.status_code}"
                )

    def _anonymous_token(self, username: str, repository: str) -> str:
        """Token of a user who is not logged in: it opens public repositories only.

        Without any token the registry answers 401 for public repositories too.
        """
        response = requests.get(
            "https://auth.docker.io/token",
            params={
                "service": "registry.docker.io",
                "scope": f"repository:{username}/{repository}:pull",
            },
            timeout=self.miner_config.CORE_API_TIMEOUT,
        )
        self._check_docker_available(response)
        if response.status_code != 200:
            raise ValueError(
                f"Could not verify Docker repository {repository}: "
                f"token status {response.status_code}"
            )
        return response.json()["token"]

    @staticmethod
    def _check_docker_available(response: requests.Response) -> None:
        """Raise an error that ``run`` retries if Docker Hub fails temporarily."""
        if _is_temporary(response.status_code):
            raise requests.RequestException(
                f"Docker Hub is unavailable (status {response.status_code})"
            )

    def _sync_registry(self, username: str, pat: str, commits: dict[str, str]) -> None:
        fingerprint = hashlib.sha256(
            (f"{username}\0{pat}\0" + "\0".join(sorted(commits.values()))).encode()
        ).hexdigest()
        if fingerprint == self._registry_fingerprint:
            return
        self._verify_docker_access(username, pat, commits)
        self.core_api.upsert_registry(username, pat)
        self._registry_fingerprint = fingerprint
        logger.info("Docker registry credentials synced to Core API.")

    def _new_pending(self, challenge: str, plain_commit: str) -> dict[str, str]:
        key = Fernet.generate_key()
        return {
            "challenge_name": challenge,
            "cipher_commit": Fernet(key).encrypt(plain_commit.encode()).decode(),
            "plain_commit": plain_commit,
        }

    def _submit_current(self, commits: dict[str, str]) -> None:
        """Submit every commit that is not submitted yet.

        A challenge that fails does not hold back the others. Afterwards one of the
        errors is raised, a temporary one if there is any, so that ``run`` retries.
        """
        temporary: list[requests.HTTPError] = []
        rejected: list[requests.HTTPError] = []
        for challenge, plain_commit in commits.items():
            try:
                self._submit_one(challenge, plain_commit)
            except requests.HTTPError as err:
                status = err.response.status_code if err.response is not None else None
                # These concern the miner or the connection, not this challenge.
                if status in {None, 401, 403, 429}:
                    raise
                logger.error(f"Commit for challenge {challenge} failed: {err}")
                (temporary if _is_temporary(status) else rejected).append(err)
        if errors := temporary + rejected:
            raise errors[0]

    def _submit_one(self, challenge: str, plain_commit: str) -> None:
        pending = self.submissions.entries.get(challenge)
        if not isinstance(pending, dict) or pending.get("plain_commit") != plain_commit:
            pending = self._new_pending(challenge, plain_commit)
            self.submissions.entries[challenge] = pending
            self.submissions.save()

        if pending.get("commit_id"):
            return
        result = self.core_api.submit_commit(
            challenge,
            pending["cipher_commit"],
            pending["plain_commit"],
        )
        state = result["state"]
        pending["commit_id"] = result["id"]
        pending["state"] = state
        pending["committed_at"] = result["committed_at"]
        self.submissions.save()
        logger.info(f"Submitted commit for challenge {challenge}.")

    def sync_once(self) -> None:
        commits = self._load_active_commits()
        username = self._docker_username(commits)
        pat = self._load_pat()
        self._sync_registry(username, pat, commits)
        self._submit_current(commits)

    def _sync_metagraph_if_due(self) -> None:
        if (
            time.monotonic() - self._last_metagraph_sync
            < self.miner_config.METAGRAPH_SYNC_INTERVAL
        ):
            return
        try:
            self.metagraph = self._fetch_metagraph()
        except OSError as err:  # Socket, DNS and timeout errors.
            raise bt.RpcConnectionError(str(err) or type(err).__name__) from err
        self._check_registration()
        self._last_metagraph_sync = time.monotonic()

    def run(self) -> None:
        # Fail fast on invalid local configuration before entering retry mode.
        self._docker_username(self._load_active_commits())
        self._load_pat()
        # One-time job: exit 0 once every active commit is submitted.
        while not self._stop_event.is_set():
            try:
                self._sync_metagraph_if_due()
                self.sync_once()
                logger.info("All commits submitted; shutting down.")
                return
            except requests.HTTPError as err:
                response = err.response
                status = response.status_code if response is not None else None
                detail = response.text if response is not None else str(err)
                if not _is_temporary(status):
                    raise RuntimeError(
                        f"Core API rejected request ({status}): {detail}"
                    ) from err
                logger.error(f"Core API sync failed; retrying: {detail}")
            except requests.RequestException as err:
                logger.error(f"Network sync failed; retrying: {err}")
            except bt.RpcConnectionError as err:
                logger.error(f"Chain connection failed; retrying: {err}")
            # Flat retry delay (MAX_RETRY_DELAY, default 300s).
            self._stop_event.wait(self.miner_config.MAX_RETRY_DELAY)


__all__ = ["Miner"]
