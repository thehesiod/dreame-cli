"""Obstacle photos the robot's camera takes during a run (AI obstacle detection).

Each obstacle in a map (live or a run log) carries file_name, object_id and key. The photo is a cloud object
`<file_name>-<object_id>`: the download is the raw AES-ECB ciphertext, keyed with md5(key) (raw bytes) and
PKCS7-padded — the cloud path of Tasshack's get_obstacle_image (its base64 encode -> find(',') -> decode round-trip is
a no-op on these bytes). Verified on the L10s 2026-12-05. Models with `local_storage` keep photos on the robot instead (RSA key exchange); not handled here.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from dreame_cli.cloud import DreameDevice

PHOTO_DIR = Path.home() / ".dreame-cli" / "photos"
SAFE_COMPONENT = re.compile(r"[A-Za-z0-9_-]+")  # no dots or separators: never '..', never a nested or absolute path


class PhotoUnavailable(RuntimeError):
    pass


def fetch(device: DreameDevice, obstacle) -> bytes:
    if not (obstacle.file_name and obstacle.key):
        raise PhotoUnavailable("obstacle has no photo")
    obj = f"{obstacle.file_name}-{obstacle.object_id}" if obstacle.object_id else obstacle.file_name
    data = device.download_object(obj)
    # AES-ECB is Dreame's own format for these photos: we decrypt what the robot uploaded, we don't choose the cipher.
    decryptor = Cipher(algorithms.AES(bytes.fromhex(hashlib.md5(obstacle.key.encode()).hexdigest())), modes.ECB()).decryptor()
    unpadder = padding.PKCS7(128).unpadder()
    try:  # partial block / bad padding: this photo is corrupt or keyed differently, not a reason to abort a sync
        image = unpadder.update(decryptor.update(data) + decryptor.finalize()) + unpadder.finalize()
    except ValueError as ex:
        raise PhotoUnavailable(f"decryption failed: {ex}") from ex
    if not image.startswith(b"\xff\xd8"):
        raise PhotoUnavailable("decrypted data is not a JPEG")

    return image


def save(device: DreameDevice, obstacle, run: str, label: str) -> Path:
    """Download one obstacle photo to PHOTO_DIR/<did>/<run>/<label>.jpg. did and label come from the cloud, so every
    component must be a plain name and the result must stay under PHOTO_DIR."""
    if bad := [c for c in (device.did, run, label) if not SAFE_COMPONENT.fullmatch(c)]:
        raise PhotoUnavailable(f"unsafe photo path component(s) from cloud data: {bad!r}")
    path = (PHOTO_DIR / device.did / run / f"{label}.jpg").resolve()
    if not path.is_relative_to(PHOTO_DIR.resolve()):
        raise PhotoUnavailable(f"photo path escapes {PHOTO_DIR}: {path}")

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(fetch(device, obstacle))
    return path
