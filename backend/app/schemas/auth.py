"""Auth — register/login/me for web & mobile clients."""

from typing import Optional

from pydantic import BaseModel, Field

from app.schemas.user import UserRead


class RegisterIn(BaseModel):
    phone: str = Field(min_length=3, max_length=50)
    password: str = Field(min_length=6, max_length=128)
    invite_code: str = Field(min_length=1, max_length=128)
    name: Optional[str] = Field(default=None, max_length=100)


class LoginIn(BaseModel):
    phone: str = Field(min_length=3, max_length=50)
    password: str = Field(min_length=1, max_length=128)


class AuthOut(BaseModel):
    token: str
    expires_in: int  # seconds
    user: UserRead
