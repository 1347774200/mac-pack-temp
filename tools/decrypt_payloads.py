#!/usr/bin/env python3
from __future__ import annotations

import io
import os
import tarfile
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ROOT = Path(__file__).resolve().parents[1]
PAYLOADS = ROOT / "payloads"


def main() -> None:
    key_hex = os.environ["PACK_KEY"].strip()
    key = bytes.fromhex(key_hex)
    out_base = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "unpacked"
    out_base.mkdir(parents=True, exist_ok=True)

    for rid in ("osx-arm64", "osx-x64"):
        parts = sorted(PAYLOADS.glob(f"{rid}.enc.part*"))
        if not parts:
            raise FileNotFoundError(f"Missing encrypted chunks for {rid}")
        blob = b"".join(p.read_bytes() for p in parts)
        nonce, ct_and_tag = blob[:12], blob[12:]
        tar_gz = AESGCM(key).decrypt(nonce, ct_and_tag, None)

        dest = out_base / rid
        dest.mkdir(parents=True, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(tar_gz), mode="r:gz") as tf:
            tf.extractall(dest)
        print(f"[{rid}] Decrypted & unpacked -> {dest}")


if __name__ == "__main__":
    main()
