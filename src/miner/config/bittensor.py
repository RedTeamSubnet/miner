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
    """Bittensor network settings. Env: RT_BT_SUBTENSOR_NETWORK, RT_BT_SUBNET_NETUID, RT_BT_LOGGING_LEVEL."""

    SUBTENSOR_NETWORK: str = Field(
        default="wss://entrypoint-finney.opentensor.ai:443",
        description="Bittensor network to connect to",
    )
    LOGGING_LEVEL: str = Field(
        default="INFO", description="Logging level (DEBUG/INFO/WARNING/ERROR/CRITICAL)"
    )
    SUBNET_NETUID: int = Field(default=61, description="Subnet NetUID", gt=0, lt=256)

    @model_validator(mode="after")
    def validate_level(self) -> Self:
        v_upper = self.LOGGING_LEVEL.upper()
        if v_upper not in _VALID_LOG_LEVELS:
            raise ValueError(
                f"Log level must be one of {sorted(_VALID_LOG_LEVELS)}, got '{self.LOGGING_LEVEL}'"
            )
        self.LOGGING_LEVEL = v_upper
        return self

    model_config = SettingsConfigDict(env_prefix=ENV_PREFIX_BT)


__all__ = ["BittensorConfig"]
