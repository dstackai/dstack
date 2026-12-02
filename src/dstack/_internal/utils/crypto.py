import os
from pathlib import Path
from typing import Optional, Tuple

from cryptography.hazmat.backends import default_backend as crypto_default_backend
from cryptography.hazmat.primitives import serialization as crypto_serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa


def generate_rsa_key_pair(private_key_path: Path, public_key_path: Optional[Path] = None):
    if public_key_path is None:
        public_key_path = private_key_path.with_suffix(private_key_path.suffix + ".pub")

    private_bytes, public_bytes = generate_rsa_key_pair_bytes()

    def key_opener(path, flags):
        return os.open(path, flags, 0o600)

    with open(private_key_path, "wb", opener=key_opener) as f:
        f.write(private_bytes)
    with open(public_key_path, "wb", opener=key_opener) as f:
        f.write(public_bytes)


def generate_rsa_key_pair_bytes(comment: str = "dstack") -> Tuple[bytes, bytes]:
    key = rsa.generate_private_key(
        backend=crypto_default_backend(), public_exponent=65537, key_size=2048
    )
    private_bytes = key.private_bytes(
        crypto_serialization.Encoding.PEM,
        crypto_serialization.PrivateFormat.PKCS8,
        crypto_serialization.NoEncryption(),
    )
    public_bytes = key.public_key().public_bytes(
        crypto_serialization.Encoding.OpenSSH,
        crypto_serialization.PublicFormat.OpenSSH,
    )
    public_bytes += f" {comment}\n".encode()

    return private_bytes, public_bytes


def generate_ed25519_key_pair_bytes(comment: str = "dstack") -> Tuple[bytes, bytes]:
    """
    Returns an Ed25519 key pair: the private key in the OpenSSH format and the public key in
    the `authorized_keys` format. Unlike RSA, generating the key takes microseconds, so it is
    safe to call in the event loop.
    """
    key = ed25519.Ed25519PrivateKey.generate()
    private_bytes = key.private_bytes(
        crypto_serialization.Encoding.PEM,
        crypto_serialization.PrivateFormat.OpenSSH,
        crypto_serialization.NoEncryption(),
    )
    public_bytes = key.public_key().public_bytes(
        crypto_serialization.Encoding.OpenSSH,
        crypto_serialization.PublicFormat.OpenSSH,
    )
    public_bytes += f" {comment}\n".encode()

    return private_bytes, public_bytes
