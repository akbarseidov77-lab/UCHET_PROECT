"""Local administrative commands. Run inside the Compose tools service."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import frappe

SITE = os.environ["RETAIL_SITE"]
URL = os.environ["RETAIL_URL"]
PRIVATE = Path("/run/retail/private")
BACKUPS = Path("/backups")
SITE_CONFIG = Path(SITE, "site_config.json")
APPS = ("frappe", "erpnext", "retail_management")
FILES = ("database.sql.gz", "public.tar", "private.tar", "site.json", "versions.json")
ROOT = Path("/opt/retail")
DB_ROOT = Path("/run/secrets/db_root")


def dump(path, value):
	path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def bench(*args):
	subprocess.run([sys.executable, "-m", "frappe.utils.bench_helper", "frappe", "--site", SITE, *args], check=True)


def assets():
	Path("assets").mkdir(exist_ok=True)
	for source in (ROOT / "release-assets").iterdir():
		destination = Path("assets", source.name)
		if source.is_symlink():
			if destination.is_symlink():
				destination.unlink()
			destination.symlink_to(source.readlink())
		elif source.is_dir():
			shutil.copytree(source, destination, dirs_exist_ok=True, symlinks=True)
		else:
			shutil.copy2(source, destination)


def initialize(demo=False, repair=False):
	from frappe.installer import _new_site

	if Path(SITE).exists():
		raise SystemExit("Сайт с таким именем уже существует.")
	config = {
		"db_host": "db", "db_port": 3306, "redis_cache": "redis://cache:6379",
		"redis_queue": "redis://queue:6379", "redis_socketio": "redis://queue:6379",
		"webserver_host": "http://app", "webserver_port": 8000, "socketio_port": 9000,
		"developer_mode": 0, "allow_tests": False,
	}
	dump(Path("common_site_config.json"), config)
	password = (PRIVATE / "site-admin").read_text().strip()
	if len(password) < 20:
		raise SystemExit("Заполните закрытый файл site-admin уникальным паролем от 20 символов.")
	frappe.init(SITE, new_site=True)
	_new_site(None, SITE, db_type="mariadb", db_host="db", db_port=3306, db_root_username="root",
		db_root_password=DB_ROOT.read_text().strip(), admin_password=password,
		mariadb_user_host_login_scope="%", install_apps=list(APPS[1:]))
	# The installer leaves the current site's configuration in Frappe's thread locals.
	frappe.destroy()
	site_values = json.loads(SITE_CONFIG.read_text())
	site_values.update(host_name=URL, retail_demo=int(demo), developer_mode=0, mute_emails=True)
	dump(SITE_CONFIG, site_values)
	assets()
	if not repair:
		finish(demo)


def finish(demo):
	bench("migrate")
	bench("enable-scheduler")
	connect()
	frappe.db.set_single_value("System Settings", "enable_telemetry", 0)
	if demo:
		from retail_management.demo import configure

		configure()
	frappe.db.commit()
	frappe.destroy()


def connect():
	frappe.init(SITE)
	frappe.connect()
	frappe.set_user("Administrator")


def configure():
	from retail_management.bootstrap import configure as business

	settings = json.loads((PRIVATE / "business.json").read_text())
	if any((PRIVATE / u["password_file"]).resolve() == (PRIVATE / "site-admin").resolve()
		for u in (settings["owner"], settings["administrator"], *settings.get("cashiers", []))):
		raise SystemExit("Файлы администратора сайта и сотрудников должны быть разными.")
	connect()
	business(settings, PRIVATE)
	frappe.db.commit()
	frappe.destroy()


def version_info():
	apps = {app: version(app) for app in APPS}
	return {"app_versions": apps, "source": (ROOT / "config/source-revision").read_text().strip(),
		"pinned": (ROOT / "config/versions.env").read_text().splitlines()}


def checksum(path):
	with path.open("rb") as stream:
		return hashlib.file_digest(stream, "sha256").hexdigest()


def verify(folder):
	folder = folder.resolve()
	if folder.parent != BACKUPS.resolve():
		raise SystemExit("Выберите один комплект непосредственно из каталога резервных копий.")
	hashes = json.loads((folder / "sha256.json").read_text())
	if set(hashes) != set(FILES) or any(hashes[name] != checksum(folder / name) for name in FILES):
		raise SystemExit("Контрольные суммы не совпали.")
	return folder


def prune(schedule):
	stamps = []
	for path in BACKUPS.glob(f"{SITE}-*"):
		try:
			stamp = datetime.fromisoformat(path.name.removeprefix(f"{SITE}-").replace("Z", "+00:00"))
		except ValueError:
			continue
		if path.is_dir() and not path.is_symlink() and (path / "sha256.json").is_file():
			stamps.append((stamp, path))
	kept = set()
	for limit, bucket in zip(schedule, (lambda v: v.date(), lambda v: v.isocalendar()[:2],
		lambda v: (v.year, v.month)), strict=True):
		groups = set()
		for stamp, path in sorted(stamps, reverse=True):
			key = bucket(stamp)
			if key not in groups and len(groups) < limit:
				groups.add(key)
				kept.add(path)
	for _, path in stamps:
		if path not in kept:
			shutil.rmtree(path)


def backup():
	from frappe.utils.backups import new_backup

	policy_file = PRIVATE / "retention.json"
	policy = json.loads(policy_file.read_text()) if policy_file.exists() else [7, 4, 6]
	if len(policy) != 3 or any(type(v) is not int or v < 1 for v in policy):
		raise SystemExit("Срок хранения задаётся тремя положительными числами.")
	version = version_info()
	with TemporaryDirectory(prefix=".pending-", dir=BACKUPS) as pending:
		folder = Path(pending)
		connect()
		odb = new_backup(backup_path_db=str(folder / FILES[0]), backup_path_files=str(folder / FILES[1]),
			backup_path_private_files=str(folder / FILES[2]), backup_path_conf=str(folder / FILES[3]), force=True)
		for attribute, name in zip(("backup_path_db", "backup_path_files", "backup_path_private_files",
			"backup_path_conf"), FILES[:4], strict=True):
			source = Path(getattr(odb, attribute))
			if source != folder / name:
				source.rename(folder / name)
		frappe.destroy()
		dump(folder / "versions.json", version)
		dump(folder / "sha256.json", {name: checksum(folder / name) for name in FILES})
		stamp = datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
		destination = BACKUPS / f"{SITE}-{stamp}"
		folder.rename(destination)
		verify(destination)
	prune(policy)
	print(destination.name)


def restore(name):
	from frappe.commands.site import _restore

	folder = verify(BACKUPS / name)
	source = json.loads((folder / "versions.json").read_text())
	if source["source"] != (ROOT / "config/source-revision").read_text().strip():
		raise SystemExit("Восстановите копию образом той же версии исходников.")
	config = json.loads((folder / "site.json").read_text())
	initialize(repair=True)
	connect()
	_restore(site=SITE, sql_file_path=str(folder / FILES[0]), db_root_username="root",
		db_root_password=DB_ROOT.read_text().strip(), with_public_files=str(folder / FILES[1]),
		with_private_files=str(folder / FILES[2]), encryption_key=config.get("backup_encryption_key")
		or config.get("encryption_key"), non_interactive=True)
	frappe.destroy()
	values = json.loads(SITE_CONFIG.read_text())
	for key in ("encryption_key", "backup_encryption_key"):
		if key in config:
			values[key] = config[key]
	dump(SITE_CONFIG, values)
	bench("migrate")
	bench("enable-scheduler")


def status():
	from frappe.utils.background_jobs import get_workers
	from frappe.utils.scheduler import is_scheduler_inactive

	connect()
	_, _, disk_free = shutil.disk_usage(".")
	counts = {
		"db": frappe.db.sql("select 1")[0][0] == 1,
		"redis_cache": bool(frappe.cache.ping()),
		"workers": len(get_workers()),
		"scheduler_enabled": not is_scheduler_inactive(),
		"disk_free_mib": disk_free // (1024 * 1024),
		"imports_pending": frappe.db.count("Retail Excel Job", {"status": "В очереди / выполняется"}),
		"valuation_pending": frappe.db.count("Repost Item Valuation", {"status": ["in", ["Queued", "In Progress"]]}),
	}
	counts["backup_latest_hours"] = None
	valid = sorted(BACKUPS.glob(f"{SITE}-*"), reverse=True)
	if valid:
		verify(valid[0])
		counts["backup_latest_hours"] = round((datetime.now(UTC).timestamp() - valid[0].stat().st_mtime) / 3600, 1)
	print(json.dumps(counts))
	if not all(counts[k] for k in ("db", "redis_cache", "workers", "scheduler_enabled")):
		raise SystemExit(1)


def main():
	if not re.fullmatch(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?", SITE) or ".." in SITE:
		raise SystemExit("Укажите DNS-имя сайта.")
	url = urlsplit(URL)
	if url.scheme != "https" or url.hostname != SITE or url.username or url.path not in ("", "/"):
		raise SystemExit("Укажите HTTPS-адрес с тем же именем.")
	os.umask(0o077)
	action, *arguments = sys.argv[1:]
	operations = {
		"init": initialize, "init-synthetic": lambda: initialize(demo=True), "business": configure,
		"backup": backup, "restore": restore, "verify": lambda name: print(verify(BACKUPS / name).name),
		"status": status, "migrate": lambda: (assets(), bench("migrate")),
	}
	operations[action](*arguments)


if __name__ == "__main__":
	main()
