import email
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
SINCE_IMAP = get_env("FEED_SINCE_IMAP", required=False) or "01-Nov-2026"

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


def clean_pan(val: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(val or "").strip().upper())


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
    pan_map: dict[str, str] = {}
    valid_ids: set[str] = set()

    for row in clients:
        cid = str(row.get("id") or "").strip()
        pan = clean_pan(row.get("pan") or "")
        if cid:
            valid_ids.add(cid)
            cid_clean = clean_pan(cid)
            pan_map[cid_clean] = cid
            if cid_clean.startswith("PAN"):
                pan_map[cid_clean[3:]] = cid
        if pan:
            pan_map[pan] = cid
            pan_map[f"PAN{pan}"] = cid
            pan_map[f"PAN_{pan}"] = cid

    print(f"[CLIENTS] loaded={len(valid_ids)} map_keys={len(pan_map)}")
    return pan_map, valid_ids


def load_existing_order_fingerprints() -> set[tuple[str, str, str, str, float]]:
    fingerprints: set[tuple[str, str, str, str, float]] = set()
    offset = 0
    limit = 1000
    while True:
        resp = requests.get(
            f"{SB_URL}/rest/v1/orders?select=client_id,order_date,scheme,type,amount&limit={limit}&offset={offset}",
            headers={"apikey": SB_KEY, "Authorization": f"Bearer {SB_KEY}"},
            timeout=30,
        )
        resp.raise_for_status()
        batch = resp.json() if isinstance(resp.json(), list) else []
        if not batch:
            break
        for r in batch:
            fp = (
                str(r.get("client_id") or "").strip(),
                str(r.get("order_date") or "").strip(),
                norm_scheme_key(r.get("scheme") or ""),
                str(r.get("type") or "").strip().upper(),
                round(abs(float(r.get("amount") or 0.0)), 2),
            )
            fingerprints.add(fp)
        if len(batch) < limit:
            break
        offset += limit
    print(f"[ORDERS_FP] loaded={len(fingerprints)}")
    return fingerprints


def resolve_client_id(
    pan: str, pan_map: dict[str, str], valid_ids: set[str]
) -> str | None:
    p = clean_pan(pan)
    if len(p) < 5:
        return None
    candidates = [p, f"PAN{p}", f"PAN_{p}"]
    if len(p) >= 9:
        candidates.extend([p[:9], f"PAN{p[:9]}", f"PAN_{p[:9]}"])
    for cand in candidates:
        mapped = pan_map.get(cand)
        if mapped and mapped in valid_ids:
            return mapped
        if cand in valid_ids:
            return cand
    return None


def classify_order_type(
    raw_type: str,
    type_flag: str = "",
    nature: str = "",
    amt: float = 0.0,
) -> str:
    t = f"{raw_type or ''} {type_flag or ''} {nature or ''}".upper()
    if "REVERS" in t:
        return "REDEMPTION_REVERS"
    if any(k in t for k in ("STPO", "STP_OUT", "STP OUT", "SYSTEMATIC TRANSFER OUT")):
        return "STP_OUT"
    if any(k in t for k in ("STPA", "STPI", "STP_IN", "STP IN", "SYSTEMATIC TRANSFER IN")):
        return "STP_IN"
    if any(
        k in t
        for k in (
            "PARTIAL SWITCH OUT",
            "FULL SWITCH OUT",
            "SWITCHOUT",
            "SWITCH OUT",
            "SWITCH_OUT",
            "SWOO",
            "SWO",
            "LTOF",
            "LTOP",
        )
    ) or str(raw_type or "").strip().upper() in ("SO1", "SO5", "SO15"):
        return "SWITCH_OUT"
    if any(k in t for k in ("SWITCH IN", "SWITCH-IN", "SWITCH_IN", "SWII", "SWI", "LTIA", "LTIN")):
        return "SWITCH_IN"
    if any(k in t for k in ("SWD", "SWP", "SYSTEMATIC WITHDRAWAL")):
        return "SWP"
    if any(k in t for k in ("RED", "FUL", "SELL", "EXIT")) or str(raw_type or "").strip().upper() in ("R", "R1", "R15", "SO"):
        return "REDEMPTION"
    if any(k in t for k in ("PUR", "ADD", "NEW", "FRESH")):
        return "PURCHASE"
    if amt < 0:
        return "REDEMPTION_REVERS"
    return "SIP"


def read_csv_smart(raw_bytes: bytes) -> pd.DataFrame:
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        for qc in ('"', "'"):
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
        print(f"[WARN] Not a ZIP payload for {source_name} (len={len(zip_bytes)})")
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

    print(f"[WARN] ZIP decrypt/read failed for {source_name}")
    return {}


def extract_body_text(msg: email.message.Message) -> str:
    chunks: list[str] = []
    for part in msg.walk():
        ctype = part.get_content_type()
        disp = str(part.get("Content-Disposition") or "").lower()
        if ctype in ("text/plain", "text/html") and "attachment" not in disp:
            payload = part.get_payload(decode=True)
            if payload:
                chunks.append(payload.decode("utf-8", errors="ignore"))
    return "\n".join(chunks)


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
    msg_id_set: set[bytes] = set()
    for q in queries:
        st, data = mail.search(None, q)
        if st == "OK" and data and data[0]:
            for mid in data[0].split():
                msg_id_set.add(mid)

    msg_ids = sorted(msg_id_set, key=lambda x: int(x) if x.isdigit() else 0)[-120:]
    print(f"[MAIL] Folder={folder} since={SINCE_IMAP} matched_msgs={len(msg_ids)}")

    for mid in msg_ids:
        st, msg_data = mail.fetch(mid, "(RFC822)")
        if st != "OK" or not msg_data or not msg_data[0]:
            continue
        raw_email = msg_data[0][1]
        if not isinstance(raw_email, (bytes, bytearray)):
            continue

        msg = email.message_from_bytes(raw_email)
        sender = str(msg.get("From") or "").lower()
        subject = str(msg.get("Subject") or "").strip()
        body_text = extract_body_text(msg)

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

        urls = set(
            re.findall(
                r"https?://[^\s<>\"']+(?:mailback|camsonline|kfintech|nseinvest)[^\s<>\"']*\.zip",
                body_text,
                flags=re.I,
            )
        )
        for url in urls:
            if url in seen_urls:
                continue
            seen_urls.add(url)
            try:
                resp = requests.get(url, timeout=12)
                if resp.ok and resp.content and is_zip_payload(resp.content):
                    fname = url.split("/")[-1].split("?")[0].lower() or "mailback.zip"
                    feeds.append(("zip", fname, resp.content, f"URL:{subject}"))
            except Exception:
                continue

    return feeds


def fetch_gmail_feeds() -> list[tuple[str, str, bytes, str]]:
    feeds: list[tuple[str, str, bytes, str]] = []
    seen_urls: set[str] = set()
    mail = imaplib.IMAP4_SSL("imap.gmail.com")
    try:
        mail.login(IMAP_USER, IMAP_PASS)
        # INBOX only (prevents 2x double-reading with [Gmail]/All Mail)
        feeds.extend(search_mailbox_feeds(mail, "INBOX", seen_urls))
        try:
            feeds.extend(search_mailbox_feeds(mail, '"[Gmail]/Spam"', seen_urls))
        except Exception:
            pass
    finally:
        try:
            mail.logout()
        except Exception:
            pass
    return feeds


def normalize_rta_df(
    df: pd.DataFrame,
    pan_map: dict[str, str],
    valid_ids: set[str],
    source_tag: str,
) -> list[dict]:
    if df is None or df.empty:
        return []
    df.columns = [str(c).strip().strip("'").upper() for c in df.columns]
    rows: list[dict] = []
    skipped_rejected = 0

    for _, r in df.iterrows():
        pan_raw = (
            r.get("PAN")
            or r.get("PAN_NO")
            or r.get("PAN1")
            or r.get("PRIMARY HOLDER PAN")
            or r.get("USERCODE")
            or ""
        )
        client_id = resolve_client_id(pan_raw, pan_map, valid_ids)
        if not client_id:
            continue

        trxn_type = str(
            r.get("TRXNTYPE")
            or r.get("TRANSACTION TYPE")
            or r.get("TYPE")
            or "SIP"
        ).strip().strip("'").upper()
        type_flag = str(
            r.get("TRXN_TYPE_FLAG")
            or r.get("TRANSACTION FLAG")
            or ""
        ).strip().strip("'").upper()
        nature = str(
            r.get("TRXN_NATURE")
            or r.get("TRANSACTION DESCRIPTION")
            or ""
        ).strip().strip("'").upper()
        remarks = str(r.get("REMARKS") or "").strip().strip("'").upper()

        units = float(pd.to_numeric(r.get("UNITS"), errors="coerce") or 0.0)

        # Skip rejected / pre-rejection rows (e.g. KFintech STPOD with 0 units)
        if (
            trxn_type in ("STPOD", "STPAD", "SIND", "ADDD", "NEWD", "LTOFD")
            or "REJECT" in nature
            or "REJECTION" in nature
            or "REQUIRED AMOUNT NOT AVAILABLE" in remarks
            or (units == 0 and "PRE REJECTION" in nature)
        ):
            skipped_rejected += 1
            continue

        raw_date = (
            r.get("TRADDATE")
            or r.get("TRXN_DATE")
            or r.get("TRANSACTION DATE")
            or r.get("POSTDATE")
            or r.get("ORDER_DATE")
            or r.get("NAVDATE")
        )
        trad_date = pd.to_datetime(raw_date, dayfirst=True, errors="coerce")
        if pd.isna(trad_date):
            continue

        amt_raw = (
            str(r.get("AMOUNT") or r.get("AMT") or r.get("ORDER_AMOUNT") or "0")
            .replace(",", "")
            .strip()
            .strip("'")
        )
        amt = float(pd.to_numeric(amt_raw, errors="coerce") or 0.0)
        nav = float(pd.to_numeric(r.get("PURPRICE") or r.get("NAV"), errors="coerce") or 0.0)

        order_type = classify_order_type(trxn_type, type_flag, nature, amt)

        scheme = str(
            r.get("SCHEME") or r.get("SCHEME_NAME") or r.get("FUND DESCRIPTION") or ""
        ).strip().strip("'")
        folio = str(
            r.get("FOLIO_NO") or r.get("FOLIO NUMBER") or r.get("FOLIO NO.") or r.get("FOLIO") or ""
        ).strip().strip("'")
        if not scheme:
            continue

        trxn_no = str(
            r.get("TRXNNO")
            or r.get("TRANSACTION NUMBER")
            or r.get("TRANSACTION ID")
            or r.get("USRTRXNO")
            or ""
        ).strip().strip("'")

        date_iso = trad_date.strftime("%Y-%m-%d")
        prefix = "KFIN" if "KFIN" in source_tag or "KARVY" in source_tag or "WBTRN" in source_tag else "CAMS"
        ext_ref = (
            f"{prefix}:{trxn_no}"
            if trxn_no
            else f"{prefix}:{clean_pan(pan_raw)}:{date_iso}:{folio}:{order_type}:{abs(amt):.2f}"
        )

        stat_raw = str(r.get("TRXNSTAT") or r.get("TRANSACTION STATUS") or "").strip().strip("'").upper()
        status = "ALLOTMENT DONE" if stat_raw in ("Y", "ALLOTTED", "SUCCESS") else "PENDING"

        rows.append(
            {
                "external_ref": ext_ref,
                "client_id": client_id,
                "order_date": date_iso,
                "type": order_type,
                "scheme": scheme,
                "folio_no": folio,
                "units": units,
                "nav": nav,
                "amount": amt if order_type == "REDEMPTION_REVERS" else abs(amt),
                "status": status,
            }
        )

    print(f"[NORMALIZE] {source_tag} -> kept={len(rows)} skipped_rejected={skipped_rejected}")
    return rows


def normalize_nse_xlsx_bytes(
    raw_bytes: bytes, pan_map: dict[str, str], valid_ids: set[str]
) -> list[dict]:
    df = pd.read_excel(io.BytesIO(raw_bytes))
    if df is None or df.empty:
        return []
    rows: list[dict] = []

    for _, r in df.iterrows():
        pan_raw = r.get("PRIMARY HOLDER PAN") or r.get("CLIENT PAN") or r.get("USERCODE") or ""
        client_id = resolve_client_id(pan_raw, pan_map, valid_ids)
        if not client_id:
            continue

        prod_id = str(r.get("PRODUCT ID") or r.get("ORDER NO") or "").strip()
        payout_dt = pd.to_datetime(
            str(r.get("AMC FUND PAYOUT DATE & TIME") or "").strip(),
            format="%d/%m/%Y %H:%M:%S",
            errors="coerce",
        )
        if pd.isna(payout_dt):
            payout_dt = pd.to_datetime(
                r.get("PRODUCT REG DATE & TIME") or r.get("ORDER DATE"),
                dayfirst=True,
                errors="coerce",
            )
        if pd.isna(payout_dt):
            continue

        amt = float(pd.to_numeric(r.get("ALLOTED AMOUNT") or r.get("AMOUNT"), errors="coerce") or 0.0)
        units = float(pd.to_numeric(r.get("ALLOTED UNIT") or r.get("UNITS"), errors="coerce") or 0.0)
        nav = float(pd.to_numeric(r.get("ALLOTED NAV") or r.get("NAV"), errors="coerce") or 0.0)

        raw_type = str(r.get("ORDER TYPE") or r.get("TRANSACTION TYPE") or r.get("TYPE") or "")
        order_type = classify_order_type(raw_type, "", "", amt)

        scheme = str(r.get("SCHEME NAME (FROM)") or r.get("SCHEME NAME") or "").strip()
        folio = str(r.get("FOLIO NO.") or r.get("FOLIO") or "").strip()
        if not scheme:
            continue

        date_iso = payout_dt.strftime("%Y-%m-%d")
        ext_ref = (
            f"NSE:{prod_id}:{date_iso}"
            if prod_id
            else f"NSE:{clean_pan(pan_raw)}:{date_iso}:{folio}:{abs(amt):.2f}"
        )

        rows.append(
            {
                "external_ref": ext_ref,
                "client_id": client_id,
                "order_date": date_iso,
                "type": order_type,
                "scheme": scheme,
                "folio_no": folio,
                "units": units,
                "nav": nav,
                "amount": amt if order_type == "REDEMPTION_REVERS" else abs(amt),
                "status": str(r.get("ORDER STATUS") or "ALLOTMENT DONE").strip(),
            }
        )
    return rows


def upsert_orders(rows: list[dict], valid_ids: set[str]) -> int:
    if not rows:
        return 0
    existing_fps = load_existing_order_fingerprints()
    filtered = [r for r in rows if r.get("client_id") in valid_ids]

    deduped: dict[str, dict] = {}
    skipped_existing = 0
    for r in filtered:
        fp = (
            str(r.get("client_id") or "").strip(),
            str(r.get("order_date") or "").strip(),
            norm_scheme_key(r.get("scheme") or ""),
            str(r.get("type") or "").strip().upper(),
            round(abs(float(r.get("amount") or 0.0)), 2),
        )
        if fp in existing_fps:
            skipped_existing += 1
            continue
        ext_ref = str(r.get("external_ref") or "").strip()
        if ext_ref:
            deduped[ext_ref] = r

    payload = list(deduped.values())
    print(f"[UPSERT] new_rows={len(payload)} skipped_existing_fp={skipped_existing}")
    total_sent = 0
    for i in range(0, len(payload), 500):
        chunk = payload[i : i + 500]
        resp = requests.post(
            f"{SB_URL}/rest/v1/orders?on_conflict=external_ref",
            headers=SB_HEADERS,
            json=chunk,
            timeout=30,
        )
        if not resp.ok:
            print(f"[ERROR] Upsert failed chunk {i}: HTTP {resp.status_code} -> {resp.text[:300]}")
            resp.raise_for_status()
        total_sent += len(chunk)
    return total_sent


def main() -> None:
    pan_map, valid_ids = load_client_pan_map()
    all_rows: list[dict] = []
    feeds = fetch_gmail_feeds()
    print(f"[FEEDS] Collected {len(feeds)} raw feed items.")

    for kind, name, raw, meta in feeds:
        tag = f"{name} {meta}".upper()
        if kind == "zip":
            files = extract_zip_bytes(raw, name)
            for inner_name, inner_bytes in files.items():
                low = inner_name.lower()
                if low.endswith(".csv"):
                    df = read_csv_smart(inner_bytes)
                    parsed = normalize_rta_df(df, pan_map, valid_ids, f"{tag} {low}")
                    print(f"[PARSE] ZIP/CSV {inner_name} -> {len(parsed)} rows")
                    all_rows.extend(parsed)
                elif low.endswith(".xlsx"):
                    parsed = normalize_nse_xlsx_bytes(inner_bytes, pan_map, valid_ids)
                    print(f"[PARSE] ZIP/XLSX {inner_name} -> {len(parsed)} rows")
                    all_rows.extend(parsed)
        elif kind == "csv":
            df = read_csv_smart(raw)
            parsed = normalize_rta_df(df, pan_map, valid_ids, tag)
            print(f"[PARSE] CSV {name} -> {len(parsed)} rows")
            all_rows.extend(parsed)
        elif kind == "xlsx":
            parsed = normalize_nse_xlsx_bytes(raw, pan_map, valid_ids)
            print(f"[PARSE] XLSX {name} -> {len(parsed)} rows")
            all_rows.extend(parsed)

    max_parsed_date = max((r["order_date"] for r in all_rows), default="NONE")
    upserted = upsert_orders(all_rows, valid_ids)
    print(f"[DONE] Parsed={len(all_rows)} Upserted={upserted} MaxDate={max_parsed_date}")


if __name__ == "__main__":
    main()
