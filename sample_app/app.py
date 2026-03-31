#!/usr/bin/env python3
"""
Sample app for Docksmith demo.
Demonstrates: ENV injection, file system isolation, visible output.
"""
import os
import sys

app_name = os.environ.get("APP_NAME", "unknown")
greeting = os.environ.get("GREETING", "Hello")

print(f"=== {app_name} ===")
print(f"{greeting}, from inside the container!")
print()
print("Environment variables:")
for key in sorted(os.environ):
    if key in ("APP_NAME", "GREETING", "PATH"):
        print(f"  {key} = {os.environ[key]}")

print()
print("Filesystem check (should NOT see host /home):")
home_visible = os.path.exists("/home") and len(os.listdir("/home")) > 0
print(f"  /home exists and has contents: {home_visible}")
print(f"  Running from: {os.getcwd()}")

# Write a file — this should NOT appear on host after container exits
test_file = "/app/container_was_here.txt"
with open(test_file, "w") as f:
    f.write("If you see this on the host, isolation FAILED.\n")
print(f"\nWrote {test_file} — verify it does NOT appear on host after container exits.")
print("\nDone!")
