#!/usr/bin/env python3
"""Fast development loop in one long-lived Linux build and test container.

    python scripts/dev.py up                 # once: tools image + container
    python scripts/dev.py run tokens fusion  # sync + build + selected SQL groups
    python scripts/dev.py build --release    # optimized helper and extension
    python scripts/dev.py test               # every SQL group (full verify_p1)
    python scripts/dev.py cargo test -p pg-qdrant-protocol
    python scripts/dev.py sh                 # interactive shell
    python scripts/dev.py down | clean       # remove container (clean: + caches)

Sources are streamed in as a tar of tracked and unignored files, so no slow
Windows bind mount is involved. Cargo's target directory and registry live in
named volumes and survive `down`; incremental compilation stays enabled.
This loop is not CI evidence: use scripts/local_ci.py for that.
"""
from __future__ import annotations

import argparse
import io
from pathlib import Path
import shlex
import subprocess
import sys
import tarfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ci_resources import local_run_lock  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
CONTAINER = "pgq-dev"
IMAGE = "pgq-dev-tools:latest"
VOLUMES = {"pgq-dev-target": "/src/target", "pgq-dev-registry": "/opt/cargo/registry"}
HELPER_CPU = "x86-64-v3"
ARTIFACTS = "/tmp/pgq-artifacts"


def docker(*args, check=True, **kwargs):
    return subprocess.run(["docker", *args], check=check, **kwargs)


def running():
    result = docker("inspect", "-f", "{{.State.Running}}", CONTAINER,
                    check=False, capture_output=True, text=True)
    return result.returncode == 0 and result.stdout.strip() == "true"


def exec_(script, *, user="root", env=None, interactive=False):
    command = ["exec", "-w", "/src", "-u", user]
    if interactive:
        command.append("-it")
    for key, value in (env or {}).items():
        command += ["-e", f"{key}={value}"]
    return docker(*command, CONTAINER, "bash", "-euo", "pipefail", "-c", script, check=False).returncode


def up(_args):
    docker("build", "--target", "build-tools", "-f", "Dockerfile.p0", "-t", IMAGE, ".", cwd=ROOT)
    if running():
        print(f"{CONTAINER} already running")
        return 0
    docker("rm", "-f", CONTAINER, check=False, capture_output=True)
    mounts = [arg for volume, path in VOLUMES.items() for arg in ("-v", f"{volume}:{path}")]
    docker("run", "-d", "--name", CONTAINER, "--cpus", "8", "--memory", "7g", "--memory-swap", "7g",
           *mounts, "-e", "CARGO_INCREMENTAL=1", "-e", "CARGO_BUILD_JOBS=8",
           "-e", "RUSTFLAGS=-Cpanic=unwind", IMAGE, "sleep", "infinity")
    return exec_("id builder >/dev/null 2>&1 || useradd --create-home --uid 10001 builder; "
                 f"mkdir -p /src {ARTIFACTS} && chown builder:builder {ARTIFACTS}")


def sync(_args=None):
    if not running():
        raise SystemExit(f"{CONTAINER} is not running; run `python scripts/dev.py up` first")
    listed = subprocess.run(["git", "ls-files", "-z", "-co", "--exclude-standard"], cwd=ROOT,
                            check=True, capture_output=True).stdout.split(b"\0")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for raw in listed:
            name = raw.decode()
            path = ROOT / name
            if not name or not path.is_file() or name.startswith("artifacts/"):
                continue
            info = archive.gettarinfo(str(path), arcname=name)
            # Windows has no exec bits; scripts are invoked through their interpreter.
            info.mode = 0o755 if name.endswith(".sh") else 0o644
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            with path.open("rb") as stream:
                archive.addfile(info, stream)
    # Replace everything except the cached target directory. Archive mtimes are
    # restored, so Cargo only rebuilds files that actually changed.
    script = ("find /src -mindepth 1 -maxdepth 1 ! -name target -exec rm -rf {} + "
              "&& tar -x -C /src --no-same-owner && chmod -R a+rX /src/crates /src/scripts")
    result = docker("exec", "-i", CONTAINER, "bash", "-c", script, input=buffer.getvalue(), check=False)
    return result.returncode


def build(args):
    profile, directory, pgrx = ("release", "release", "--release") if args.release else ("dev", "debug", "")
    features = "pg17 p0-managed-helper" + (" p0-fault-injection" if args.faults else "")
    helper_features = "--features=p0-fault-injection" if args.faults else ""
    script = f"""
RUSTFLAGS="-Cpanic=unwind -Ctarget-cpu={HELPER_CPU}" \\
  cargo build --locked --profile {profile} --target-dir target/helper -p pg-qdrant-helper {helper_features}
install -m 755 target/helper/{directory}/pg_qdrant_p0_helper "$(pg_config --bindir)/pg_qdrant_p0_helper"
cargo pgrx install --manifest-path crates/pg_qdrant/Cargo.toml {pgrx} --no-default-features \\
  --features "{features}" --pg-config "$PGRX_PG_CONFIG_PATH" --cargo=--locked
"""
    return exec_(script)


def test(args):
    env = {"PG_QDRANT_ARTIFACT_DIR": ARTIFACTS, "PG_QDRANT_MANAGED_HELPER": "1",
           "PGQ_VERIFY_ONLY": ",".join(args.groups)}
    return exec_("bash /src/crates/pg_qdrant/tests/run-p1.sh", user="builder", env=env)


def run(args):
    for step in (sync, build, test):
        code = step(args)
        if code:
            return code
    return 0


def cargo(args):
    return exec_("cargo " + " ".join(shlex.quote(item) for item in args.rest))


def shell(_args):
    return exec_("exec bash", interactive=True)


def down(_args):
    docker("rm", "-f", CONTAINER, check=False)
    return 0


def clean(args):
    down(args)
    docker("volume", "rm", *VOLUMES, check=False)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("up").set_defaults(func=up)
    commands.add_parser("sync").set_defaults(func=sync)
    for name, func in (("build", build), ("run", run)):
        command = commands.add_parser(name)
        command.add_argument("--release", action="store_true")
        command.add_argument("--faults", action="store_true")
        if name == "run":
            command.add_argument("groups", nargs="*")
        command.set_defaults(func=func)
    command = commands.add_parser("test")
    command.add_argument("groups", nargs="*", help="verify_p1 groups; none runs everything")
    command.set_defaults(func=test)
    command = commands.add_parser("cargo")
    command.add_argument("rest", nargs=argparse.REMAINDER)
    command.set_defaults(func=cargo)
    commands.add_parser("sh").set_defaults(func=shell)
    commands.add_parser("down").set_defaults(func=down)
    commands.add_parser("clean").set_defaults(func=clean)
    args = parser.parse_args()
    if args.command in ("sh", "down", "clean"):
        return args.func(args)
    # Share the local CI lock: the dev container and the CI builder must not
    # compete for the same 9 GiB WSL memory budget.
    with local_run_lock():
        return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
