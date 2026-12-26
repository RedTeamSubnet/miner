import os
import sys

if sys.version_info >= (3, 11):
    from typing import Self
else:
    from typing_extensions import Self

from pydantic import Field, model_validator
from pydantic_settings import SettingsConfigDict

from .base import BaseConfig, ENV_PREFIX_BT

_VALID_LOG_LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


class BittensorConfig(BaseConfig):
    """Bittensor settings, same names as the stack `.env.example` (`RT_BT_*`)."""

    SUBTENSOR_WS_SCHEME: str = Field(default="wss", min_length=2)
    SUBTENSOR_HOST: str = Field(default="entrypoint-finney.opentensor.ai", min_length=1)
    SUBTENSOR_WS_PORT: int = Field(default=443, gt=0, le=65535)
    SUBTENSOR_NETWORK: str | None = Field(
        default=None,
        description="Full subtensor endpoint. Built from SCHEME/HOST/WS_PORT when unset.",
    )
    SUBNET_NETUID: int = Field(default=61, description="Subnet NetUID", gt=0, lt=256)
    WALLETS_DIR: str = Field(default="~/.bittensor/wallets", min_length=2)
    LOGGING_LEVEL: str = Field(
        default="INFO", description="Logging level (DEBUG/INFO/WARNING/ERROR/CRITICAL)"
    )

    @model_validator(mode="after")
    def _resolve(self) -> Self:
        if self.SUBTENSOR_NETWORK is None:
            self.SUBTENSOR_NETWORK = (
                f"{self.SUBTENSOR_WS_SCHEME}://{self.SUBTENSOR_HOST}:{self.SUBTENSOR_WS_PORT}"
            )
        self.WALLETS_DIR = os.path.expanduser(self.WALLETS_DIR)

        v_upper = self.LOGGING_LEVEL.upper()
        if v_upper not in _VALID_LOG_LEVELS:
            raise ValueError(
                f"Log level must be one of {sorted(_VALID_LOG_LEVELS)}, got '{self.LOGGING_LEVEL}'"
            )
        self.LOGGING_LEVEL = v_upper
        return self

    model_config = SettingsConfigDict(env_prefix=ENV_PREFIX_BT)


__all__ = ["BittensorConfig"]
