from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel

try:
    from pydantic import ConfigDict
except ImportError:  # pragma: no cover - pydantic v1 compatibility
    ConfigDict = None

_PYDANTIC_V2 = hasattr(BaseModel, "model_validate")


class LoginRequest(BaseModel):
    username: str
    password: str
    totp_code: Optional[str] = None


class TOTPRequiredResponse(BaseModel):
    requires_totp: Literal[True] = True


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class PasskeyStatusResponse(BaseModel):
    enabled: bool


class UserOut(BaseModel):
    id: int
    username: str
    created_at: datetime

    if _PYDANTIC_V2 and ConfigDict is not None:
        model_config = ConfigDict(from_attributes=True)
    else:

        class Config:
            orm_mode = True
