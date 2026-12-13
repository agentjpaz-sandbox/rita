#!/usr/bin/env python3
"""Check a cross-built macOS rita without a Mac: the release workflow's smoke test for a binary it
cannot run.

    tools/check_binary.py target/aarch64-apple-darwin/release/rita

Fails unless the file is a 64-bit arm64 Mach-O executable that links only libSystem (present on
every Mac), carries a code signature (Apple silicon refuses to run arm64 code without one; an
ad-hoc signature is enough), and targets macOS 11 or older. Standard library only.
"""
import struct
import sys

MH_MAGIC_64, CPU_ARM64, MH_EXECUTE = 0xFEEDFACF, 0x0100000C, 2
LC_LOAD_DYLIB, LC_LOAD_WEAK_DYLIB, LC_CODE_SIGNATURE, LC_BUILD_VERSION = 0xC, 0x80000018, 0x1D, 0x32
ALLOWED_DYLIBS = {"/usr/lib/libSystem.B.dylib"}
MAX_MINOS = (11, 0)


def problems(data: bytes) -> list[str]:
    if len(data) < 32:
        return ["not a Mach-O file: too short"]
    magic, cpu, _, filetype, ncmds = struct.unpack_from("<IiiII", data, 0)
    if magic != MH_MAGIC_64:
        return [f"not a 64-bit Mach-O file (magic {magic:#x})"]
    out = []
    if cpu != CPU_ARM64:
        out.append(f"cpu type {cpu:#x}, not arm64")
    if filetype != MH_EXECUTE:
        out.append(f"file type {filetype}, not an executable")
    dylibs, signed, minos = [], False, None
    off = 32
    for _ in range(ncmds):
        cmd, size = struct.unpack_from("<II", data, off)
        if cmd in (LC_LOAD_DYLIB, LC_LOAD_WEAK_DYLIB):
            name_off = struct.unpack_from("<I", data, off + 8)[0]
            dylibs.append(data[off + name_off:off + size].split(b"\0")[0].decode())
        elif cmd == LC_CODE_SIGNATURE:
            signed = True
        elif cmd == LC_BUILD_VERSION:
            v = struct.unpack_from("<I", data, off + 12)[0]
            minos = (v >> 16, (v >> 8) & 0xFF)
        off += size
    for d in dylibs:
        if d not in ALLOWED_DYLIBS:
            out.append(f"links {d}, which not every Mac has. Fix: drop the dependency that needs it")
    if not signed:
        out.append("no code signature: Apple silicon will not run it. Fix: link with a linker that signs ad hoc (zig does)")
    if minos is None:
        out.append("no LC_BUILD_VERSION: the minimum macOS version is unknown")
    elif minos > MAX_MINOS:
        out.append(f"needs macOS {minos[0]}.{minos[1]}. Fix: build with MACOSX_DEPLOYMENT_TARGET=11.0")
    return out


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__.strip().split("\n\n")[1], file=sys.stderr)
        return 2
    found = problems(open(argv[0], "rb").read())
    for p in found:
        print(f"check_binary: {argv[0]}: {p}", file=sys.stderr)
    if not found:
        print(f"check_binary: {argv[0]}: arm64 Mach-O, libSystem only, signed, macOS 11+")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
