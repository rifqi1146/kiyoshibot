import asyncio
import csv
import hashlib
import io
import json
import logging
import os
import re
import tempfile
import time
import uuid
import xml.sax.saxutils as xml_escape

log = logging.getLogger(__name__)

MAX_CONTENT_CHARS = 120_000
MAX_FILE_BYTES = 8 * 1024 * 1024
OUT_DIR = os.path.join(tempfile.gettempdir(), "kiyoshi_ai_files")
MAX_FILES_PER_TURN = 3

FORMATS = {
    "md": ("text/markdown", ".md"),
    "markdown": ("text/markdown", ".md"),
    "txt": ("text/plain", ".txt"),
    "log": ("text/plain", ".log"),
    "csv": ("text/csv", ".csv"),
    "tsv": ("text/tab-separated-values", ".tsv"),
    "json": ("application/json", ".json"),
    "xml": ("application/xml", ".xml"),
    "yml": ("application/yaml", ".yml"),
    "yaml": ("application/yaml", ".yaml"),
    "ini": ("text/plain", ".ini"),
    "html": ("text/html", ".html"),
    "htm": ("text/html", ".htm"),
    "py": ("text/x-python", ".py"),
    "js": ("text/javascript", ".js"),
    "ts": ("application/typescript", ".ts"),
    "xlsx": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".xlsx",
    ),
    "pdf": ("application/pdf", ".pdf"),
    "docx": (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".docx",
    ),
}

_TEXT_FORMATS = (
    "md", "markdown", "txt", "log", "csv", "tsv", "json", "xml", "yml",
    "yaml", "ini", "html", "htm", "py", "js", "ts",
)

CREATE_FILE_TOOL = {
    "type": "function",
    "function": {
        "name": "create_file",
        "description": (
            "Buat dokumen untuk dikirim ke user sebagai lampiran. Pakai kalau user "
            "minta file, tabel, laporan, atau dokumen yang bisa diunduh. Isi `content` "
            "pakai teks biasa; untuk xlsx/docx/pdf tulis tabel sebagai markdown "
            "(`| a | b |`) dan bagian sebagai heading `## Judul`. Untuk format teks "
            "(html, json, xml, yaml, log, py, js, ts, txt, md) `content` ditulis apa "
            "adanya ke file."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "format": {
                    "type": "string",
                    "enum": sorted(FORMATS),
                    "description": "Jenis file yang dibuat.",
                },
                "filename": {
                    "type": "string",
                    "description": "Nama file tanpa path, tanpa ekstensi.",
                },
                "content": {
                    "type": "string",
                    "description": "Isi dokumen (markdown/CSV/teks biasa).",
                },
            },
            "required": ["format", "filename", "content"],
        },
    },
}

_TABLE_SEP = re.compile(r"^[\s:\-|]+$")
_HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.*)$")
_BULLET = re.compile(r"^\s{0,3}[-*+]\s+(.*)$")
_EMPHASIS = re.compile(r"(\*\*|__|\*|_|`)")
_SHEET_BAD = re.compile(r"[\[\]:*?/\\]")


def _clean(text: str) -> str:
    return _EMPHASIS.sub("", str(text or "")).strip()


def _split_sections(lines: list[str]) -> list[tuple[str | None, list[str]]]:
    sections: list[tuple[str | None, list[str]]] = [(None, [])]
    for line in lines:
        m = _HEADING.match(line)
        if m and len(m.group(1)) <= 3:
            sections.append((_clean(m.group(2)), []))
            continue
        sections[-1][1].append(line)
    return [(title, body) for title, body in sections if title or any(x.strip() for x in body)]


def _parse_tables(lines: list[str], clean: bool = False) -> list[list[list[str]]]:
    tables: list[list[list[str]]] = []
    i = 0
    while i < len(lines):
        if not lines[i].strip().startswith("|"):
            i += 1
            continue
        rows: list[list[str]] = []
        while i < len(lines) and lines[i].strip().startswith("|"):
            raw = lines[i].strip()
            i += 1
            if _TABLE_SEP.match(raw) and not re.search(r"[A-Za-z0-9]", raw):
                continue
            cells = [_clean(c) if clean else c.strip() for c in raw.strip("|").split("|")]
            if cells:
                rows.append(cells)
        if rows:
            tables.append(rows)
    return tables


class Outbox(list):
    def __init__(self, scope=None):
        super().__init__()
        self.scope = str(scope) if scope is not None else None


_RECENT_TTL_SEC = 1800
_RECENT_MAX = 512
_RECENT: dict[str, dict[str, float]] = {}

def _signature(fmt, name: str, content: str) -> str:
    norm = re.sub(r"[^0-9a-z]+", "", str(content or "").lower())
    digest = hashlib.sha1(norm.encode("utf-8", "ignore")).hexdigest()
    return f"{str(fmt or '').strip().lower()}:{name}:{digest}"

def _already_sent(scope: str | None, signature: str) -> bool:
    if not scope:
        return False
    now = time.time()
    for key in [k for k, seen in _RECENT.items() if all(now - ts > _RECENT_TTL_SEC for ts in seen.values())]:
        _RECENT.pop(key, None)
    ts = _RECENT.get(scope, {}).get(signature)
    return ts is not None and now - ts <= _RECENT_TTL_SEC

def _remember(scope: str | None, signature: str) -> None:
    if not scope:
        return
    if len(_RECENT) >= _RECENT_MAX and scope not in _RECENT:
        oldest = min(_RECENT, key=lambda k: max(_RECENT[k].values(), default=0.0))
        _RECENT.pop(oldest, None)
    _RECENT.setdefault(scope, {})[signature] = time.time()


def _target_name(fmt, filename) -> str:
    fmt = str(fmt or "").strip().lower().lstrip(".")
    ext = FORMATS[fmt][1] if fmt in FORMATS else ".md"
    return _sanitize_name(filename or "dokumen", ext)


def _sanitize_name(name: str, ext: str) -> str:
    base = str(name or "").strip().replace("\\", "/").split("/")[-1]
    base = re.sub(r"[\x00-\x1f<>:\"|?*]", "", base).strip(" .")
    base = re.sub(r"\s+", "_", base)[:80] or "dokumen"
    if base.lower().endswith(ext):
        base = base[: -len(ext)]
    return base + ext


_THOUSANDS_RE = re.compile(r"^-?\d{1,3}(?:\.\d{3})+(?:,\d+)?$")
_DECIMAL_RE = re.compile(r"^-?\d+,\d+$")
_FLOAT_RE = re.compile(r"^-?\d+\.\d+$")
_INT_RE = re.compile(r"^-?\d+$")


def _needs_guard(s: str) -> bool:
    if not s:
        return False
    if s[0] in "=+@\t\r":
        return True
    return s[0] == "-" and not (len(s) > 1 and s[1].isdigit())


_CSV_RISKY_RE = re.compile(r"^(?:=|@[A-Za-z]+\(|[+\-][A-Za-z(]|[+\-]\s*[A-Za-z(])")


def _guard_text(s: str) -> str:
    if s and _CSV_RISKY_RE.match(s):
        return "'" + s
    return s


class _Cell:
    __slots__ = ("value", "guarded", "formula")

    def __init__(self, value, guarded=False, formula=False):
        self.value = value
        self.guarded = guarded
        self.formula = formula


def _col_name(idx: int) -> str:
    out = ""
    n = idx + 1
    while n:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


def _translate_formula(formula: str) -> str:
    f = formula.strip()
    out: list[str] = []
    in_str = False
    i = 0
    while i < len(f):
        ch = f[i]
        if ch == '"':
            in_str = not in_str
            out.append(ch)
            i += 1
            continue
        if in_str:
            out.append(ch)
            i += 1
            continue
        if ch == ";":
            out.append(",")
            i += 1
            continue
        num = re.match(r"\d+(?:[.,]\d+)?", f[i:])
        if num and (i == 0 or not (f[i - 1].isalpha() or f[i - 1].isdigit() or f[i - 1] in "_.$" or f[i - 1] == ":") and (i < 2 or f[i - 2] not in "0123456789Ee")):
            token = num.group(0)
            if "," in token and "." not in token:
                after = f[i + len(token):i + len(token) + 1]
                before_ok = i == 0 or f[i - 1] in "(,;:+-*/^<>= "
                after_ok = after in ("", ")", ",", ";", "+", "-", "*", "/", "^", "<", ">", "=", " ", ":")
                if before_ok and after_ok:
                    token = token.replace(",", ".")
            out.append(token)
            i += len(num.group(0))
            continue
        out.append(ch)
        i += 1
    return "".join(out)


_TOKEN_RE = re.compile(
    r'\s*(?:(?P<num>\d+(?:\.\d+)?)|(?P<str>"[^"]*")|(?P<ref>\$?[A-Z]{1,3}\$?\d+)'
    r'|(?P<func>[A-Z][A-Z0-9.]*)\s*\(|(?P<op><=|>=|<>|[-+*/^<>=(),:]))'
)


class _FormulaError(Exception):
    pass


def _tokenize(formula: str) -> list[tuple[str, str]]:
    pos = 0
    out: list[tuple[str, str]] = []
    text = formula.strip().lstrip("=")
    while pos < len(text):
        m = _TOKEN_RE.match(text, pos)
        if not m or m.end() == pos:
            raise _FormulaError(f"token tidak dikenal di posisi {pos}")
        pos = m.end()
        for kind in ("num", "str", "ref", "func", "op"):
            if m.group(kind) is not None:
                out.append((kind, m.group(kind)))
                break
    return out


class _Parser:
    def __init__(self, tokens, values):
        self.tokens = tokens
        self.values = values
        self.pos = 0

    def peek(self):
        return self.tokens[self.pos] if self.pos < len(self.tokens) else (None, None)

    def take(self, expected=None):
        tok = self.peek()
        if tok[0] is None or (expected is not None and tok[1] != expected):
            raise _FormulaError(f"harus {expected!r}, dapat {tok[1]!r}")
        self.pos += 1
        return tok

    def parse(self):
        value = self.comparison()
        if self.pos != len(self.tokens):
            raise _FormulaError("sisa token tidak terpakai")
        return value

    def comparison(self):
        left = self.expr()
        kind, op = self.peek()
        if kind == "op" and op in ("<", ">", "<=", ">=", "=", "<>"):
            self.pos += 1
            right = self.expr()
            if op == "<":
                return left < right
            if op == ">":
                return left > right
            if op == "<=":
                return left <= right
            if op == ">=":
                return left >= right
            if op == "=":
                return left == right
            return left != right
        return left

    def expr(self):
        value = self.term()
        while True:
            kind, op = self.peek()
            if kind == "op" and op in ("+", "-"):
                self.pos += 1
                right = self.term()
                value = value + right if op == "+" else value - right
            else:
                return value

    def term(self):
        value = self.factor()
        while True:
            kind, op = self.peek()
            if kind == "op" and op in ("*", "/", "^"):
                self.pos += 1
                right = self.factor()
                if op == "*":
                    value = value * right
                elif op == "/":
                    if right == 0:
                        raise _FormulaError("pembagian dengan nol")
                    value = value / right
                else:
                    value = value ** right
            else:
                return value

    def factor(self):
        kind, tok = self.peek()
        if kind == "op" and tok == "-":
            self.pos += 1
            return -self.factor()
        if kind == "op" and tok == "+":
            self.pos += 1
            return self.factor()
        if kind == "op" and tok == "(":
            self.pos += 1
            value = self.comparison()
            self.take(")")
            return value
        if kind == "num":
            self.pos += 1
            return float(tok) if "." in tok else int(tok)
        if kind == "str":
            self.pos += 1
            return tok[1:-1]
        if kind == "ref":
            self.pos += 1
            start = tok.replace("$", "")
            if self.peek() == ("op", ":"):
                self.pos += 1
                kind2, tok2 = self.take()
                if kind2 != "ref":
                    raise _FormulaError("range tidak valid")
                return self.range_values(start, tok2.replace("$", ""))
            return self.cell_value(start)
        if kind == "func":
            self.pos += 1
            return self.call(tok.upper())
        raise _FormulaError(f"token tak terduga {tok!r}")

    def range_values(self, start: str, end: str):
        a = re.match(r"([A-Z]+)(\d+)", start)
        b = re.match(r"([A-Z]+)(\d+)", end)
        if not a or not b:
            raise _FormulaError("range tidak valid")
        c1, r1 = _col_index(a.group(1)), int(a.group(2))
        c2, r2 = _col_index(b.group(1)), int(b.group(2))
        out = []
        for r in range(min(r1, r2), max(r1, r2) + 1):
            for c in range(min(c1, c2), max(c1, c2) + 1):
                out.append(self.cell_value(f"{_col_name(c)}{r}"))
        return out

    def cell_value(self, coord: str):
        if coord not in self.values:
            raise _FormulaError(f"referensi kosong {coord}")
        value = self.values[coord]
        if value is None:
            return 0
        return value

    def call(self, name: str):
        args = []
        if self.peek() == ("op", ")"):
            self.pos += 1
            return self.apply(name, args)
        while True:
            args.append(self.comparison())
            kind, tok = self.take()
            if tok == ")":
                break
            if tok != ",":
                raise _FormulaError("argumen fungsi tidak valid")
        return self.apply(name, args)

    @staticmethod
    def flat(args) -> list:
        out = []
        for arg in args:
            if isinstance(arg, list):
                out.extend(arg)
            else:
                out.append(arg)
        return out

    def apply(self, name: str, args):
        nums = [a for a in self.flat(args) if isinstance(a, (int, float)) and not isinstance(a, bool)]
        if name == "SUM":
            return sum(nums)
        if name == "AVERAGE":
            if not nums:
                raise _FormulaError("AVERAGE tanpa angka")
            return sum(nums) / len(nums)
        if name == "MIN":
            return min(nums) if nums else 0
        if name == "MAX":
            return max(nums) if nums else 0
        if name == "COUNT":
            return len(nums)
        if name == "ABS":
            return abs(nums[0]) if nums else 0
        if name == "ROUND":
            digits = int(nums[1]) if len(nums) > 1 else 0
            return round(nums[0], digits)
        if name == "IF":
            if len(args) < 2:
                raise _FormulaError("IF butuh minimal 2 argumen")
            return args[1] if args[0] else (args[2] if len(args) > 2 else False)
        if name == "AND":
            return all(bool(a) for a in self.flat(args))
        if name == "OR":
            return any(bool(a) for a in self.flat(args))
        if name == "NOT":
            return not bool(args[0])
        raise _FormulaError(f"fungsi tidak didukung: {name}")


def _col_index(name: str) -> int:
    idx = 0
    for ch in name:
        idx = idx * 26 + (ord(ch) - 64)
    return idx - 1


def evaluate_formula(formula: str, values: dict) -> object:
    return _Parser(_tokenize(formula), values).parse()


def _cell_value(raw) -> _Cell:
    s = str(raw or "").strip()
    if not s:
        return _Cell(None)
    if s.startswith("=") and not s.startswith("=="):
        return _Cell(s, formula=True)
    if _needs_guard(s):
        return _Cell(s, guarded=True)
    t = s.replace(" ", "")
    if _THOUSANDS_RE.match(t):
        v = float(t.replace(".", "").replace(",", "."))
        return _Cell(int(v) if v == int(v) else v)
    if _DECIMAL_RE.match(t) or _FLOAT_RE.match(t):
        return _Cell(float(t.replace(",", ".")))
    if _INT_RE.match(t):
        digits = t.lstrip("-")
        if len(digits) > 1 and digits.startswith("0"):
            return _Cell(s)
        return _Cell(int(t))
    return _Cell(s)


def _write_text(content: str, fmt: str) -> bytes:
    if fmt == "csv":
        tables = _parse_tables(content.splitlines())
        if not tables:
            return content.encode("utf-8")
        buf = io.StringIO()
        writer = csv.writer(buf)
        for row in tables[0]:
            writer.writerow([_guard_text(str(cell)) for cell in row])
        return buf.getvalue().encode("utf-8")
    if fmt == "tsv":
        return content.replace(";", "\t").encode("utf-8")
    if fmt == "json":
        try:
            parsed = json.loads(str(content).strip())
        except Exception:
            return str(content).encode("utf-8")
        return json.dumps(parsed, ensure_ascii=False, indent=2).encode("utf-8")
    return content.encode("utf-8")


def _write_xlsx(content: str) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    wb.remove(wb.active)
    used: set[str] = set()
    for title, body in _split_sections(content.splitlines()):
        tables = _parse_tables(body)
        if not tables:
            continue
        for rows in tables:
            name = _SHEET_BAD.sub(" ", _clean(title) or "Sheet")
            name = re.sub(r"\s+", " ", name).strip()[:31] or "Sheet"
            base, n = name, 2
            while name.lower() in used:
                suffix = f" {n}"
                name = base[: 31 - len(suffix)] + suffix
                n += 1
            used.add(name.lower())
            ws = wb.create_sheet(name)
            values: dict[str, object] = {}
            for row_idx, row in enumerate(rows, 1):
                for col_idx, raw in enumerate(row):
                    cell = ws.cell(row=row_idx, column=col_idx + 1)
                    info = _cell_value(raw)
                    coord = f"{_col_name(col_idx)}{row_idx}"
                    if info.formula:
                        translated = _translate_formula(info.value)
                        try:
                            computed = evaluate_formula(translated, values)
                        except Exception as e:
                            log.warning("formula ditolak, disimpan sebagai teks | %s=%s err=%r", coord, info.value, e)
                            cell.value = info.value
                            cell.data_type = "s"
                            values[coord] = info.value
                        else:
                            cell.value = translated
                            values[coord] = computed
                    else:
                        cell.value = info.value
                        if info.guarded:
                            cell.data_type = "s"
                        values[coord] = info.value
            if rows:
                for cell in ws[1]:
                    cell.font = Font(bold=True)
            for col_idx, column in enumerate(ws.columns):
                width = max(len(str(c.value or "")) for c in column)
                ws.column_dimensions[_col_name(col_idx)].width = min(60, max(10, width + 2))
    if not wb.sheetnames:
        ws = wb.create_sheet("Sheet")
        for line in content.splitlines():
            if line.strip():
                ws.append([_clean(line)])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _write_docx(content: str) -> bytes:
    from docx import Document

    doc = Document()
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        heading = _HEADING.match(stripped)
        if heading:
            level = min(4, len(heading.group(1)))
            doc.add_heading(_clean(heading.group(2)), level=level)
            continue
        if stripped.startswith("|"):
            continue
        bullet = _BULLET.match(stripped)
        if bullet:
            doc.add_paragraph(_clean(bullet.group(1)), style="List Bullet")
            continue
        doc.add_paragraph(_clean(stripped))
    for title, body in _split_sections(content.splitlines()):
        tables = _parse_tables(body, clean=True)
        for rows in tables:
            if title:
                doc.add_heading(_clean(title), level=3)
            width = max(len(r) for r in rows)
            table = doc.add_table(rows=0, cols=width)
            table.style = "Table Grid"
            for row in rows:
                cells = table.add_row().cells
                for idx in range(width):
                    cells[idx].text = row[idx] if idx < len(row) else ""
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


def _write_pdf(content: str) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import (
        ListFlowable,
        ListItem,
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    styles = getSampleStyleSheet()
    body = ParagraphStyle("body", parent=styles["BodyText"], fontSize=10, leading=14, spaceAfter=6)
    h1 = ParagraphStyle("h1", parent=styles["Heading1"], fontSize=18, spaceAfter=10)
    h2 = ParagraphStyle("h2", parent=styles["Heading2"], fontSize=14, spaceAfter=8)
    h3 = ParagraphStyle("h3", parent=styles["Heading3"], fontSize=12, spaceAfter=6)
    heading_styles = {1: h1, 2: h2, 3: h3}
    cell = ParagraphStyle("cell", parent=body, fontSize=8, leading=11, spaceAfter=0)

    def para(text: str) -> str:
        return xml_escape.escape(text)

    flow = []
    lines = content.splitlines()
    i = 0
    while i < len(lines):
        raw = lines[i]
        stripped = raw.strip()
        if not stripped:
            i += 1
            continue
        heading = _HEADING.match(stripped)
        if heading:
            level = min(3, len(heading.group(1)))
            flow.append(Paragraph(para(_clean(heading.group(2))), heading_styles[level]))
            i += 1
            continue
        if stripped.startswith("|"):
            rows: list[list[str]] = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                line = lines[i].strip()
                i += 1
                if _TABLE_SEP.match(line) and not re.search(r"[A-Za-z0-9]", line):
                    continue
                rows.append([_clean(c) for c in line.strip("|").split("|")])
            if rows:
                width = max(len(r) for r in rows)
                data = [
                    [Paragraph(para(c), cell) for c in (row + [""] * (width - len(row)))]
                    for row in rows
                ]
                table = Table(data, repeatRows=1, hAlign="LEFT")
                table.setStyle(
                    TableStyle(
                        [
                            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#b0b0b0")),
                            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eaeaea")),
                            ("VALIGN", (0, 0), (-1, -1), "TOP"),
                            ("LEFTPADDING", (0, 0), (-1, -1), 4),
                            ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                        ]
                    )
                )
                flow.append(table)
                flow.append(Spacer(1, 8))
            continue
        bullet = _BULLET.match(stripped)
        if bullet:
            items = []
            while i < len(lines):
                m = _BULLET.match(lines[i].strip())
                if not m:
                    break
                items.append(ListItem(Paragraph(para(_clean(m.group(1))), body)))
                i += 1
            flow.append(ListFlowable(items, bulletType="bullet", leftIndent=14))
            flow.append(Spacer(1, 4))
            continue
        chunk = [stripped]
        i += 1
        while i < len(lines):
            nxt = lines[i].strip()
            if not nxt or _HEADING.match(nxt) or nxt.startswith("|") or _BULLET.match(nxt):
                break
            chunk.append(nxt)
            i += 1
        flow.append(Paragraph(para(" ".join(_clean(x) for x in chunk)), body))

    out = io.BytesIO()
    doc = SimpleDocTemplate(
        out,
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
        title="Dokumen",
    )
    doc.build(flow or [Paragraph("(kosong)", body)])
    return out.getvalue()


def build_document(fmt: str, filename: str, content: str) -> tuple[str, str, str]:
    fmt = str(fmt or "").strip().lower().lstrip(".")
    if fmt not in FORMATS:
        raise ValueError(f"Format tidak didukung: {fmt or '(kosong)'}")
    text = str(content or "")[:MAX_CONTENT_CHARS]
    if not text.strip():
        raise ValueError("Isi dokumen kosong.")
    mime, ext = FORMATS[fmt]
    name = _sanitize_name(filename, ext)
    if fmt in _TEXT_FORMATS:
        data = _write_text(text, fmt)
    elif fmt == "xlsx":
        data = _write_xlsx(text)
    elif fmt == "docx":
        data = _write_docx(text)
    else:
        data = _write_pdf(text)
    if len(data) > MAX_FILE_BYTES:
        raise ValueError(f"File terlalu besar ({len(data) // 1024} KB, maks 8 MB).")
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, f"{uuid.uuid4().hex}_{name}")
    with open(path, "wb") as fh:
        fh.write(data)
    return path, name, mime


FILE_TOOL_HINT = (
    "[Tool Dokumen]\n"
    "Kamu punya tool `create_file` untuk membuat dokumen (md, txt, csv, xlsx, pdf, docx) "
    "yang langsung dikirim ke user sebagai lampiran. Putuskan sendiri kapan perlu: kalau "
    "jawaban lebih berguna sebagai file (tabel panjang, laporan, dokumen siap unduh), "
    "panggil tool-nya. Kalau cukup dibaca di chat, jangan panggil — jangan membuat file "
    "hanya karena user menyebut kata file, excel, atau pdf. Setelah tool berhasil, "
    "ringkas isinya di chat; JANGAN menempelkan seluruh isi file, dan jangan bilang "
    "kamu tidak bisa mengirim file.\n"
    "Untuk xlsx: boleh pakai formula Excel ASLI seperti =AVERAGE(B2:C2) atau "
    '=IF(D2>=75,"Lulus","Remedial"). '
    "Formula itu disimpan berfungsi dan "
    "dihitung Excel saat file dibuka. Tapi formula yang mereferensikan sel kosong, "
    "membagi dengan nol, atau sintaksnya rusak akan digagalkan server dan disimpan "
    "sebagai teks biasa, jadi pastikan referensinya ada dan pembaginya bukan nol. "
    "Selalu tulis header yang jelas, dan untuk kolom turunan (rata-rata, total, status) "
    "lebih baik pakai formula daripada angka hasil hitungan manual.\n"
    "Untuk csv: JANGAN pakai formula sama sekali, tulis nilai hasil hitungannya langsung "
    "karena CSV tidak menjalankan formula — sel yang diawali = akan tampil sebagai error.\n"
    "Kalau user mengirim dokumen, isinya sudah disuntik ke pesan sebagai blok "
    "[Isi file terlampir] — pakai itu, jangan minta user menempel ulang isinya. "
    "Jangan pernah membuat ulang file yang sama di turn berikutnya hanya karena "
    "user bilang terima kasih/nice/setuju — file sebelumnya sudah terkirim. "
    "Panggil create_file lagi hanya kalau user minta file BARU atau isi yang "
    "berbeda secara nyata."
)


async def create_document(fmt: str, filename: str, content: str) -> dict:
    path, name, mime = await asyncio.to_thread(build_document, fmt, filename, content)
    return {"path": path, "filename": name, "mime": mime, "size": os.path.getsize(path)}


async def execute_create_file(arguments: str, files_out: list | None) -> str:
    scope = getattr(files_out, "scope", None)
    try:
        args = json.loads(arguments or "{}")
    except Exception:
        return "Gagal: argumen tool bukan JSON yang valid."
    if not isinstance(args, dict):
        return "Gagal: argumen tool harus objek JSON."
    if files_out is not None and len(files_out) >= MAX_FILES_PER_TURN:
        return f"Gagal: maksimal {MAX_FILES_PER_TURN} file per jawaban."
    wanted = _target_name(args.get("format"), args.get("filename"))
    signature = _signature(args.get("format"), wanted, args.get("content") or "")
    if files_out is not None and any(existing.get("filename") == wanted for existing in files_out):
        return (
            f"Duplikat: file {wanted} sudah dibuat di jawaban ini. "
            "Jangan buat ulang, langsung jawab user sekarang."
        )
    if _already_sent(scope, signature):
        return (
            f"Duplikat: file {wanted} dengan isi yang sama persis baru saja dikirim ke user ini. "
            "Jangan buat ulang. Kalau user cuma bilang terima kasih atau tidak minta file baru, "
            "cukup balas singkat tanpa memanggil tool lagi."
        )
    try:
        item = await create_document(
            args.get("format") or "",
            args.get("filename") or "dokumen",
            args.get("content") or "",
        )
    except Exception as e:
        log.warning("create_file failed | args=%s err=%r", str(args)[:200], e)
        return f"Gagal membuat file: {e}"
    if files_out is not None:
        files_out.append(item)
    _remember(scope, signature)
    return (
        f"File siap dikirim: {item['filename']} ({item['mime']}, "
        f"{item['size'] // 1024} KB). Ringkas isinya di chat, jangan tempel ulang seluruh isi."
    )


async def send_files(bot, chat_id, files: list[dict], *, reply_to=None, thread_id=None) -> list[int]:
    sent: list[int] = []
    queue = list(files or [])
    if files is not None:
        files.clear()
    for item in queue[:MAX_FILES_PER_TURN]:
        path = item.get("path")
        if not path or not os.path.isfile(path):
            continue
        kwargs = {"chat_id": chat_id, "document": open(path, "rb"), "filename": item.get("filename")}
        if reply_to:
            kwargs["reply_to_message_id"] = reply_to
        if thread_id:
            kwargs["message_thread_id"] = thread_id
        try:
            msg = await bot.send_document(**kwargs)
            if getattr(msg, "message_id", None):
                sent.append(msg.message_id)
        except Exception as e:
            log.warning("send generated file failed | file=%s err=%r", item.get("filename"), e)
        finally:
            handle = kwargs.get("document")
            if hasattr(handle, "close"):
                handle.close()
            try:
                os.remove(path)
            except OSError:
                pass
    return sent


def cleanup(files: list[dict]) -> None:
    for item in files or []:
        path = item.get("path")
        if not path:
            continue
        try:
            os.remove(path)
        except OSError:
            pass


def reset(files: list | None) -> None:
    if files is None:
        return
    cleanup(files)
    files.clear()
