#!/usr/bin/env python3
"""Commands run on the build coordinator."""
from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
import json
import os
import re
import shlex
import shutil
import subprocess as sp
import sys
import tempfile

BASE = Path.home() / ".rom"
TREE = Path.home() / "android"
SOURCES = range(1, 4)
WORKERS = range(4, 10)
STAMP_NAME = ".rom-clang-stamp"


def node_count():
    return int((BASE / "count").read_text().strip())


def clustered():
    return node_count() > 1


def workers():
    count = node_count()
    if count <= 1:
        return []
    hosts_file = Path.home() / ".distcc/hosts"
    if hosts_file.is_file():
        matched = sorted({int(m) for m in re.findall(r"rom(\d+)/", hosts_file.read_text()) if 1 <= int(m) < count})
        if matched:
            return matched
    return list(range(1, count))


def parallel(items, task):
    items = list(items)
    if not items:
        return []
    with ThreadPoolExecutor(max_workers=min(len(items), 24)) as pool:
        return list(pool.map(task, items))


def space():
    unified = Path.home() / "unified"
    if unified.is_mount():
        sp.run(["df", "-h", "/", str(unified)], check=True)
        sp.run(["free", "-h"], check=True)
        sp.run(["swapon", "--show"], check=False)
        print("The older ~/android mount shares the same disks. Do not add its free space to this total.")
        return
    paths = [Path.home() / "rom-disk"]
    if clustered():
        paths.extend(BASE / f"disk{i}" for i in range(1, node_count()))
    free = [shutil.disk_usage(p).free / 1e9 for p in paths]
    print("Free GB per node  " + "  ".join(f"{i}={v:.1f}" for i, v in enumerate(free)))
    usable = sum(max(0, n - 3.3) for n in free)
    print(f"About {usable:.0f} GB after reserves. Coordinator RAM is separate.")
    if clustered():
        print(f"Three download disks have {sum(free[1:4]):.0f} GB total before reserves.")
    if usable < 400:
        print("Below the 400 GB full AOSP guideline. Check your target's actual size before syncing.")


def check(compiler="gcc"):
    base = Path.home() / "unified"
    with tempfile.TemporaryDirectory(dir=base if base.is_mount() else TREE) as tmp:
        path = Path(tmp)
        (path / "test.c").write_text("int rom_test(void){return 7;}\n")
        (path / "main.c").write_text("int rom_test(void); int main(void){return rom_test()!=7;}\n")

        def compile_one(i):
            obj = f"worker{i}.o"
            cmd = [compiler, "-c", "test.c", "-o", obj]
            if i:
                host = f"runner@rom{i}/4,lzo"
                env = dict(os.environ, DISTCC_HOSTS=host, DISTCC_VERBOSE="1",
                           DISTCC_FALLBACK="0", DISTCC_SKIP_LOCAL_RETRY="1")
                result = sp.run(["distcc", *cmd], env=env, cwd=path, text=True, capture_output=True)
                if result.returncode or f"on {host} completed ok" not in result.stderr:
                    sys.exit(f"Remote compilation failed on rom{i}\n{result.stderr[-1600:]}")
            else:
                sp.run(cmd, check=True, cwd=path)
            sp.run(["gcc", "main.c", obj, "-o", f"check{i}"], cwd=path, check=True)
            sp.run([f"./check{i}"], cwd=path, check=True)
            print(f"rom{i} compiled and linked successfully", flush=True)

        parallel([0, *workers()] if clustered() else [0], compile_one)
    space()


def split_paths(paths):
    # Keep subprojects on the same physical disk as their parent checkout.
    seen = {}
    groups = [[], [], []]
    for name in sorted(paths):
        p = Path(name)
        if (not name or p.is_absolute() or ".." in p.parts or name.startswith("-")
                or str(p) != name or name == "." or name in seen):
            raise ValueError(f"Unexpected project path {name!r}")
        index = next((seen[str(parent)] for parent in p.parents if str(parent) in seen), None)
        if index is None:
            index = min(range(3), key=lambda n: len(groups[n]))
        seen[name] = index
        groups[index].append(name)
    return groups


def find_rom_root(start=None):
    cwd = Path(start or Path.cwd()).resolve()
    for candidate in (cwd, *cwd.parents):
        if (candidate / "build/soong/cc/config/global.go").is_file():
            return candidate
    return None


def parse_textproto_clang(path):
    match = re.search(r'string_value\s*:\s*"(clang-r[^"]+)"', path.read_text(errors="replace"))
    return match.group(1) if match else None


def detect_clang(root=None, release=None, product=None, build_id=None):
    """Resolve the active Android Clang prebuilt directory and the file that selected it."""
    rom_root = find_rom_root(root)
    if not rom_root:
        raise ValueError("Run from inside a synced Android ROM tree (missing build/soong/cc/config/global.go).")
    rel = (release or os.environ.get("TARGET_RELEASE") or "").strip().lower()
    if not rel:
        bid = (build_id or os.environ.get("BUILD_ID") or "").strip()
        if bid:
            rel = bid.split(".", 1)[0].lower()
    prod = (product or os.environ.get("TARGET_PRODUCT") or "").strip()
    vendor_name = prod.split("_", 1)[0].lower() if prod else ""
    candidates = []
    if rel:
        if vendor_name:
            candidates.append(rom_root / f"vendor/{vendor_name}/release/flag_values/{rel}/RELEASE_BUILD_CLANG_VERSION.textproto")
        for path in sorted(rom_root.glob(f"vendor/*/release/flag_values/{rel}/RELEASE_BUILD_CLANG_VERSION.textproto")):
            if path not in candidates:
                candidates.append(path)
        candidates.append(rom_root / f"build/release/flag_values/{rel}/RELEASE_BUILD_CLANG_VERSION.textproto")
    chosen = None
    source = None
    for path in candidates:
        if path.is_file():
            ver = parse_textproto_clang(path)
            if ver:
                chosen = ver
                source = path
                break
    if not chosen:
        global_go = rom_root / "build/soong/cc/config/global.go"
        match = re.search(r'ClangDefaultVersion\s*=\s*"(clang-r[^"]+)"', global_go.read_text(errors="replace"))
        if match:
            chosen = match.group(1)
            source = global_go
    if not chosen:
        raise ValueError("Could not detect Clang version automatically. Pass prebuilts/clang/host/linux-x86/clang-r....")
    toolchain = rom_root / "prebuilts/clang/host/linux-x86" / chosen
    if not (toolchain / "bin/clang").is_file():
        raise ValueError(f"Detected {chosen} from {source}, but {toolchain / 'bin/clang'} does not exist.")
    return toolchain, source


def sync():
    parser = ArgumentParser(prog="rom-sync", description="Fetch one manifest across the three source nodes")
    parser.add_argument("manifest")
    parser.add_argument("branch")
    args = parser.parse_args()
    if not args.manifest.startswith("https://") or args.branch.startswith("-"):
        sys.exit("Pass an HTTPS manifest URL and a branch.")
    if not clustered():
        sys.exit("Use repo init and repo sync directly in single-node mode.")
    signature = sha256((args.manifest + "\n" + args.branch).encode()).hexdigest()
    marker = BASE / "sync-project"
    if marker.exists() and marker.read_text() != signature:
        sys.exit("Different project already initialized. Use a clean run.")
    if not marker.exists() and (TREE / ".repo").exists():
        sys.exit("Already initialized. Use normal repo sync or start a clean job.")
    marker.write_text(signature)
    space()
    print("Downloading to disks 1–3. Each shard must fit its own disk.", flush=True)
    local = Path.home() / "local_manifests"

    def init(i):
        host = f"rom{i}"
        command = shlex.join(["repo", "init", "-u", args.manifest, "-b", args.branch,
                              "--depth=1", "--no-clone-bundle", "--git-lfs"])
        sp.run(["ssh", host, "cd ~/rom-disk && " + command], stdin=sp.DEVNULL, check=True)
        if local.is_dir():
            sp.run(["rsync", "-a", f"{local}/", f"{host}:rom-disk/.repo/local_manifests/"], check=True)
        return sp.check_output(["ssh", host,
                "set -o pipefail; cd ~/rom-disk && repo manifest -o - | sha256sum && repo list -a -p"], text=True)

    manifests = parallel(SOURCES, init)
    if len(set(manifests)) != 1:
        sys.exit("Manifests differ across source nodes. Check for branch changes.")
    paths = manifests[0].splitlines()[1:]
    if not paths:
        sys.exit("No manifest projects found.")
    shards = split_paths(paths)

    def fetch(i):
        names = shards[i - 1]
        if not names:
            return
        print(f"rom{i} fetching {len(names)} projects", flush=True)
        # Send the paths as data. Never interpolate manifest data into a shell.
        script = ("import sys,os,json; "
                  "os.execvp('repo',['repo','sync','--no-manifest-update','-c','-j8','--no-clone-bundle',"
                  "'--no-tags','--optimized-fetch','--prune','--',*json.load(sys.stdin)])")
        sp.run(["ssh", f"rom{i}", "cd ~/rom-disk && python3 -c " + shlex.quote(script)],
               input=json.dumps(names), text=True, check=True)

    parallel(SOURCES, fetch)
    missing = [p for p in paths if not (TREE / p).is_dir()]
    if missing:
        sys.exit(f"Missing {len(missing)} projects from pooled view, including {missing[:3]}")
    print(f"Found {len(paths)} project directories. Build from ~/android.")


def clang_stamp(path):
    st = (path / "bin/clang").stat()
    return f"{st.st_size}:{st.st_mtime_ns}:{path}"


def push_clang_zstd(path, targets, stamp):
    archive = BASE / "clang-pkg.tar.zst"
    parent = str(path.parent)
    name = path.name
    stamp_path = str(path / STAMP_NAME)
    print(f"Packing {name} once with zstd -1 for {len(targets)} worker(s)...", flush=True)
    try:
        tar = sp.Popen(["tar", "-C", parent, "-cf", "-", name], stdout=sp.PIPE)
        zstd = sp.Popen(["zstd", "-1", "-T0", "-q", "-f", "-o", str(archive)], stdin=tar.stdout)
        tar.stdout.close()
        rc_zstd = zstd.wait()
        rc_tar = tar.wait()
        if rc_zstd or rc_tar:
            raise sp.CalledProcessError(rc_zstd or rc_tar, "tar|zstd")
        size_mb = archive.stat().st_size / (1024 * 1024)
        print(f"Packed to {size_mb:.0f} MiB. Uploading to {len(targets)} worker(s) in parallel...", flush=True)

        def upload(i):
            remote = (
                f"mkdir -p {shlex.quote(parent)} && "
                f"rm -rf {shlex.quote(str(path))} && "
                f"zstd -dc | tar -C {shlex.quote(parent)} -xf - && "
                f"printf '%s\\n' {shlex.quote(stamp)} > {shlex.quote(stamp_path)}"
            )
            with archive.open("rb") as fh:
                sp.run(["ssh", f"rom{i}", remote], stdin=fh, check=True)
            print(f"rom{i} received {name}", flush=True)

        parallel(targets, upload)
    finally:
        archive.unlink(missing_ok=True)


def push_clang_rsync(path, targets, stamp):
    parent = str(path.parent)
    stamp_path = str(path / STAMP_NAME)

    def send(i):
        sp.run(["ssh", f"rom{i}", "mkdir -p " + shlex.quote(parent)], check=True)
        sp.run(["rsync", "-a", "-s", str(path), f"rom{i}:{parent}/"], check=True)
        sp.run(["ssh", f"rom{i}", f"printf '%s\\n' {shlex.quote(stamp)} > {shlex.quote(stamp_path)}"], check=True)
        print(f"rom{i} received {path.name}", flush=True)

    parallel(targets, send)


def clang():
    parser = ArgumentParser(prog="rom-enable-clang")
    parser.add_argument("toolchain", nargs="?", type=Path)
    parser.add_argument("--release", default="")
    parser.add_argument("--product", default="")
    parser.add_argument("--build-id", default="")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    if not clustered():
        sys.exit("Use a multi-node run (10, 15 or 20 nodes) for remote compilation.")
    if args.toolchain is None:
        path, source = detect_clang(release=args.release, product=args.product, build_id=args.build_id)
        print(f"Auto-detected {path.name} from {source}", flush=True)
    else:
        path = args.toolchain.resolve()
    allowed = [TREE / "prebuilts/clang/host/linux-x86"]
    rom_root = find_rom_root()
    if rom_root and rom_root.is_relative_to(Path.home() / "unified"):
        allowed.append(rom_root / "prebuilts/clang/host/linux-x86")
    if Path.cwd().is_relative_to(Path.home() / "unified"):
        allowed.append(Path.cwd() / "prebuilts/clang/host/linux-x86")
    if not any(path.is_relative_to(d) for d in allowed) or not (path / "bin/clang").is_file():
        sys.exit("Specify your ROM's exact prebuilts/clang/host/linux-x86/clang-r... directory.")
    target_workers = workers()
    stamp = clang_stamp(path)
    stamp_path = str(path / STAMP_NAME)

    def needs_sync(i):
        if args.force:
            return i
        cmd = (f"test -x {shlex.quote(str(path / 'bin/clang'))} && "
               f"test \"$(cat {shlex.quote(stamp_path)} 2>/dev/null)\" = {shlex.quote(stamp)}")
        res = sp.run(["ssh", f"rom{i}", cmd], stdout=sp.DEVNULL, stderr=sp.DEVNULL)
        return None if res.returncode == 0 else i

    missing = [i for i in parallel(target_workers, needs_sync) if i is not None]
    active = BASE / "active-clang"
    if not missing and not args.force and active.is_file() and active.read_text().strip() == str(path):
        print(f"{path.name} already ready on all {len(target_workers)} workers.", flush=True)
        return
    if missing:
        BASE.mkdir(mode=0o700, exist_ok=True)
        if shutil.which("zstd") and shutil.disk_usage(BASE).free > 6 * 1024**3:
            push_clang_zstd(path, missing, stamp)
        else:
            push_clang_rsync(path, missing, stamp)
    else:
        print(f"All {len(target_workers)} workers already have {path.name}; verifying.", flush=True)
    check(str(path / "bin/clang"))
    active.write_text(str(path))
    print(f"Compiler workers ready ({len(target_workers)} remote nodes). "
          "Only compatible CC_WRAPPER/CXX_WRAPPER commands are distributed.")


def detect_cli():
    parser = ArgumentParser(prog="rom-detect-clang")
    parser.add_argument("--root", default="")
    parser.add_argument("--release", default="")
    parser.add_argument("--product", default="")
    parser.add_argument("--build-id", default="")
    args = parser.parse_args()
    path, source = detect_clang(args.root or None, args.release, args.product, args.build_id)
    print(path)
    print(f"source={source}", file=sys.stderr)


def main():
    tool = Path(sys.argv[0]).name
    if tool == "rom-attach":
        (BASE / "attached").touch()
        os.execlp("tmux", "tmux", "-S", str(BASE / "tmux.sock"), "new-session",
                  "-A", "-s", "rom", "-c", str(TREE), "exec bash -i")
    elif tool == "rom-done":
        (BASE / "done").touch()
    elif tool == "rom-check":
        check()
    elif tool == "rom-space":
        space()
    elif tool == "rom-sync":
        sync()
    elif tool == "rom-enable-clang":
        clang()
    elif tool == "rom-detect-clang":
        detect_cli()
    else:
        sys.exit("Unknown ROM command")


if __name__ == "__main__":
    try:
        main()
    except (sp.CalledProcessError, OSError, ValueError) as error:
        sys.exit(str(error))
