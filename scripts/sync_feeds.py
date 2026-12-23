import csv
import hashlib
import io
import json
import os
import re
from datetime import datetime
from pathlib import Path

import requests

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")

REJECT_TYPES = {"STPOD", "STPAD", "SIND", "ADDD", "NEWD", "LTOFD", "FULR"}
PURCHASE_TYPES = {
    "ADD", "NEW", "IPO", "LTIA", "LTIN", "PUR", "PURCHASE", "SIP", "ADDP",
    "PSBF1", "PNBF1", "PSELF1", "P1MCFS", "P1FR", "PNCF", "P23AN", "P45",
    "PNUST", "PNONF", "P11EA", "P6LTVFS",
}
SWITCH_IN_TYPES = {
    "SIN", "STPA", "SWIA", "SWITCH_IN", "STI", "STP_IN",
    "SINBF1", "SINMAF1", "SISELF1", "SI7", "SINMCF1",
}
REDEMPTION_TYPES = {
    "FUL", "RED", "LTOP", "LTOF", "SWD", "REDEMPTION", "SWP",
    "SO5", "SO1", "SO15", "R1", "R15",
}
SWITCH_OUT_TYPES = {"STPO", "SWITCH_OUT", "STO", "STP_OUT"}


def normalize_pan(val: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]", "", str(val or "")).upper()
    return s if re.match(r"^[A-Z]{5}[0-9]{4}[A-Z]$", s) else ""


def parse_float(val: str) -> float:
    s = re.sub(r"[,'\s]", "", str(val or ""))
    try:
        v = float(s)
        return abs(v) if v == v else 0.0
    except ValueError:
        return 0.0


def parse_date_iso(val: str, dayfirst: bool) -> str | None:
    s = str(val or "").strip().strip("'")
    if not s:
        return None
    formats = (
        ["%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d", "%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y"]
        if dayfirst
        else ["%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y", "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"]
    )
    for fmt in formats:
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def map_order_type(txn_type: str, head: str = "", nature: str = "") -> str | None:
    u = str(txn_type or "").strip().strip("'").upper()
    h = str(head or "").strip().strip("'").upper()
    if u in REJECT_TYPES:
        return None
    if u in PURCHASE_TYPES:
        return "PURCHASE"
    if u in SWITCH_IN_TYPES:
        return "SWITCH_IN"
    if u in REDEMPTION_TYPES:
        return "REDEMPTION"
    if u in SWITCH_OUT_TYPES:
        return "SWITCH_OUT"
    if h == "P":
        return "PURCHASE"
    if h == "R":
        return "REDEMPTION"
    n = str(nature or "").upper()
    if "SWITCH" in n and "OUT" in n:
        return "SWITCH_OUT"
    if "SWITCH" in n:
        return "SWITCH_IN"
    if "RED" in n:
        return "REDEMPTION"
    if "PUR" in n or "SIP" in n:
        return "PURCHASE"
    return None


def sha256_short(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def read_csv_rows(path: Path, quotechar: str = '"') -> list[dict[str, str]]:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "latin1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    reader = csv.DictReader(io.StringIO(text), quotechar=quotechar)
    rows = []
    for r in reader:
        cleaned = {
            str(k or "").strip().strip("'").upper(): str(v or "").strip().strip("'")
            for k, v in r.items()
        }
        rows.append(cleaned)
    return rows


def parse_cams_dir(folder: Path) -> list[dict]:
    orders = []
    if not folder.exists():
        return orders
    for p in sorted(folder.glob("*.csv")):
        for r in read_csv_rows(p, quotechar="'"):
            status = (r.get("TRXNSTAT") or "").upper()
            if status and status not in {"Y", "ALLOTTED", "SUCCESS"}:
                continue
            order_type = map_order_type(r.get("TRXNTYPE", ""), "", r.get("TRXN_NATURE", ""))
            order_date = parse_date_iso(r.get("TRADDATE", ""), dayfirst=False)
            if not order_type or not order_date:
                continue
            pan = normalize_pan(r.get("PAN", ""))
            folio = r.get("FOLIO_NO") or ""
            scheme = r.get("SCHEME") or ""
            units = parse_float(r.get("UNITS", "0"))
            amount = parse_float(r.get("AMOUNT", "0"))
            nav = parse_float(r.get("PURPRICE", "0")) or None
            raw_ref = r.get("TRXNNO") or r.get("USRTRXNO") or ""
            sig = f"CAMS|{pan}|{folio}|{order_date}|{order_type}|{scheme}|{units:.4f}|{amount:.2f}|{raw_ref}"
            orders.append({
                "external_ref": f"CAMS:{sha256_short(sig)}",
                "pan": pan or None,
                "source": "CAMS",
                "order_date": order_date,
                "type": order_type,
                "scheme": scheme,
                "isin": None,
                "scheme_code": r.get("PRODCODE") or None,
                "folio_no": folio or None,
                "units": units,
                "nav": nav,
                "amount": amount,
            })
    return orders


def parse_karvy_dir(folder: Path) -> list[dict]:
    orders = []
    if not folder.exists():
        return orders
    for p in sorted(folder.glob("*.csv")):
        for r in read_csv_rows(p, quotechar='"'):
            status = (r.get("TRANSACTION STATUS") or "").upper()
            if status and status not in {"Y", "ALLOTTED", "SUCCESS"}:
                continue
            order_type = map_order_type(
                r.get("TRANSACTION TYPE", ""),
                r.get("TRANSACTION HEAD", ""),
                r.get("TRANSACTION DESCRIPTION", "") or r.get("TRANSACTION NATURE", ""),
            )
            order_date = parse_date_iso(r.get("TRANSACTION DATE", "") or r.get("TRADDATE", ""), dayfirst=True)
            if not order_type or not order_date:
                continue
            pan = normalize_pan(r.get("PAN1", "") or r.get("PAN", ""))
            folio = r.get("FOLIO NUMBER") or r.get("FOLIO_NO") or ""
            scheme = r.get("SCHEME") or r.get("SCHEME NAME") or ""
            units = parse_float(r.get("UNITS", "0"))
            amount = parse_float(r.get("AMOUNT", "0"))
            nav = parse_float(r.get("NAV", "") or r.get("PRICE", "")) or None
            raw_ref = r.get("TRANSACTION ID") or r.get("TRANSACTION NUMBER") or ""
            sig = f"KFIN|{pan}|{folio}|{order_date}|{order_type}|{scheme}|{units:.4f}|{amount:.2f}|{raw_ref}"
            orders.append({
                "external_ref": f"KFIN:{sha256_short(sig)}",
                "pan": pan or None,
                "source": "KFIN",
                "order_date": order_date,
                "type": order_type,
                "scheme": scheme,
                "isin": (r.get("ISIN") or "").upper() or None,
                "scheme_code": r.get("SCHEME CODE") or None,
                "folio_no": folio or None,
                "units": units,
                "nav": nav,
                "amount": amount,
            })
    return orders


def extract_missing_column(resp_text: str) -> str | None:
    m = re.search(r"Could not find the '([^']+)' column", resp_text)
    return m.group(1) if m else None


def upsert_orders_chunk(headers: dict, chunk: list[dict], chunk_idx: int) -> None:
    url = f"{SUPABASE_URL}/rest/v1/orders?on_conflict=external_ref"
    payload = [dict(row) for row in chunk]
    dropped = []

    for _ in range(10):
        r = requests.post(url, headers=headers, data=json.dumps(payload), timeout=60)
        if r.ok:
            return
        missing_col = extract_missing_column(r.text)
        if r.status_code == 400 and missing_col and any(missing_col in row for row in payload):
            dropped.append(missing_col)
            payload = [{k: v for k, v in row.items() if k != missing_col} for row in payload]
            continue
        sample = json.dumps(payload[0])[:600] if payload else "{}"
        raise RuntimeError(
            f"SUPABASE_400 chunk {chunk_idx} dropped={dropped}: {r.status_code} {r.text} | sample={sample}"
        )

    raise RuntimeError(f"SUPABASE_400 chunk {chunk_idx}: too many missing columns {dropped}")


def main() -> None:
    if not SUPABASE_URL or not SERVICE_ROLE_KEY:
        raise RuntimeError("Missing SUPABASE_URL or SUPABASE_SERVICE_ROLE_KEY")

    headers = {
        "apikey": SERVICE_ROLE_KEY,
        "Authorization": f"Bearer {SERVICE_ROLE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates,return=minimal",
    }

    resp = requests.get(f"{SUPABASE_URL}/rest/v1/clients?select=id,pan", headers=headers, timeout=30)
    resp.raise_for_status()
    pan_to_client = {
        normalize_pan(c.get("pan")): c["id"]
        for c in resp.json()
        if normalize_pan(c.get("pan"))
    }

    cams_orders = parse_cams_dir(Path("rta-feeds/cams"))
    karvy_orders = parse_karvy_dir(Path("rta-feeds/karvy"))
    all_orders = cams_orders + karvy_orders

    deduped = {}
    quarantine = []
    for o in all_orders:
        client_id = pan_to_client.get(o["pan"] or "")
        if not client_id:
            quarantine.append({**o, "status": "UNMATCHED_PAN"})
            continue
        deduped[o["external_ref"]] = {**o, "client_id": client_id}

    valid_rows = list(deduped.values())
    chunk_size = 50
    upserted = 0
    for idx, i in enumerate(range(0, len(valid_rows), chunk_size), start=1):
        chunk = valid_rows[i : i + chunk_size]
        upsert_orders_chunk(headers, chunk, idx)
        upserted += len(chunk)

    q_inserted = 0
    for i in range(0, len(quarantine), chunk_size):
        chunk = quarantine[i : i + chunk_size]
        r = requests.post(
            f"{SUPABASE_URL}/rest/v1/feed_quarantine_orders",
            headers={k: v for k, v in headers.items() if k != "Prefer"},
            data=json.dumps(chunk),
            timeout=60,
        )
        if r.ok:
            q_inserted += len(chunk)

    print(f"CAMS={len(cams_orders)} KARVY={len(karvy_orders)} UPSERTED={upserted} QUARANTINE={q_inserted}")


if __name__ == "__main__":
    main()
