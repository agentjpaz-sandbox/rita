#!/usr/bin/env python3
"""Bind scenario, step 7: the console on a real tailnet-range address with real peers.

Run inside a private network namespace so nothing on the machine changes:

    unshare -n python3 tailnet_bind.py <path to rita-console> <path to the tailscale stub>

It gives the namespace's loopback interface the addresses the stub knows (100.64.0.10 as this
node, .11 alice, .12 mallory, .99 unknown to whois), starts the console on 100.64.0.10, and
checks who may read. Exit 0 = ran and passed, 77 = could not set the addresses up (skipped),
anything else = failed. Standard library only.
"""
import fcntl
import http.client
import os
import socket
import struct
import subprocess
import sys
import tempfile

SIOCGIFFLAGS, SIOCSIFFLAGS, SIOCSIFADDR, SIOCSIFNETMASK = 0x8913, 0x8914, 0x8916, 0x891C
NODE, ALICE, MALLORY, UNKNOWN = "100.64.0.10", "100.64.0.11", "100.64.0.12", "100.64.0.99"


def sockaddr(ip):
    return struct.pack("H2s4s8s", socket.AF_INET, b"\0\0", socket.inet_aton(ip), b"\0" * 8)


def ifreq(name, payload):
    return struct.pack("16s", name.encode()) + payload.ljust(24, b"\0")


def set_up_addresses():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    flags = struct.unpack("16sH", fcntl.ioctl(s, SIOCGIFFLAGS, ifreq("lo", b""))[:18])[1]
    if flags & 1:
        # An interface that is already up means this is not a fresh namespace: change nothing.
        raise OSError("loopback is already up; refusing to add addresses outside a private namespace")
    fcntl.ioctl(s, SIOCSIFFLAGS, ifreq("lo", struct.pack("H", flags | 1)))
    for i, ip in enumerate([NODE, ALICE, MALLORY, UNKNOWN]):
        fcntl.ioctl(s, SIOCSIFADDR, ifreq(f"lo:{i}", sockaddr(ip)))
        fcntl.ioctl(s, SIOCSIFNETMASK, ifreq(f"lo:{i}", sockaddr("255.255.255.255")))


def request(port, source, method="GET", path="/api/v1/whoami", headers=None, body=None):
    conn = http.client.HTTPConnection(NODE, port, timeout=10, source_address=(source, 0))
    conn.request(method, path, body=body, headers=headers or {})
    r = conn.getresponse()
    return r.status, r.read().decode()


def main():
    binary, stub = sys.argv[1], sys.argv[2]
    try:
        set_up_addresses()
    except OSError as e:
        print(f"tailnet-bind: skipped: {e}", file=sys.stderr)
        return 77
    state = tempfile.mkdtemp(prefix="rita-console-tailnet-")
    env = dict(os.environ, RITA_TAILSCALE_CMD=stub, RITA_OPERATOR_DIR=os.path.join(state, "operator"))
    env.pop("STUB_TAILSCALE_IPS", None)
    proc = subprocess.Popen(
        [binary, "--bind", f"{NODE}:0", "--allow-user", "alice@example.com", "--demo"],
        env=env, stdout=subprocess.PIPE, text=True,
    )
    try:
        line = proc.stdout.readline()
        assert "listening on http://" in line, f"no readiness line: {line!r}"
        port = int(line.rsplit(":", 1)[1])
        token = open(os.path.join(state, "operator", "operator.token")).read()

        status, body = request(port, ALICE)
        assert status == 200 and '"login":"alice@example.com"' in body and '"class":"tailnet"' in body, (status, body)
        status, body = request(port, MALLORY)
        assert status == 403, ("a user off the allowlist", status, body)
        status, body = request(port, UNKNOWN)
        assert status == 403, ("a peer whois does not know", status, body)
        status, body = request(port, NODE)
        assert status == 200 and '"class":"local"' in body, ("this machine's own address", status, body)

        # Loopback does not reach a console bound to the tailnet address.
        try:
            socket.create_connection(("127.0.0.1", port), timeout=2).close()
            raise AssertionError("the console answered on 127.0.0.1 although it was bound to the tailnet address")
        except OSError:
            pass

        # Alice may read; without the operator token she may not write.
        approve = "/api/v1/grants/g-demo-1/approve"
        status, body = request(port, ALICE, "POST", approve, {"Content-Type": "application/json"}, '{"scope":"session"}')
        assert status == 403, ("write without the token", status, body)
        status, body = request(port, MALLORY, "POST", approve, {"X-Rita-Operator-Token": token}, '{"scope":"session"}')
        assert status == 403, ("the token does not help a caller off the allowlist", status, body)
        status, body = request(port, ALICE, "POST", approve, {"X-Rita-Operator-Token": token}, '{"scope":"session"}')
        assert status == 200 and '"decided_by":"alice@example.com"' in body, (status, body)
    finally:
        proc.kill()
        proc.wait()
    print("tailnet-bind: ran (alice 200, mallory 403, unknown peer 403, own address local, write needs the token)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
