"""Check physical page sizes and decode PDF barcodes with independent ZXing-C++."""

import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

import zxingcpp
from PIL import Image


def _gtin13_from_upce(code):
	system, body, check = code[0], code[1:7], code[-1]
	prefix, digit = body[:5], body[-1]
	if digit in "012":
		parts = (body[:2], digit, "0000", body[2:5])
	elif digit == "3":
		parts = (body[:3], "00000", body[3:5])
	elif digit == "4":
		parts = (body[:4], "00000", body[4])
	else:
		parts = (prefix, "0000", digit)
	return "0" + system + "".join(parts) + check


def run(directory):
	manifest = json.loads((directory / "labels-manifest.json").read_text(encoding="utf-8"))
	for name, expected in manifest.items():
		pdf = directory / (name + ".pdf")
		info = subprocess.check_output(["pdfinfo", str(pdf)], text=True)
		dimensions = re.search(r"Page size:\s+([\d.]+) x ([\d.]+)", info)
		assert dimensions, info
		for points, axis in zip(dimensions.groups(), ("width", "height"), strict=True):
			assert abs(float(points) * 25.4 / 72 - expected[axis]) < 0.04, (name, info)
		content = subprocess.check_output(["pdftotext", "-layout", str(pdf), "-"], text=True)
		assert re.search(r"[А-Яа-я]", content) and "₽" in content, name
		if name == "price-58x40":
			assert re.search(r"4\s500,00", content)
		with TemporaryDirectory(prefix="retail-pdf-") as tmp:
			prefix = Path(tmp) / "page"
			subprocess.run(["pdftoppm", "-r", "203", "-png", str(pdf), str(prefix)], check=True)
			found = Counter()
			formats = {fmt: getattr(zxingcpp.BarcodeFormat, key) for fmt, key in (
				("Code 128", "Code128"), ("EAN-13", "EAN13"), ("EAN-8", "EAN8"),
				("UPC-A", "UPCA"), ("UPC-E", "UPCE"))}
			expanded = {_gtin13_from_upce(code): code for code, fmt in expected["formats"].items() if fmt == "UPC-E"}
			chosen = zxingcpp.BarcodeFormats(tuple({formats[fmt] for fmt in expected["formats"].values()}))
			for raster in sorted(Path(tmp).glob("page-*.png")):
				with Image.open(raster) as image:
					for result in zxingcpp.read_barcodes(image, formats=chosen):
						code = result.text
						if result.format == zxingcpp.BarcodeFormat.UPCA and len(code) == 13 and code.startswith("0"):
							# ZXing exposes UPC-A in its zero-padded GTIN-13 representation.
							code = code[1:]
						elif result.format == zxingcpp.BarcodeFormat.UPCE:
							code = expanded.get(code, code)
						found[code] += 1
		assert found == expected["codes"], (name, found, expected["codes"])
		print(name, dimensions.groups(), f"{sum(found.values())} codes")


if __name__ == "__main__":
	run(Path(sys.argv[1]))
