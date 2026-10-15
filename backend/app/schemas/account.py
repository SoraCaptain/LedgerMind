from datetime import datetime
from decimal import Decimal
from typing import List, Optional

from pydantic import BaseModel, field_validator

from app.models.account import AccountType


def normalize_aliases(v: Optional[List[str]]) -> Optional[List[str]]:
    """Shared alias normalizer: strip, drop empties, dedupe case-insensitively
    (matching is CI, so Wallet/wallet would be redundant). None/[] stay as-is —
    None = untouched (update), [] = clear."""
    if v is None:
        return None
    seen: set[str] = set()
    out: List[str] = []
    for raw in v:
        a = str(raw).strip()
        if a and a.lower() not in seen:
            seen.add(a.lower())
            out.append(a)
    return out


class AccountBase(BaseModel):
    name: str
    type: AccountType
    default_currency: str = "CNY"
    balance: Decimal = Decimal("0.00")
    notes: Optional[str] = None
    aliases: Optional[List[str]] = None
    # card/account number for statement auto-match; spaces stripped
    number: Optional[str] = None
    # off-book: funds not the user's — txns paying from this account are
    # excluded from stats/asset totals unless explicitly included
    off_book: bool = False

    @field_validator("aliases")
    @classmethod
    def validate_aliases(cls, v: Optional[List[str]]) -> Optional[List[str]]:
        return normalize_aliases(v)

    @field_validator("number")
    @classmethod
    def validate_number(cls, v: Optional[str]) -> Optional[str]:
        v = (v or "").strip() or None
        return v.replace(" ", "") if v else v

    @field_validator("default_currency")
    @classmethod
    def validate_currency(cls, v: str) -> str:
        if len(v) != 3:
            raise ValueError("Currency must be a 3-letter ISO 4217 code")
        return v.upper()


class AccountCreate(AccountBase):
    pass


class AccountUpdate(BaseModel):
    name: Optional[str] = None
    type: Optional[AccountType] = None
    default_currency: Optional[str] = None
    notes: Optional[str] = None
    aliases: Optional[List[str]] = None
    off_book: Optional[bool] = None
    number: Optional[str] = None

    @field_validator("aliases")
    @classmethod
    def validate_aliases(cls, v: Optional[List[str]]) -> Optional[List[str]]:
        return normalize_aliases(v)

    @field_validator("number")
    @classmethod
    def validate_number(cls, v: Optional[str]) -> Optional[str]:
        v = (v or "").strip() or None
        return v.replace(" ", "") if v else v

    @field_validator("default_currency")
    @classmethod
    def validate_currency(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and len(v) != 3:
            raise ValueError("Currency must be a 3-letter ISO 4217 code")
        return v.upper() if v else v


class AccountReorder(BaseModel):
    """Full-list reorder: listed ids get sort_order = 1..N (in list order);
    any of the user's accounts NOT listed are reset to NULL (back to the
    alphabetical default). An empty list resets everything to NULL."""

    account_ids: List[int] = []


class AccountSummary(BaseModel):
    """Income/expense totals of one account, in the account's own currency."""

    currency: str
    total_income: Decimal
    total_expense: Decimal


class AccountRead(AccountBase):
    id: int
    sort_order: Optional[int] = None
    created_at: datetime

    model_config = {"from_attributes": True}

    @field_validator("default_currency")
    @classmethod
    def validate_currency(cls, v: str) -> str:
        # Same name as AccountBase's validator → overrides it. The read path
        # must tolerate legacy/dirty rows (e.g. '' written by the agent path
        # before validation existed) without failing the whole list.
        return v.upper() if len(v) == 3 else v


class AccountMergeRequest(BaseModel):
    target_account_id: int
    execute: bool = False   # false = dry-run summary only, nothing mutates
    keep_source: bool = False  # true = migrate txns/adjustments only, keep the source account
