#!/usr/bin/env python3
"""
setup_base_images.py

Downloads Alpine Linux base image ONCE and imports it into ~/.docksmith/.
Run this ONCE before any builds. After this, everything works offline.

Usage:
    sudo python3 setup_base_images.py
"""

import hashlib
import json
import os
import shutil
import sys
import tarfile
import tempfile
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

STATE_DIR  = Path.home() / ".docksmith"
IMAGES_DIR = STATE_DIR / "images"
LAYERS_DIR = STATE_DIR / "layers"
CACHE_DIR  = STATE_DIR / "cache"

def ensure_dirs():
    for d in (IMAGES_DIR, LAYERS_DIR, CACHE_DIR):
        d.mkdir(parents=True, exist_ok=True)

def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return "sha256:" + h.hexdigest()

def sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()

def save_image(manifest: dict):
    name = manifest["name"]
    tag  = manifest["tag"]
    tmp  = dict(manifest)
    tmp["digest"] = ""
    canonical = json.dumps(tmp, sort_keys=True, separators=(",", ":"))
    digest = sha256_bytes(canonical.encode())
    manifest["digest"] = digest
    p = IMAGES_DIR / f"{name}_{tag}.json"
    with open(p, "w") as f:
        json.dump(manifest, f, indent=2)
    print(f"  Manifest written: {p.name}  (digest: {digest[:19]}...)")
    return digest

def robust_download(url: str, dest: Path, max_retries: int = 5):
    """Download url to dest with resume-on-retry support."""
    for attempt in range(1, max_retries + 1):
        existing_size = dest.stat().st_size if dest.exists() else 0

        headers = {}
        if existing_size > 0:
            headers["Range"] = f"bytes={existing_size}-"
            print(f"  Resuming from byte {existing_size} (attempt {attempt}/{max_retries})...")
        else:
            print(f"  Starting download (attempt {attempt}/{max_retries})...")

        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=60) as resp:
                content_length = int(resp.headers.get("Content-Length", 0))

                if existing_size > 0 and resp.status == 206:
                    # Server supports range — append
                    mode = "ab"
                    expected_total = existing_size + content_length
                else:
                    # Full download (server ignored Range or fresh start)
                    mode = "wb"
                    existing_size = 0
                    expected_total = content_length

                with open(dest, mode) as f:
                    downloaded = existing_size
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        f.write(chunk)
                        downloaded += len(chunk)
                        if expected_total > 0:
                            pct = downloaded * 100 // expected_total
                            print(f"\r  {pct}%  ({downloaded}/{expected_total} bytes)  ", end="", flush=True)

            print()  # newline
            final_size = dest.stat().st_size
            print(f"  Download complete: {final_size} bytes on disk.")

            if final_size < 100_000:
                print(f"  File suspiciously small, retrying from scratch...")
                dest.unlink(missing_ok=True)
                time.sleep(2)
                continue

            # Validate as gzipped tar
            try:
                with tarfile.open(dest, "r:gz") as tf:
                    members = tf.getmembers()
                    if len(members) < 5:
                        raise ValueError(f"Only {len(members)} tar members — likely corrupt")
                print(f"  Tar OK: {len(members)} entries.")
                return  # success
            except Exception as e:
                print(f"  Tar validation failed: {e}. Retrying from scratch...")
                dest.unlink(missing_ok=True)
                time.sleep(2)
                continue

        except (urllib.error.URLError, OSError, EOFError) as e:
            print(f"\n  Error: {e}")
            if attempt < max_retries:
                wait = 2 ** attempt
                print(f"  Waiting {wait}s before retry...")
                time.sleep(wait)
            else:
                sys.exit(f"\nFailed to download after {max_retries} attempts. Check your connection.")


def download_alpine():
    URL = "https://dl-cdn.alpinelinux.org/alpine/v3.18/releases/x86_64/alpine-minirootfs-3.18.6-x86_64.tar.gz"
    print(f"Downloading Alpine 3.18 minirootfs from:\n  {URL}\n")

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_gz    = Path(tmpdir) / "alpine.tar.gz"
        plain_tar = Path(tmpdir) / "alpine_plain.tar"

        robust_download(URL, tmp_gz)

        print("\n  Repacking as reproducible plain tar (sorted, timestamps zeroed)...")
        with tarfile.open(tmp_gz, "r:gz") as src_tf:
            members = sorted(src_tf.getmembers(), key=lambda m: m.name)
            with tarfile.open(plain_tar, "w") as dst_tf:
                for member in members:
                    member.mtime = 0
                    member.uid   = 0
                    member.gid   = 0
                    member.uname = ""
                    member.gname = ""
                    if member.isfile():
                        fobj = src_tf.extractfile(member)
                        dst_tf.addfile(member, fobj)
                    else:
                        dst_tf.addfile(member)

        layer_digest = sha256_file(plain_tar)
        hex_  = layer_digest.replace("sha256:", "")
        dest  = LAYERS_DIR / f"{hex_}.tar"
        shutil.copy2(str(plain_tar), str(dest))
        size  = dest.stat().st_size
        print(f"  Layer stored: {hex_[:16]}...  ({size} bytes)")

        manifest = {
            "name":    "alpine",
            "tag":     "3.18",
            "digest":  "",
            "created": datetime.now(timezone.utc).isoformat(),
            "config": {
                "Env":        ["PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"],
                "Cmd":        ["/bin/sh"],
                "WorkingDir": "",
            },
            "layers": [
                {
                    "digest":    layer_digest,
                    "size":      size,
                    "createdBy": "alpine:3.18 base layer"
                }
            ]
        }
        digest = save_image(manifest)
        print(f"\n✓  Imported alpine:3.18  (manifest digest: {digest[:19]}...)")
        print("\nYou can now use  FROM alpine:3.18  in your Docksmithfile.")
        print("No further network access is needed.")


if __name__ == "__main__":
    ensure_dirs()
    existing = IMAGES_DIR / "alpine_3.18.json"
    if existing.exists():
        print("alpine:3.18 already in local store. Nothing to do.")
        print("To re-import, delete:  ~/.docksmith/images/alpine_3.18.json")
        sys.exit(0)
    download_alpine()
