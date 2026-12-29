from __future__ import annotations

from pydantic import BaseModel, field_validator


class Company(BaseModel):
    """Карточка из открытых реестров — фолбэк, когда в файле нет сайта или директора."""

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
        return "".join(ch for ch in str(value or "") if ch.isdigit())
