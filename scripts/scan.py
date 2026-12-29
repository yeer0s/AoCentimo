"""Document discovery scan — read-only inventory of the household's document folder.

Usage:
    python scripts/scan.py <documents-folder>                     # print inventory report
    python scripts/scan.py <documents-folder> --out <dossier-dir> # also write document-inventory.md/.json there

STRICTLY READ-ONLY on the scanned folder: never moves, renames, modifies, or deletes a
user file. "Sorting" is a categorized REPORT (the assistant and user decide any moves).
Writes only the two inventory files, and only into the --out folder the user designates
(normally the handoff dossier folder). Plain Python stdlib; no network, no subprocess,
no environment access. The inventory lists real filenames (the user's own data, destined
for their own dossier); the skill's no-PII rule governs MEMORY.md, not this deliverable.
"""
import argparse, datetime, hashlib, json, os, re, sys, unicodedata

EXT_CLASS = {
    ".pdf": "pdf", ".jpg": "image", ".jpeg": "image", ".png": "image", ".heic": "image",
    ".csv": "csv", ".xlsx": "spreadsheet", ".xls": "spreadsheet",
    ".txt": "text", ".md": "text", ".eml": "email", ".msg": "email",
}

# filename heuristics -> suggested dossier category (PT document-naming reality). Keys are
# regexes matched on WHOLE words of the split, lowercase, accent-free name (see classify).
CATEGORY_PATTERNS = [
    (("vencimentos?", "recibos? venc", "salarios?", "payslips?", "folha", "folhaferias", "folhajaneiro"),"payslip (Anexo A support)"),
    (("recibos? verdes?", "rv", "atos? isolados?"), "recibos verdes (Anexo B support)"),
    (("efaturas?", "consulta faturas"), "e-Fatura export"),
    (("rendas?", "arrendamentos?", "arrendatario", "landlord"), "rent (78-E support)"),
    (("farmacias?", "clinicas?", "hospital(?:ar)?", "hospitais", "medic(?:[oa]s?|al|acao|amentos?|ina)",
      "medicodefamilia", "saude", "receitas?", "receitaeletronica"), "health (78-C support)"),
    (("propinas?", "escolas?", "escolar(?:es)?", "universidades?", "colegios?", "creches?",
      "explica(?:cao|coes|dor|dora)"), "education (78-D support)"),
    (("ppr",), "PPR statement"),
    (("donativos?", "mecenato", "donations?"), "donation receipt"),
    (("juros", "irs bancario", "declaracao fiscal", "extrato anual", "annual statement"), "bank/broker annual statement"),
    (("extratos?", "statements?", "movimentos"), "bank statement / movements"),
    (("modelo 3", r"irs 20\d+"), "prior Modelo 3 / IRS document"),
    (("lar", "lares", "larsantamaria", "apoio domiciliario"), "nursing home (art. 84 support)"),
    # "pensao" alone is ambiguous (a pension is income): alimony needs "alimentos" or "alimenticia"
    (("alimentos", "pensao alimenticia", "pensoes alimenticias"), "alimony (83-A support)"),
    (("seguros?", "seguradoras?", "apolices?", "premios?", "premioanual", "premiovida"), "insurance (annual-bill / possible deduction)"),
]

# Names written without separators (recibovencimento202501.pdf), tried only when no whole
# word matched. Searched INSIDE words, so each key is one that ordinary words do not contain:
# no bare renda (merenda), lar (escolar, dolar) or medic (medicao). Second field: how the
# category above starts.
_MONTH = "jan|fev|mar|abr|mai|jun|jul|ago|set|out|nov|dez"
JOINED_PATTERNS = [
    (r"(?<!con)vencimento|recibos?venc|salario|payslip|folhapagamento|folhas?salaria(?:l|is)", "payslip"),
    (r"recibos?verdes?|\batos?isolados?", "recibos verdes"),
    (r"\befatura(?!cao)|consultas?faturas?", "e-Fatura"),
    (r"(?:recibos?|contratos?|faturas?|comprovativos?|pagamentos?|transferencias?)(?:d[ae])?rendas?"
     r"|\brendas?(?:d[ae])?(?:casa|habitacao|apartamento|mensal|" + _MONTH + r")"
     r"|arrendamento|landlord", "rent"),
    (r"farmacia|clinica|hospital(?!i[dt])|medic[oa]s?\b|medic[oa]s?dentista|medicament|medicina"
     r"|medicacao|saude", "health"),
    (r"propina|(?<!d)escola|universidade|colegio|creche|explicador|explicacoes", "education"),
    (r"\bppr|ppr\b", "PPR"),
    (r"donativo|mecenato|donation", "donation"),
    (r"(?<!per)juros|irsbancario|declaracaofiscal|extratoanual|annualstatement", "bank/broker"),
    (r"extrato|(?:bank|account|card)statement|movimentos", "bank statement"),
    (r"modelo 3\b|(?:declaracao|comprovativo|entrega|liquidacao)(?:d[ae])?irs 20\d+", "prior Modelo 3"),
    (r"\blar(?:es)?(?:de|da)?(?:idosos?|residencial)|(?:mensalidade|recibos?|faturas?)lar(?:es)?\b"
     r"|apoiodomiciliario", "nursing home"),
    (r"pens(?:ao|oes)(?:d[ae])?alimentos", "alimony"),
    (r"(?<!in)seguro(?!social)|seguradora|apolice", "insurance"),
]

def classify(name):
    plain = "".join(c for c in unicodedata.normalize("NFKD", name) if not unicodedata.combining(c))
    plain = re.sub(r"(?i)(?<![a-z])e-?fatura", "efatura", plain)
    # split at separators, digits and camelCase: ReciboRenda2025 -> recibo renda 2025
    words = " ".join(re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", plain)).lower()
    for keys, cat in CATEGORY_PATTERNS:
        if re.search(r"\b(?:%s)\b" % "|".join(keys), words):
            return cat
    for joined, start in JOINED_PATTERNS:
        if re.search(joined, words):
            return next(cat for _, cat in CATEGORY_PATTERNS if cat.startswith(start))
    return "unclassified (assistant to review)"

def modified_date(path):
    """ISO date of the file's mtime; "unknown" when the stored time is not a valid date."""
    try:
        return datetime.date.fromtimestamp(os.path.getmtime(path)).isoformat()
    except (OSError, OverflowError, ValueError):
        return "unknown"

def scan(folder):
    rows, errors = [], []
    for root, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for f in files:
            p = os.path.join(root, f)
            rel = os.path.relpath(p, folder)
            try:
                size = os.path.getsize(p)
                h = hashlib.sha256()
                with open(p, "rb") as fh:
                    for chunk in iter(lambda: fh.read(1 << 20), b""):
                        h.update(chunk)
                rows.append({
                    "file": rel.replace(os.sep, "/"),
                    "sha256_16": h.hexdigest()[:16],
                    "size": size,
                    "modified": modified_date(p),
                    "type": EXT_CLASS.get(os.path.splitext(f)[1].lower(), "other"),
                    "suggested_category": classify(f),
                    "flags": (["zero-byte"] if size == 0 else []),
                })
            except OSError as e:
                errors.append(rel + ": unreadable (" + type(e).__name__ + ")")
    # duplicate detection by content hash
    by_hash = {}
    for r in rows:
        by_hash.setdefault(r["sha256_16"], []).append(r)
    for h, group in by_hash.items():
        if len(group) > 1 and group[0]["size"] > 0:
            for r in group:
                r["flags"].append("duplicate-content x" + str(len(group)))
    return rows, errors

def report_md(folder, rows, errors):
    lines = ["# Document inventory — " + folder,
             "", "_Scanned " + datetime.date.today().isoformat() +
             " (read-only; no files were moved or modified). Categories are SUGGESTIONS "
             "for the assistant and user to confirm — not decisions._", ""]
    by_cat = {}
    for r in rows:
        by_cat.setdefault(r["suggested_category"], []).append(r)
    lines.append("| Suggested category | File | Type | Modified | Size | Flags |")
    lines.append("|---|---|---|---|---|---|")
    for cat in sorted(by_cat):
        for r in sorted(by_cat[cat], key=lambda x: x["file"]):
            lines.append("| " + cat + " | " + r["file"] + " | " + r["type"] + " | " +
                         r["modified"] + " | " + str(r["size"]) + " | " +
                         (", ".join(r["flags"]) or "—") + " |")
    dupes = sum(1 for r in rows if any(f.startswith("duplicate") for f in r["flags"]))
    unclass = sum(1 for r in rows if r["suggested_category"].startswith("unclassified"))
    lines += ["", "**Totals:** " + str(len(rows)) + " files · " + str(dupes) +
              " in duplicate groups · " + str(unclass) + " unclassified · " +
              str(len(errors)) + " unreadable"]
    if errors:
        lines += ["", "## Unreadable"] + ["- " + e for e in errors]
    lines += ["", "_Scanned-image and PDF contents are NOT extracted by this script. Text "
              "extraction happens in the assistant session (or via a user-installed OCR "
              "tool such as ocrmypdf/tesseract for scans) — this inventory is the map, "
              "not the reading._"]
    return "\n".join(lines) + "\n"

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("folder")
    ap.add_argument("--out", metavar="DOSSIER_DIR")
    a = ap.parse_args()
    if not os.path.isdir(a.folder):
        print("FAIL  not a folder: " + a.folder); sys.exit(2)
    rows, errors = scan(a.folder)
    md = report_md(a.folder, rows, errors)
    if a.out:
        os.makedirs(a.out, exist_ok=True)
        with open(os.path.join(a.out, "document-inventory.json"), "w", encoding="utf-8") as f:
            json.dump({"scanned": datetime.date.today().isoformat(), "root": a.folder,
                       "files": rows, "unreadable": errors}, f, ensure_ascii=False, indent=1)
        with open(os.path.join(a.out, "document-inventory.md"), "w", encoding="utf-8") as f:
            f.write(md)
        print("OK    inventory written to " + a.out + " (" + str(len(rows)) + " files, read-only scan)")
    else:
        print(md)
    sys.exit(0)

if __name__ == "__main__":
    main()
