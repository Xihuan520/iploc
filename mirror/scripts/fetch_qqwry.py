#!/usr/bin/env python3
"""Best-effort fetch and decode of the legacy cz88 qqwry update endpoint.

The endpoint may have changed or be blocked outside mainland China.  Failures
are recorded without deleting previous successful downloads.  The decoded data
is not committed or published by the default mirror script because its
redistribution terms are not part of this repository's BSD license.
"""
from __future__ import annotations

import argparse
import json
import struct
import subprocess
import zlib
from datetime import datetime, timezone
from pathlib import Path


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def curl(url: str, dest: Path) -> tuple[int, str, str]:
    dest.parent.mkdir(parents=True, exist_ok=True)
    p = subprocess.run([
        "curl", "-L", "--fail", "--silent", "--show-error",
        "--connect-timeout", "20", "--max-time", "300",
        "-A", "Mozilla/3.0 (compatible; Indy Library)",
        "-o", str(dest), url,
    ], text=True, capture_output=True)
    return p.returncode, (p.stderr or "").strip(), (p.stdout or "").strip()


def parse_copywrite(data: bytes) -> tuple[int, int, str]:
    if len(data) < 32 or not data.startswith(b"Rar!"):
        raise ValueError("copywrite response is not a legacy RAR file")
    file_size = struct.unpack_from("<I", data, 12)[0]
    key = struct.unpack_from("<I", data, 20)[0]
    start = 24
    end = data.find(b" ", start)
    if end < 0:
        raise ValueError("version separator not found")
    start = end + 1
    end = data.find(b"\x00", start)
    if end < 0:
        raise ValueError("version terminator not found")
    version = data[start:end].decode("gbk", errors="replace")
    return file_size, key, version


def decode_qqwry(raw: bytes, key: int) -> bytes:
    data = bytearray(raw)
    for i in range(min(0x200, len(data))):
        key = (key * 0x805 + 1) & 0xFF
        data[i] ^= key
    return zlib.decompress(bytes(data))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--state", required=True)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    out = Path(args.out)
    state = Path(args.state)
    raw_dir = out.parent / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    state.parent.mkdir(parents=True, exist_ok=True)
    attempts: list[dict] = []

    if out.exists() and out.stat().st_size > 0 and not args.force:
        result = {
            "status": "cached", "path": str(out), "size": out.stat().st_size,
            "attempted_at": now(),
        }
        state.write_text(json.dumps({"attempts": [result]}, ensure_ascii=False, indent=2) + "\n")
        print(json.dumps(result, ensure_ascii=False))
        return 0

    copy_url = "http://update.cz88.net/ip/copywrite.rar"
    data_url = "http://update.cz88.net/ip/qqwry.rar"
    copy_path = raw_dir / f"copywrite-{datetime.now().strftime('%Y%m%d%H%M%S')}.rar"
    code, err, _ = curl(copy_url, copy_path)
    attempts.append({"url": copy_url, "status": "downloaded" if code == 0 else "failed",
                     "path": str(copy_path), "size": copy_path.stat().st_size if copy_path.exists() else 0,
                     "error": err, "attempted_at": now()})
    if code != 0:
        # Preserve the body for diagnosis (often an HTML error page), but do not
        # claim it is a RAR.
        state.write_text(json.dumps({"attempts": attempts}, ensure_ascii=False, indent=2) + "\n")
        print(f"[WARN] copywrite endpoint failed: {err}", flush=True)
        return 2

    try:
        file_size, key, version = parse_copywrite(copy_path.read_bytes())
    except Exception as e:
        attempts[-1]["status"] = "invalid_format"
        attempts[-1]["error"] = str(e)
        state.write_text(json.dumps({"attempts": attempts}, ensure_ascii=False, indent=2) + "\n")
        print(f"[WARN] invalid copywrite metadata: {e}", flush=True)
        return 3

    raw_path = raw_dir / f"qqwry-{datetime.now().strftime('%Y%m%d%H%M%S')}.rar"
    code, err, _ = curl(data_url, raw_path)
    attempts.append({"url": data_url, "status": "downloaded" if code == 0 else "failed",
                     "path": str(raw_path), "size": raw_path.stat().st_size if raw_path.exists() else 0,
                     "expected_size": file_size, "version": version, "error": err,
                     "attempted_at": now()})
    if code != 0:
        state.write_text(json.dumps({"attempts": attempts}, ensure_ascii=False, indent=2) + "\n")
        print(f"[WARN] qqwry endpoint failed: {err}", flush=True)
        return 4

    try:
        decoded = decode_qqwry(raw_path.read_bytes(), key)
        out.write_bytes(decoded)
    except Exception as e:
        attempts[-1]["status"] = "decode_failed"
        attempts[-1]["error"] = str(e)
        state.write_text(json.dumps({"attempts": attempts}, ensure_ascii=False, indent=2) + "\n")
        print(f"[WARN] decode failed: {e}", flush=True)
        return 5

    result = {
        "status": "decoded", "path": str(out), "size": out.stat().st_size,
        "version": version, "source_size": raw_path.stat().st_size,
        "attempted_at": now(),
    }
    attempts.append(result)
    state.write_text(json.dumps({"attempts": attempts}, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
