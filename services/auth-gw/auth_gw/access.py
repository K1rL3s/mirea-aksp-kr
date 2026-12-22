from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Protocol
from uuid import UUID, uuid4

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError


class Role(StrEnum):
    CLIENT = "client"
    OPERATOR = "operator"


class ApiError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class License:
    number: str
    expires_on: date
    status: str = "pending"

    @property
    def current_status(self) -> str:
        if self.expires_on < datetime.now(UTC).date():
            return "expired"
        return self.status

    def matches(self, number: str, expires_on: date) -> bool:
        return self.number == number and self.expires_on == expires_on


@dataclass(frozen=True)
class Account:
    user_id: UUID
    email: str
    password_hash: str
    role: Role
    license: License | None = None

    @property
    def license_status(self) -> str:
        return self.license.current_status if self.license else "missing"


class Accounts(Protocol):
    def find_by_email(self, email: str) -> Account | None: ...

    def find_by_id(self, user_id: UUID) -> Account | None: ...

    def add(self, account: Account) -> bool: ...

    def change_license(
        self,
        user_id: UUID,
        change: Callable[[License | None], License],
    ) -> License | None: ...


class Access:
    def __init__(self, accounts: Accounts) -> None:
        self.accounts = accounts
        self.passwords = PasswordHasher()

    def register(self, email: str, password: str) -> Account:
        account = self.new_account(email, password, Role.CLIENT)
        if not self.accounts.add(account):
            raise ApiError("email_exists")
        return account

    def seed_operator(self, email: str, password: str) -> None:
        existing = self.accounts.find_by_email(email)
        if existing is None:
            if self.accounts.add(self.new_account(email, password, Role.OPERATOR)):
                return
            existing = self.accounts.find_by_email(email)
        if existing is None or existing.role != Role.OPERATOR:
            raise RuntimeError("The demo operator email is already in use")

    def login(self, email: str, password: str) -> Account:
        account = self.accounts.find_by_email(email)
        if account is None:
            raise ApiError("unauthorized")
        try:
            self.passwords.verify(account.password_hash, password)
        except VerifyMismatchError as error:
            raise ApiError("unauthorized") from error
        return account

    def require_account(self, user_id: UUID) -> Account:
        account = self.accounts.find_by_id(user_id)
        if account is None:
            raise ApiError("unauthorized")
        return account

    def submit_license(self, user_id: UUID, number: str, expires_on: date) -> License:
        def submit(current: License | None) -> License:
            if current and current.matches(number, expires_on):
                return current
            return License(number, expires_on)

        result = self.accounts.change_license(user_id, submit)
        if result is None:
            raise ApiError("unauthorized")
        return result

    def verify_license(self, user_id: UUID, number: str, expires_on: date) -> License:
        def verify(current: License | None) -> License:
            if current is None or current.current_status == "expired":
                raise ApiError("license_unavailable")
            if not current.matches(number, expires_on):
                raise ApiError("license_changed")
            return License(number, expires_on, "verified")

        result = self.accounts.change_license(user_id, verify)
        if result is None:
            raise ApiError("license_unavailable")
        return result

    def new_account(self, email: str, password: str, role: Role) -> Account:
        return Account(uuid4(), email, self.passwords.hash(password), role)
