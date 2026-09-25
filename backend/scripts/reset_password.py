#!/usr/bin/env python3
"""Reset a user's web-login password from the local shell.

For when you know the phone but not the password (typo'd at registration,
password manager lost it, …). Local shell access == admin on this homelab,
so no old-password verification is required — that's the recovery path by
design (the online /auth endpoints never allow blind overwrites).

Usage (from backend/):
    uv run python scripts/reset_password.py                    # prompts for phone + new password
    uv run python scripts/reset_password.py --phone +85269934836

Password is read via getpass (hidden, never in shell history) and stored
as a bcrypt hash — plaintext is never persisted.
"""

import argparse
import getpass
import sys

from app.core import security
from app.database import SessionLocal
from app.models.user import User


def main() -> int:
    parser = argparse.ArgumentParser(description="Reset a user's web password (bcrypt).")
    parser.add_argument("--phone", help="user phone (E.164, e.g. +85269934836); prompted if omitted")
    args = parser.parse_args()

    phone = args.phone or input("手机号: ").strip()
    if not phone:
        print("✗ 手机号不能为空")
        return 1

    session = SessionLocal()
    try:
        user = session.query(User).filter(User.phone == phone).first()
        if not user:
            # friendlier retry for the common missing-'+' typo
            alt = phone[1:] if phone.startswith("+") else f"+{phone}"
            user = session.query(User).filter(User.phone == alt).first()
            if user:
                print(f"ℹ 按 {user.phone} 匹配到用户")
        if not user:
            print(f"✗ 找不到手机号为 {phone} 的用户")
            return 1

        print(f"目标用户: id={user.id}  phone={user.phone}  name={user.name or '(无)'}")

        while True:
            new_pw = getpass.getpass("新密码 (≥6位, 输入不回显): ")
            if len(new_pw) < 6:
                print("✗ 密码至少 6 位，请重试")
                continue
            if new_pw != getpass.getpass("再输入一次确认: "):
                print("✗ 两次输入不一致，请重试")
                continue
            break

        user.password_hash = security.hash_password(new_pw)
        session.commit()
        print(f"✓ 已重置 user_id={user.id} 的密码（bcrypt 哈希），现在可以用新密码登录了")
        return 0
    finally:
        session.close()


if __name__ == "__main__":
    sys.exit(main())
