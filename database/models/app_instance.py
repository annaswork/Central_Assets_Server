"""App instance models for app entity management."""

from datetime import datetime

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

from config.constants import DEFAULT_PAGE_SIZE, MAX_APP_PAGE_SIZE
from database.models.common import MongoInDBModel, MongoModel, TimestampMixin
from utils.validators import is_valid_package_name


class AppInstanceCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: str = Field(..., min_length=1, max_length=120)
    package_name: str | None = Field(default=None, max_length=150)
    app_icon: str | None = None
    owner_id: str | None = None
    page_size: int = Field(
        default=DEFAULT_PAGE_SIZE,
        ge=1,
        le=MAX_APP_PAGE_SIZE,
        validation_alias=AliasChoices("page_size", "pageSize"),
    )

    @field_validator("page_size", mode="before")
    @classmethod
    def default_page_size_if_none(cls, v: object) -> object:
        return DEFAULT_PAGE_SIZE if v is None or v == "" else v

    @field_validator("package_name")
    @classmethod
    def validate_pkg(cls, v: str | None) -> str | None:
        if v is not None and v.strip():
            v_clean = v.strip()
            if v_clean.lower() == "none":
                return None
            if not is_valid_package_name(v_clean):
                raise ValueError("Invalid package name format (e.g. com.example.app)")
            return v_clean
        return None


class AppInstanceUpdate(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: str | None = Field(default=None, min_length=1, max_length=120)
    package_name: str | None = None
    app_icon: str | None = None
    page_size: int | None = Field(
        default=None,
        ge=1,
        le=MAX_APP_PAGE_SIZE,
        validation_alias=AliasChoices("page_size", "pageSize"),
    )

    @field_validator("package_name")
    @classmethod
    def validate_pkg(cls, v: str | None) -> str | None:
        if v is not None and v.strip():
            v_clean = v.strip()
            if v_clean.lower() == "none":
                return None
            if not is_valid_package_name(v_clean):
                raise ValueError("Invalid package name format (e.g. com.example.app)")
            return v_clean
        return None


class AppInstanceOut(MongoModel):
    id: str
    name: str
    package_name: str | None = None
    app_icon: str | None = None
    owner_id: str | None = None
    page_size: int = DEFAULT_PAGE_SIZE
    created_at: datetime
    updated_at: datetime


class AppInstanceInDB(MongoInDBModel, TimestampMixin):
    name: str
    package_name: str | None = None
    app_icon: str | None = None
    owner_id: str | None = None
    page_size: int = DEFAULT_PAGE_SIZE
