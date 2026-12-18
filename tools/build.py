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


def compile_app(tmp, upstream, antt, app, output, crates):
    driver = tmp / "driver"
    overlay(driver, upstream / "rattle")
    empty = tmp / "empty"
    empty.touch()
    manifest = tmp / "crates"
    lines = [f"core {ROOT}/bootstrap/core/lib.rt", f"os {ROOT}/bootstrap/os/lib.rt core",
             f"rokio {ROOT}/src/lib.rt core os"]
    names = ["core", "os", "rokio"]
    for entry in crates:
        # Each additional crate explicitly declares its earlier dependencies.
        spec, sep, filename = entry.partition("=")
        name, *deps = spec.split(",")
        path = Path(filename).resolve()
        if (not sep or not name.isidentifier() or name in names + ["app"]
                or not path.is_file() or any(c.isspace() for c in str(path))
                or any(dep not in names for dep in deps)):
            raise SystemExit(f"Invalid --crate {entry}")
        lines.append(f"{name} {path} core " + " ".join(deps))
        names.append(name)
    lines.append(f"app {app} " + " ".join(names))
    manifest.write_text("\n".join(lines) + "\n")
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
    shutil.copy2(tmp / "exe", output)
    print(f"Built {output} (x86-64 Linux, Stage 0, unproved)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rattle", type=Path, required=True, help="anthropics/rattle checkout")
    parser.add_argument("--crate", action="append", default=[], metavar="NAME[,DEP...]=FILE")
    parser.add_argument("--out", type=Path, help="executable path for other projects")
    parser.add_argument("target", help="model, smoke, net, time, echo, or path/to/main.rt")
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
            folders = {"smoke": "tests/smoke", "net": "tests/net", "time": "tests/time", "echo": "examples/echo"}
            if args.target in folders:
                path = ROOT / folders[args.target] / "main.rt"
                name = args.target
            else:
                path = Path(args.target).resolve()
                if path.suffix != ".rt" or not path.is_file() or any(c.isspace() for c in str(path)):
                    parser.error("expected a Rattle entry point in a path without spaces")
                name = "app"
            output = args.out.resolve() if args.out else build / name
            output.parent.mkdir(parents=True, exist_ok=True)
            compile_app(tmp, upstream, antt, path, output, args.crate)


if __name__ == "__main__":
    main()
