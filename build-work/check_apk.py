#!/usr/bin/env python3
"""Gate-style self-check for the built APK (stdlib only).

Mirrors what the pipeline gate does: presence + zip integrity + magic header +
`aapt2 dump badging` (package / label / min / target sdk) + `apksigner verify`.
Writes build-work/artifact.json and BUILD_REPORT.md, exits non-zero on failure.

Usage: python3 build-work/check_apk.py [path/to/app-debug.apk]
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import zipfile
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BT = os.environ.get(
    "ANDROID_BUILD_TOOLS",
    "/var/lib/mcp-buildtoolchain/android-sdk/build-tools/34.0.0",
)
TOOLCHAIN = os.environ.get("MCP_TOOLCHAIN_DIR", "/var/lib/mcp-buildtoolchain")


def run(cmd):
    p = subprocess.run(cmd, capture_output=True, text=True)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def main():
    apk = sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "app-debug.apk")
    checks, errors = [], []

    def check(name, ok, detail=""):
        checks.append({"name": name, "passed": bool(ok), "detail": detail})
        if not ok:
            errors.append(f"{name}: {detail or 'failed'}")

    present = os.path.isfile(apk)
    check("artifact_present", present, apk)
    if not present:
        finish(apk, checks, errors, {}, "", "")
        return 1

    data = open(apk, "rb").read()
    sha = hashlib.sha256(data).hexdigest()
    check("magic_zip", data[:4] == b"PK\x03\x04", repr(data[:4]))

    zf = zipfile.ZipFile(apk)
    bad = zf.testzip()
    names = zf.namelist()
    check("zip_integrity", bad is None, "OK" if bad is None else f"corrupt: {bad}")
    check("zip_entry_AndroidManifest", "AndroidManifest.xml" in names,
          f"{len(names)} entries")
    check("zip_entry_classes.dex", "classes.dex" in names, "")
    check("zip_signed_entries", any(n.startswith("META-INF/") for n in names),
          ", ".join(n for n in names if n.startswith("META-INF/")))

    rc, badging = run([os.path.join(BT, "aapt2"), "dump", "badging", apk])
    check("aapt2_badging", rc == 0, badging.strip().splitlines()[:1][0] if badging else "")
    pkg = (re.search(r"package: name='([^']+)'", badging) or [None, ""])[1]
    label = (re.search(r"application-label:'([^']*)'", badging) or [None, ""])[1]
    minsdk = (re.search(r"sdkVersion:'([^']*)'", badging) or [None, ""])[1]
    targetsdk = (re.search(r"targetSdkVersion:'([^']*)'", badging) or [None, ""])[1]
    act = (re.search(r"launchable-activity: name='([^']+)'", badging) or [None, ""])[1]
    check("package_com_example_hello", pkg == "com.example.hello", pkg)
    check("application_label", bool(label), label)
    check("target_sdk_34", targetsdk == "34", targetsdk)

    rc, sig = run([os.path.join(BT, "apksigner"), "verify", "--verbose", apk])
    check("apksigner_verify", rc == 0, "verified" if rc == 0 else sig.strip())
    v1 = "v1 scheme (JAR signing): true" in sig
    v2 = "v2 scheme (APK Signature Scheme v2): true" in sig
    check("signature_v1_v2", v1 and v2, f"v1={v1} v2={v2}")

    info = {
        "artifact": "app-debug.apk",
        "path": os.path.relpath(apk, ROOT),
        "size_bytes": len(data),
        "sha256": sha,
        "package": pkg,
        "application_label": label,
        "min_sdk": minsdk,
        "target_sdk": targetsdk,
        "launchable_activity": act,
        "signed": v1 or v2,
        "zip_entries": len(names),
        "built_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "toolchain": {
            "MCP_TOOLCHAIN_DIR": TOOLCHAIN,
            "gradle": f"{TOOLCHAIN}/gradle/8.7/bin/gradle (assembleDebug, --no-daemon)",
            "android_home": os.environ.get(
                "ANDROID_HOME", f"{TOOLCHAIN}/android-sdk"),
            "build_tools": BT,
            "java": os.environ.get("JAVA_HOME", "system java 21"),
        },
    }
    finish(apk, checks, errors, info, badging, sig)
    print(json.dumps({"passed": not errors, "errors": errors, **info},
                     ensure_ascii=False, indent=2))
    return 1 if errors else 0


def finish(apk, checks, errors, info, badging, sig):
    payload = {"checks": checks, "errors": errors, "report": info}
    with open(os.path.join(ROOT, "build-work", "artifact.json"), "w") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    lines = [
        "# Отчёт: сборка APK фикстуры (настоящий тулчейн)",
        "",
        f"- Артефакт: `app-debug.apk` в КОРНЕ дерева сборки "
        f"(копия: `build-work/app-debug.apk`)",
        f"- Размер: {info.get('size_bytes', '-')} байт, sha256: `{info.get('sha256', '-')}`",
        f"- Пакет: `{info.get('package', '-')}`, label: `{info.get('application_label', '-')}`, "
        f"minSdk `{info.get('min_sdk', '-')}`, targetSdk `{info.get('target_sdk', '-')}`",
        f"- Gradle: `{TOOLCHAIN}/gradle/8.7/bin/gradle`, задача `assembleDebug`, `--no-daemon`",
        f"- Android SDK 34: `{BT}` (aapt2, apksigner)",
        "",
        "## Проверки",
        "",
        "| проверка | результат | detail |",
        "|---|---|---|",
    ]
    for c in checks:
        detail = str(c["detail"]).replace("|", "\\|").replace("\n", " ")[:120]
        lines.append(f"| {c['name']} | {'PASS' if c['passed'] else 'FAIL'} | {detail} |")
    lines += [
        "",
        f"Итог: {'PASSED' if not errors else 'FAILED: ' + '; '.join(errors)}",
        "",
        "## aapt2 dump badging",
        "",
        "```",
        badging.strip(),
        "```",
        "",
        "## apksigner verify --verbose",
        "",
        "```",
        sig.strip(),
        "```",
        "",
        "## Как воспроизвести",
        "",
        "```bash",
        "bash build-work/build_apk.sh    # gradle assembleDebug -> app-debug.apk в корне",
        "bash build-work/verify_apk.sh   # zip + aapt2 badging + apksigner (лог verify.log)",
        "python3 build-work/check_apk.py # гейт-подобная проверка -> build-work/artifact.json",
        "```",
        "",
    ]
    with open(os.path.join(ROOT, "BUILD_REPORT.md"), "w") as fh:
        fh.write("\n".join(lines))


if __name__ == "__main__":
    sys.exit(main())
