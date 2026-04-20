from datetime import datetime

from pydantic import BaseModel, field_validator


class CurrencyCreate(BaseModel):
    code: str
    name: str

    @field_validator("code")
    @classmethod
    def code_must_be_3_letters(cls, v: str) -> str:
        v = v.strip().upper()
        if len(v) != 3 or not v.isalpha():
            raise ValueError("货币代码必须是3位字母 (ISO 4217)，如 HKD / CNY / USD")
        return v


class CurrencyRead(BaseModel):
    id: int
    code: str
    name: str
    created_at: datetime

    model_config = {"from_attributes": True}
