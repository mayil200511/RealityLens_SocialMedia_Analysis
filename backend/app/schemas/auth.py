"""Authentication request and response schemas."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, EmailStr, Field, SecretStr, field_validator


class RegisterRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    email: EmailStr
    password: SecretStr = Field(min_length=12, max_length=128)

    @field_validator("name")
    @classmethod
    def strip_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Name cannot be blank.")
        return cleaned


class EmailRequest(BaseModel):
    email: EmailStr


class VerifyEmailRequest(EmailRequest):
    otp: str = Field(pattern=r"^\d{6}$")


class LoginRequest(EmailRequest):
    password: SecretStr = Field(min_length=1, max_length=128)


class LoginOtpRequest(BaseModel):
    challenge_id: UUID
    otp: str = Field(pattern=r"^\d{6}$")


class LoginOtpResendRequest(BaseModel):
    challenge_id: UUID


class LoginChallengeResponse(BaseModel):
    status: Literal["otp_required"] = "otp_required"
    challenge_id: UUID
    expires_in: int


class UserResponse(BaseModel):
    id: UUID
    name: str
    email: EmailStr
    is_verified: bool


class VerificationResponse(BaseModel):
    user: UserResponse


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user: UserResponse


class MessageResponse(BaseModel):
    message: str
