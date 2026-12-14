"""Physical page layout and vector barcodes for retail labels."""

import base64
from io import BytesIO
from itertools import groupby
from pathlib import Path
from xml.etree import ElementTree as xml

import barcode
from barcode.charsets.ean import CODES
from reportlab.lib.utils import ImageReader, simpleSplit
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas
from reportlab.lib.units import mm

from retail_management.barcodes import valid_code
from retail_management.cashier import _fail

FONT = "RetailLabelSans"
TEMPLATES = {"40x30": (40, 30), "58x40": (58, 40), "50x30": (50, 30), "a4": (58, 40), "custom": None}
ENCODERS = {"Code 128": "code128", "EAN-13": "ean13", "EAN-8": "ean8", "UPC-A": "upca"}
QUIET = {"Code 128": (10, 10), "EAN-13": (11, 7), "EAN-8": (7, 7), "UPC-A": (9, 9), "UPC-E": (9, 7)}
UPCE_PARITY = (0x38, 0x34, 0x32, 0x31, 0x2C, 0x26, 0x23, 0x2A, 0x29, 0x25)


def _font():
	if FONT not in pdfmetrics.getRegisteredFontNames():
		source = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
		if not source.is_file():
			_fail("missing_font", "Установите DejaVu Sans на сервере печати.", 409)
		pdfmetrics.registerFont(TTFont(FONT, source.as_posix()))


def bars(code, fmt):
	if not valid_code(code, fmt):
		_fail("invalid_barcode", "Выберите код с поддерживаемым форматом и корректной контрольной цифрой.")
	if fmt == "UPC-E":
		mask = UPCE_PARITY[int(code[-1])]
		if code[0] == "1":
			mask ^= 0x3F
		encoded = "101" + "".join(CODES["B" if mask & (32 >> idx) else "A"][int(digit)]
			for idx, digit in enumerate(code[1:7])) + "010101"
	else:
		encoded = barcode.get(ENCODERS[fmt], code).build()[0]
	left, right = QUIET[fmt]
	return "0" * left + encoded + "0" * right, (0.26 if fmt == "Code 128" else 0.33) * mm


def _geometry(settings):
	size = TEMPLATES[settings["template"]] or (settings["width"], settings["height"])
	w, h = size
	if settings["template"] == "custom" and settings["orientation"] == "landscape":
		w, h = max(w, h), min(w, h)
	elif settings["template"] == "custom" and settings["orientation"] == "portrait":
		w, h = min(w, h), max(w, h)
	w, h = w * mm, h * mm
	if settings["template"] == "a4":
		pw, ph = (297 * mm, 210 * mm) if settings["orientation"] == "landscape" else (210 * mm, 297 * mm)
		sheet_margin, gap = settings["sheet_margin"] * mm, settings["gap"] * mm
		cols = int((pw - 2 * sheet_margin + gap) // (w + gap))
		rows = int((ph - 2 * sheet_margin + gap) // (h + gap))
	else:
		pw, ph, sheet_margin, gap, cols, rows = w, h, 0, 0, 1, 1
	if rows < 1 or cols < 1:
		_fail("label_size", "Уменьшите поля листа или выберите другой шаблон.")
	return pw, ph, w, h, sheet_margin, gap, cols, rows


def _cash_text(price, currency):
	if price is None:
		return "Цена не задана"
	amount = f"{price:,.2f}".replace(",", " ").replace(".", ",")
	return amount + (" ₽" if currency == "RUB" else " " + currency)


def _lines(line, settings, width, kind, store_name, currency):
	size = settings["text_size"]
	titles = [("store", store_name if settings["show_store"] else ""), ("name", line["name"])]
	if settings["show_sku"]:
		titles.append(("sku", line["sku"]))
	if settings["show_attributes"]:
		titles.append(("attributes", " / ".join(part for part in (line["size"], line["color"]) if part)))
	if settings["show_price"] or kind == "price":
		titles.append(("price", _cash_text(line["price"], currency)))
	lines = []
	for field, part in titles:
		if not part:
			continue
		font_size = size + 1 if field == "price" and kind == "price" else size
		clean = " ".join(part.split())
		if field in ("name", "store", "attributes"):
			max_lines = 2 if field == "name" else 1
			wrapped = simpleSplit(clean, FONT, font_size, width)
			for index, text in enumerate(wrapped[:max_lines]):
				if ((index == max_lines - 1 and len(wrapped) > max_lines)
					or pdfmetrics.stringWidth(text, FONT, font_size) > width):
					while text and pdfmetrics.stringWidth(text + "…", FONT, font_size) > width:
						text = text[:-1]
					text = text.rstrip() + "…"
				lines.append((font_size, text))
		else:
			if pdfmetrics.stringWidth(clean, FONT, font_size) > width:
				_fail("label_size", "Текст артикула или цены не помещается. Выберите более широкую этикетку.")
			lines.append((font_size, clean))
	return lines


def _label(pdf, x, y, width, height, line, snapshot):
	settings = snapshot["settings"]
	margin = settings["margin"] * mm
	area = width - 2 * margin
	bits, module = bars(line["code"], line["format"])
	barcode_w = len(bits) * module
	bar_height = 8 * mm
	code_size = 7
	barcode_h = bar_height + code_size + 1.2 * mm
	if barcode_w > area or pdfmetrics.stringWidth(line["code"], FONT, code_size) > area:
		_fail("label_size", f"Штрихкод {line['sku']} не помещается с полями. Выберите более широкую этикетку.")
	lines = _lines(line, settings, area, snapshot["kind"], snapshot["brand"], snapshot["currency"])
	logo = snapshot.get("logo")
	logo_h = 5 * mm if logo else 0
	line_h = sum(size + 1 for size, _ in lines)
	if barcode_h + line_h + logo_h > height - 2 * margin:
		_fail("label_size", f"Текст и читаемый штрихкод {line['sku']} не помещаются. Выберите высоту или уберите поля.")
	top = y + height - margin
	center = x + width / 2
	barcode_bottom = y + margin if settings["position"] == "bottom" else top - barcode_h
	if settings["position"] == "top":
		top = barcode_bottom
	if logo:
		pdf.drawImage(ImageReader(BytesIO(base64.b64decode(logo))), center - 8 * mm, top - 4.5 * mm,
			width=16 * mm, height=4.5 * mm, preserveAspectRatio=True, mask="auto")
		top -= logo_h
	for size, caption in lines:
		top -= size
		pdf.setFont(FONT, size)
		pdf.drawCentredString(center, top, caption)
		top -= 1
	pdf.setFont(FONT, code_size)
	pdf.drawCentredString(center, barcode_bottom, line["code"])
	left = center - barcode_w / 2
	bottom = barcode_bottom + code_size + 1.2 * mm
	for fill, run in groupby(bits):
		span = len(list(run)) * module
		if fill == "1":
			pdf.rect(left, bottom, span, bar_height, stroke=0, fill=1)
		left += span


def _positions(snapshot):
	pw, ph, w, h, margin, gap, cols, rows = _geometry(snapshot["settings"])
	capacity = cols * rows
	index = 0
	for line in snapshot["rows"]:
		for _ in range(line["copies"]):
			slot = index % capacity
			x = margin + (slot % cols) * (w + gap)
			y = ph - margin - (slot // cols) * (h + gap) - h
			yield index // capacity, x, y, w, h, line
			index += 1


def render(snapshot):
	_font()
	size = _geometry(snapshot["settings"])[:2]
	buffer = BytesIO()
	pdf = Canvas(buffer, pagesize=size, invariant=True, pageCompression=1)
	pdf.setTitle("Розничные этикетки" if snapshot["kind"] == "label" else "Розничные ценники")
	prev_page = 0
	for page, x, y, w, h, line in _positions(snapshot):
		if page != prev_page:
			pdf.showPage()
			prev_page = page
		_label(pdf, x, y, w, h, line, snapshot)
	pdf.save()
	return buffer.getvalue()


class _Preview:
	"""Map the PDF drawing primitives to a browser image with the same coordinates."""

	def __init__(self, width, height, logo):
		self.height = height
		self.logo = logo
		self.svg = xml.Element("svg", {"xmlns": "http://www.w3.org/2000/svg",
			"viewBox": f"0 0 {width} {height}", "width": f"{width}pt", "height": f"{height}pt",
			"font-family": "DejaVu Sans, sans-serif", "fill": "#000"})
		xml.SubElement(self.svg, "rect", width=str(width), height=str(height), fill="#fff")
		self.font_size = 7

	def setFont(self, name, size):
		self.font_size = size

	def drawCentredString(self, x, y, text):
		xml.SubElement(self.svg, "text", {"x": str(x), "y": str(self.height - y),
			"font-size": str(self.font_size), "text-anchor": "middle"}).text = text

	def rect(self, x, y, width, height, **kwargs):
		xml.SubElement(self.svg, "rect", x=str(x), y=str(self.height - y - height),
			width=str(width), height=str(height))

	def drawImage(self, image, x, y, width, height, **kwargs):
		xml.SubElement(self.svg, "image", x=str(x), y=str(self.height - y - height),
			width=str(width), height=str(height), href="data:image/png;base64," + self.logo)


def render_preview(snapshot):
	_font()
	width, height = _geometry(snapshot["settings"])[:2]
	preview = _Preview(width, height, snapshot.get("logo"))
	for page, x, y, w, h, line in _positions(snapshot):
		if page:
			break
		_label(preview, x, y, w, h, line, snapshot)
	return xml.tostring(preview.svg, encoding="utf-8")
