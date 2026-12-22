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
ZIP_PASS = get_env("FEED_ZIP_PASSWORD").encode("utf-8")
IMAP_USER = get_env("GMAIL_IMAP_USER")
IMAP_PASS = get_env("GMAIL_IMAP_APP_PASSWORD").replace(" ", "")

SB_HEADERS = {
    "apikey": SB_KEY,
    "Authorization": f"Bearer {SB_KEY}",
    "Content-Type": "application/json",
    "Prefer": "resolution=merge-duplicates,return=minimal",
}


def load_client_pan_map() -> dict[str, str]:
    resp = requests.get(
        f"{SB_URL}/rest/v1/clients?select=id,pan",
        headers={"apikey": SB_KEY, "Authorization": f"Bearer {SB_KEY}"},
        timeout=30,
    )
    resp.raise_for_status()
    pan_map: dict[str, str] = {}
    for row in resp.json():
        cid = str(row.get("id") or "").strip()
        pan = str(row.get("pan") or "").strip().upper()
        if pan:
            pan_map[pan] = cid
        if cid:
            pan_map[cid.upper()] = cid
    return pan_map


def extract_zip_bytes(zip_bytes: bytes) -> dict[str, bytes]:
    extracted: dict[str, bytes] = {}
    buf = io.BytesIO(zip_bytes)

    try:
        with pyzipper.AESZipFile(buf) as zf:
            zf.pwd = ZIP_PASS
            for name in zf.namelist():
                if not name.endswith("/"):
                    extracted[name] = zf.read(name)
            return extracted
    except Exception:
        buf.seek(0)

    with zipfile.ZipFile(buf) as zf:
        for name in zf.namelist():
            if not name.endswith("/"):
                try:
                    extracted[name] = zf.read(name, pwd=ZIP_PASS)
                except RuntimeError:
                    extracted[name] = zf.read(name)
    return extracted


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


def fetch_gmail_feeds() -> list[tuple[str, str, bytes]]:
    feeds: list[tuple[str, str, bytes]] = []
    mail = imaplib.IMAP4_SSL("imap.gmail.com")
    try:
        mail.login(IMAP_USER, IMAP_PASS)
        mail.select("INBOX")
        criteria = '(OR (FROM "camsonline.com") (OR (FROM "kfintech.com") (FROM "nseinvest.com")))'
        status, data = mail.search(None, criteria)
        if status != "OK" or not data or not data[0]:
            return feeds

        msg_ids = data[0].split()[-40:]
        for mid in msg_ids:
            status, msg_data = mail.fetch(mid, "(RFC822)")
            if status != "OK" or not msg_data or not msg_data[0]:
                continue
            raw_email = msg_data[0][1]
            if not isinstance(raw_email, (bytes, bytearray)):
                continue

            msg = email.message_from_bytes(raw_email)
            body_text = extract_body_text(msg)

            for part in msg.walk():
                disp = str(part.get("Content-Disposition") or "").lower()
                fname = (part.get_filename() or "").strip().lower()
                if "attachment" in disp or fname:
                    payload = part.get_payload(decode=True)
                    if not payload:
                        continue
                    if fname.endswith(".zip"):
                        feeds.append(("zip", fname, payload))
                    elif fname.endswith(".csv"):
                        feeds.append(("csv", fname, payload))
                    elif fname.endswith(".xlsx"):
                        feeds.append(("xlsx", fname, payload))

            urls = set(re.findall(r"https://mailback[^\s<>\"']+\.zip", body_text, flags=re.I))
            for url in urls:
                try:
                    resp = requests.get(url, timeout=45)
                    if resp.ok and resp.content:
                        fname = url.split("/")[-1].split("?")[0].lower() or "mailback.zip"
                        feeds.append(("zip", fname, resp.content))
                except Exception as exc:
                    print(f"Download failed for {url}: {exc}")
    finally:
        try:
            mail.logout()
        except Exception:
            pass

    return feeds


def resolve_client_id(pan: str, pan_map: dict[str, str]) -> str | None:
    clean_pan = (pan or "").strip().upper()
    if not clean_pan:
        return None
    if clean_pan in pan_map:
        return pan_map[clean_pan]
    prefix_9 = "PAN_" + clean_pan[:9]
    if prefix_9 in pan_map:
        return pan_map[prefix_9]
    prefix_10 = "PAN_" + clean_pan
    return pan_map.get(prefix_10)


def normalize_cams_df(df: pd.DataFrame, pan_map: dict[str, str]) -> list[dict]:
    df.columns = [str(c).strip().strip("'").upper() for c in df.columns]
    rows: list[dict] = []

    for _, r in df.iterrows():
        pan = str(r.get("PAN") or r.get("PAN_NO") or r.get("PAN1") or "").strip().upper()
        client_id = resolve_client_id(pan, pan_map)
        if not client_id:
            continue

        trxn_no = str(r.get("TRXNNO") or r.get("USRTRXNO") or "").strip()
        raw_date = r.get("TRADDATE") or r.get("TRXN_DATE") or r.get("POSTDATE")
        trad_date = pd.to_datetime(raw_date, errors="coerce")
        if pd.isna(trad_date):
            continue

        trxn_type = str(r.get("TRXNTYPE") or "").strip().upper()
        order_type = "REDEMPTION" if any(k in trxn_type for k in ("RED", "SWO", "SELL")) else "SIP"

        amt_raw = str(r.get("AMOUNT") or "0").replace(",", "").strip()
        amt = float(pd.to_numeric(amt_raw, errors="coerce") or 0.0)
        units = float(pd.to_numeric(r.get("UNITS"), errors="coerce") or 0.0)
        nav = float(pd.to_numeric(r.get("PURPRICE"), errors="coerce") or 0.0)
        scheme = str(r.get("SCHEME") or "").strip()
        folio = str(r.get("FOLIO_NO") or "").strip()
        if not scheme:
            continue

        ext_ref = f"CAMS:{trxn_no}" if trxn_no else f"CAMS:{pan}:{trad_date.strftime('%Y-%m-%d')}:{folio}:{amt}"
        status = "ALLOTMENT DONE" if str(r.get("TRXNSTAT") or "").strip().upper() == "Y" else "PENDING"

        rows.append(
            {
                "external_ref": ext_ref,
                "client_id": client_id,
                "order_date": trad_date.strftime("%Y-%m-%d"),
                "type": order_type,
                "scheme": scheme,
                "folio_no": folio,
                "units": units,
                "nav": nav,
                "amount": abs(amt),
                "status": status,
            }
        )
    return rows


def normalize_nse_xlsx_bytes(raw_bytes: bytes, pan_map: dict[str, str]) -> list[dict]:
    df = pd.read_excel(io.BytesIO(raw_bytes))
    rows: list[dict] = []

    for _, r in df.iterrows():
        pan = str(r.get("PRIMARY HOLDER PAN") or "").strip().upper()
        client_id = resolve_client_id(pan, pan_map)
        if not client_id:
            continue

        prod_id = str(r.get("PRODUCT ID") or "").strip()
        payout_dt = pd.to_datetime(
            str(r.get("AMC FUND PAYOUT DATE & TIME") or "").strip(),
            format="%d/%m/%Y %H:%M:%S",
            errors="coerce",
        )
        if pd.isna(payout_dt):
            payout_dt = pd.to_datetime(r.get("PRODUCT REG DATE & TIME"), errors="coerce")
        if pd.isna(payout_dt):
            continue

        amt = float(pd.to_numeric(r.get("ALLOTED AMOUNT"), errors="coerce") or 0.0)
        units = float(pd.to_numeric(r.get("ALLOTED UNIT"), errors="coerce") or 0.0)
        nav = float(pd.to_numeric(r.get("ALLOTED NAV"), errors="coerce") or 0.0)
        scheme = str(r.get("SCHEME NAME (FROM)") or "").strip()
        folio = str(r.get("FOLIO NO.") or "").strip()
        if not scheme:
            continue

        ext_ref = f"NSE:{prod_id}:{payout_dt.strftime('%Y-%m-%d')}"
        rows.append(
            {
                "external_ref": ext_ref,
                "client_id": client_id,
                "order_date": payout_dt.strftime("%Y-%m-%d"),
                "type": "SIP",
                "scheme": scheme,
                "folio_no": folio,
                "units": units,
                "nav": nav,
                "amount": abs(amt),
                "status": str(r.get("ORDER STATUS") or "ALLOTMENT DONE").strip(),
            }
        )
    return rows


def upsert_orders(rows: list[dict]) -> None:
    if not rows:
        return
    deduped = {r["external_ref"]: r for r in rows}
    payload = list(deduped.values())
    for i in range(0, len(payload), 500):
        chunk = payload[i : i + 500]
        resp = requests.post(
            f"{SB_URL}/rest/v1/orders?on_conflict=external_ref",
            headers=SB_HEADERS,
            json=chunk,
            timeout=30,
        )
        resp.raise_for_status()


def main() -> None:
    pan_map = load_client_pan_map()
    all_rows: list[dict] = []

    for kind, name, raw in fetch_gmail_feeds():
        if kind == "zip":
            try:
                files = extract_zip_bytes(raw)
            except Exception as exc:
                print(f"ZIP decrypt failed for {name}: {exc}")
                continue
            for inner_name, inner_bytes in files.items():
                low = inner_name.lower()
                if low.endswith(".csv"):
                    df = pd.read_csv(io.BytesIO(inner_bytes))
                    all_rows.extend(normalize_cams_df(df, pan_map))
                elif low.endswith(".xlsx"):
                    all_rows.extend(normalize_nse_xlsx_bytes(inner_bytes, pan_map))
        elif kind == "csv":
            df = pd.read_csv(io.BytesIO(raw))
            all_rows.extend(normalize_cams_df(df, pan_map))
        elif kind == "xlsx":
            all_rows.extend(normalize_nse_xlsx_bytes(raw, pan_map))

    upsert_orders(all_rows)
    print(f"Synced {len(all_rows)} normalized order rows.")


if __name__ == "__main__":
    main()
