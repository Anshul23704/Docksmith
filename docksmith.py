#!/usr/bin/env python3
"""
Docksmith - A simplified Docker-like build and runtime system.
Single-file CLI binary. All state lives in ~/.docksmith/
"""

import argparse
import ctypes
import ctypes.util
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from datetime import datetime, timezone
from fnmatch import fnmatch
from pathlib import Path

# ── State directory layout ──────────────────────────────────────────────────
STATE_DIR   = Path.home() / ".docksmith"
IMAGES_DIR  = STATE_DIR / "images"
LAYERS_DIR  = STATE_DIR / "layers"
CACHE_DIR   = STATE_DIR / "cache"
CACHE_INDEX = CACHE_DIR / "index.json"

def ensure_state_dirs():
    for d in (IMAGES_DIR, LAYERS_DIR, CACHE_DIR):
        d.mkdir(parents=True, exist_ok=True)

# ── Libc helpers for namespace isolation ────────────────────────────────────
_libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)

CLONE_NEWNS  = 0x00020000   # new mount namespace
CLONE_NEWPID = 0x20000000   # new PID namespace
CLONE_NEWUTS = 0x04000000   # new UTS namespace
CLONE_NEWIPC = 0x08000000   # new IPC namespace
MS_PRIVATE   = 1 << 18
MS_REC       = 1 << 14
MS_BIND      = 4096

def _unshare(flags: int):
    ret = _libc.unshare(flags)
    if ret != 0:
        errno = ctypes.get_errno()
        raise OSError(errno, f"unshare failed: {os.strerror(errno)}")

def _mount(src, tgt, fs, flags, data=b""):
    src_b  = src.encode()  if isinstance(src, str)  else src
    tgt_b  = tgt.encode()  if isinstance(tgt, str)  else tgt
    fs_b   = fs.encode()   if isinstance(fs,  str)  else fs
    data_b = data.encode() if isinstance(data, str) else data
    ret = _libc.mount(src_b, tgt_b, fs_b, flags, data_b)
    if ret != 0:
        errno = ctypes.get_errno()
        raise OSError(errno, f"mount({src!r}, {tgt!r}) failed: {os.strerror(errno)}")

# ── Hashing helpers ──────────────────────────────────────────────────────────
def sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()

def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return "sha256:" + h.hexdigest()

def sha256_string(s: str) -> str:
    return sha256_bytes(s.encode())

# ── Tar helpers (reproducible) ───────────────────────────────────────────────
def _reset_tarinfo(ti: tarfile.TarInfo) -> tarfile.TarInfo:
    """Zero out timestamps for reproducible tars."""
    ti.mtime = 0
    ti.uid   = 0
    ti.gid   = 0
    ti.uname = ""
    ti.gname = ""
    return ti

def create_tar_from_mapping(dest_tar: Path, file_mapping: list[tuple[Path, str]]):
    """
    Create a reproducible tar.
    file_mapping: list of (host_path, archive_name)
    Sorted by archive_name for reproducibility.
    """
    file_mapping_sorted = sorted(file_mapping, key=lambda x: x[1])
    with tarfile.open(dest_tar, "w") as tf:
        for host_path, arc_name in file_mapping_sorted:
            tf.add(host_path, arcname=arc_name, filter=_reset_tarinfo, recursive=False)

def extract_tar(tar_path: Path, dest_dir: Path):
    dest_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tar_path, "r") as tf:
        # Security: strip absolute paths
        for member in tf.getmembers():
            member.name = member.name.lstrip("/")
        tf.extractall(dest_dir)

# ── Glob helper ───────────────────────────────────────────────────────────────
def glob_paths(context_dir: Path, pattern: str) -> list[Path]:
    """Expand glob pattern relative to context_dir."""
    results = []
    for root, dirs, files in os.walk(context_dir):
        dirs.sort()
        files.sort()
        for name in files:
            full = Path(root) / name
            rel  = full.relative_to(context_dir)
            rel_str = str(rel)
            parts   = rel.parts
            if fnmatch(rel_str, pattern) or any(fnmatch(p, pattern) for p in parts):
                results.append(full)
        # handle ** : if not **, don't recurse into subdirs that can't match
        if "**" not in pattern:
            dirs[:] = [d for d in dirs if fnmatch(d, pattern.split("/")[0])]
    # Also check direct match
    direct = list(context_dir.glob(pattern))
    combined = list(dict.fromkeys(direct + results))  # deduplicate, preserve order
    return sorted(combined)

# ── Image store ───────────────────────────────────────────────────────────────
def image_path(name: str, tag: str) -> Path:
    return IMAGES_DIR / f"{name}_{tag}.json"

def load_image(name: str, tag: str) -> dict:
    p = image_path(name, tag)
    if not p.exists():
        sys.exit(f"Error: image '{name}:{tag}' not found in local store.")
    with open(p) as f:
        return json.load(f)

def save_image(manifest: dict):
    name = manifest["name"]
    tag  = manifest["tag"]
    # Compute digest: set digest="" then hash the canonical JSON
    tmp = dict(manifest)
    tmp["digest"] = ""
    canonical = json.dumps(tmp, sort_keys=True, separators=(",", ":"))
    digest = sha256_bytes(canonical.encode())
    manifest["digest"] = digest
    p = image_path(name, tag)
    with open(p, "w") as f:
        json.dump(manifest, f, indent=2)
    return digest

def list_images() -> list[dict]:
    images = []
    for p in sorted(IMAGES_DIR.glob("*.json")):
        with open(p) as f:
            images.append(json.load(f))
    return images

# ── Cache ─────────────────────────────────────────────────────────────────────
def load_cache() -> dict:
    if CACHE_INDEX.exists():
        with open(CACHE_INDEX) as f:
            return json.load(f)
    return {}

def save_cache(index: dict):
    with open(CACHE_INDEX, "w") as f:
        json.dump(index, f, indent=2)

def compute_cache_key(prev_digest: str, instruction: str, workdir: str,
                       env_state: dict, copy_hashes: str = "") -> str:
    env_serialized = ";".join(f"{k}={v}" for k, v in sorted(env_state.items()))
    raw = "|".join([prev_digest, instruction, workdir, env_serialized, copy_hashes])
    return sha256_string(raw)

def cache_lookup(key: str) -> str | None:
    """Returns layer digest if cache hit AND layer file exists, else None."""
    index = load_cache()
    digest = index.get(key)
    if digest:
        layer_file = LAYERS_DIR / (digest.replace("sha256:", "") + ".tar")
        if layer_file.exists():
            return digest
    return None

def cache_store(key: str, layer_digest: str):
    index = load_cache()
    index[key] = layer_digest
    save_cache(index)

# ── Docksmithfile parser ──────────────────────────────────────────────────────
VALID_INSTRUCTIONS = {"FROM", "COPY", "RUN", "WORKDIR", "ENV", "CMD"}

def parse_docksmithfile(path: Path) -> list[tuple[int, str, str]]:
    """Returns list of (lineno, instruction, args)."""
    steps = []
    with open(path) as f:
        lines = f.readlines()
    for lineno, line in enumerate(lines, 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        instr = parts[0].upper()
        args  = parts[1] if len(parts) > 1 else ""
        if instr not in VALID_INSTRUCTIONS:
            sys.exit(f"Error: unrecognised instruction '{instr}' at line {lineno}")
        steps.append((lineno, instr, args))
    return steps

# ── Layer writer ──────────────────────────────────────────────────────────────
def write_layer(tmp_dir: Path, files_added: list[tuple[Path, str]]) -> tuple[str, int]:
    """
    Write a delta layer tar from (host_path, archive_name) pairs.
    Returns (digest, size).
    """
    tmp_tar = tmp_dir / "_layer_tmp.tar"
    create_tar_from_mapping(tmp_tar, files_added)
    digest = sha256_file(tmp_tar)
    hex_   = digest.replace("sha256:", "")
    final  = LAYERS_DIR / f"{hex_}.tar"
    if not final.exists():
        shutil.move(str(tmp_tar), str(final))
    else:
        tmp_tar.unlink(missing_ok=True)
    size = final.stat().st_size
    return digest, size

# ── Filesystem assembly ───────────────────────────────────────────────────────
def assemble_fs(layers: list[dict], dest_dir: Path):
    """Extract all layers in order into dest_dir."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    for layer in layers:
        hex_ = layer["digest"].replace("sha256:", "")
        tar_path = LAYERS_DIR / f"{hex_}.tar"
        if not tar_path.exists():
            sys.exit(f"Error: layer {layer['digest']} missing from disk.")
        extract_tar(tar_path, dest_dir)

# ── Process isolation (the core primitive) ────────────────────────────────────
def run_isolated(rootfs: Path, command: list[str], env: dict, workdir: str = "/"):
    """
    Run command inside rootfs with full isolation:
      - new mount namespace (CLONE_NEWNS)
      - new UTS namespace  (CLONE_NEWUTS)
      - new IPC namespace  (CLONE_NEWIPC)
      - chroot into rootfs

    We do NOT use CLONE_NEWPID here because that requires a fork() + /proc mount
    inside the child which complicates things significantly without adding to the
    project requirements. CLONE_NEWNS + chroot already satisfies the hard requirement:
    "a file written inside a container must not appear on the host filesystem."

    Must be run as root (or with CAP_SYS_ADMIN / CAP_SYS_CHROOT).
    """
    rootfs_str = str(rootfs.resolve())

    # Build env list
    env_list = [f"{k}={v}" for k, v in env.items()]

    # We fork so that unshare/chroot only affect the child
    pid = os.fork()
    if pid == 0:
        # ── CHILD ──────────────────────────────────────────────────────────
        try:
            # New mount + UTS + IPC namespaces
            _unshare(CLONE_NEWNS | CLONE_NEWUTS | CLONE_NEWIPC)

            # Make all mounts private so host doesn't see anything
            _mount("none", "/", "", MS_REC | MS_PRIVATE)

            # chroot
            os.chroot(rootfs_str)
            os.chdir(workdir if workdir else "/")

            os.execvpe(command[0], command, {k: v for k, v in env.items()})
        except Exception as e:
            print(f"[docksmith] isolation error: {e}", file=sys.stderr)
            os._exit(127)
    else:
        # ── PARENT ─────────────────────────────────────────────────────────
        _, status = os.waitpid(pid, 0)
        return os.WEXITSTATUS(status)

# ── COPY instruction handler ──────────────────────────────────────────────────
def handle_copy(args: str, context_dir: Path, rootfs: Path, workdir: str,
                tmp_dir: Path) -> tuple[str, int]:
    """
    Execute COPY <src> <dest>.
    Returns (digest, size) of the new layer.
    """
    parts = args.split()
    if len(parts) < 2:
        sys.exit(f"COPY requires at least src and dest, got: {args!r}")
    dest   = parts[-1]
    srcs   = parts[:-1]

    # Resolve dest inside rootfs
    if not dest.startswith("/"):
        dest = os.path.join(workdir if workdir else "/", dest)

    files_to_add: list[tuple[Path, str]] = []

    for src in srcs:
        matched = glob_paths(context_dir, src)
        # fallback: try direct relative path
        if not matched:
            direct = context_dir / src
            if direct.exists():
                matched = [direct]
        if not matched:
            sys.exit(f"COPY: no files matched '{src}'")

        for host_path in matched:
            rel = host_path.relative_to(context_dir)
            if dest.endswith("/"):
                arc_name = dest.lstrip("/") + str(rel)
            else:
                arc_name = dest.lstrip("/")
            files_to_add.append((host_path, arc_name))

            # Also materialise into rootfs for subsequent steps
            target = rootfs / arc_name
            target.parent.mkdir(parents=True, exist_ok=True)
            if host_path.is_file():
                shutil.copy2(str(host_path), str(target))
            elif host_path.is_dir():
                if target.exists():
                    shutil.rmtree(str(target))
                shutil.copytree(str(host_path), str(target))

    return write_layer(tmp_dir, files_to_add)

# ── RUN instruction handler ───────────────────────────────────────────────────
def handle_run(args: str, rootfs: Path, env: dict, workdir: str,
               tmp_dir: Path) -> tuple[str, int]:
    """
    Execute RUN <command> inside rootfs (isolated).
    Capture changed files by snapshot diff, return (digest, size).
    """
    # Snapshot before
    before = _snapshot(rootfs)

    # Shell to use inside container
    shell = _find_shell(rootfs)
    cmd   = [shell, "-c", args]

    exit_code = run_isolated(rootfs, cmd, env, workdir)
    if exit_code != 0:
        sys.exit(f"RUN command failed with exit code {exit_code}: {args!r}")

    # Snapshot after — collect delta
    after = _snapshot(rootfs)
    delta = _diff_snapshots(before, after)

    files_to_add: list[tuple[Path, str]] = []
    for rel_str in delta:
        host_path = rootfs / rel_str
        if host_path.exists():
            files_to_add.append((host_path, rel_str))

    if not files_to_add:
        # RUN produced no file changes; write an empty tar as a layer
        pass  # write_layer handles empty list

    return write_layer(tmp_dir, files_to_add)

def _find_shell(rootfs: Path) -> str:
    for sh in ("/bin/sh", "/bin/bash", "/bin/ash"):
        if (rootfs / sh.lstrip("/")).exists():
            return sh
    return "/bin/sh"

def _snapshot(rootfs: Path) -> dict[str, float]:
    """Map relative path -> mtime for all files."""
    snap = {}
    for root, dirs, files in os.walk(str(rootfs)):
        dirs.sort()
        for name in sorted(files):
            full = Path(root) / name
            rel  = str(full.relative_to(rootfs))
            try:
                snap[rel] = full.stat().st_mtime
            except OSError:
                pass
    return snap

def _diff_snapshots(before: dict, after: dict) -> list[str]:
    """Return list of relative paths that are new or modified."""
    changed = []
    for path, mtime in after.items():
        if path not in before or before[path] != mtime:
            changed.append(path)
    return sorted(changed)

# ── BUILD ENGINE ──────────────────────────────────────────────────────────────
def cmd_build(args):
    ensure_state_dirs()

    context_dir = Path(args.context).resolve()
    docksmithfile = context_dir / "Docksmithfile"
    if not docksmithfile.exists():
        sys.exit(f"Error: No Docksmithfile found in {context_dir}")

    name, tag = (args.tag.split(":", 1) + ["latest"])[:2]
    no_cache  = args.no_cache

    steps = parse_docksmithfile(docksmithfile)
    total_steps = len(steps)

    # State accumulated during build
    base_manifest    = None
    current_layers:  list[dict] = []
    env_state:       dict[str, str] = {}
    workdir:         str = ""
    cmd_value        = None
    prev_digest:     str = ""  # digest of last layer-producing step
    cache_miss_flag: bool = False
    original_created = None

    build_start = time.monotonic()

    with tempfile.TemporaryDirectory(prefix="docksmith_build_") as tmpdir:
        tmp_dir = Path(tmpdir)
        rootfs  = tmp_dir / "rootfs"
        rootfs.mkdir()

        for step_i, (lineno, instr, instr_args) in enumerate(steps, 1):
            step_label = f"Step {step_i}/{total_steps} : {instr} {instr_args}"

            # ── FROM ──────────────────────────────────────────────────────
            if instr == "FROM":
                parts    = instr_args.split(":")
                b_name   = parts[0]
                b_tag    = parts[1] if len(parts) > 1 else "latest"
                base_manifest = load_image(b_name, b_tag)
                current_layers = list(base_manifest["layers"])
                # Inherit config
                base_cfg = base_manifest.get("config", {})
                for e in base_cfg.get("Env", []):
                    k, _, v = e.partition("=")
                    env_state[k] = v
                workdir  = base_cfg.get("WorkingDir", "")
                cmd_value = base_cfg.get("Cmd")
                prev_digest = base_manifest["digest"]
                # Assemble base layers into rootfs
                assemble_fs(current_layers, rootfs)
                print(step_label)
                continue

            # ── WORKDIR ───────────────────────────────────────────────────
            if instr == "WORKDIR":
                workdir = instr_args.strip()
                print(step_label)
                continue

            # ── ENV ───────────────────────────────────────────────────────
            if instr == "ENV":
                k, _, v = instr_args.partition("=")
                env_state[k.strip()] = v.strip()
                print(step_label)
                continue

            # ── CMD ───────────────────────────────────────────────────────
            if instr == "CMD":
                try:
                    cmd_value = json.loads(instr_args)
                except json.JSONDecodeError:
                    sys.exit(f"Error: CMD must be a JSON array, got: {instr_args!r} (line {lineno})")
                print(step_label)
                continue

            # ── Layer-producing: COPY or RUN ──────────────────────────────

            # Ensure WORKDIR exists in rootfs
            if workdir:
                wd_path = rootfs / workdir.lstrip("/")
                wd_path.mkdir(parents=True, exist_ok=True)

            # Compute cache key
            copy_hashes = ""
            if instr == "COPY":
                parts_ = instr_args.split()
                srcs_  = parts_[:-1]
                file_hashes = []
                for src in sorted(srcs_):
                    for hp in sorted(glob_paths(context_dir, src)):
                        file_hashes.append(sha256_file(hp))
                copy_hashes = ";".join(file_hashes)

            cache_key = compute_cache_key(prev_digest, f"{instr} {instr_args}",
                                           workdir, env_state, copy_hashes)

            step_start = time.monotonic()

            if not no_cache and not cache_miss_flag:
                hit_digest = cache_lookup(cache_key)
            else:
                hit_digest = None

            if hit_digest:
                # CACHE HIT
                elapsed = time.monotonic() - step_start
                print(f"{step_label} [CACHE HIT] {elapsed:.2f}s")
                # Extract layer into rootfs
                hex_ = hit_digest.replace("sha256:", "")
                extract_tar(LAYERS_DIR / f"{hex_}.tar", rootfs)
                # Find size
                size_ = (LAYERS_DIR / f"{hex_}.tar").stat().st_size
                layer_entry = {
                    "digest":    hit_digest,
                    "size":      size_,
                    "createdBy": f"{instr} {instr_args}"
                }
                current_layers.append(layer_entry)
                prev_digest = hit_digest
                # Preserve original created time
                if original_created is None:
                    # Try to load existing manifest
                    existing_p = image_path(name, tag)
                    if existing_p.exists():
                        with open(existing_p) as f_:
                            existing = json.load(f_)
                        original_created = existing.get("created")
            else:
                # CACHE MISS
                cache_miss_flag = True
                if instr == "COPY":
                    digest, size = handle_copy(instr_args, context_dir, rootfs,
                                                workdir, tmp_dir)
                else:  # RUN
                    digest, size = handle_run(instr_args, rootfs, env_state,
                                               workdir, tmp_dir)

                elapsed = time.monotonic() - step_start
                print(f"{step_label} [CACHE MISS] {elapsed:.2f}s")

                if not no_cache:
                    cache_store(cache_key, digest)

                layer_entry = {
                    "digest":    digest,
                    "size":      size,
                    "createdBy": f"{instr} {instr_args}"
                }
                current_layers.append(layer_entry)
                prev_digest = digest

    # ── Write manifest ─────────────────────────────────────────────────────
    created = original_created or datetime.now(timezone.utc).isoformat()

    manifest = {
        "name":    name,
        "tag":     tag,
        "digest":  "",   # filled by save_image
        "created": created,
        "config": {
            "Env":        [f"{k}={v}" for k, v in sorted(env_state.items())],
            "Cmd":        cmd_value or [],
            "WorkingDir": workdir,
        },
        "layers": current_layers,
    }
    final_digest = save_image(manifest)

    total_elapsed = time.monotonic() - build_start
    short_digest  = final_digest.replace("sha256:", "")[:8]
    print(f"\nSuccessfully built sha256:{short_digest} {name}:{tag} ({total_elapsed:.2f}s)")


# ── IMAGES command ────────────────────────────────────────────────────────────
def cmd_images(args):
    ensure_state_dirs()
    images = list_images()
    if not images:
        print("No images found.")
        return
    fmt = "{:<20} {:<10} {:<14} {}"
    print(fmt.format("NAME", "TAG", "ID", "CREATED"))
    for img in images:
        short_id = img["digest"].replace("sha256:", "")[:12]
        print(fmt.format(img["name"], img["tag"], short_id, img["created"][:19]))


# ── RMI command ───────────────────────────────────────────────────────────────
def cmd_rmi(args):
    ensure_state_dirs()
    parts = args.name.split(":", 1)
    name  = parts[0]
    tag   = parts[1] if len(parts) > 1 else "latest"
    manifest = load_image(name, tag)
    # Remove layer files
    for layer in manifest.get("layers", []):
        hex_  = layer["digest"].replace("sha256:", "")
        lpath = LAYERS_DIR / f"{hex_}.tar"
        if lpath.exists():
            lpath.unlink()
            print(f"Deleted layer {layer['digest'][:19]}...")
    # Remove manifest
    image_path(name, tag).unlink()
    print(f"Removed {name}:{tag}")


# ── RUN command ───────────────────────────────────────────────────────────────
def cmd_run(args):
    ensure_state_dirs()
    parts = args.name.split(":", 1)
    name  = parts[0]
    tag   = parts[1] if len(parts) > 1 else "latest"
    manifest = load_image(name, tag)

    cfg      = manifest.get("config", {})
    img_cmd  = cfg.get("Cmd", [])
    workdir  = cfg.get("WorkingDir", "/") or "/"

    # Determine command
    if args.cmd:
        command = args.cmd
    elif img_cmd:
        command = img_cmd
    else:
        sys.exit("Error: no CMD defined in image and no command given at runtime.")

    # Build env
    env = {}
    for e in cfg.get("Env", []):
        k, _, v = e.partition("=")
        env[k] = v
    # Apply -e overrides
    for override in (args.e or []):
        k, _, v = override.partition("=")
        env[k] = v

    with tempfile.TemporaryDirectory(prefix="docksmith_run_") as tmpdir:
        rootfs = Path(tmpdir) / "rootfs"
        rootfs.mkdir()
        assemble_fs(manifest["layers"], rootfs)

        exit_code = run_isolated(rootfs, command, env, workdir)

    sys.exit(exit_code)


# ── CLI entry point ───────────────────────────────────────────────────────────
def main():
    if os.geteuid() != 0:
        print("Warning: docksmith requires root (or CAP_SYS_ADMIN) for namespace isolation.",
              file=sys.stderr)

    parser = argparse.ArgumentParser(prog="docksmith",
                                     description="Simplified Docker-like build & runtime system")
    sub = parser.add_subparsers(dest="command")

    # build
    p_build = sub.add_parser("build", help="Build an image from a Docksmithfile")
    p_build.add_argument("-t", dest="tag", required=True, metavar="name:tag",
                         help="Name and tag for the image")
    p_build.add_argument("--no-cache", action="store_true",
                         help="Skip all cache lookups and writes")
    p_build.add_argument("context", help="Build context directory")
    p_build.set_defaults(func=cmd_build)

    # images
    p_images = sub.add_parser("images", help="List images")
    p_images.set_defaults(func=cmd_images)

    # rmi
    p_rmi = sub.add_parser("rmi", help="Remove an image")
    p_rmi.add_argument("name", metavar="name:tag")
    p_rmi.set_defaults(func=cmd_rmi)

    # run
    p_run = sub.add_parser("run", help="Run a container")
    p_run.add_argument("name", metavar="name:tag")
    p_run.add_argument("cmd", nargs="*", help="Override CMD")
    p_run.add_argument("-e", action="append", metavar="KEY=VALUE",
                       help="Override/add environment variable (repeatable)")
    p_run.set_defaults(func=cmd_run)

    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        sys.exit(1)
    args.func(args)


if __name__ == "__main__":
    main()
