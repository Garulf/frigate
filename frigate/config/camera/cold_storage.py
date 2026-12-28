from pathlib import PurePosixPath

from pydantic import Field, field_validator

from frigate.const import RECORD_DIR

from ..base import FrigateBaseModel

__all__ = ["ColdStorageConfig"]


class ColdStorageConfig(FrigateBaseModel):
    enabled: bool = Field(
        default=False,
        title="Enable cold storage",
        description="Move older recordings to a second disk or network share. They stay playable and are deleted by the regular retention settings.",
    )
    path: str = Field(
        default="/media/frigate_cold",
        title="Cold storage path",
        description="Path inside the container where the cold storage disk or network share is mounted.",
    )
    after_days: float = Field(
        default=14,
        ge=1,
        title="Move after days",
        description="Age in days at which recordings that are still retained move to cold storage.",
    )

    @field_validator("path")
    @classmethod
    def validate_path(cls, v: str) -> str:
        path = PurePosixPath(v)

        if not path.is_absolute() or ".." in path.parts:
            raise ValueError("cold storage path must be absolute")

        if path.is_relative_to(RECORD_DIR):
            raise ValueError(f"cold storage path can not be inside {RECORD_DIR}")

        return str(path)
