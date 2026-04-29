from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.api.deps import SessionDep, UserDep
from app.models.user import User
from app.services.security import create_access_token, hash_password, verify_password

router = APIRouter(prefix="/auth", tags=["auth"])


class LoginIn(BaseModel):
    username: str
    password: str = ""


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    role: str
    username: str
    must_change_password: bool = False


@router.post("/login", response_model=TokenOut)
async def login(session: SessionDep, body: LoginIn) -> TokenOut:
    result = await session.execute(select(User).where(User.username == body.username))
    user = result.scalar_one_or_none()
    if not user or not user.is_active or not verify_password(body.password, user.password_hash):
        raise HTTPException(status_code=401, detail="invalid credentials")
    token = create_access_token(subject=user.username, role=user.role)
    return TokenOut(
        access_token=token,
        role=user.role,
        username=user.username,
        must_change_password=user.must_change_password,
    )


class MeOut(BaseModel):
    username: str
    role: str
    must_change_password: bool = False


@router.get("/me", response_model=MeOut)
async def me(session: SessionDep, user: UserDep) -> MeOut:
    result = await session.execute(select(User).where(User.username == user.username))
    row = result.scalar_one_or_none()
    if not row or not row.is_active:
        raise HTTPException(status_code=401, detail="user disabled")
    return MeOut(
        username=row.username,
        role=row.role,
        must_change_password=row.must_change_password,
    )


class ChangePasswordIn(BaseModel):
    current_password: str = ""
    new_password: str = Field(min_length=8, max_length=256)


@router.post("/change-password", status_code=204)
async def change_password(
    session: SessionDep, user: UserDep, body: ChangePasswordIn
) -> None:
    result = await session.execute(select(User).where(User.username == user.username))
    row = result.scalar_one_or_none()
    if not row or not row.is_active:
        raise HTTPException(status_code=401, detail="user disabled")
    if not verify_password(body.current_password, row.password_hash):
        raise HTTPException(status_code=400, detail="current password is incorrect")
    if body.new_password == body.current_password:
        raise HTTPException(status_code=400, detail="new password must differ from current")
    row.password_hash = hash_password(body.new_password)
    row.must_change_password = False
    await session.commit()
