"""Auth endpoints — account+password login for web/mobile frontend.

Trust model note: this is a single-household homelab deployment. `register`
against a phone that already exists BUT has no password set (i.e. a user
auto-created by the Signal webhook) *claims* that account by setting its
password — that's how Signal users attach web access to their existing data.
Phishing someone else's Signal number is out of threat scope here; if this
ever goes multi-tenant, replace claiming with an out-of-band verification.
"""

import re
import secrets
import structlog
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.core import security
from app.core.config import settings
from app.core.deps import get_current_user
from app.core.ratelimit import SlidingWindowLimiter, client_ip
from app.database import get_db
from app.models.user import User
from app.schemas.auth import AuthOut, LoginIn, RegisterIn
from app.schemas.user import UserRead

router = APIRouter(prefix="/auth", tags=["auth"])
logger = structlog.get_logger()

# Brute-force guard shared by /auth/login and /auth/register, per client IP.
_auth_limiter = SlidingWindowLimiter(settings.AUTH_RATE_LIMIT_PER_MIN)


def _rate_limit(request: Request) -> None:
    _auth_limiter.check(client_ip(request))


def _phone_variants(phone: str) -> list[str]:
    """Lookups try the raw input plus a normalized form (spaces/dashes/
    parens stripped, missing leading '+' added) so `85269934836` matches
    the stored `+85269934836`."""
    cleaned = re.sub(r"[\s()\-.]", "", phone)
    variants = [phone]
    if cleaned and cleaned != phone:
        variants.append(cleaned)
    if cleaned and cleaned.isdigit() and not cleaned.startswith("+"):
        variants.append("+" + cleaned)
    return list(dict.fromkeys(v for v in variants if v))


def _find_user(db: Session, phone: str) -> Optional[User]:
    return db.query(User).filter(User.phone.in_(_phone_variants(phone))).first()


def _auth_out(user: User) -> AuthOut:
    return AuthOut(
        token=security.create_token(user.id),
        expires_in=security.TOKEN_TTL_SECONDS,
        user=UserRead.model_validate(user),
    )


@router.post("/register", response_model=AuthOut, status_code=status.HTTP_201_CREATED, dependencies=[Depends(_rate_limit)])
def register(body: RegisterIn, db: Session = Depends(get_db)):
    if not settings.REGISTER_INVITE_CODE:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "注册未开放（未配置邀请码）")
    if not secrets.compare_digest(body.invite_code, settings.REGISTER_INVITE_CODE):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "邀请码无效")
    user = _find_user(db, body.phone)
    if user is None:
        user = User(phone=body.phone, name=body.name)
        user.password_hash = security.hash_password(body.password)
        db.add(user)
        db.commit()
        db.refresh(user)
        logger.info("auth_registered", user_id=user.id, phone=body.phone)
        return _auth_out(user)

    if user.password_hash:
        # Account already has credentials — registering again would be a takeover.
        raise HTTPException(status.HTTP_409_CONFLICT, "该账号已存在，请直接登录")
    # Password-less Signal user: attach a password (see trust model note above).
    user.password_hash = security.hash_password(body.password)
    if body.name and not user.name:
        user.name = body.name
    db.commit()
    db.refresh(user)
    logger.info("auth_claimed_signal_user", user_id=user.id, phone=body.phone)
    return _auth_out(user)


@router.post("/login", response_model=AuthOut, dependencies=[Depends(_rate_limit)])
def login(body: LoginIn, db: Session = Depends(get_db)):
    user = _find_user(db, body.phone)
    if user is None or not user.password_hash or not security.verify_password(body.password, user.password_hash):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "手机号或密码错误")
    return _auth_out(user)


@router.get("/me", response_model=UserRead)
def me(user: User = Depends(get_current_user)):
    return user
