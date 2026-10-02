"""FastAPI dependency: Bearer token → User row.

Security model (public-internet deployment):
- Identity comes ONLY from the HMAC-signed token issued by /auth/login.
- Client-supplied user_id (query param, path, or body field) is NEVER
  trusted — routers must use `user: User = Depends(get_current_user)`
  and derive user_id from `user.id`.
- Object endpoints additionally check ownership (`obj.user_id == user.id`)
  and return 404 (not 403) for other users' objects, to avoid leaking
  existence.

Exception: capability-URL image endpoints (uploads by uuid hex name,
attachments by unguessable storage key) stay tokenless because browser
<img> tags cannot send Authorization headers.
"""

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy.orm import Session

from app.core import security
from app.database import get_db
from app.models.user import User


def get_current_user(
    authorization: str = Header(default=""),
    db: Session = Depends(get_db),
) -> User:
    """Resolve the Authorization: Bearer <token> header to a User row.

    Raises 401 for missing/invalid/expired tokens or deleted users.
    """
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "缺少认证令牌")
    user_id = security.parse_token(token)
    if user_id is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "令牌无效或已过期")
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "用户不存在")
    return user
