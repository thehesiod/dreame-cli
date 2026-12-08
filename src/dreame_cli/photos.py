"""Obstacle photos the robot's camera takes during a run (AI obstacle detection).

Each obstacle in a map (live or a run log) carries file_name, object_id and key. The photo is a cloud object
`<file_name>-<object_id>`: base64 text whose part after the first ',' is AES-ECB encrypted with
md5(key) (raw bytes) and PKCS7-padded — the cloud path of Tasshack's get_obstacle_image. Verified on the L10s
2026-12-05. Models with `local_storage` keep photos on the robot instead (RSA key exchange); not handled here.
"""

from __future__ import annotations

import base64
import hashlib
from pathlib import Path

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from dreame_cli.cloud import DreameDevice

PHOTO_DIR = Path.home() / ".dreame-cli" / "photos"


class PhotoUnavailable(RuntimeError):
    pass


def fetch(device: DreameDevice, obstacle) -> bytes:
    if not (obstacle.file_name and obstacle.key):
        raise PhotoUnavailable("obstacle has no photo")
    obj = f"{obstacle.file_name}-{obstacle.object_id}" if obstacle.object_id else obstacle.file_name
    text = base64.b64encode(device.download_object(obj)).decode()
    data = base64.b64decode(text[text.find(",") + 1 :])
    # AES-ECB is Dreame's own format for these photos: we decrypt what the robot uploaded, we don't choose the cipher.
    decryptor = Cipher(algorithms.AES(bytes.fromhex(hashlib.md5(obstacle.key.encode()).hexdigest())), modes.ECB()).decryptor()
    unpadder = padding.PKCS7(128).unpadder()
    image = unpadder.update(decryptor.update(data) + decryptor.finalize()) + unpadder.finalize()
    if not image.startswith(b"\xff\xd8"):
        raise PhotoUnavailable("decrypted data is not a JPEG")

    return image


def save(device: DreameDevice, obstacle, folder: Path, label: str) -> Path:
    """Download one obstacle photo into folder as <label>.jpg (label must already be filename-safe)."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{label}.jpg"
    path.write_bytes(fetch(device, obstacle))
    return path
