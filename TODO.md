# TODO: 账户密码登录

## Backend
- [x] uv add bcrypt
- [x] users model: password_hash column
- [x] core/security.py (hash/verify/token)
- [x] schemas/auth.py
- [x] routers/auth.py + main.py registration
- [x] alembic migration (e4a2c1f07b31)
- [x] tests/test_auth.py — 8 passed; full suite 220 passed, 6 skipped

## Frontend
- [x] lib/auth.tsx AuthContext (+ lib/queryClient.ts shared instance)
- [x] api.ts bearer header
- [x] routes/login.tsx (responsive, desktop+mobile)
- [x] App.tsx RequireAuth
- [x] de-hardcode user_id=1 (all 13 occurrences)
- [x] TopBar logout + user avatar
- [x] tsc --noEmit clean, vite build OK

## Verified
- [x] live smoke test: register/login/me/wrong-pw/bad-token, DB stores `$2b$12$` bcrypt

## Deploy note
- `cd backend && uv run alembic upgrade head`
- set `SECRET_KEY` in backend `.env` (else tokens invalidate on every restart)
