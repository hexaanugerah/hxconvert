from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.errors import ConflictError, ValidationAppError
from app.core.rate_limit import enforce_rate_limit
from app.core.storage import remove_job_files
from app.core.security import (
    ACCESS_COOKIE,
    GUEST_COOKIE,
    AuthError,
    cookie_options,
    create_access_token,
    get_current_user,
    get_optional_user,
    hash_password,
    verify_password,
)
from app.models.conversion import ConversionJob
from app.models.user import User
from app.repositories.conversions import delete_job
from app.schemas.auth import (
    AuthResponse,
    ChangePasswordRequest,
    DeleteAccountRequest,
    LoginRequest,
    RegisterRequest,
    UpdateProfileRequest,
    UserOut,
)
from app.services.result_cache import remove as remove_cached_result

router = APIRouter(prefix="/auth", tags=["auth"])

# bcrypt hash of a throwaway value. Verifying against it when the email does not
# exist keeps the failed-login response time the same as a wrong password, so
# accounts cannot be enumerated by timing.
_TIMING_EQUALISER_HASH = (
    "$2b$12$ErHigJBY8fGlE4RdunUo6uREOGTNj2e8GnwqxlC5jVhXe66TXsfQu"
)


def _set_auth_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        ACCESS_COOKIE,
        token,
        max_age=settings.access_token_expire_minutes * 60,
        **cookie_options(),
    )


def _claim_guest_jobs(db: Session, request: Request, user: User) -> None:
    guest_id = request.cookies.get(GUEST_COOKIE)
    if not guest_id:
        return
    db.execute(
        update(ConversionJob)
        .where(ConversionJob.guest_id == guest_id, ConversionJob.user_id.is_(None))
        .values(user_id=user.id, guest_id=None)
    )
    db.commit()


@router.post("/register", response_model=AuthResponse, status_code=201)
def register(
    payload: RegisterRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    _rate=Depends(enforce_rate_limit),
):
    existing = db.scalar(select(User).where(User.email == payload.email))
    if existing:
        raise ConflictError("An account with that email already exists.")
    user = User(name=payload.name, email=payload.email, password_hash=hash_password(payload.password))
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        # Two concurrent registrations can both pass the SELECT above; the
        # unique constraint is the real guard and must answer 409, not 500.
        db.rollback()
        raise ConflictError("An account with that email already exists.")
    db.refresh(user)
    _claim_guest_jobs(db, request, user)
    token = create_access_token(user.id, user.token_version)
    _set_auth_cookie(response, token)
    response.delete_cookie(GUEST_COOKIE)
    return AuthResponse(user=UserOut.model_validate(user), access_token=token)


@router.post("/login", response_model=AuthResponse)
def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    _rate=Depends(enforce_rate_limit),
):
    user = db.scalar(select(User).where(User.email == payload.email))
    if user is None:
        verify_password(payload.password, _TIMING_EQUALISER_HASH)
        raise AuthError("Email or password is incorrect.")
    if not verify_password(payload.password, user.password_hash):
        raise AuthError("Email or password is incorrect.")
    _claim_guest_jobs(db, request, user)
    token = create_access_token(user.id, user.token_version)
    _set_auth_cookie(response, token)
    response.delete_cookie(GUEST_COOKIE)
    return AuthResponse(user=UserOut.model_validate(user), access_token=token)


@router.post("/logout", status_code=204)
def logout(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    # A JWT stays valid until it expires, so deleting the cookie is not enough:
    # a copied token would still work. Bumping the user's token version revokes
    # every token issued before this logout.
    user = get_optional_user(request, db)
    if user is not None:
        user.token_version = (user.token_version or 0) + 1
        db.commit()
    response.delete_cookie(ACCESS_COOKIE, path="/")
    response.status_code = 204
    return response


@router.get("/me", response_model=UserOut)
def me(user: User = Depends(get_current_user)):
    return UserOut.model_validate(user)


@router.patch("/me", response_model=UserOut)
def update_profile(
    payload: UpdateProfileRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    changing_email = bool(payload.email and payload.email != user.email)
    if changing_email:
        # Changing the sign-in address is as sensitive as changing the password,
        # so the current password must be supplied. A missing or wrong password
        # is rejected before any other work happens.
        if not payload.current_password or not verify_password(
            payload.current_password, user.password_hash
        ):
            raise AuthError(
                "Masukkan kata sandi saat ini yang benar untuk mengubah email."
            )
        existing = db.scalar(select(User).where(User.email == payload.email, User.id != user.id))
        if existing:
            raise ConflictError("That email is already in use.")
        user.email = payload.email
    if payload.name is not None:
        if len(payload.name) < 2:
            raise ValidationAppError("Name must be at least 2 characters.")
        user.name = payload.name
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise ConflictError("That email is already in use.")
    db.refresh(user)
    return UserOut.model_validate(user)


@router.delete("/me", status_code=204)
def delete_account(
    payload: DeleteAccountRequest,
    response: Response,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete the account and everything it owns.

    Dropping the user row alone would leave the conversions behind: the foreign
    key cascades remove the job rows but not their files on disk, and the
    content-hash cache is keyed by content rather than by owner, so the deleted
    account's result would still be served to whoever uploads the same file.
    """
    if not verify_password(payload.password, user.password_hash):
        raise AuthError("Your password is incorrect.")
    jobs = list(db.scalars(select(ConversionJob).where(ConversionJob.user_id == user.id)).all())
    cache_keys = [job.cache_key for job in jobs if job.cache_key]
    for job in jobs:
        remove_job_files(job.id)
        delete_job(db, job)
    db.commit()
    db.delete(user)
    db.commit()
    for cache_key in cache_keys:
        remove_cached_result(cache_key)
    response.delete_cookie(ACCESS_COOKIE, path="/")
    response.delete_cookie(GUEST_COOKIE, path="/")
    response.status_code = 204
    return response


@router.post("/change-password", status_code=204)
def change_password(
    payload: ChangePasswordRequest,
    response: Response,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not verify_password(payload.current_password, user.password_hash):
        raise AuthError("Your current password is incorrect.")
    if verify_password(payload.new_password, user.password_hash):
        raise ValidationAppError(
            "Kata sandi baru harus berbeda dari kata sandi saat ini."
        )
    user.password_hash = hash_password(payload.new_password)
    # Revoke every existing token (including other devices), then hand the
    # current session a fresh one so it does not get logged out too.
    user.token_version = (user.token_version or 0) + 1
    db.commit()
    _set_auth_cookie(response, create_access_token(user.id, user.token_version))
    response.status_code = 204
    return response


@router.get("/session", response_model=dict)
def session_info(user: User | None = Depends(get_optional_user)):
    return {
        "authenticated": user is not None,
        "user": UserOut.model_validate(user).model_dump(mode="json") if user else None,
        "anonymous_allowed": settings.allow_anonymous,
    }
