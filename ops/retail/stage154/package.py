"""Build a code-only ZIP from the checked-in implementation."""

import hashlib
import subprocess
import sys
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[3]
BASE = "1fa3e5cc733b66cc7c20827244497100e1e706ff"
PREFIX = "apps/retail_management"


def git(*args):
	return subprocess.check_output(["git", *args], cwd=ROOT)


def build(target):
	revision = git("rev-parse", "HEAD").decode().strip()
	git("merge-base", "--is-ancestor", BASE, revision)
	paths = git("diff", "--no-renames", "--name-only", BASE, revision, "--", PREFIX).decode().splitlines()
	paths = [path for path in paths if not path.endswith("_checks.py")]
	if not paths or any(
		Path(path).suffix not in {".py", ".json", ".html", ".js", ".css", ".toml"} for path in paths
	):
		raise ValueError("Unexpected runtime changes")
	files = {
		"revision": (revision + "\n").encode(),
		"runtime.patch": git("diff", "--no-ext-diff", "--no-renames", BASE, revision, "--", *paths),
	}
	for name in ("README.md", "prepare-image.sh", "Prepare.ps1"):
		files[name] = git("show", f"{revision}:ops/retail/stage154/{name}")
	files["SHA256SUMS"] = "".join(
		f"{hashlib.sha256(value).hexdigest()}  {name}\n" for name, value in files.items()
	).encode()
	with ZipFile(target, "x", ZIP_DEFLATED) as output:
		for name, value in files.items():
			output.writestr(name, value)
	print(revision, len(paths), "files")


if __name__ == "__main__":
	build(sys.argv[1])
