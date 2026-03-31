# Docksmith

A simplified Docker-like build and runtime system built from scratch in Python.

---

## Requirements

| Requirement | Notes |
|---|---|
| **Linux only** | Uses `unshare(2)` + `chroot(2)` — macOS/Windows: use WSL2 or VirtualBox |
| Python 3.10+ | Uses `match` and `list[...]` type hints |
| **Run as root** | Namespace isolation requires `CAP_SYS_ADMIN` / `CAP_SYS_CHROOT` |

No third-party Python packages are needed. All libraries used are stdlib.

---

## Libraries Used (all stdlib)

| Module | Used for |
|---|---|
| `argparse` | CLI subcommands and flags |
| `ctypes` | Call `unshare(2)` and `mount(2)` directly via libc |
| `hashlib` | SHA-256 for content-addressing layers and cache keys |
| `json` | Image manifests, cache index |
| `os` | `fork`, `chroot`, `execvpe`, filesystem ops |
| `tarfile` | Create and extract layer tars reproducibly |
| `tempfile` | Temporary rootfs directories for build and run |
| `shutil` | Copy files into rootfs |
| `pathlib` | Clean path handling |
| `fnmatch` | Glob expansion for COPY |

---

## Setup (run once)

```bash
# 1. Clone / copy project files
mkdir docksmith && cd docksmith
# place docksmith.py, setup_base_images.py, sample_app/ here

# 2. Download Alpine base image (ONLY time network is used)
sudo python3 setup_base_images.py

# 3. Make CLI executable
chmod +x docksmith.py
sudo ln -s $(pwd)/docksmith.py /usr/local/bin/docksmith
```

---

## Demo Walkthrough (matches spec section 9)

### 1. Cold build — all CACHE MISS
```bash
sudo docksmith build -t myapp:latest ./sample_app
```
Expected output:
```
Step 1/6 : FROM alpine:3.18
Step 2/6 : WORKDIR /app
Step 3/6 : ENV APP_NAME=docksmith-demo
Step 4/6 : ENV GREETING=Hello
Step 5/6 : COPY app.py /app/ [CACHE MISS] 0.03s
Step 6/6 : RUN ... [CACHE MISS] 0.12s

Successfully built sha256:a3f9b2c1 myapp:latest (0.18s)
```

### 2. Warm build — all CACHE HIT
```bash
sudo docksmith build -t myapp:latest ./sample_app
```
Expected: all layer steps show `[CACHE HIT]`, completes near-instantly.

### 3. Partial cache invalidation
```bash
# Edit sample_app/app.py, then rebuild
echo "# change" >> sample_app/app.py
sudo docksmith build -t myapp:latest ./sample_app
# COPY step and RUN step show [CACHE MISS]; steps above show [CACHE HIT]
```

### 4. List images
```bash
sudo docksmith images
```

### 5. Run container
```bash
sudo docksmith run myapp:latest
```

### 6. Override environment variable
```bash
sudo docksmith run -e GREETING=Howdy myapp:latest
```

### 7. Verify isolation (PASS/FAIL)
```bash
# Inside the container, app.py writes /app/container_was_here.txt
# After it exits, check the host:
sudo docksmith run myapp:latest
ls /app/container_was_here.txt   # Should NOT exist on host → PASS
```

### 8. Remove image
```bash
sudo docksmith rmi myapp:latest
```

---

## State Directory Layout

```
~/.docksmith/
  images/
    alpine_3.18.json        ← base image manifest
    myapp_latest.json       ← built image manifest
  layers/
    <sha256hex>.tar         ← content-addressed delta layers
  cache/
    index.json              ← cache key → layer digest mapping
```

---

## How Isolation Works

```
docksmith run / RUN during build
         │
         ├─ fork()
         │    └─ child:
         │         unshare(CLONE_NEWNS | CLONE_NEWUTS | CLONE_NEWIPC)
         │         mount("none", "/", "", MS_REC | MS_PRIVATE)
         │         chroot(rootfs)
         │         chdir(workdir)
         │         execvpe(command, env)
         └─ parent: waitpid()
```

The child process sees the assembled image layers as its entire filesystem.
Any writes it makes go into the temporary rootfs directory which is deleted after the container exits.

---

## Common Issues

| Problem | Fix |
|---|---|
| `unshare failed: Operation not permitted` | Run with `sudo` |
| `image 'alpine:3.18' not found` | Run `sudo python3 setup_base_images.py` first |
| `RUN command failed` | The shell command exited non-zero; check your Docksmithfile |
| Cache never hits | Ensure file timestamps are zeroed in tar (already handled) |
