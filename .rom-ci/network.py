"""Validate untrusted artifact and dispatch data before using it with OpenSSH."""
import base64
import ipaddress
import json
from pathlib import Path
import struct


def key(text):
    if not isinstance(text, str) or not text.startswith("ssh-ed25519 ") or len(text) > 100:
        raise ValueError("Expected a plain Ed25519 public key")
    raw = base64.b64decode(text[12:], validate=True)
    if len(raw) != 51 or not raw.startswith(struct.pack(">I", 11) + b"ssh-ed25519" + struct.pack(">I", 32)):
        raise ValueError("Invalid Ed25519 key")
    return text


def read_peer(path, index):
    peer = json.loads(Path(path).read_text())
    if type(peer["id"]) is not int or peer["id"] != index:
        raise ValueError("Wrong node")
    if ipaddress.IPv4Address(peer["ip"]) not in ipaddress.ip_network("100.64.0.0/10"):
        raise ValueError("Expected a private Tailscale address")
    key(peer["host"])
    if index == 0:
        key(peer["client"])
    return peer


def known_host(peer):
    return f"rom{peer['id']} {peer['host']}\n"
