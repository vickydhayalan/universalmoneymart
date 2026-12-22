import imaplib, email, re, io, os, requests, pandas as pd, pyzipper

SB_URL = os.environ["SUPABASE_URL"].rstrip("/")
SB_KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
ZIP_PASS = os.environ["FEED_ZIP_PASSWORD"].encode("utf-8")
IMAP_USER = os.environ["GMAIL_IMAP_USER"]
IMAP_PASS = os.environ["GMAIL_IMAP_APP_PASSWORD"]

SB_HEADERS = {
    "apikey": SB_KEY,
    "Authorization": f"Bearer {SB_KEY}",
    "Content-Type": "application/json",
    "Prefer": "resolution=merge-duplicates,return=minimal",
}

def load_client_pan_map():
    r = requests.get(
        f"{SB_URL}/rest/v1/clients?select=id,pan",
        headers={"apikey": SB_KEY, "Authorization": f"Bearer {SB_KEY}"},
        timeout=30,
    )
    r.raise_for_status()
    pan_map = {}
    for row in r.json():
        cid = str(row.get("id") or "").strip()
        pan = str(row.get("pan") or "").strip().upper()
        if pan:
            pan_map[pan] = cid
        if cid:
            pan_map[cid.upper()] = cid
    return pan_map

def extract_zip_bytes(zip_bytes: bytes) -> dict[str, bytes]:
    out = {}
    with pyzipper.AESZipFile(io.BytesIO(zip_bytes)) as zf:
        zf.pwd = ZIP_PASS
        for name in zf.namelist():
            if not name.endswith("/"):
                out[name] = zf.read(name)
    return out

def fetch_gmail_feeds():
    mail = imaplib.IMAP4_SSL("imap.gmail.com")
    mail.login(IMAP_USER, IMAP_PASS)
    mail.select("INBOX")
    _, data = mail.search(None, '(OR (FROM "camsonline.com") (OR (FROM "kfintech.com") (FROM "nseinvest.com")))')
    ids = data[0].split()[-25:]
    feeds = []
    for mid in ids:
        _, msg_data = mail.fetch(mid, "(RFC822)")
        msg = email.message_from_bytes(msg_data[0][1])
        body_text = ""
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "")
            if ctype in ("text/plain", "text/html") and "attachment" not in disp:
                payload = part.get_payload(decode=True)
                if payload:
                    body_text += payload.decode("utf-8", errors="ignore") + "\n"
            elif "attachment" in disp or part.get_filename():
                fname = (part.get_filename() or "").lower()
                raw = part.get_payload(decode=True)
                if raw and fname.endswith(".zip"):
                    feeds.append(("zip", fname, raw))
                elif raw and fname.endswith(".csv"):
                    feeds.append(("csv", fname, raw))
                elif raw and fname.endswith(".xlsx"):
                    feeds.append(("xlsx", fname, raw))
        for url in set(re.findall(r"https://mailback[^\s<>\"']+\.zip", body_text)):
            resp = requests.get(url, timeout=30)
            if resp.ok:
                feeds.append(("zip", url.split("/")[-1].lower(), resp.content))
    mail.logout()
    return feeds

def normalize_cams_df(df: pd.DataFrame, pan_map: dict) -> list[dict]:
    df.columns = [str(c).strip().strip("'").upper() for c in df.columns]
    rows = []
    for _, r in df.iterrows():
        pan = str(r.get("PAN") or "").strip().upper()
        client_id = pan_map.get(pan) or pan_map.get("PAN_" + pan[:9])
        if not client_id:
            continue
        trxn_no = str(r.get("TRXNNO") or "").strip()
        trad_date = pd.to_datetime(r.get("TRADDATE"), errors="coerce")
        if pd.isna(trad_date):
            continue
        trxn_type = str(r.get("TRXNTYPE") or "").upper()
        order_type = "REDEMPTION" if any(x in trxn_type for x in ["RED", "SWO", "SELL"]) else "SIP"
        amt = float(pd.to_numeric(r.get("AMOUNT"), errors="coerce") or 0)
        units = float(pd.to_numeric(r.get("UNITS"), errors="coerce") or 0)
        nav = float(pd.to_numeric(r.get("PURPRICE"), errors="coerce") or 0)
        scheme = str(r.get("SCHEME") or "").strip()
        folio = str(r.get("FOLIO_NO") or "").strip()
        ext_ref = f"CAMS:{trxn_no}" if trxn_no else f"CAMS:{pan}:{trad_date.date()}:{folio}:{amt}"
        rows.append({
            "external_ref": ext_ref,
            "client_id": client_id,
            "order_date": trad_date.strftime("%Y-%m-%d"),
            "type": order_type,
            "scheme": scheme,
            "folio_no": folio,
            "units": units,
            "nav": nav,
            "amount": abs(amt),
            "status": "ALLOTMENT DONE" if str(r.get("TRXNSTAT") or "").upper() == "Y" else "PENDING",
        })
    return rows

def upsert_orders(rows: list[dict]):
    if not rows:
        return
    for i in range(0, len(rows), 500):
        r = requests.post(
            f"{SB_URL}/rest/v1/orders?on_conflict=external_ref",
            headers=SB_HEADERS,
            json=rows[i:i+500],
            timeout=30,
        )
        r.raise_for_status()

def main():
    pan_map = load_client_pan_map()
    all_rows = []
    for kind, name, raw in fetch_gmail_feeds():
        if kind == "zip":
            for inner_name, inner_bytes in extract_zip_bytes(raw).items():
                if inner_name.lower().endswith(".csv"):
                    df = pd.read_csv(io.BytesIO(inner_bytes))
                    all_rows.extend(normalize_cams_df(df, pan_map))
        elif kind == "csv":
            df = pd.read_csv(io.BytesIO(raw))
            all_rows.extend(normalize_cams_df(df, pan_map))
    upsert_orders(all_rows)
    print(f"Synced {len(all_rows)} order rows.")

if __name__ == "__main__":
    main()
