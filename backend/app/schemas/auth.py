from uuid import UUID
from pydantic import BaseModel, ConfigDict, Field, field_validator


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=1024, repr=False)

    @field_validator("username")
    @classmethod
    def normalize_username(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("아이디를 입력해 주세요.")
        return value


class PublicUser(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    username: str
    is_admin: bool = False


class AuthResponse(BaseModel):
    user: PublicUser | None
