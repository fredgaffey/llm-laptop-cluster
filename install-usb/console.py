#!/usr/bin/env python3
"""Type commands into the test VM console and print what comes back."""
import socket, sys, time
s = socket.socket(socket.AF_UNIX); s.connect("/home/fred/lbtest/serial.sock"); s.settimeout(0.5)
def drain(t):
    out, end = b"", time.time() + t
    while time.time() < end:
        try: out += s.recv(65536)
        except socket.timeout: pass
    return out.decode(errors="replace").replace("\r", "")
for cmd in sys.argv[1:]:
    s.sendall(cmd.encode() + b"\n"); print(drain(6), end="")
