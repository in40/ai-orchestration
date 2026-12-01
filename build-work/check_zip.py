#!/usr/bin/env python3
"""Zip-integrity check for the built APK (used by verify_apk.sh)."""
import sys
import zipfile

path = sys.argv[1]
with zipfile.ZipFile(path) as z:
    bad = z.testzip()
if bad is None:
    print(f"zip OK, entries: {len(z.namelist())}")
    sys.exit(0)
print(f"CORRUPT ENTRY: {bad}")
sys.exit(1)
