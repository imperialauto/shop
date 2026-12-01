"""Prints a new VAPID key pair for phone alerts (Web Push). Run once, then set these on the service:

    VAPID_PUBLIC_KEY=...   VAPID_PRIVATE_KEY=...   VAPID_SUBJECT=mailto:you@example.com

Keep the private key secret (a Railway variable, never in git). A new pair means every phone has to
turn alerts on again, so only make one when setting up or when the old key may have leaked.
Usage: python scripts/make_vapid_keys.py
"""
import base64

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def main() -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    public = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    private = key.private_numbers().private_value.to_bytes(32, "big")
    print(f"VAPID_PUBLIC_KEY={b64u(public)}")
    print(f"VAPID_PRIVATE_KEY={b64u(private)}")
    print("VAPID_SUBJECT=mailto:")  # finish with the shop's own address


if __name__ == "__main__":
    main()
