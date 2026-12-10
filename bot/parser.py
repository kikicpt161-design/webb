import ast
import json
import re


def parse_stock_input(raw_text: str, stock_format: str = "auto") -> tuple[list[dict], list[str]]:
    items: list[dict] = []
    errors: list[str] = []

    text = raw_text.strip()
    if not text:
        return [], ["Input stok kosong."]

    mode = stock_format
    if mode == "auto":
        if re.search(r"(?im)^(email|password|akses)\s*:", text):
            mode = "key_value"
        else:
            mode = "pipe_only"

    if mode == "pipe_only":
        for idx, raw_line in enumerate(text.splitlines(), start=1):
            line = raw_line.strip()
            if not line:
                continue
            if "|" not in line:
                errors.append(f"Baris {idx}: wajib menggunakan pemisah '|'.")
                continue
            parts = [p.strip() for p in line.split("|")]
            items.append({
                "raw_data": line,
                "parsed": {
                    "type": "pipe",
                    "parts": parts,
                    "raw": line,
                },
            })

    elif mode == "key_value":
        blocks = [b.strip() for b in re.split(r"\n\s*\n", text) if b.strip()]
        for b_idx, block in enumerate(blocks, start=1):
            entry: dict[str, str] = {}
            for line in block.splitlines():
                if ":" not in line:
                    continue
                k, v = line.split(":", 1)
                key = k.strip().lower()
                val = v.strip()
                if key in {"email", "password", "akses"} and val:
                    entry[key] = val

            if "email" in entry and "password" in entry:
                items.append({
                    "raw_data": block,
                    "parsed": {
                        "type": "key_value",
                        "email": entry["email"],
                        "password": entry["password"],
                        "akses": entry.get("akses", "-"),
                    },
                })
            else:
                errors.append(f"Blok {b_idx}: wajib memiliki 'email :' dan 'password :'.")

    return items, errors


def format_delivery_for_telegram(parsed_item: dict, delivery_label: str = "") -> str:
    if parsed_item.get("type") == "key_value":
        return (
            f"• Email : {parsed_item.get('email', '-')}\n"
            f"• Password : {parsed_item.get('password', '-')}\n"
            f"• Akses : {parsed_item.get('akses', '-')}"
        )

    parts = parsed_item.get("parts", [])
    if delivery_label:
        labels = [lbl.strip() for lbl in delivery_label.split("|") if lbl.strip()]
        if len(labels) == len(parts):
            return "\n".join(f"• {lbl} : {val}" for lbl, val in zip(labels, parts))

    return f"• Data Akun : {parsed_item.get('raw', '')}"


def _clean_field_token(token: str) -> str:
    s = (token or "").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in {"'", '"'}:
        s = s[1:-1].strip()
    return s


def _try_parse_dict_string(raw_line: str) -> list[tuple[str, str]] | None:
    s = (raw_line or "").strip()
    if not (s.startswith("{") and s.endswith("}")):
        return None
    parsed_obj = None
    try:
        parsed_obj = json.loads(s)
    except Exception:
        try:
            parsed_obj = ast.literal_eval(s)
        except Exception:
            parsed_obj = None

    if isinstance(parsed_obj, dict):
        pairs: list[tuple[str, str]] = []
        for k, v in parsed_obj.items():
            key_s = _clean_field_token(str(k))
            val_s = _clean_field_token(str(v))
            if key_s.lower().startswith("field_") and not val_s:
                continue
            if key_s == val_s:
                continue
            if val_s:
                pairs.append((key_s, val_s))
        if pairs:
            return pairs
    return None


def _extract_stock_pairs(raw_line: str, delivery_label: str = "") -> list[tuple[str, str]]:
    s = (raw_line or "").strip()
    if not s:
        return []

    dict_pairs = _try_parse_dict_string(s)
    if dict_pairs:
        labels = [lbl.strip() for lbl in (delivery_label or "").split("|") if lbl.strip()]
        out: list[tuple[str, str]] = []
        for idx, (k, v) in enumerate(dict_pairs):
            if idx < len(labels):
                col = labels[idx]
            elif re.fullmatch(r"field_\d+", k, flags=re.IGNORECASE):
                col = f"Field {idx + 1}"
            else:
                col = k
            out.append((col, v))
        return out

    if "|" in s:
        parts = [_clean_field_token(p) for p in s.split("|") if _clean_field_token(p)]
    else:
        protected = re.sub(r"(https?)://", lambda m: f"{m.group(1)}__PROTO__", s)
        if ":" in protected:
            parts = [
                _clean_field_token(p.replace("__PROTO__", "://"))
                for p in protected.split(":")
                if _clean_field_token(p.replace("__PROTO__", "://"))
            ]
        else:
            parts = [_clean_field_token(s)]

    if not parts:
        return []

    labels = [lbl.strip() for lbl in (delivery_label or "").split("|") if lbl.strip()]
    if len(parts) >= 2:
        return [
            (labels[i] if i < len(labels) else f"Field {i + 1}", val)
            for i, val in enumerate(parts)
        ]
    return [("Data Akun", parts[0])]


def parse_stock_flexible(raw_text: str, stock_format: str = "auto") -> tuple[list[dict], list[str]]:
    items: list[dict] = []
    errors: list[str] = []
    seen_lines: set[str] = set()

    for line_no, raw_line in enumerate((raw_text or "").splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue

        pairs = _extract_stock_pairs(line)
        if pairs and len(pairs) >= 2:
            parts = [val for _, val in pairs if val]
            normalized_raw = "|".join(parts)
            if normalized_raw in seen_lines or line in seen_lines:
                continue
            seen_lines.add(normalized_raw)
            seen_lines.add(line)
            parsed_dict = {f"field_{i + 1}": val for i, val in enumerate(parts)}
            if len(parts) == 2:
                parsed_dict["part_1"] = parts[0]
                parsed_dict["part_2"] = parts[1]
            items.append({
                "raw_data": normalized_raw,
                "parsed": parsed_dict,
            })
        else:
            if line in seen_lines:
                continue
            seen_lines.add(line)
            sub_items, sub_errs = parse_stock_input(line, stock_format=stock_format)
            if sub_items:
                for si in sub_items:
                    items.append(si)
            else:
                clean_line = _clean_field_token(line)
                items.append({
                    "raw_data": clean_line,
                    "parsed": {"value": clean_line},
                })
                if sub_errs:
                    errors.append(f"Baris {line_no}: {sub_errs[0]}")

    return items, errors
