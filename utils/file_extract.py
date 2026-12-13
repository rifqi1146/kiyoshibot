import asyncio
import io
import logging

log = logging.getLogger(__name__)

MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_CHARS = 120_000
MAX_PDF_PAGES = 100
MAX_SHEETS = 12
MAX_ROWS_PER_SHEET = 1000

_TEXT_EXTS = {
    ".txt",
    ".md",
    ".markdown",
    ".csv",
    ".tsv",
    ".json",
    ".log",
    ".xml",
    ".yml",
    ".yaml",
    ".ini",
    ".py",
    ".js",
    ".ts",
    ".html",
    ".htm",
    ".rtf",
}
_DOC_EXTS = {".pdf", ".xlsx", ".docx"}
SUPPORTED_EXTS = _TEXT_EXTS | _DOC_EXTS


def ext_of(filename: str) -> str:
    name = str(filename or "").lower().rsplit("/", 1)[-1]
    return "." + name.rsplit(".", 1)[-1] if "." in name else ""


def is_extractable(filename: str) -> bool:
    return ext_of(filename) in SUPPORTED_EXTS


def pick_document(msg):
    if msg is None:
        return None
    for source in (msg, getattr(msg, "reply_to_message", None)):
        doc = getattr(source, "document", None) if source else None
        if doc and not (getattr(doc, "mime_type", "") or "").lower().startswith("image/"):
            if is_extractable(getattr(doc, "file_name", "") or ""):
                return doc
    return None


def _extract_text(filename: str, data: bytes) -> str:
    ext = ext_of(filename)
    if ext in _TEXT_EXTS and ext not in (".rtf",):
        return data.decode("utf-8-sig", errors="replace")
    if ext == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise ValueError("PDF terproteksi password.")
        parts = []
        for page in reader.pages[:MAX_PDF_PAGES]:
            text = page.extract_text() or ""
            if text.strip():
                parts.append(text)
        return "\n".join(parts)
    if ext == ".xlsx":
        from openpyxl import load_workbook

        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        try:
            blocks = []
            for ws in wb.worksheets[:MAX_SHEETS]:
                rows = []
                for row in ws.iter_rows(values_only=True):
                    cells = ["" if c is None else str(c) for c in row]
                    if any(cells):
                        rows.append(" | ".join(cells))
                    if len(rows) >= MAX_ROWS_PER_SHEET:
                        break
                if rows:
                    blocks.append(f"Sheet: {ws.title}\n" + "\n".join(rows))
            return "\n\n".join(blocks)
        finally:
            wb.close()
    if ext == ".docx":
        from docx import Document

        doc = Document(io.BytesIO(data))
        parts = [p.text for p in doc.paragraphs if p.text.strip()]
        for table in doc.tables:
            for row in table.rows:
                parts.append(" | ".join(c.text for c in row.cells))
        return "\n".join(parts)
    raise ValueError(f"Format file tidak didukung: {ext or 'tanpa ekstensi'}.")


def extract_from_bytes(filename: str, data: bytes) -> str:
    if not is_extractable(filename):
        raise ValueError(f"Format file tidak didukung: {ext_of(filename) or 'tanpa ekstensi'}.")
    text = _extract_text(filename, data).strip()
    if not text:
        raise ValueError("Isi file kosong atau tidak terbaca.")
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS] + "\n[...isi file terpotong...]"
    return text


def build_block(filename: str, text: str) -> str:
    return f"[Isi file terlampir: {filename}]\n{text}"


async def extract_document(bot, document) -> tuple[str, str]:
    filename = getattr(document, "file_name", "") or "file"
    size = getattr(document, "file_size", None) or 0
    if size > MAX_FILE_BYTES:
        raise ValueError("File terlalu besar (maks 20 MB).")
    tg_file = await bot.get_file(document.file_id)
    raw = await tg_file.download_as_bytearray()
    text = await asyncio.to_thread(extract_from_bytes, filename, bytes(raw))
    log.info("Document extracted | file=%s chars=%s", filename, len(text))
    return filename, text


def inject_block(messages: list[dict], block: str) -> None:
    if not block:
        return
    for item in reversed(messages or []):
        if item.get("role") == "user":
            content = item.get("content")
            if isinstance(content, list):
                content.append({"type": "text", "text": f"\n\n{block}"})
            elif isinstance(content, str):
                item["content"] = content + f"\n\n{block}"
            else:
                item["content"] = block
            return
    messages.append({"role": "user", "content": block})
