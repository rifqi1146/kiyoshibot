import re


def _title_with_commands(title: str, content: str) -> str:
    cmds: list[str] = []
    for m in re.findall(r"(/[\w]+)", content):
        c = m.lower()
        if c not in cmds:
            cmds.append(c)
        if len(cmds) >= 6:
            break
    return f"{title} {' '.join(cmds)}" if cmds else title


def chunk_markdown(doc_id: str, title: str, text: str, max_chunk_chars: int = 600) -> list[dict]:
    lines = text.splitlines()
    sections = []
    current_title = title
    current_lines = []

    for line in lines:
        stripped = line.strip()
        if stripped.startswith(("# ", "## ", "### ")):
            if current_lines:
                chunk_text = "\n".join(current_lines).strip()
                if chunk_text:
                    sections.append((current_title, chunk_text))
                current_lines = []
            header_name = re.sub(r"^#+\s*", "", stripped).strip()
            current_title = f"{title} - {header_name}" if title != header_name else header_name
        else:
            current_lines.append(line)

    if current_lines:
        chunk_text = "\n".join(current_lines).strip()
        if chunk_text:
            sections.append((current_title, chunk_text))

    chunks = []
    for idx, (sec_title, content) in enumerate(sections):
        if len(content) <= max_chunk_chars:
            chunks.append({
                "id": f"{doc_id}_{idx}",
                "title": _title_with_commands(sec_title, content),
                "content": content,
            })
        else:
            units: list[str] = []
            for line in content.splitlines():
                if re.match(r"\s*[-*]\s+", line) and units:
                    units.append(line)
                elif units:
                    units[-1] += "\n" + line
                else:
                    units.append(line)
            buf: list[str] = []
            sub_idx = 0
            for unit in units:
                unit = unit.strip()
                if not unit:
                    continue
                if buf and sum(len(x) for x in buf) + len(unit) > max_chunk_chars:
                    joined = "\n".join(buf).strip()
                    chunks.append({
                        "id": f"{doc_id}_{idx}_{sub_idx}",
                        "title": _title_with_commands(sec_title, joined),
                        "content": joined,
                    })
                    sub_idx += 1
                    buf = []
                buf.append(unit)
            if buf:
                joined = "\n".join(buf).strip()
                chunks.append({
                    "id": f"{doc_id}_{idx}_{sub_idx}",
                    "title": _title_with_commands(sec_title, joined),
                    "content": joined,
                })

    return chunks


def chunk_text(text: str, max_size: int = 500) -> list[str]:
    chunks = []
    buf = ""
    for line in text.splitlines():
        if len(buf) + len(line) > max_size:
            if buf.strip():
                chunks.append(buf.strip())
            buf = ""
        buf += line + "\n"
    if buf.strip():
        chunks.append(buf.strip())
    return chunks
