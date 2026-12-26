from typing import Tuple, Type

from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

ENV_PREFIX = "RT_"
ENV_PREFIX_BT = f"{ENV_PREFIX}BT_"
ENV_PREFIX_MINER = f"{ENV_PREFIX}MINER_"


class BaseConfig(BaseSettings):
    """Settings base: dotenv and environment take precedence over init values."""

    model_config = SettingsConfigDict(extra="allow")

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: Type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> Tuple[PydanticBaseSettingsSource, ...]:
        return dotenv_settings, env_settings, init_settings, file_secret_settings


__all__ = ["BaseConfig", "ENV_PREFIX", "ENV_PREFIX_BT", "ENV_PREFIX_MINER"]
