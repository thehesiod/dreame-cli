"""Thin adapter over Tasshack's DreameHome cloud protocol.

Design rule: everything here speaks raw MIoT (siid/piid/aiid) and raw cloud API calls, so features Tasshack
doesn't model (schedule editing, new properties on newer models) can be built on top without patching vendor code.
All reach-ins to Tasshack private attributes live in this file only.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from dreame.protocol import DreameVacuumDreameHomeCloudProtocol

from dreame_cli import auth


class CloudError(RuntimeError):
    pass


@dataclass(frozen=True)
class PropKey:
    siid: int
    piid: int

    @classmethod
    def parse(cls, text: str) -> PropKey:
        siid, piid = text.split(".")
        return cls(int(siid), int(piid))

    def __str__(self) -> str:
        return f"{self.siid}.{self.piid}"


class DreameCloud:
    def __init__(self, proto: DreameVacuumDreameHomeCloudProtocol, account: auth.StoredAccount) -> None:
        self._proto = proto
        self._account = account

    @classmethod
    def login_with_password(cls, username: str, password: str, country: str, account_type: str = "dreame") -> DreameCloud:
        proto = DreameVacuumDreameHomeCloudProtocol(username, password, account_type, country)
        if not proto.login():
            raise CloudError("DreameHome login failed (see log above)")

        account = auth.StoredAccount(username, country, account_type, proto.auth_key)
        auth.save(account)
        return cls(proto, account)

    @classmethod
    def from_keyring(cls) -> DreameCloud:
        account = auth.load()
        # No password: refresh-token grant only, so a bad token can't trigger password-attempt lockouts.
        proto = DreameVacuumDreameHomeCloudProtocol(
            account.username, None, account.account_type, account.country, auth_key=account.refresh_token
        )
        if not proto.login():
            raise CloudError("Refresh-token login failed; run `dreame login` again")

        cloud = cls(proto, account)
        cloud._persist_rotated_token()
        return cloud

    def _persist_rotated_token(self) -> None:
        if (token := self._proto.auth_key) and token != self._account.refresh_token:
            self._account.refresh_token = token
            auth.save(self._account)

    # ---- account-level ----

    def devices(self) -> list[dict[str, Any]]:
        if (data := self._proto.get_devices()) is None:
            raise CloudError("device list request failed")

        return list(data["page"]["records"])

    def device(self, did: str) -> DreameDevice:
        self._proto._did = str(did)
        if not self._proto.get_device_info():
            raise CloudError(f"device info request failed for did={did}")

        return DreameDevice(self._proto, {attr: getattr(self._proto, attr) for attr in DEVICE_CONTEXT})

    def disconnect(self) -> None:
        self._proto.disconnect()


# Per-device fields Tasshack's cloud session keeps on itself (set by get_device_info -> _handle_device_info). One
# session serves every device, so each DreameDevice restores its own copy before each call; without this, every
# device object silently talks to whichever device was selected last.
DEVICE_CONTEXT = ("_did", "_uid", "_model", "_host", "_stream_key")


class DreameDevice:
    """Raw MIoT access to one device. Higher-level features (schedule, settings) compose these."""

    def __init__(self, proto: DreameVacuumDreameHomeCloudProtocol, context: dict[str, Any]) -> None:
        self._proto = proto
        self._context = context

    def _activate(self) -> DreameVacuumDreameHomeCloudProtocol:
        for attr, value in self._context.items():
            setattr(self._proto, attr, value)
        return self._proto

    @property
    def did(self) -> str:
        return str(self._context["_did"])

    @property
    def model(self) -> str:
        return self._context["_model"]

    def send(self, method: str, params: Any) -> Any:
        if (result := self._activate().send(method, params)) is None:
            raise CloudError(f"{method} returned no result")

        return result

    def get_props(self, keys: list[PropKey]) -> dict[str, Any]:
        result = self.send("get_properties", [{"did": str(k), "siid": k.siid, "piid": k.piid} for k in keys])
        # "did" is an echo key we set to "siid.piid"; error replies omit siid/piid but keep it.
        return {r["did"]: r.get("value") if r.get("code", 0) == 0 else {"error": r.get("code")} for r in result}

    def set_props(self, values: dict[PropKey, Any]) -> list[dict[str, Any]]:
        return self.send(
            "set_properties", [{"did": self.did, "siid": k.siid, "piid": k.piid, "value": v} for k, v in values.items()]
        )

    def action(self, siid: int, aiid: int, params: list[Any] | None = None) -> Any:
        return self.send("action", {"did": self.did, "siid": siid, "aiid": aiid, "in": params or []})

    def device_info(self) -> dict[str, Any]:
        """Cloud device record (model, fw_ver, ...) in the shape Tasshack's DreameVacuumDeviceInfo expects."""
        if not (info := self._activate().get_device_info()):
            raise CloudError("device info request failed")

        return info

    def download_file(self, object_name: str) -> bytes:
        """Fetch a device file (e.g. the saved-map list) from Dreame's object storage."""
        if not (url := self._activate().get_interim_file_url(object_name)):
            raise CloudError(f"no download URL for {object_name}")
        if (data := self._proto.get_file(url)) is None:
            raise CloudError(f"download failed for {object_name}")

        return data

    def download_object(self, object_name: str) -> bytes:
        """Fetch a stored object (e.g. an obstacle photo) via the non-interim file URL."""
        if not (url := self._activate().get_file_url(object_name)):
            raise CloudError(f"no download URL for {object_name}")
        if (data := self._proto.get_file(url)) is None:
            raise CloudError(f"download failed for {object_name}")

        return data

    def cloud_props(self, keys: list[str]) -> Any:
        """Cloud-cached property snapshot (no round-trip to the robot)."""
        return self._activate().get_properties(",".join(keys))
