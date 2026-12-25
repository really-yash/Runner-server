"""Bootstrap one member of a temporary GitHub Actions build."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess as sp
import sys
import time
from network import key, known_host, read_peer

HOME = Path.home()
BASE = HOME / ".rom"
TEMP = Path(os.environ["RUNNER_TEMP"])
INDEX = int(os.environ["NODE"])
COUNT = int(os.environ["NODES"])
ATTEMPT = os.environ["GITHUB_RUN_ATTEMPT"]
REPO = os.environ["GITHUB_REPOSITORY"]
RUN = os.environ["GITHUB_RUN_ID"]
ENDPOINT = TEMP / "peer.json"


def output(*cmd):
    return sp.check_output(cmd, text=True).strip()


def generate(name):
    path = BASE / name
    sp.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", path], check=True)
    return key(" ".join(path.with_suffix(".pub").read_text().split()[:2]))


def identity():
    peer = dict(id=INDEX, ip=output("tailscale", "ip", "-4"), host=generate("host"))
    if INDEX == 0:
        peer["client"] = generate("client")
    ENDPOINT.write_text(json.dumps(peer))
    read_peer(ENDPOINT, INDEX)
    (BASE / "node").write_text(str(INDEX))
    (BASE / "count").write_text(str(COUNT))


def get_peer(i):
    folder = TEMP / f"peer-{i}"
    folder.mkdir(exist_ok=True)
    end = time.monotonic() + 480
    while True:
        result = sp.run(["gh", "run", "download", RUN, "-R", REPO, "-D", folder,
                         "-n", f"rom-peer-{ATTEMPT}-{i}"], capture_output=True, text=True)
        if not result.returncode:
            return read_peer(folder / "peer.json", i)
        if time.monotonic() > end:
            raise RuntimeError(f"Missing node {i} registration. {result.stderr}")
        time.sleep(10)


def serve(ip, auth):
    authfile = BASE / "authorized_keys"
    authfile.write_text(auth + "\n")
    authfile.chmod(0o600)
    cfg = BASE / "sshd_config"
    cfg.write_text(f"""Port 2222
ListenAddress {ip}
HostKey {BASE}/host
PidFile {BASE}/sshd.pid
AuthorizedKeysFile {authfile}
AllowUsers runner
UsePAM yes
PasswordAuthentication no
KbdInteractiveAuthentication no
AuthenticationMethods publickey
PermitRootLogin no
DisableForwarding yes
PermitUserEnvironment no
MaxSessions 40
ClientAliveInterval 30
ClientAliveCountMax 3
Subsystem sftp internal-sftp
""")
    sp.run(["sudo", "/usr/sbin/sshd", "-t", "-f", cfg], check=True)
    sp.run(["sudo", "/usr/sbin/sshd", "-f", cfg], check=True)


def join():
    me = read_peer(ENDPOINT, INDEX)
    if INDEX:
        leader = get_peer(0)
        serve(me["ip"], f'from="{leader["ip"]}",restrict {leader["client"]}')
        return
    phone = key(os.environ["PHONE_KEY"])
    if COUNT > 1:
        with ThreadPoolExecutor(max_workers=max(4, min(COUNT - 1, 20))) as pool:
            peers = list(pool.map(get_peer, range(1, COUNT)))
        (BASE / "hosts").write_text("".join(known_host(p) for p in peers))
        config = "".join(f"Host rom{p['id']}\n    HostName {p['ip']}\n    HostKeyAlias rom{p['id']}\n" for p in peers)
        config += f"""Host rom? rom??
    User runner
    Port 2222
    IdentityFile {BASE}/client
    IdentitiesOnly yes
    UserKnownHostsFile {BASE}/hosts
    StrictHostKeyChecking yes
    ConnectTimeout 8
    ServerAliveInterval 15
    ServerAliveCountMax 3
    BatchMode yes
    ControlMaster auto
    ControlPersist 300
    ControlPath {BASE}/socket-%h
"""
        with (HOME / ".ssh/config").open("a") as file:
            file.write("\n" + config)
        (HOME / ".ssh/config").chmod(0o600)
    # Start the phone endpoint only after the build checks finish.
    (BASE / "phone").write_text(phone)


def mount_disk(i):
    remote = f"rom{i}"
    for _ in range(36):
        if sp.run(["ssh", remote, "true"], stderr=sp.DEVNULL).returncode == 0:
            break
        time.sleep(4)
    else:
        raise RuntimeError(f"Worker {remote} failed SSH check")
    path = BASE / f"disk{i}"
    path.mkdir()
    sp.run(["sshfs", f"{remote}:/home/runner/rom-disk", str(path),
            "-o", "reconnect,dir_cache=no,ServerAliveInterval=15,ServerAliveCountMax=3"], check=True)
    probe = path / ".rom-write-check"
    probe.write_text(remote)
    if output("ssh", remote, "cat rom-disk/.rom-write-check") != remote:
        raise RuntimeError("Shared disk verification failed")
    probe.unlink()
    return path


def test():
    if COUNT > 1:
        with ThreadPoolExecutor(max_workers=COUNT - 1) as pool:
            disks = list(pool.map(mount_disk, range(1, COUNT)))
        paths = [HOME / "rom-disk", *disks]
        # Ubuntu packages mergerfs-fusermount without the mount privilege.
        # Select the system FUSE helper for this process only.
        (BASE / "mergerfs-fusermount").symlink_to("/usr/bin/fusermount3")
        opts = "category.create=mfs,minfreespace=3G,moveonenospc=true,cache.files=partial,dropcacheonclose=true"
        sp.run(["mergerfs", "-o", opts, ":".join(map(str, paths)), HOME / "android"],
               env=dict(os.environ, PATH=f"{BASE}:" + os.environ["PATH"]), check=True)
        if not os.path.ismount(HOME / "android"):
            raise RuntimeError("Missing pooled workspace mount")
        (HOME / ".distcc").mkdir(exist_ok=True)
        hosts = " ".join(f"runner@rom{i}/4,lzo" for i in range(1, COUNT))
        (HOME / ".distcc/hosts").write_text(hosts + " --localslots_cpp=6 --randomize\n")
    (BASE / "project").write_text(REPO)
    with (HOME / ".bashrc").open("a") as rc:
        rc.write('\nexport ROM_PROJECT="$(cat ~/.rom/project)"\n')
    sp.run(["rom-check"], check=True, timeout=180)
    serve(read_peer(ENDPOINT, 0)["ip"], "restrict,pty " + key((BASE / "phone").read_text()))


def supervise():
    # The coordinator closes all workers on exit. Matrix fail-fast handles errors.
    limit = time.monotonic() + (340 if INDEX else 320) * 60
    detached = None
    started = time.monotonic()
    try:
        while time.monotonic() < limit:
            if (BASE / "done").exists():
                return
            if INDEX == 0:
                attached = (BASE / "attached").exists()
                if not attached and time.monotonic() - started > 12 * 60:
                    print("Closed unused session.")
                    return
                if attached and time.time() - (BASE / "attached").stat().st_mtime > 20:
                    panes = sp.run(["tmux", "-S", BASE / "tmux.sock", "list-panes", "-a",
                                    "-F", "#{session_attached} #{pane_current_command}"],
                                   text=True, capture_output=True)
                    if panes.returncode:
                        return
                    idle = all(line in {"0 bash", "0 sh", "0 zsh"} for line in panes.stdout.splitlines())
                    detached = (detached or time.monotonic()) if idle else None
                    if detached and time.monotonic() - detached > 60 * 60:
                        print("Closed idle detached shell.")
                        return
            time.sleep(8)
    finally:
        if INDEX == 0 and COUNT > 1:
            with ThreadPoolExecutor(max_workers=COUNT - 1) as pool:
                list(pool.map(lambda i: sp.run(["ssh", f"rom{i}", "touch ~/.rom/done"]), range(1, COUNT)))


if __name__ == "__main__":
    if COUNT not in (1, 10, 15, 20) or INDEX not in range(COUNT):
        raise ValueError("Invalid matrix")
    {"identity": identity, "join": join, "test": test, "supervise": supervise}[sys.argv[1]]()
