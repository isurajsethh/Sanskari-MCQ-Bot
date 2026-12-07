import io
import json
import re
from typing import Any, Dict, List


OPTION_LABELS = ["A", "B", "C", "D"]


def _clean_line(line: str) -> str:
    return re.sub(r"\s+", " ", (line or "").strip())


def _option_index_from_token(tok: str) -> int:
    t = (tok or "").strip().upper()
    mapping = {
        "A": 0, "1": 0, "क": 0, "(A)": 0, "A)": 0, "A.": 0, "(क)": 0, "क)": 0, "क.": 0,
        "B": 1, "2": 1, "ख": 1, "(B)": 1, "B)": 1, "B.": 1, "(ख)": 1, "ख)": 1, "ख.": 1,
        "C": 2, "3": 2, "ग": 2, "(C)": 2, "C)": 2, "C.": 2, "(ग)": 2, "ग)": 2, "ग.": 2,
        "D": 3, "4": 3, "घ": 3, "(D)": 3, "D)": 3, "D.": 3, "(घ)": 3, "घ)": 3, "घ.": 3,
    }
    return mapping.get(t, -1)


def parse_txt_content(text: str) -> List[Dict[str, Any]]:
    if not text or not text.strip():
        return []

    raw_lines = [ln.rstrip("\r") for ln in text.splitlines()]
    questions: List[Dict[str, Any]] = []

    q_text = ""
    opts: List[str] = []
    correct_idx = -1
    explanation = ""

    def flush() -> None:
        nonlocal q_text, opts, correct_idx, explanation
        q_clean = _clean_line(q_text)
        clean_opts = [_clean_line(o) for o in opts if _clean_line(o)][:4]
        if q_clean and len(clean_opts) >= 2:
            while len(clean_opts) < 4:
                clean_opts.append(f"विकल्प {len(clean_opts) + 1}")
            ans_final = correct_idx if 0 <= correct_idx < len(clean_opts) else 0
            questions.append(
                {
                    "question": q_clean,
                    "options": clean_opts[:4],
                    "correct_index": ans_final,
                    "explanation": _clean_line(explanation),
                }
            )
        q_text = ""
        opts = []
        correct_idx = -1
        explanation = ""

    opt_re = re.compile(
        r"^(?:[\(\[]?\s*(?:[A-Da-d1-4]|[क-घ])\s*[\)\].:-])\s*(.+)$"
    )
    ans_re = re.compile(
        r"^(?:ans(?:wer)?|उत्तर|सही\s*उत्तर|correct(?:\s*option)?)\s*[:=\-–—]\s*(.+)$",
        re.IGNORECASE,
    )
    exp_re = re.compile(
        r"^(?:exp(?:lanation)?|व्याख्या|नोट|hint)\s*[:=\-–—]\s*(.+)$",
        re.IGNORECASE,
    )
    q_start_re = re.compile(
        r"^(?:q(?:uestion)?\s*\d+\s*[:.)-]?|\d+\s*[\).:-]|प्रश्न\s*\d+\s*[:.)-]?|प्र\.\s*\d+\s*[:.)-]?|प्र\s*\d+\s*[:.)-]?|Q\.\s*\d+\s*[:.)-]?)\s*(.+)$",
        re.IGNORECASE,
    )

    for raw in raw_lines:
        line = _clean_line(raw)
        if not line:
            if q_text and len(opts) >= 4 and correct_idx >= 0:
                flush()
            continue

        if set(line) <= {"=", "-", "_", "*", "~", "•"} and len(line) >= 3:
            continue

        m_ans = ans_re.match(line)
        if m_ans:
            ans_val = _clean_line(m_ans.group(1))
            idx = _option_index_from_token(ans_val)
            if idx < 0 and ans_val:
                first_tok = re.split(r"[\s\)\].:-]+", ans_val, maxsplit=1)[0]
                idx = _option_index_from_token(first_tok)
            if idx < 0 and opts:
                low_ans = ans_val.lower()
                for i, o in enumerate(opts):
                    if low_ans in o.lower() or o.lower() in low_ans:
                        idx = i
                        break
            correct_idx = idx if idx >= 0 else 0
            continue

        m_exp = exp_re.match(line)
        if m_exp:
            explanation = (explanation + " " + m_exp.group(1)).strip()
            continue

        m_opt = opt_re.match(line)
        if m_opt:
            tok_match = re.match(r"^[\(\[]?\s*([A-Da-d1-4]|[क-घ])\s*[\)\].:-]", line)
            if tok_match:
                opt_idx = _option_index_from_token(tok_match.group(1))
                if opt_idx == 0 and len(opts) >= 4 and q_text:
                    flush()
            opts.append(m_opt.group(1))
            continue

        m_q = q_start_re.match(line)
        if m_q:
            if len(opts) >= 2 or correct_idx >= 0:
                flush()
                q_text = m_q.group(1)
                continue
            elif not q_text:
                q_text = m_q.group(1)
                continue

        if not opts:
            q_text = (q_text + " " + line).strip() if q_text else line
        elif correct_idx < 0:
            opts[-1] = (opts[-1] + " " + line).strip()
        else:
            explanation = (explanation + " " + line).strip()

    flush()
    return questions


def parse_json_content(raw_str: str) -> List[Dict[str, Any]]:
    data = json.loads(raw_str)
    items = data.get("questions", data) if isinstance(data, dict) else data
    if not isinstance(items, list):
        return []
    out: List[Dict[str, Any]] = []
    for row in items:
        if not isinstance(row, dict):
            continue
        q_str = _clean_line(str(row.get("question") or row.get("q") or ""))
        raw_opts = row.get("options") or []
        if isinstance(raw_opts, dict):
            clean_opts = [_clean_line(str(v)) for _, v in list(raw_opts.items())[:4]]
        elif isinstance(raw_opts, list):
            clean_opts = [_clean_line(str(v)) for v in raw_opts[:4]]
        else:
            clean_opts = []
        if not q_str or len(clean_opts) < 2:
            continue
        while len(clean_opts) < 4:
            clean_opts.append(f"विकल्प {len(clean_opts) + 1}")

        ans_raw = row.get("correct_index")
        if ans_raw is None:
            ans_raw = row.get("answer", row.get("ans", 0))
        if isinstance(ans_raw, int):
            c_idx = ans_raw if 0 <= ans_raw < 4 else 0
        else:
            c_idx = _option_index_from_token(str(ans_raw))
            if c_idx < 0:
                c_idx = 0

        out.append(
            {
                "question": q_str,
                "options": clean_opts[:4],
                "correct_index": c_idx,
                "explanation": _clean_line(str(row.get("explanation") or "")),
            }
        )
    return out


def _extract_pdf_text(data: bytes) -> str:
    try:
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(data))
        return "\n".join((page.extract_text() or "") for page in reader.pages)
    except Exception:
        pass
    try:
        import fitz
        doc = fitz.open(stream=data, filetype="pdf")
        txt = "\n".join(page.get_text("text") for page in doc)
        doc.close()
        return txt
    except Exception:
        pass
    return data.decode("utf-8", errors="ignore")


def parse_quiz_bytes(filename: str, data: bytes) -> List[Dict[str, Any]]:
    if not data:
        return []
    name_low = (filename or "").lower()
    if name_low.endswith(".pdf") or data[:5] == b"%PDF-":
        pdf_txt = _extract_pdf_text(data)
        return parse_txt_content(pdf_txt)
    text = data.decode("utf-8", errors="ignore")
    if name_low.endswith(".json") or text.lstrip().startswith(("{", "[")):
        try:
            qs = parse_json_content(text)
            if qs:
                return qs
        except Exception:
            pass
    return parse_txt_content(text)


def questions_to_json_str(questions: List[Dict[str, Any]]) -> str:
    return json.dumps({"questions": questions}, ensure_ascii=False, indent=2)


def questions_to_txt_str(questions: List[Dict[str, Any]]) -> str:
    blocks: List[str] = []
    for i, q in enumerate(questions, start=1):
        opts = q.get("options", [])
        c_idx = int(q.get("correct_index", 0))
        ans_label = OPTION_LABELS[c_idx] if 0 <= c_idx < len(OPTION_LABELS) else "A"
        lines = [
            f"Q{i}. {q.get('question', '')}",
            f"A) {opts[0] if len(opts) > 0 else ''}",
            f"B) {opts[1] if len(opts) > 1 else ''}",
            f"C) {opts[2] if len(opts) > 2 else ''}",
            f"D) {opts[3] if len(opts) > 3 else ''}",
            f"Answer: {ans_label}",
        ]
        if q.get("explanation"):
            lines.append(f"Explanation: {q['explanation']}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)
