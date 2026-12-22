"""Build a self-contained Windows x64 portable ZIP (bundled Python + Node + server deps).

Reuses the user's desktop Microsoft Edge and never touches local `.runtime/` or private files.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

PYTHON_EMBED_VERSION = "3.14.11"
PYTHON_EMBED_URL = (
    f"https://www.python.org/ftp/python/{PYTHON_EMBED_VERSION}/"
    f"python-{PYTHON_EMBED_VERSION}-embed-amd64.zip"
)
PYTHON_EMBED_SHA256 = "52b9775fe08eb7344068fb2ea161482cd78fdccbbe921603271cd60aaaec5964"

NODE_VERSION = "24.24.0"
NODE_URL = f"https://nodejs.org/dist/v{NODE_VERSION}/node-v{NODE_VERSION}-win-x64.zip"
NODE_SHA256 = "97cde0e6f2bfc44422cdb37ea507ca06f257b8bd70852ee532d44684e46561fc"

ALLOW_FILES = (
    "LICENSE",
    "README.md",
    "README.en.md",
    "pyproject.toml",
    "启动工作台.cmd",
    "configs/personas/default.example.md",
    "web/THIRD_PARTY_NOTICES.md",
    ".deployment/start-local-viewer.py",
    ".deployment/watch-mcp.py",
    ".deployment/agy-companion-settings.json",
    ".deployment/reader/package.json",
    ".deployment/reader/package-lock.json",
    ".deployment/reader/reader.mjs",
    ".deployment/reader/outputs.mjs",
    ".deployment/reader/battery-balance.mjs",
)

FORBIDDEN_TOP_LEVEL = (".runtime", "陪看助手", ".venv", ".git", ".env", "tests", "build", "dist")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download_verified(url: str, dest: Path, expected_sha256: str) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and sha256_file(dest) == expected_sha256:
        print(f"Using cached {dest.name}")
        return dest
    tmp = dest.with_suffix(dest.suffix + ".part")
    print(f"Downloading {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "live-ai-viewer-packager"})
    with urllib.request.urlopen(req, timeout=180) as resp, tmp.open("wb") as out:
        shutil.copyfileobj(resp, out, length=1024 * 1024)
    actual = sha256_file(tmp)
    if actual != expected_sha256:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"SHA-256 mismatch for {dest.name}: expected {expected_sha256}, got {actual}")
    tmp.replace(dest)
    return dest


def copy_app_files(stage: Path) -> None:
    for rel in ALLOW_FILES:
        src = ROOT / rel
        if not src.is_file():
            raise FileNotFoundError(f"Missing release file: {src}")
        dst = stage / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    for folder in ("src/live_ai_viewer", "docs"):
        src_root = ROOT / folder
        if not src_root.is_dir():
            raise FileNotFoundError(f"Missing release directory: {src_root}")
        for src in sorted(src_root.rglob("*")):
            if src.is_dir():
                continue
            rel = src.relative_to(ROOT)
            if "__pycache__" in rel.parts or src.suffix in {".pyc", ".pyo"}:
                continue
            dst = stage / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)


def load_server_requirements() -> list[str]:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    reqs = list(data["project"]["dependencies"])
    reqs.extend(data["project"]["optional-dependencies"]["server"])
    return reqs


def install_python_runtime(stage: Path, cache_dir: Path, pip_python: str) -> None:
    py_zip = download_verified(
        PYTHON_EMBED_URL,
        cache_dir / f"python-{PYTHON_EMBED_VERSION}-embed-amd64.zip",
        PYTHON_EMBED_SHA256,
    )
    py_dir = stage / "runtime" / "python"
    py_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(py_zip) as zf:
        zf.extractall(py_dir)

    pth_files = list(py_dir.glob("python*._pth"))
    if len(pth_files) != 1:
        raise RuntimeError(f"Expected one embeddable ._pth file in {py_dir}, found {pth_files}")
    pth_files[0].write_text(
        "python314.zip\n.\nLib\\site-packages\n..\\..\\src\nimport site\n",
        encoding="utf-8",
    )

    site_packages = py_dir / "Lib" / "site-packages"
    site_packages.mkdir(parents=True, exist_ok=True)
    reqs = load_server_requirements()
    print(f"Installing Python runtime dependencies into {site_packages}: {reqs}")
    cmd = [
        pip_python,
        "-m",
        "pip",
        "install",
        "--disable-pip-version-check",
        "--no-cache-dir",
        "--no-compile",
        "--only-binary=:all:",
        "--platform",
        "win_amd64",
        "--python-version",
        "3.14",
        "--implementation",
        "cp",
        "--abi",
        "cp314",
        "--target",
        str(site_packages),
        *reqs,
    ]
    subprocess.run(cmd, check=True)

    # Remove unneeded bytecode / build leftovers while keeping pywin32 DLLs reachable via pywin32.pth.
    for cache in list(site_packages.rglob("__pycache__")):
        if cache.is_dir():
            shutil.rmtree(cache, ignore_errors=True)
    # Remove console launcher scripts whose shebangs point at the build machine.
    bin_dir = site_packages / "bin"
    if bin_dir.is_dir():
        shutil.rmtree(bin_dir, ignore_errors=True)


def install_node_runtime(stage: Path, cache_dir: Path, npm_cmd: str, npm_registry: str) -> None:
    node_zip = download_verified(
        NODE_URL,
        cache_dir / f"node-v{NODE_VERSION}-win-x64.zip",
        NODE_SHA256,
    )
    node_dir = stage / "runtime" / "node"
    node_dir.mkdir(parents=True, exist_ok=True)
    prefix = f"node-v{NODE_VERSION}-win-x64/"
    with zipfile.ZipFile(node_zip) as zf:
        for name in ("node.exe", "LICENSE"):
            member = prefix + name
            with zf.open(member) as src, (node_dir / name).open("wb") as dst:
                shutil.copyfileobj(src, dst, length=1024 * 1024)

    reader_dir = stage / ".deployment" / "reader"
    npm_args = [npm_cmd, "ci", "--ignore-scripts", "--no-audit", "--no-fund"]
    if npm_registry == "official":
        npm_args.extend(["--registry=https://registry.npmjs.org/", "--replace-registry-host=always"])
    print(f"Installing Reader node_modules via {' '.join(npm_args)}")
    try:
        subprocess.run(npm_args, cwd=reader_dir, check=True)
    except subprocess.CalledProcessError:
        if npm_registry == "official":
            raise
        print("Mirror install failed, retrying with official npm registry...")
        subprocess.run(
            [
                npm_cmd,
                "ci",
                "--registry=https://registry.npmjs.org/",
                "--replace-registry-host=always",
                "--ignore-scripts",
                "--no-audit",
                "--no-fund",
            ],
            cwd=reader_dir,
            check=True,
        )


def smoke_test(stage: Path) -> None:
    for forbidden in FORBIDDEN_TOP_LEVEL:
        if (stage / forbidden).exists():
            raise RuntimeError(f"Forbidden path leaked into stage: {forbidden}")

    temp_root = Path(tempfile.mkdtemp(prefix="lav-smoke-"))
    try:
        env = {
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", r"C:\Windows"),
            "WINDIR": os.environ.get("WINDIR", r"C:\Windows"),
            "COMSPEC": os.environ.get("COMSPEC", r"C:\Windows\System32\cmd.exe"),
            "TEMP": str(temp_root),
            "TMP": str(temp_root),
            "PATH": r"C:\Windows\System32",
        }
        py_exe = stage / "runtime" / "python" / "python.exe"
        node_exe = stage / "runtime" / "node" / "node.exe"

        py_check = (
            "from pathlib import Path; "
            "import fastapi, httpx, mcp, pydantic, uvicorn, yaml, win32api, win32security; "
            "from mcp.server.fastmcp import FastMCP; "
            "from live_ai_viewer.server import watch, companion; "
            "from live_ai_viewer.server.http_api import create_desktop_app; "
            "stage = Path.cwd().resolve(); "
            "resolved = watch._resolve_node_exe(stage); "
            "assert resolved == str(stage / 'runtime' / 'node' / 'node.exe'), f'bad node: {resolved}'; "
            "assert (stage / 'src' / 'live_ai_viewer' / 'web_dist' / 'index.html').is_file(); "
            "print('PYTHON_SMOKE_OK', resolved)"
        )
        subprocess.run(
            [str(py_exe), "-I", "-B", "-X", "utf8", "-c", py_check],
            cwd=stage,
            env=env,
            check=True,
        )
        subprocess.run(
            [
                str(py_exe),
                "-I",
                "-B",
                "-X",
                "utf8",
                "-c",
                "from pathlib import Path; "
                "import sys; "
                "s = Path.cwd(); "
                "[compile((s / p).read_text('utf-8'), p, 'exec') for p in "
                "('.deployment/start-local-viewer.py', '.deployment/watch-mcp.py')]; "
                "print('SYNTAX_OK')",
            ],
            cwd=stage,
            env=env,
            check=True,
        )
        subprocess.run([str(node_exe), "-v"], cwd=stage, env=env, check=True)
        subprocess.run(
            [
                str(node_exe),
                "-e",
                "import('playwright-core').then(m => { if (!m.chromium) process.exit(1); console.log('NODE_SMOKE_OK'); })",
            ],
            cwd=stage / ".deployment" / "reader",
            env=env,
            check=True,
        )
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)


def write_zip(stage: Path, top_name: str, zip_path: Path) -> str:
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    if zip_path.exists():
        zip_path.unlink()
    files = sorted(p for p in stage.rglob("*") if p.is_file())
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for path in files:
            arcname = f"{top_name}/{path.relative_to(stage).as_posix()}"
            zf.write(path, arcname)
    return sha256_file(zip_path)


def main() -> int:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    default_version = data["project"]["version"]

    parser = argparse.ArgumentParser(description="Build portable Windows x64 ZIP package.")
    parser.add_argument("--version", default=default_version)
    parser.add_argument("--out-dir", type=Path, default=ROOT / "dist")
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=Path(tempfile.gettempdir()) / "live-ai-viewer-packager-cache",
    )
    parser.add_argument("--pip-python", default=sys.executable)
    parser.add_argument("--npm-cmd", default="npm.cmd" if os.name == "nt" else "npm")
    parser.add_argument("--npm-registry", choices=("default", "official"), default="default")
    args = parser.parse_args()

    top_name = f"live-ai-viewer-v{args.version}-win64"
    zip_name = f"{top_name}-portable.zip"
    zip_path = args.out_dir / zip_name

    stage_parent = Path(tempfile.mkdtemp(prefix="lav-portable-"))
    stage = stage_parent / top_name
    stage.mkdir(parents=True, exist_ok=True)
    try:
        copy_app_files(stage)
        install_python_runtime(stage, args.cache_dir, args.pip_python)
        install_node_runtime(stage, args.cache_dir, args.npm_cmd, args.npm_registry)
        smoke_test(stage)
        digest = write_zip(stage, top_name, zip_path)
        sums_path = args.out_dir / "SHA256SUMS.txt"
        sums_path.write_text(f"{digest}  {zip_name}\n", encoding="utf-8")
        size_mb = zip_path.stat().st_size / (1024 * 1024)
        print(f"Built {zip_path} ({size_mb:.1f} MiB)")
        print(f"SHA-256: {digest}")
        return 0
    finally:
        shutil.rmtree(stage_parent, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
