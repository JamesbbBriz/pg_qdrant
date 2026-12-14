#!/usr/bin/env python3
"""Fast development loop for pg_qdrant (native WSL2 default, Docker fallback).

    python scripts/dev.py status                 # show active backend and memory
    python scripts/dev.py up                     # ensure dev environment is ready
    python scripts/dev.py run --fast outbox      # sync + build + fast selective SQL
    python scripts/dev.py test --fast models     # sync + run SQL without rebuilding Rust
    python scripts/dev.py build --ext-only       # rebuild extension/SQL only (skip helper)
    python scripts/dev.py build --helper-only    # rebuild helper only (skip pgrx)
    python scripts/dev.py build --release        # optimized helper and extension
    python scripts/dev.py unit                   # contracts + Linux Python script tests
    python scripts/dev.py cargo test -p pg-qdrant-protocol
    python scripts/dev.py ci --profile static    # run local_ci.py via on-demand WSL docker-ce
    python scripts/dev.py sh                     # interactive Linux shell
    python scripts/dev.py down | clean           # stop WSL/container (clean: + caches)

On Windows, when the dedicated E-drive WSL2 Ubuntu 24.04 distro (`pgq-dev`) is
installed, `--backend wsl` is selected automatically: daily development runs
natively on Linux ext4 with zero Docker Desktop overhead, incremental rsync
(<0.3s), bounded Cargo parallelism (`--jobs 4`), and `lld` linking. Full CI
(`dev.py ci`) starts native Linux `docker-ce` inside WSL2 on demand and stops it
afterwards. Pass `--backend docker` to use the legacy Docker Desktop container.
"""
from __future__ import annotations

import argparse
import io
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tarfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ci_resources import local_run_lock  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
CONTAINER = "pgq-dev"
WSL_DISTRO = os.environ.get("PGQ_WSL_DISTRO", "pgq-dev")
IMAGE = "pgq-dev-tools:latest"
VOLUMES = {"pgq-dev-target": "/src/target", "pgq-dev-registry": "/opt/cargo/registry"}
HELPER_CPU = "x86-64-v3"
ARTIFACTS = "/tmp/pgq-artifacts"
DEFAULT_JOBS = 4
WSL_ENV_PREFIX = (
    'export CARGO_HOME=/opt/cargo RUSTUP_HOME=/opt/rustup '
    'PGRX_PG_CONFIG_PATH=/usr/lib/postgresql/17/bin/pg_config '
    'PATH="/opt/cargo/bin:/usr/lib/postgresql/17/bin:$PATH"'
)


def wsl_distro_exists(name: str = WSL_DISTRO) -> bool:
    if os.name != "nt":
        return False
    res = subprocess.run(["wsl", "--list", "--quiet"], capture_output=True, check=False)
    if res.returncode != 0:
        return False
    text = res.stdout.decode("utf-16-le", errors="replace").replace("\x00", "")
    return any(line.strip() == name for line in text.splitlines())


def resolve_backend(requested: str | None) -> str:
    choice = requested or os.environ.get("PGQ_DEV_BACKEND") or "auto"
    if choice != "auto":
        return choice
    if os.name != "nt":
        return "native"
    return "wsl" if wsl_distro_exists() else "docker"


def to_wsl_path(path: Path) -> str:
    resolved = path.resolve()
    if os.name != "nt":
        return resolved.as_posix()
    drive = resolved.drive.rstrip(":").lower()
    rest = resolved.as_posix().split(":", 1)[1].lstrip("/")
    return f"/mnt/{drive}/{rest}"


def docker(*args, check=True, **kwargs):
    return subprocess.run(["docker", *args], check=check, **kwargs)


def container_running() -> bool:
    result = docker("inspect", "-f", "{{.State.Running}}", CONTAINER,
                    check=False, capture_output=True, text=True)
    return result.returncode == 0 and result.stdout.strip() == "true"


def exec_linux(backend: str, script: str, *, user: str = "builder", env=None,
               interactive: bool = False, cwd: str = "/src") -> int:
    exports = [WSL_ENV_PREFIX]
    for key, value in (env or {}).items():
        exports.append(f"export {key}={shlex.quote(str(value))}")
    full_script = "\n".join(exports) + f"\ncd {shlex.quote(cwd)}\n" + script + "\n"
    if backend == "wsl":
        if interactive:
            cmd = ["wsl", "-d", WSL_DISTRO, "-u", user, "--cd", cwd]
            return subprocess.run(cmd, check=False).returncode
        cmd = ["wsl", "-d", WSL_DISTRO, "-u", user, "--", "bash", "-euo", "pipefail", "-s"]
        return subprocess.run(cmd, input=full_script.encode("utf-8"), check=False).returncode
    if backend == "native":
        if interactive:
            return subprocess.run(["bash"], cwd=cwd, check=False).returncode
        if user == "root" and os.geteuid() != 0:
            cmd = ["sudo", "bash", "-euo", "pipefail", "-s"]
        else:
            cmd = ["bash", "-euo", "pipefail", "-s"]
        return subprocess.run(cmd, input=full_script.encode("utf-8"), check=False).returncode
    command = ["exec", "-w", cwd, "-u", user]
    if interactive:
        command.append("-it")
    for key, value in (env or {}).items():
        command += ["-e", f"{key}={value}"]
    return docker(*command, CONTAINER, "bash", "-euo", "pipefail", "-c", script, check=False).returncode


def status(args) -> int:
    backend = resolve_backend(args.backend)
    print(f"backend: {backend}" + (f" (distro={WSL_DISTRO})" if backend == "wsl" else ""))
    if backend in ("wsl", "native"):
        return exec_linux(
            backend,
            'echo "kernel: $(uname -r)"\n'
            'echo "rustc: $(rustc --version)"\n'
            'echo "pgrx: $(cargo pgrx --version)"\n'
            'echo "pg: $(pg_config --version)"\n'
            'echo "lld: $(ld.lld --version | head -n1)"\n'
            'free -h | sed -n "1,2p"\n'
            'docker_state=$(systemctl is-active docker 2>/dev/null || true)\n'
            'echo "dockerd: ${docker_state:-inactive}"\n'
            'df -h /src | tail -n 1',
            cwd="/",
        )
    print(f"container {CONTAINER} running: {container_running()}")
    return 0


def up(args) -> int:
    backend = resolve_backend(args.backend)
    if backend in ("wsl", "native"):
        if backend == "wsl" and not wsl_distro_exists():
            raise SystemExit(f"WSL distro {WSL_DISTRO} not found")
        return exec_linux(
            backend,
            f"mkdir -p /src {ARTIFACTS} && chown -R builder:builder /src {ARTIFACTS}",
            user="root",
            cwd="/",
        )
    docker("build", "--target", "build-tools", "-f", "Dockerfile.p0", "-t", IMAGE, ".", cwd=ROOT)
    if container_running():
        print(f"{CONTAINER} already running")
        return 0
    docker("rm", "-f", CONTAINER, check=False, capture_output=True)
    mounts = [arg for volume, path in VOLUMES.items() for arg in ("-v", f"{volume}:{path}")]
    docker("run", "-d", "--name", CONTAINER, "--cpus", "6", "--memory", "6g", "--memory-swap", "7g",
           *mounts, "-e", "CARGO_INCREMENTAL=1", "-e", f"CARGO_BUILD_JOBS={args.jobs}",
           "-e", "RUSTFLAGS=-Cpanic=unwind", IMAGE, "sleep", "infinity")
    return exec_linux(backend, "id builder >/dev/null 2>&1 || useradd --create-home --uid 10001 builder; "
                      f"mkdir -p /src {ARTIFACTS} && chown builder:builder {ARTIFACTS}", user="root")


def sync(args) -> int:
    backend = resolve_backend(args.backend)
    if backend in ("wsl", "native"):
        src_mount = to_wsl_path(ROOT).rstrip("/") + "/"
        if backend == "native" and Path(src_mount).resolve() == Path("/src").resolve():
            return 0
        script = (
            f"mkdir -p /src && "
            f"rsync -a --delete --no-perms --chmod=Du=rwx,Dgo=rx,Fu=rw,Fgo=r "
            f"--exclude='/target' --exclude='/artifacts' --exclude='/.git' "
            f"--exclude='/.planning' --exclude='/.local-notes' "
            f"--exclude='__pycache__/' --exclude='*.pyc' "
            f"{shlex.quote(src_mount)} /src/ && "
            f"chmod a+x /src/crates/pg_qdrant/tests/*.sh /src/experiments/p1-ledger/*.sh /src/packaging/*.sh 2>/dev/null || true"
        )
        return exec_linux(backend, script, user="builder", cwd="/")
    if not container_running():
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
            info.mode = 0o755 if name.endswith(".sh") else 0o644
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            with path.open("rb") as stream:
                archive.addfile(info, stream)
    script = ("find /src -mindepth 1 -maxdepth 1 ! -name target -exec rm -rf {} + "
              "&& tar -x -C /src --no-same-owner && chmod -R a+rX /src/crates /src/scripts")
    result = docker("exec", "-i", CONTAINER, "bash", "-c", script, input=buffer.getvalue(), check=False)
    return result.returncode


def build(args) -> int:
    backend = resolve_backend(args.backend)
    profile, directory, pgrx_install_flag, pgrx_pkg_flag = (
        ("release", "release", "--release", "") if args.release else ("dev", "debug", "", "--debug")
    )
    features = "pg17 p0-managed-helper" + (" p0-fault-injection" if args.faults else "")
    helper_features = "--features=p0-fault-injection" if args.faults else ""
    build_helper = not getattr(args, "ext_only", False)
    build_ext = not getattr(args, "helper_only", False)
    lld_flag = "" if getattr(args, "no_lld", False) or backend == "docker" else " -Clink-arg=-fuse-ld=lld"
    base_rustflags = f"-Cpanic=unwind{lld_flag}"
    helper_rustflags = f"-Cpanic=unwind -Ctarget-cpu={HELPER_CPU}{lld_flag}"
    jobs = getattr(args, "jobs", DEFAULT_JOBS) or DEFAULT_JOBS

    parts = [f"export CARGO_INCREMENTAL=1 CARGO_BUILD_JOBS={jobs}"]
    if backend in ("wsl", "native"):
        if build_helper:
            parts.append(
                f'RUSTFLAGS={shlex.quote(helper_rustflags)} '
                f'cargo build --locked --profile {profile} --target-dir target/helper '
                f'-p pg-qdrant-helper {helper_features}'
            )
            parts.append(
                f'sudo install -m 755 target/helper/{directory}/pg_qdrant_p0_helper '
                f'"$(pg_config --bindir)/pg_qdrant_p0_helper"'
            )
        if build_ext:
            parts.append(
                f'rm -rf /tmp/pgq-pgrx-pkg && '
                f'RUSTFLAGS={shlex.quote(base_rustflags)} '
                f'cargo pgrx package --manifest-path crates/pg_qdrant/Cargo.toml {pgrx_pkg_flag} '
                f'--no-default-features --features "{features}" '
                f'--pg-config "$PGRX_PG_CONFIG_PATH" --out-dir /tmp/pgq-pgrx-pkg --cargo=--locked'
            )
            parts.append('sudo cp -a /tmp/pgq-pgrx-pkg/usr/. /usr/')
        return exec_linux(backend, "\n".join(parts), user="builder")

    if build_helper:
        parts.append(
            f'RUSTFLAGS={shlex.quote(helper_rustflags)} '
            f'cargo build --locked --profile {profile} --target-dir target/helper '
            f'-p pg-qdrant-helper {helper_features}'
        )
        parts.append(
            f'install -m 755 target/helper/{directory}/pg_qdrant_p0_helper '
            f'"$(pg_config --bindir)/pg_qdrant_p0_helper"'
        )
    if build_ext:
        parts.append(
            f'RUSTFLAGS={shlex.quote(base_rustflags)} '
            f'cargo pgrx install --manifest-path crates/pg_qdrant/Cargo.toml {pgrx_install_flag} '
            f'--no-default-features --features "{features}" '
            f'--pg-config "$PGRX_PG_CONFIG_PATH" --cargo=--locked'
        )
    return exec_linux(backend, "\n".join(parts), user="root")


def test(args) -> int:
    backend = resolve_backend(args.backend)
    if not getattr(args, "no_sync", False):
        code = sync(args)
        if code:
            return code
    env = {
        "PG_QDRANT_ARTIFACT_DIR": ARTIFACTS,
        "PG_QDRANT_MANAGED_HELPER": "1",
        "PGQ_VERIFY_ONLY": ",".join(args.groups),
        "PGQ_DEV_FAST": "1" if getattr(args, "fast", False) else "0",
    }
    return exec_linux(backend, "bash /src/crates/pg_qdrant/tests/run-p1.sh", user="builder", env=env)


def run(args) -> int:
    for step in (sync, build):
        code = step(args)
        if code:
            return code
    args.no_sync = True
    return test(args)


def unit(args) -> int:
    backend = resolve_backend(args.backend)
    code = sync(args)
    if code:
        return code
    return exec_linux(
        backend,
        "python3 scripts/check_contracts.py && python3 -m unittest discover -s scripts/tests -p 'test_*.py'",
        user="builder",
    )


def cargo(args) -> int:
    backend = resolve_backend(args.backend)
    jobs = getattr(args, "jobs", DEFAULT_JOBS) or DEFAULT_JOBS
    lld_flag = "" if getattr(args, "no_lld", False) or backend == "docker" else " -Clink-arg=-fuse-ld=lld"
    env = {"CARGO_BUILD_JOBS": str(jobs), "RUSTFLAGS": f"-Cpanic=unwind{lld_flag}"}
    return exec_linux(backend, "cargo " + " ".join(shlex.quote(item) for item in args.rest),
                      user="builder", env=env)


def docker_toggle(args, enable: bool) -> int:
    backend = resolve_backend(args.backend)
    if backend not in ("wsl", "native"):
        print("docker-on/docker-off only applies to WSL/native Linux backend")
        return 0
    if enable:
        return exec_linux(backend, "sudo systemctl start docker && docker info --format '{{.ServerVersion}}'",
                          user="builder", cwd="/")
    return exec_linux(backend, "sudo systemctl stop docker docker.socket containerd || true",
                      user="builder", cwd="/")


def ci(args) -> int:
    backend = resolve_backend(args.backend)
    if backend not in ("wsl", "native"):
        return subprocess.run([sys.executable, str(ROOT / "scripts/local_ci.py"),
                               "--profile", args.profile], cwd=ROOT, check=False).returncode
    repo_wsl = to_wsl_path(ROOT)
    # Run local_ci.py inside WSL2 Linux with on-demand docker-ce so Docker
    # Desktop never needs to run and idle memory returns to ~300 MB afterwards.
    keep_up = getattr(args, "keep_docker", False)
    stop_trap = "" if keep_up else "trap 'sudo systemctl stop docker docker.socket containerd >/dev/null 2>&1 || true' EXIT; "
    script = (
        f"{stop_trap}"
        "sudo systemctl start docker; "
        f"git config --global --add safe.directory {shlex.quote(repo_wsl)} >/dev/null 2>&1 || true; "
        f"python3 scripts/local_ci.py --profile {shlex.quote(args.profile)}"
    )
    return exec_linux(backend, script, user="builder", cwd=repo_wsl)


def shell(args) -> int:
    backend = resolve_backend(args.backend)
    if backend == "wsl":
        return subprocess.run(["wsl", "-d", WSL_DISTRO, "-u", "builder", "--cd", "/src"], check=False).returncode
    return exec_linux(backend, "exec bash", interactive=True)


def down(args) -> int:
    backend = resolve_backend(args.backend)
    if backend == "wsl":
        subprocess.run(["wsl", "--terminate", WSL_DISTRO], check=False)
        return 0
    if backend == "docker":
        docker("rm", "-f", CONTAINER, check=False)
    return 0


def clean(args) -> int:
    backend = resolve_backend(args.backend)
    if backend in ("wsl", "native"):
        return exec_linux(backend, "rm -rf /src/target /tmp/pgq-pgrx-pkg /tmp/pgq-artifacts/*",
                          user="builder", cwd="/")
    down(args)
    docker("volume", "rm", *VOLUMES, check=False)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--backend", choices=["auto", "wsl", "native", "docker"], default=None,
                        help="execution backend (default: wsl if pgq-dev exists on Windows, else docker)")
    parser.add_argument("--jobs", type=int, default=DEFAULT_JOBS,
                        help=f"Cargo parallel jobs (default: {DEFAULT_JOBS})")
    parser.add_argument("--no-lld", action="store_true", help="disable lld linker in WSL/native dev builds")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status").set_defaults(func=status)
    commands.add_parser("up").set_defaults(func=up)
    commands.add_parser("sync").set_defaults(func=sync)
    for name, func in (("build", build), ("run", run)):
        command = commands.add_parser(name)
        command.add_argument("--release", action="store_true")
        command.add_argument("--faults", action="store_true")
        command.add_argument("--helper-only", action="store_true")
        command.add_argument("--ext-only", action="store_true")
        if name == "run":
            command.add_argument("--fast", action="store_true",
                                 help="disable fsync for selective non-crash dev groups")
            command.add_argument("groups", nargs="*")
        command.set_defaults(func=func)
    command = commands.add_parser("test")
    command.add_argument("--fast", action="store_true",
                         help="disable fsync for selective non-crash dev groups")
    command.add_argument("--no-sync", action="store_true", help="skip rsync before running tests")
    command.add_argument("groups", nargs="*", help="verify_p1 groups; none runs everything")
    command.set_defaults(func=test)
    commands.add_parser("unit").set_defaults(func=unit)
    command = commands.add_parser("cargo")
    command.add_argument("rest", nargs=argparse.REMAINDER)
    command.set_defaults(func=cargo)
    command = commands.add_parser("ci")
    command.add_argument("--profile", choices=["full", "engine", "ledger", "static"], default="full")
    command.add_argument("--keep-docker", action="store_true", help="leave WSL docker-ce running after CI")
    command.set_defaults(func=ci)
    commands.add_parser("docker-on").set_defaults(func=lambda a: docker_toggle(a, True))
    commands.add_parser("docker-off").set_defaults(func=lambda a: docker_toggle(a, False))
    commands.add_parser("sh").set_defaults(func=shell)
    commands.add_parser("down").set_defaults(func=down)
    commands.add_parser("clean").set_defaults(func=clean)
    args = parser.parse_args()
    if args.command in ("status", "sh", "down", "clean", "docker-on", "docker-off"):
        return args.func(args)
    if args.command == "ci":
        # local_ci.py acquires local_run_lock inside WSL itself.
        return args.func(args)
    with local_run_lock():
        return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
