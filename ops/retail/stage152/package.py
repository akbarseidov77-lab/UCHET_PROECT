"""Create an offline code delta. No working tree files, data or Docker layers."""
import hashlib
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

BASE = "6813fee401fc390d2cae875ef3f1cb458c9024b5"
ROOT = Path(__file__).resolve().parents[3]
PREFIX = "apps/retail_management/retail_management/"


def git(*args):
	return subprocess.check_output(["git", *args], cwd=ROOT)


def build(target):
	rev = git("rev-parse", "HEAD").decode().strip()
	git("merge-base", "--is-ancestor", BASE, rev)
	files = git("diff", "--name-only", BASE, rev, "--", PREFIX).decode().splitlines()
	files = [f for f in files if not f.endswith("_checks.py")]
	if not files or any(Path(f).suffix not in {".py", ".html", ".js", ".css"} for f in files):
		raise ValueError("Review unexpected update contents")
	data = {"retail.patch": git("diff", "--no-ext-diff", "--no-renames", BASE, rev, "--", *files),
		"revision": (rev + "\n").encode()}
	for name in ("Update.ps1", "update.sh", "recover.sh", "README.md"):
		data[name] = git("show", f"{rev}:ops/retail/stage152/{name}")
	data["SHA256SUMS"] = "".join(f"{hashlib.sha256(data[k]).hexdigest()}  {k}\n" for k in data).encode()
	with ZipFile(target, "x", ZIP_DEFLATED) as archive:
		for name, content in data.items():
			archive.writestr(name, content)
	print(rev, len(files), "files")


if __name__ == "__main__":
	build(sys.argv[1])
