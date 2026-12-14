"""Decode and re-encode raster photos before publishing through Frappe File."""

import base64
import binascii
from io import BytesIO
from uuid import uuid4

import frappe
from frappe.utils.file_manager import save_file
from PIL import Image, ImageOps, UnidentifiedImageError

from retail_management.cashier import _fail

LIMIT = 5 * 1024 * 1024
PIXELS = 16_000_000
EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")


def approved_urls(urls):
	candidates = [url for url in set(urls) if isinstance(url, str) and url.startswith("/files/")
		and url.lower().endswith(EXTENSIONS)]
	if not candidates:
		return set()
	return set(frappe.get_all("File", filters={"file_url": ["in", candidates], "is_private": 0,
		"attached_to_doctype": "Item"}, pluck="file_url"))


def _jpeg(encoded):
	if not isinstance(encoded, str) or len(encoded) > ((LIMIT + 2) // 3) * 4:
		_fail("bad_photo", "Допустимы JPEG, PNG и WebP до 5 МБ.")
	try:
		data = base64.b64decode(encoded, validate=True)
		if len(data) > LIMIT:
			raise ValueError
		with Image.open(BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as photo:
			if photo.width * photo.height > PIXELS or getattr(photo, "n_frames", 1) != 1:
				raise ValueError
			photo.verify()
		with Image.open(BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as photo:
			rgb = ImageOps.exif_transpose(photo).convert("RGB")
			rgb.thumbnail((2000, 2000))
			output = BytesIO()
			rgb.save(output, "JPEG", quality=87, optimize=True)
			return output.getvalue()
	except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError, binascii.Error):
		_fail("bad_photo", "Файл должен быть корректным статичным JPEG, PNG или WebP до 5 МБ и 16 Мп.")


def change(doc, encoded):
	old = doc.image
	if encoded is None:
		doc.image = None
	else:
		image = save_file(f"retail-photo-{uuid4().hex}.jpg", _jpeg(encoded), "Item", doc.name, df="image")
		doc.image = image.file_url
	doc.flags.dont_update_variants = True
	doc.save(ignore_permissions=True)
	if old and old != doc.image:
		# Keep shared and legacy files. Core File handles reference-counted content deduplication.
		name = frappe.db.get_value("File", {"file_url": old, "attached_to_doctype": "Item",
			"attached_to_name": doc.name, "is_private": 0, "file_name": ["like", "retail-photo-%"]})
		if name and not frappe.db.exists("Item", {"image": old}):
			frappe.delete_doc("File", name, ignore_permissions=True)
	return doc.image
