import email
import hashlib
import imaplib
import io
import os
import re
import zipfile

import pandas as pd
import pyzipper
import requests


def get_env(name: str, required: bool = True) -> str:
    val = (os.environ.get(name) or "").strip()
    if required and not val:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return val


SB_URL = get_env("SUPABASE_URL").rstrip("/")
SB_KEY = get_env("SUPABASE_SERVICE_ROLE_KEY")
IMAP_USER = get_env("GMAIL_IMAP_USER")
IMAP_PASS = get_env("GMAIL_IMAP_APP_PASSWORD").replace(" ", "")
SINCE_IMAP = get_env("FEED_SINCE_IMAP", required=False) or "01-Jan-2024"

ZIP_PASSWORDS: list[bytes] = []
for env_key in ("FEED_ZIP_PASSWORD", "FEED_ZIP_PASSWORD_FALLBACK"):
    p = get_env(env_key, required=False)
    if p and p.encode("utf-8") not in ZIP_PASSWORDS:
        ZIP_PASSWORDS.append(p.encode("utf-8"))

SB_HEADERS = {
    "apikey": SB_KEY,
    "Authorization": f"Bearer {SB_KEY}",
    "Content-Type": "application/json",
    "Prefer": "resolution=merge-duplicates,return=minimal",
}

REJECT_TRXN_TYPES = {"STPOD", "STPAD", "SIND", "ADDD", "NEWD", "LTOFD", "FULR"}


def clean_pan(val: str) -> str:
    s = re.sub(r"[^A-Z0-9]", "", str(val or "").strip().strip("'").upper())
    return s if len(s) == 10 else ""


def norm_scheme_key(val: str) -> str:
    s = str(val or "").strip().strip("'").upper()
    s = re.sub(r"\(FORMERLY KNOWN AS.*?\)", "", s)
    return re.sub(r"[^A-Z0-9]+", " ", s).strip()


def load_client_pan_map() -> tuple[dict[str, str], set[str]]:
    resp = requests.get(
        f"{SB_URL}/rest/v1/clients?select=id,pan&limit=10000",
        headers={"apikey": SB_KEY, "Authorization": f"Bearer {SB_KEY}"},
        timeout=30,
    )
    resp.raise_for_status()
    clients = resp.json() if isinstance(resp.json(), list) else []
    pan_to_client: dict[str, str] = {}
    valid_ids: set[str] = set()

    for row in clients:
        cid = str(row.get("id") or "").strip()
        pan = clean_pan(row.get("pan") or "")
        if cid:
            valid_ids.add(cid)
        if pan and cid:
            pan_to_client[pan] = cid
    print(f"[CLIENTS] valid_ids={len(valid_ids)} pan_keys={len(pan_to_client)}")
    return pan_to_client, valid_ids


def resolve_client_by_pans(
    pans: list[str], pan_to_client: dict[str, str]
) -> tuple[str, str | None]:
    for raw in pans:
        p = clean_pan(raw)
        if p:
            return p, pan_to_client.get(p)
    return "", None


def classify_order_type(
    raw_type: str,
    type_flag: str = "",
    nature: str = "",
    amt: float = 0.0,
) -> str:
    t = f"{raw_type or ''} {type_flag or ''} {nature or ''}".upper()
    rt = str(raw_type or "").strip().upper()
    if "REVERS" in t or amt < 0:
        return "REDEMPTION_REVERSAL"
    if any(k in t for k in ("STPO", "STP_OUT", "STP OUT", "SYSTEMATIC TRANSFER OUT")):
        return "STP_OUT"
    if any(k in t for k in ("STPA", "STPI", "STP_IN", "STP IN", "SYSTEMATIC TRANSFER IN")):
        return "STP_IN"
    if rt in ("SO1", "SO5", "SO15", "LTOF", "LTOP") or any(
        k in t for k in ("SWITCH OUT", "SWITCHOUT", "SWITCH_OUT", "SWOO", "SWO")
    ):
        return "SWITCH_OUT"
    if rt in ("LTIA", "LTIN") or any(
        k in t for k in ("SWITCH IN", "SWITCH-IN", "SWITCH_IN", "SWII", "SWI")
    ):
        return "SWITCH_IN"
    if rt in ("SWD", "SWP") or "SYSTEMATIC WITHDRAWAL" in t:
        return "SWP_OUT"
    if rt in ("RED", "FUL", "R", "R1", "R15", "SO") or any(
        k in t for k in ("REDEMPTION", "SELL", "EXIT")
    ):
        return "REDEMPTION"
    if rt in ("PUR", "ADD", "NEW") or any(k in t for k in ("PURCHASE", "FRESH")):
        return "PURCHASE"
    return "SIP"


def read_csv_smart(raw_bytes: bytes) -> pd.DataFrame:
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        for qc in ("'", '"'):
            try:
                df = pd.read_csv(
                    io.BytesIO(raw_bytes),
                    encoding=enc,
                    quotechar=qc,
                    low_memory=False,
                )
                if df is not None and not df.empty and len(df.columns) > 5:
                    return df
            except Exception:
                continue
    return pd.DataFrame()


def is_zip_payload(data: bytes) -> bool:
    return len(data) >= 4 and data[:2] == b"PK"


def extract_zip_bytes(zip_bytes: bytes, source_name: str = "") -> dict[str, bytes]:
    if not is_zip_payload(zip_bytes):
        return {}
    extracted: dict[str, bytes] = {}
    passwords = ZIP_PASSWORDS or [b""]
    for pwd in passwords:
        buf = io.BytesIO(zip_bytes)
        try:
            with pyzipper.AESZipFile(buf) as zf:
                if pwd:
                    zf.pwd = pwd
                for name in zf.namelist():
                    if not name.endswith("/"):
                        extracted[name] = zf.read(name)
                if extracted:
                    return extracted
        except Exception:
            pass
        buf.seek(0)
        try:
            with zipfile.ZipFile(buf) as zf:
                for name in zf.namelist():
                    if not name.endswith("/"):
                        try:
                            extracted[name] = zf.read(name, pwd=pwd if pwd else None)
                        except RuntimeError:
                            continue
                if extracted:
                    return extracted
        except Exception:
            continue
    print(f"[WARN] ZIP decrypt failed: {source_name}")
    return {}


def search_mailbox_feeds(
    mail: imaplib.IMAP4_SSL, folder: str, seen_urls: set[str]
) -> list[tuple[str, str, bytes, str]]:
    feeds: list[tuple[str, str, bytes, str]] = []
    status, _ = mail.select(folder, readonly=True)
    if status != "OK":
        return feeds

    queries = [
        f'(SINCE "{SINCE_IMAP}" FROM "camsonline.com")',
        f'(SINCE "{SINCE_IMAP}" FROM "kfintech.com")',
        f'(SINCE "{SINCE_IMAP}" FROM "nseinvest.com")',
    ]
    msg_ids: set[bytes] = set()
    for q in queries:
        st, data = mail.search(None, q)
        if st == "OK" and data and data[0]:
            msg_ids.update(data[0].split())

    for mid in sorted(msg_ids, key=lambda x: int(x) if x.isdigit() else 0):
        st, msg_data = mail.fetch(mid, "(RFC822)")
        if st != "OK" or not msg_data or not msg_data[0]:
            continue
        raw_email = msg_data[0][1]
        if not isinstance(raw_email, (bytes, bytearray)):
            continue
        msg = email.message_from_bytes(raw_email)
        sender = str(msg.get("From") or "").lower()
        subject = str(msg.get("Subject") or "").strip()
        for part in msg.walk():
            disp = str(part.get("Content-Disposition") or "").lower()
            fname = (part.get_filename() or "").strip().lower()
            if "attachment" in disp or fname:
                payload = part.get_payload(decode=True)
                if not payload:
                    continue
                if fname.endswith(".zip"):
                    feeds.append(("zip", fname, payload, f"{folder}:{sender}:{subject}"))
                elif fname.endswith(".csv"):
                    feeds.append(("csv", fname, payload, f"{folder}:{sender}:{subject}"))
                elif fname.endswith(".xlsx"):
                    feeds.append(("xlsx", fname, payload, f"{folder}:{sender}:{subject}"))
    return feeds


def fetch_gmail_feeds() -> list[tuple[str, str, bytes, str]]:
    feeds: list[tuple[str, str, bytes, str]] = []
    seen_urls: set[str] = set()
    mail = imaplib.IMAP4_SSL("imap.gmail.com")
    try:
        mail.login(IMAP_USER, IMAP_PASS)
        feeds.extend(search_mailbox_feeds(mail, "INBOX", seen_urls))
    finally:
        try:
            mail.logout()
        except Exception:
            pass
    return feeds


def normalize_rta_df(
    df: pd.DataFrame,
    pan_to_client: dict[str, str],
    source_tag: str,
) -> tuple[list[dict], list[dict]]:
    if df is None or df.empty:
        return [], []
    df.columns = [str(c).strip().strip("'").upper() for c in df.columns]
    is_kfin = "TRANSACTION TYPE" in df.columns or "PAN1" in df.columns or "KFIN" in source_tag.upper() or "WBTRN" in source_tag.upper()

    orders_out: list[dict] = []
    quarantine_out: list[dict] = []
    rejected_cnt = 0
    unmatched_cnt = 0

    for _, r in df.iterrows():
        if is_kfin:
            pans = [r.get("PAN1"), r.get("PAN2"), r.get("PAN3")]
            trxn_type = str(r.get("TRANSACTION TYPE") or "").strip().upper()
            type_flag = str(r.get("TRANSACTION FLAG") or "").strip().upper()
            nature = str(r.get("TRANSACTION DESCRIPTION") or "").strip().upper()
            stat_raw = str(r.get("TRANSACTION STATUS") or "").strip().upper()
            raw_date = r.get("TRANSACTION DATE") or r.get("PROCESS DATE") or r.get("NAV DATE")
            units = float(pd.to_numeric(r.get("UNITS"), errors="coerce") or 0.0)
            amt_raw = str(r.get("AMOUNT") or "0").replace(",", "").strip()
            nav = float(pd.to_numeric(r.get("NAV") or r.get("PRICE"), errors="coerce") or 0.0)
            scheme = str(r.get("FUND DESCRIPTION") or r.get("SCHEME") or "").strip()
            folio = str(r.get("FOLIO NUMBER") or "").strip()
            isin = str(r.get("ISIN") or "").strip().upper()
            scheme_code = str(r.get("SCHEME CODE") or r.get("PRODUCT CODE") or "").strip().upper()
            trxn_no = str(r.get("TRANSACTION ID") or r.get("TRANSACTION NUMBER") or "").strip()
            remarks = str(r.get("REMARKS") or "").strip().upper()
            rta_prefix = "KFIN"
        else:
            pans = [r.get("PAN")]
            trxn_type = str(r.get("TRXNTYPE") or "").strip().strip("'").upper()
            type_flag = str(r.get("TRXN_TYPE_FLAG") or "").strip().strip("'").upper()
            nature = str(r.get("TRXN_NATURE") or "").strip().strip("'").upper()
            stat_raw = str(r.get("TRXNSTAT") or "").strip().strip("'").upper()
            raw_date = r.get("TRADDATE") or r.get("POSTDATE")
            units = float(pd.to_numeric(r.get("UNITS"), errors="coerce") or 0.0)
            amt_raw = str(r.get("AMOUNT") or "0").replace(",", "").strip().strip("'")
            nav = float(pd.to_numeric(r.get("PURPRICE"), errors="coerce") or 0.0)
            scheme = str(r.get("SCHEME") or "").strip().strip("'")
            folio = str(r.get("FOLIO_NO") or "").strip().strip("'")
            isin = ""
            scheme_code = str(r.get("PRODCODE") or "").strip().strip("'").upper()
            trxn_no = str(r.get("TRXNNO") or r.get("USRTRXNO") or "").strip().strip("'")
            remarks = str(r.get("REMARKS") or "").strip().strip("'").upper()
            rta_prefix = "CAMS"

        amt = float(pd.to_numeric(amt_raw, errors="coerce") or 0.0)
        dt = pd.to_datetime(raw_date, dayfirst=True, errors="coerce")
        if pd.isna(dt) or not scheme:
            continue
        date_iso = dt.strftime("%Y-%m-%d")

        pan, client_id = resolve_client_by_pans(pans, pan_to_client)

        if (
            trxn_type in REJECT_TRXN_TYPES
            or (stat_raw and stat_raw not in ("Y", "ALLOTTED", "SUCCESS"))
            or "REJECT" in nature
            or "REJECTION" in nature
            or "REQUIRED AMOUNT NOT AVAILABLE" in remarks
            or (units == 0 and "PRE REJECTION" in nature)
        ):
            rejected_cnt += 1
            continue

        order_type = classify_order_type(trxn_type, type_flag, nature, amt)
        payload_hash = hashlib.sha256(
            f"{rta_prefix}|{pan}|{date_iso}|{isin or norm_scheme_key(scheme)}|{order_type}|{units:.4f}|{abs(amt):.2f}".encode()
        ).hexdigest()[:24]
        ext_ref = f"{rta_prefix}:{trxn_no}" if trxn_no else f"{rta_prefix}:{payload_hash}"

        row = {
            "external_ref": ext_ref,
            "client_id": client_id,
            "order_date": date_iso,
            "type": order_type,
            "scheme": scheme,
            "isin": isin or None,
            "scheme_code": scheme_code or None,
            "folio_no": folio,
            "units": units,
            "nav": nav,
            "amount": amt if order_type == "REDEMPTION_REVERSAL" else abs(amt),
            "status": "ALLOTMENT DONE",
        }
        if not client_id:
            unmatched_cnt += 1
            quarantine_out.append({**row, "pan": pan or "MISSING", "source": source_tag})
            continue
        orders_out.append(row)

    print(
        f"[PAN_NORM] {source_tag} rta={'KFIN' if is_kfin else 'CAMS'} "
        f"kept={len(orders_out)} rejected={rejected_cnt} unmatched_pan={unmatched_cnt}"
    )
    return orders_out, quarantine_out


def upsert_orders(rows: list[dict]) -> int:
    if not rows:
        return 0
    deduped: dict[str, dict] = {}
    for r in rows:
        ext_ref = str(r.get("external_ref") or "").strip()
        if ext_ref:
            deduped[ext_ref] = r
    payload = list(deduped.values())
    sent = 0
    for i in range(0, len(payload), 500):
        chunk = payload[i : i + 500]
        resp = requests.post(
            f"{SB_URL}/rest/v1/orders?on_conflict=external_ref",
            headers=SB_HEADERS,
            json=chunk,
            timeout=30,
        )
        if not resp.ok:
            print(f"[ERROR] Upsert chunk {i}: {resp.status_code} {resp.text[:300]}")
            resp.raise_for_status()
        sent += len(chunk)
    return sent


def main() -> None:
    pan_to_client, _ = load_client_pan_map()
    all_orders: list[dict] = []
    all_quarantine: list[dict] = []

    for kind, name, raw, meta in fetch_gmail_feeds():
        tag = f"{name} {meta}".upper()
        if kind == "zip":
            for inner, b in extract_zip_bytes(raw, name).items():
                if inner.lower().endswith(".csv"):
                    o, q = normalize_rta_df(read_csv_smart(b), pan_to_client, f"{tag} {inner}")
                    all_orders.extend(o)
                    all_quarantine.extend(q)
        elif kind == "csv":
            o, q = normalize_rta_df(read_csv_smart(raw), pan_to_client, tag)
            all_orders.extend(o)
            all_quarantine.extend(q)

    upserted = upsert_orders(all_orders)
    print(f"[DONE] orders={len(all_orders)} upserted={upserted} unmatched_quarantine={len(all_quarantine)}")


if __name__ == "__main__":
    main()
