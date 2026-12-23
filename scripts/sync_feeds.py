import csv
import glob
import hashlib
import imaplib
import io
import email
import os
import re
import zipfile
from datetime import datetime
from typing import Dict, List, Optional, Tuple

import pandas as pd
import requests

try:
    import pyzipper  # type: ignore
except ImportError:
    pyzipper = None


REJECT_KFIN_TYPES = {"STPOD", "STPAD", "SIND", "ADDD", "NEWD", "LTOFD", "FULR"}
INFLOW_TYPES = {"PURCHASE", "SWITCH_IN", "STP_IN"}
OUTFLOW_TYPES = {"REDEMPTION", "SWITCH_OUT", "STP_OUT", "SWP_OUT"}


def env_str(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def normalize_pan(val: Optional[str]) -> str:
    if not val:
        return ""
    s = re.sub(r"[^A-Za-z0-9]", "", str(val).strip().strip("'")).upper()
    return s if re.match(r"^[A-Z]{5}[0-9]{4}[A-Z]$", s) else ""


def normalize_scheme_name(name: Optional[str]) -> str:
    if not name:
        return ""
    s = str(name).strip().strip("'").lower()
    s = re.sub(r"\(formerly known as[^)]*\)", " ", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def parse_rta_date(val: Optional[str], rta: str = "CAMS") -> Optional[str]:
    if val is None:
        return None
    s = str(val).strip().strip("'").split(" ")[0]
    if not s:
        return None
    s = re.sub(r"[-.]", "/", s)
    parts = s.split("/")
    if len(parts) != 3:
        return None
    try:
        a, b, c = int(parts[0]), int(parts[1]), int(parts[2])
    except ValueError:
        return None
    if c < 100:
        c += 2000

    if a > 12 and b <= 12:
        day, month = a, b
    elif b > 12 and a <= 12:
        month, day = a, b
    else:
        if (rta or "").upper() == "KFIN":
            day, month = a, b
        else:
            month, day = a, b

    try:
        return datetime(c, month, day).strftime("%Y-%m-%d")
    except ValueError:
        return None


def parse_num(val: Optional[str]) -> float:
    if val is None:
        return 0.0
    s = re.sub(r"[,'\s₹]", "", str(val).strip())
    if not s or s in {"-", "NA", "N/A", "None", "null"}:
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def map_cams_type(trxn_type: str) -> Optional[str]:
    t = (trxn_type or "").strip().strip("'").upper()
    if t.startswith("P") or t.startswith("SI") or t.startswith("TI"):
        return "PURCHASE" if t.startswith("P") else "SWITCH_IN"
    if t.startswith("R") or t.startswith("SWP"):
        return "REDEMPTION"
    if t.startswith("SO") or t.startswith("TO"):
        return "SWITCH_OUT"
    return None


def map_kfin_type(trxn_type: str, trxn_nature: str = "") -> Optional[str]:
    t = (trxn_type or "").strip().strip("'").upper()
    if t in REJECT_KFIN_TYPES:
        return None
    if t in {"P", "PUR", "PURCHASE", "NFO", "SIP", "ADDP"}:
        return "PURCHASE"
    if t in {"R", "RED", "REDEMPTION", "SWP"}:
        return "REDEMPTION"
    if t in {"SI", "SWITCH_IN", "STI", "STP_IN"}:
        return "SWITCH_IN"
    if t in {"SO", "SWITCH_OUT", "STO", "STP_OUT"}:
        return "SWITCH_OUT"
    nat = (trxn_nature or "").strip().upper()
    if "SWITCH" in nat and "OUT" in nat:
        return "SWITCH_OUT"
    if "SWITCH" in nat:
        return "SWITCH_IN"
    if "RED" in nat:
        return "REDEMPTION"
    if "PUR" in nat or "SIP" in nat:
        return "PURCHASE"
    return None


def extract_csvs_from_zip(raw_bytes: bytes, passwords: List[str], label: str) -> List[Tuple[str, bytes]]:
    out: List[Tuple[str, bytes]] = []
    pw_list = [p for p in passwords if p]

    # Try standard zipfile first (unencrypted or PKZIP)
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            for info in zf.infolist():
                if info.is_dir() or not info.filename.lower().endswith(".csv"):
                    continue
                try:
                    data = zf.read(info.filename)
                    out.append((info.filename, data))
                except RuntimeError:
                    for pw in pw_list:
                        try:
                            data = zf.read(info.filename, pwd=pw.encode("utf-8"))
                            out.append((info.filename, data))
                            break
                        except Exception:
                            continue
        if out:
            return out
    except Exception:
        pass

    # Try pyzipper for AES-256 encrypted ZIPs
    if pyzipper is not None:
        for pw in [""] + pw_list:
            try:
                with pyzipper.AESZipFile(io.BytesIO(raw_bytes)) as zf:
                    if pw:
                        zf.setpassword(pw.encode("utf-8"))
                    for info in zf.infolist():
                        if info.is_dir() or not info.filename.lower().endswith(".csv"):
                            continue
                        out.append((info.filename, zf.read(info.filename)))
                if out:
                    return out
            except Exception:
                continue

    print(f"[WARN] ZIP decrypt failed: {label}")
    return out


def fetch_imap_csvs(since_date: str, passwords: List[str]) -> List[Tuple[str, str, bytes]]:
    host = env_str("IMAP_HOST", "imap.gmail.com")
    user = env_str("GMAIL_IMAP_USER")
    app_pw = env_str("GMAIL_IMAP_APP_PASSWORD")
    if not user or not app_pw:
        print("[WARN] IMAP credentials missing; skipping IMAP fetch")
        return []

    items: List[Tuple[str, str, bytes]] = []
    mail = imaplib.IMAP4_SSL(host)
    try:
        mail.login(user, app_pw)
        mail.select("INBOX")
        criteria = f'(SINCE "{since_date}")'
        typ, data = mail.search(None, criteria)
        if typ != "OK":
            return items
        msg_ids = (data[0] or b"").split()
        for mid in msg_ids:
            typ, msg_data = mail.fetch(mid, "(RFC822)")
            if typ != "OK" or not msg_data:
                continue
            raw_email = msg_data[0][1]
            if not isinstance(raw_email, (bytes, bytearray)):
                continue
            msg = email.message_from_bytes(raw_email)
            sender = (msg.get("From") or "").lower()
            rta = "KFIN" if "kfintech" in sender or "karvy" in sender else "CAMS"
            for part in msg.walk():
                fname = part.get_filename()
                if not fname:
                    continue
                low = fname.lower()
                payload = part.get_payload(decode=True)
                if not payload:
                    continue
                if low.endswith(".csv"):
                    items.append((rta, fname, payload))
                elif low.endswith(".zip"):
                    for inner_name, inner_bytes in extract_csvs_from_zip(payload, passwords, fname):
                        items.append((rta, f"{fname}:{inner_name}", inner_bytes))
    finally:
        try:
            mail.logout()
        except Exception:
            pass
    return items


def fetch_local_drop_csvs() -> List[Tuple[str, str, bytes]]:
    drop_dir = env_str("KFIN_DROP_DIR", "data/feeds/kfin")
    if not os.path.isdir(drop_dir):
        return []
    items: List[Tuple[str, str, bytes]] = []
    for path in sorted(glob.glob(os.path.join(drop_dir, "*.csv"))):
        with open(path, "rb") as f:
            items.append(("KFIN", os.path.basename(path), f.read()))
    return items


def load_clients_map(sb_url: str, sb_key: str) -> Dict[str, str]:
    headers = {"apikey": sb_key, "Authorization": f"Bearer {sb_key}"}
    resp = requests.get(f"{sb_url}/rest/v1/clients?select=id,pan", headers=headers, timeout=30)
    resp.raise_for_status()
    pan_to_id: Dict[str, str] = {}
    for row in resp.json():
        p = normalize_pan(row.get("pan"))
        if p and row.get("id"):
            pan_to_id[p] = str(row["id"])
    return pan_to_id


def normalize_rta_rows(
    rta: str,
    source_label: str,
    csv_bytes: bytes,
    pan_to_client_id: Dict[str, str],
) -> Tuple[List[dict], List[dict], int, int]:
    quotechar = "'" if rta == "CAMS" and b"'" in csv_bytes[:512] else '"'
    df = pd.read_csv(io.BytesIO(csv_bytes), encoding="utf-8-sig", quotechar=quotechar, low_memory=False)
    df.columns = [str(c).strip().strip("'").upper() for c in df.columns]

    orders: List[dict] = []
    quarantine: List[dict] = []
    kept = 0
    rejected = 0

    for idx, row in df.iterrows():
        if rta == "CAMS":
            status = str(row.get("TRXNSTAT", "")).strip().strip("'").upper()
            if status and status not in {"Y", "ALLOTTED", "SUCCESS"}:
                rejected += 1
                continue
            pan = normalize_pan(row.get("PAN"))
            order_date = parse_rta_date(row.get("TRADDATE"), "CAMS")
            mapped_type = map_cams_type(str(row.get("TRXNTYPE", "")))
            scheme = str(row.get("SCHEME", "")).strip().strip("'")
            folio = str(row.get("FOLIO_NO", "")).strip().strip("'")
            isin = str(row.get("ISIN", "")).strip().strip("'").upper() or None
            scheme_code = str(row.get("SCHEME_CODE", "")).strip().strip("'") or None
            units = abs(parse_num(row.get("UNITS")))
            amount = abs(parse_num(row.get("AMOUNT")))
            nav = parse_num(row.get("PRICE"))
            raw_ref = str(row.get("TXNNO") or row.get("USRTRXNO") or "").strip().strip("'")
        else:
            status = str(row.get("TRANSACTION STATUS", "")).strip().strip("'").upper()
            if status and status not in {"Y", "ALLOTTED", "SUCCESS"}:
                rejected += 1
                continue
            pan = normalize_pan(row.get("PAN1") or row.get("PAN"))
            order_date = parse_rta_date(row.get("TRANSACTION DATE") or row.get("TRADDATE"), "KFIN")
            mapped_type = map_kfin_type(
                str(row.get("TRANSACTION TYPE", "")),
                str(row.get("TRANSACTION NATURE", "")),
            )
            scheme = str(row.get("SCHEME NAME", "") or row.get("SCHEME", "")).strip().strip("'")
            folio = str(row.get("FOLIO NO", "") or row.get("FOLIO_NO", "")).strip().strip("'")
            isin = str(row.get("ISIN", "")).strip().strip("'").upper() or None
            scheme_code = str(row.get("SCHEME CODE", "") or row.get("SCHEME_CODE", "")).strip().strip("'") or None
            units = abs(parse_num(row.get("UNITS")))
            amount = abs(parse_num(row.get("AMOUNT")))
            nav = parse_num(row.get("NAV") or row.get("PRICE"))
            raw_ref = str(row.get("TRANSACTION ID") or row.get("TXNNO") or "").strip().strip("'")

        if not mapped_type or not order_date:
            rejected += 1
            continue

        payload_sig = f"{rta}|{pan}|{folio}|{order_date}|{mapped_type}|{scheme}|{units:.4f}|{amount:.2f}|{raw_ref}|{idx}"
        ext_ref = f"{rta}:{hashlib.sha256(payload_sig.encode('utf-8')).hexdigest()[:24]}"

        record = {
            "external_ref": ext_ref,
            "pan": pan or None,
            "source": rta,
            "order_date": order_date,
            "type": mapped_type,
            "scheme": scheme,
            "isin": isin,
            "scheme_code": scheme_code,
            "folio_no": folio or None,
            "units": units,
            "nav": nav or None,
            "amount": amount,
        }

        client_id = pan_to_client_id.get(pan)
        if not client_id:
            quarantine.append({**record, "status": "UNMATCHED_PAN"})
            continue

        record["client_id"] = client_id
        orders.append(record)
        kept += 1

    print(f"[PAN_NORM] {source_label} rta={rta} kept={kept} rejected={rejected} unmatched_pan={len(quarantine)}")
    return orders, quarantine, kept, rejected


def post_rows(sb_url: str, sb_key: str, table: str, rows: List[dict], on_conflict: Optional[str] = None) -> int:
    if not rows:
        return 0
    headers = {
        "apikey": sb_key,
        "Authorization": f"Bearer {sb_key}",
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates,return=minimal" if on_conflict else "return=minimal",
    }
    url = f"{sb_url}/rest/v1/{table}"
    if on_conflict:
        url += f"?on_conflict={on_conflict}"

    total = 0
    batch_size = 250
    for i in range(0, len(rows), batch_size):
        chunk = rows[i : i + batch_size]
        resp = requests.post(url, headers=headers, json=chunk, timeout=60)
        resp.raise_for_status()
        total += len(chunk)
    return total


def main() -> None:
    sb_url = env_str("SUPABASE_URL").rstrip("/")
    sb_key = env_str("SUPABASE_SERVICE_ROLE_KEY")
    if not sb_url or not sb_key:
        raise RuntimeError("Missing SUPABASE_URL or SUPABASE_SERVICE_ROLE_KEY")

    since_date = env_str("FEED_SINCE_IMAP", "01-Jan-2024")
    passwords = [
        env_str("FEED_ZIP_PASSWORD"),
        env_str("FEED_ZIP_PASSWORD_FALLBACK"),
    ]

    pan_to_client_id = load_clients_map(sb_url, sb_key)
    print(f"[CLIENTS] valid_ids={len(pan_to_client_id)} pan_keys={len(pan_to_client_id)}")

    feeds = fetch_imap_csvs(since_date, passwords) + fetch_local_drop_csvs()
    all_orders: List[dict] = []
    all_quarantine: List[dict] = []
    total_kept = 0
    total_rejected = 0

    for rta, label, payload in feeds:
        orders, quarantine, kept, rejected = normalize_rta_rows(rta, label, payload, pan_to_client_id)
        all_orders.extend(orders)
        all_quarantine.extend(quarantine)
        total_kept += kept
        total_rejected += rejected

    # Deduplicate orders by external_ref within current batch
    deduped: Dict[str, dict] = {r["external_ref"]: r for r in all_orders}
    final_orders = list(deduped.values())

    upserted = post_rows(sb_url, sb_key, "orders", final_orders, on_conflict="external_ref")
    q_inserted = post_rows(sb_url, sb_key, "feed_quarantine_orders", all_quarantine)

    print(
        f"[DONE] orders={total_kept} upserted={upserted} "
        f"rejected={total_rejected} unmatched_quarantine={q_inserted}"
    )


if __name__ == "__main__":
    main()
