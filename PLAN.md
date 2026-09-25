# Plan: 账户密码登录 (Web + Mobile)

## Backend
1. `uv add bcrypt` — password hashing (ARM64 wheels available)
2. `app/models/user.py`: add `password_hash: Mapped[Optional[str]]` (String(255), nullable — Signal-only users have none)
3. `app/core/security.py`: bcrypt hash/verify + stateless HMAC-signed token (`SECRET_KEY` env; random fallback w/ warning)
4. `app/schemas/auth.py`: RegisterIn / LoginIn / AuthOut
5. `app/routers/auth.py`:
   - `POST /auth/register` — new user, or claim existing password-less user (homelab trust model, documented)
   - `POST /auth/login` — verify → 401 on mismatch
   - `GET /auth/me` — Bearer token → UserRead
6. Alembic migration `add_users_password_hash`; register router in `main.py`
7. Tests `tests/test_auth.py`: register/login, wrong-password 401, dup 409, hash-not-plaintext

NOT in scope: gating every existing API endpoint (Signal webhook uses them internally; frontend guard is UX-level).

## Frontend
1. `lib/auth.tsx`: AuthContext (user/token/login/register/logout) persisted in localStorage
2. `api.ts`: attach `Authorization: Bearer` when token present
3. `routes/login.tsx`: responsive 登录/注册 page (single page covers desktop + mobile, matches Tailwind theme tokens)
4. `App.tsx`: `/login` public; all other routes behind `RequireAuth`
5. Replace hardcoded `user_id=1` with logged-in user id (ledgers/transactions/budgets/account-detail/chat/LedgerSwitcher/reports/dashboard)
6. TopBar: user name + 退出 button
