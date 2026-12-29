from __future__ import annotations

from pydantic import BaseModel, Field, field_validator


def _clean_inn(value: str) -> str:
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    return digits


class InnHint(BaseModel):
    """Данные из строки Excel — сайт/контакты/ФИО до обхода карточек."""

    name: str = ""
    website: str = ""
    general_email: str = ""
    general_phone: str = ""
    ceo_name: str = ""


class Company(BaseModel):
    inn: str
    name: str = ""
    website: str = ""
    okved: str = ""
    revenue: int | None = None
    ceo_name: str = ""
    ceo_position: str = ""
    general_email: str = ""
    general_phone: str = ""
    sales_phone: str = ""
    error: str = ""

    @field_validator("inn")
    @classmethod
    def inn_digits(cls, value: str) -> str:
        return _clean_inn(value)


class Person(BaseModel):
    inn: str
    full_name: str = ""
    position: str = ""
    email: str = ""
    email_status: str = "unknown"
    phone: str = ""
    source: str = ""

    @field_validator("inn")
    @classmethod
    def inn_digits(cls, value: str) -> str:
        return _clean_inn(value)

    @field_validator("email_status")
    @classmethod
    def status_known(cls, value: str) -> str:
        allowed = {"verified", "risky", "unknown", "invalid"}
        text = (value or "unknown").strip().lower()
        return text if text in allowed else "unknown"

    @field_validator("source")
    @classmethod
    def source_known(cls, value: str) -> str:
        allowed = {"egrul", "website", "hh", "guessed", ""}
        text = (value or "").strip().lower()
        return text if text in allowed else text


class WebsiteParseResult(BaseModel):
    emails: list[str] = Field(default_factory=list)
    phones: list[str] = Field(default_factory=list)
    general_email: str = ""
    general_phone: str = ""
    sales_phone: str = ""
    people: list[Person] = Field(default_factory=list)
    pages_ok: int = 0
    error: str = ""
