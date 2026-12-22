from asyncio import timeout
from collections.abc import Callable
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection, OperationalError as PostgresOperationalError
from psycopg.errors import UniqueViolation
from sqlalchemy import (
    Column,
    Date,
    Engine,
    ForeignKey,
    MetaData,
    Select,
    String,
    Table,
    Text,
    Uuid,
    select,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError

from .access import Account, ApiError, License, Role

metadata = MetaData()
users = Table(
    "users",
    metadata,
    Column("user_id", Uuid, primary_key=True),
    Column("email", Text, nullable=False),
    Column("password_hash", Text, nullable=False),
    Column("role", Text, nullable=False),
)
licenses = Table(
    "driver_licenses",
    metadata,
    Column("user_id", Uuid, ForeignKey("users.user_id"), primary_key=True),
    Column("number", String(10), nullable=False),
    Column("expires_on", Date, nullable=False),
    Column("status", Text, nullable=False),
)
account_query = select(
    users,
    licenses.c.number,
    licenses.c.expires_on,
    licenses.c.status,
).select_from(users.outerjoin(licenses))


class PostgresAccounts:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def find_by_email(self, email: str) -> Account | None:
        return self.find(account_query.where(users.c.email == email))

    def find_by_id(self, user_id: UUID) -> Account | None:
        return self.find(account_query.where(users.c.user_id == user_id))

    def find(self, statement: Select[Any]) -> Account | None:
        with self.engine.connect() as connection:
            record = connection.execute(statement).one_or_none()
        if record is None:
            return None
        license = (
            License(record.number, record.expires_on, record.status)
            if record.number is not None
            else None
        )
        return Account(
            record.user_id,
            record.email,
            record.password_hash,
            Role(record.role),
            license,
        )

    def add(self, account: Account) -> bool:
        statement = (
            insert(users)
            .values(
                user_id=account.user_id,
                email=account.email,
                password_hash=account.password_hash,
                role=account.role,
            )
            .on_conflict_do_nothing(index_elements=[users.c.email])
            .returning(users.c.user_id)
        )
        with self.engine.begin() as connection:
            return connection.execute(statement).scalar_one_or_none() is not None

    def change_license(
        self,
        user_id: UUID,
        change: Callable[[License | None], License],
    ) -> License | None:
        try:
            with self.engine.begin() as connection:
                user = connection.execute(
                    select(users.c.user_id)
                    .where(users.c.user_id == user_id)
                    .with_for_update(),
                ).scalar_one_or_none()
                if user is None:
                    return None
                record = connection.execute(
                    select(licenses)
                    .where(licenses.c.user_id == user_id)
                    .with_for_update(),
                ).one_or_none()
                current = (
                    License(record.number, record.expires_on, record.status)
                    if record
                    else None
                )
                updated = change(current)
                if updated != current:
                    values = {
                        "number": updated.number,
                        "expires_on": updated.expires_on,
                        "status": updated.status,
                    }
                    connection.execute(
                        insert(licenses)
                        .values(user_id=user_id, **values)
                        .on_conflict_do_update(
                            index_elements=[licenses.c.user_id],
                            set_=values,
                        ),
                    )
                return updated
        except IntegrityError as error:
            if (
                isinstance(error.orig, UniqueViolation)
                and error.orig.diag.constraint_name == "uq_driver_licenses_number"
            ):
                raise ApiError("license_in_use") from error
            raise

    async def check(self) -> None:
        parameters = self.engine.url.translate_connect_args(
            username="user",
            database="dbname",
        )
        try:
            async with timeout(1.5):
                connection = await AsyncConnection.connect(**parameters)
                await connection.close()
        except (TimeoutError, PostgresOperationalError) as error:
            raise ApiError("dependency_unavailable") from error
