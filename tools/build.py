"""Build a scoped Rattle application with the pinned Stage 0 reference compiler."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
REVISION = "3237c1496bb7566637d2bacf51c67d8c984d4e56"

# Stage 0 recognizes only the calls needed to bootstrap Rattle. Expose
# additional existing Linux table entries to the reference front end.
CALLS = (
    "epoll_create1", "epoll_ctl_add", "epoll_ctl_del", "epoll_wait",
    "clock_gettime", "socket", "listen", "bind", "getsockname",
    "accept4_no_address", "sendto", "connect", "getsockopt_error",
)


def overlay(root, upstream):
    for directory in ("bootstrap", "reference"):
        shutil.copytree(upstream / directory, root / directory, symlinks=True)
    for directory in ("compiler", "library", "logic", "third_party", "antt", "bazel"):
        (root / directory).symlink_to(upstream / directory, target_is_directory=True)
    path = root / "reference/src/Encoding/Lang.antt"
    source = path.read_text()
    anchor = '"getdents64", "lseek"'
    if source.count(anchor) != 1:
        raise SystemExit("unexpected Stage 0 syscall table")
    additions = ", ".join(map(json.dumps, CALLS))
    path.write_text(source.replace(anchor, additions + ", " + anchor))


def check_model(tmp, upstream, antt):
    lib = upstream / "antt/lib"
    project = tmp / "model"
    project.mkdir()
    (project / "src").symlink_to(ROOT / "model/src", target_is_directory=True)
    (project / "antt-project.json").write_text(json.dumps({
        "name": "Rokio",
        "mounts": {"std": str(lib), "native": str(lib / "native")},
        "native-extensions": ["nat"],
    }))
    subprocess.run([antt, "check", "--no-cache", "src"], cwd=project, check=True)


def compile_app(tmp, upstream, antt, app, output):
    driver = tmp / "driver"
    overlay(driver, upstream / "rattle")
    empty = tmp / "empty"
    empty.touch()
    manifest = tmp / "crates"
    manifest.write_text(
        f"core {ROOT}/bootstrap/core/lib.rt\n"
        f"os {ROOT}/bootstrap/os/lib.rt core\n"
        f"rokio {ROOT}/src/lib.rt core os\n"
        f"app {app} core os rokio\n"
    )
    work = tmp / "steps"
    env = dict(os.environ, ANTT=str(antt), WORK=str(work),
               X86_MODEL=str(upstream / "x86-model"),
               SKIPPED=str(empty), UNCOMPILED=str(empty))
    env.setdefault("ANTT_CACHE_DIR", str(ROOT / "build/antt-cache"))
    env.setdefault("JOBS", "4")
    env.setdefault("JOB_MEMORY", "3")
    subprocess.run([driver / "reference/stage0/stage0.sh", "--unproved",
                    manifest, tmp / "exe"], check=True, cwd=driver, env=env)
    for report in ("skipped", "uncompiled", "stubs"):
        if (work / report).read_text().strip():
            raise SystemExit(f"nonempty compiler report: {report}")
    (tmp / "exe").replace(output)
    print(f"Built {output} (x86-64 Linux, Stage 0, unproved)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rattle", type=Path, required=True, help="anthropics/rattle checkout")
    parser.add_argument("target", help="model, smoke, net, echo, or path/to/main.rt")
    args = parser.parse_args()
    upstream = args.rattle.resolve()
    revision = subprocess.check_output(["git", "-C", upstream, "rev-parse", "HEAD"], text=True)
    if revision.strip() != REVISION:
        raise SystemExit(f"Use anthropics/rattle at {REVISION}")
    antt = upstream / "antt/target/release/antt"
    if not antt.is_file():
        raise SystemExit("Build AnTT first (see README)")
    if any(c.isspace() for c in str(ROOT) + str(upstream)):
        raise SystemExit("Stage 0 requires paths without whitespace")
    build = ROOT / "build"
    build.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=build) as directory:
        tmp = Path(directory)
        if args.target == "model":
            check_model(tmp, upstream, antt)
        else:
            folders = {"smoke": "tests/smoke", "net": "tests/net", "echo": "examples/echo"}
            if args.target in folders:
                path = ROOT / folders[args.target] / "main.rt"
                name = args.target
            else:
                path = Path(args.target).resolve()
                if path.suffix != ".rt" or not path.is_file() or any(c.isspace() for c in str(path)):
                    parser.error("expected a Rattle entry point in a path without spaces")
                name = "app"
            compile_app(tmp, upstream, antt, path, build / name)


if __name__ == "__main__":
    main()
