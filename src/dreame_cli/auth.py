"""Credential storage: only the DreameHome refresh token is persisted (in the OS keyring), never the password."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass

import keyring

SERVICE = "dreame-cli"
KEY = "account"


class NotLoggedInError(RuntimeError):
    def __init__(self) -> None:
        super().__init__("Not logged in. Run: dreame login --username <email> --country <us|eu|cn|...>")


@dataclass
class StoredAccount:
    username: str
    country: str
    account_type: str
    refresh_token: str


def load() -> StoredAccount:
    if not (raw := keyring.get_password(SERVICE, KEY)):
        raise NotLoggedInError()

    return StoredAccount(**json.loads(raw))


def save(account: StoredAccount) -> None:
    keyring.set_password(SERVICE, KEY, json.dumps(asdict(account)))


def clear() -> None:
    keyring.delete_password(SERVICE, KEY)
