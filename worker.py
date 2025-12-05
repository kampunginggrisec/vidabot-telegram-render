# worker.py
import os
import time
import asyncio
import pathlib
from dotenv import load_dotenv
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from telethon import TelegramClient
import pandas as pd

load_dotenv()

# --- ENV / config ---
API_ID = int(os.getenv("API_ID", "0"))
API_HASH = os.getenv("API_HASH", "")
SESSION_NAME = os.getenv("SESSION_NAME", "vidabot_session")
VIDABOT_USERNAME = os.getenv("VIDABOT_USERNAME", "")
SERVICE_ACCOUNT_FILE = os.getenv("SERVICE_ACCOUNT_FILE", "service_account.json")
SPREADSHEET_ID = os.getenv("SPREADSHEET_ID", "")
SHEET_NAME = os.getenv("SHEET_NAME", "Sheet1")
DRIVE_FOLDER_ID = os.getenv("DRIVE_FOLDER_ID", "")
POLL_INTERVAL = int(os.getenv("POLL_INTERVAL", "30"))
RESULT_TIMEOUT = int(os.getenv("RESULT_TIMEOUT", "600"))
DOWNLOAD_DIR = os.getenv("DOWNLOAD_DIR", "./downloads")

# column letters (A..E)
COL_STATUS = os.getenv("COL_STATUS", "D")
COL_RESULT = os.getenv("COL_RESULT", "E")

# validation
for name, v in [
    ("API_ID", API_ID), ("API_HASH", API_HASH), ("VIDABOT_USERNAME", VIDABOT_USERNAME),
    ("SERVICE_ACCOUNT_FILE", SERVICE_ACCOUNT_FILE), ("SPREADSHEET_ID", SPREADSHEET_ID),
    ("DRIVE_FOLDER_ID", DRIVE_FOLDER_ID)
]:
    if not v:
        raise SystemExit(f"Missing required ENV: {name}")

Path = pathlib.Path
Path(DOWNLOAD_DIR).mkdir(parents=True, exist_ok=True)

# --- Google setup ---
SCOPES = ["https://www.googleapis.com/auth/drive", "https://www.googleapis.com/auth/spreadsheets"]
creds = service_account.Credentials.from_service_account_file(SERVICE_ACCOUNT_FILE, scopes=SCOPES)
sheets = build("sheets", "v4", credentials=creds)
drive = build("drive", "v3", credentials=creds)

def read_sheet_values():
    rng = f"{SHEET_NAME}!A:E"
    res = sheets.spreadsheets().values().get(spreadsheetId=SPREADSHEET_ID, range=rng).execute()
    return res.get("values", [])

def update_cell(a1_range: str, value: str):
    sheets.spreadsheets().values().update(
        spreadsheetId=SPREADSHEET_ID,
        range=a1_range,
        valueInputOption="RAW",
        body={"values": [[value]]}
    ).execute()

def make_drive_public_and_get_url(file_id):
    try:
        drive.permissions().create(fileId=file_id, body={"type":"anyone", "role":"reader"}).execute()
    except Exception:
        pass
    return f"https://drive.google.com/file/d/{file_id}/view"

# --- Telegram client ---
client = TelegramClient(SESSION_NAME, API_ID, API_HASH)

async def send_prompt_and_wait_for_media(prompt: str, images: list, timeout: int = RESULT_TIMEOUT):
    """
    Simple flow:
    - get latest message id from vidabot (last_id)
    - send prompt (and optional image URLs)
    - poll messages from vidabot with id > last_id, return first message with media
    """
    # get last message id
    msgs = await client.get_messages(VIDABOT_USERNAME, limit=1)
    last_id = msgs[0].id if msgs else 0

    # if images provided and are URLs, send as text prompt containing URLs then prompt
    # (This respects simple workflows; adapt if you need multipart uploads)
    composed = ""
    if images:
        composed += " ".join(images) + "\n\n"
    composed += prompt

    await client.send_message(VIDABOT_USERNAME, composed)

    # poll for new messages
    start = time.time()
    while time.time() - start < timeout:
        msgs = await client.get_messages(VIDABOT_USERNAME, limit=10)
        for m in msgs:
            if m.id and m.id > last_id:
                if m.media:
                    # download
                    fname = f"vidabot_{m.id}.mp4"
                    fpath = str(Path(DOWNLOAD_DIR) / fname)
                    await m.download_media(file=fpath)
                    return fpath, None
                else:
                    # maybe text reply (error) — capture as error if last
                    text = m.message or ""
                    # if text contains recognizable error, return error
                    if "error" in text.lower() or "failed" in text.lower():
                        return None, f"bot_text: {text[:200]}"
                    # otherwise continue waiting
                    continue
        await asyncio.sleep(3)
    return None, "timeout"

async def process_once():
    vals = read_sheet_values()
    if not vals or len(vals) <= 1:
        print("Sheet kosong atau hanya header.")
        return
    rows = vals[1:]
    for idx, row in enumerate(rows, start=2):
        while len(row) < 5:
            row.append("")
        topic, scene, prompt, status, result = (row[0].strip(), row[1].strip(), row[2].strip(), row[3].strip(), row[4].strip())
        if not prompt or status.lower() == "completed":
            continue
        print(f"[Row {idx}] Processing: Topic='{topic}' Prompt='{prompt[:60]}'")
        # mark processing
        update_cell(f"{SHEET_NAME}!{COL_STATUS}{idx}", "processing")
        images = []
        if scene:
            images = [s.strip() for s in scene.split(",") if s.strip()]
        try:
            local_path, err = await send_prompt_and_wait_for_media(prompt, images, timeout=RESULT_TIMEOUT)
            if err:
                print(f"[Row {idx}] Error: {err}")
                update_cell(f"{SHEET_NAME}!{COL_STATUS}{idx}", f"error: {err[:100]}")
                continue
            if not local_path or not Path(local_path).exists():
                print(f"[Row {idx}] No file downloaded.")
                update_cell(f"{SHEET_NAME}!{COL_STATUS}{idx}", "error: no_file")
                continue
            # upload to Drive
            media = MediaFileUpload(local_path, resumable=True)
            meta = {"name": Path(local_path).name, "parents":[DRIVE_FOLDER_ID]}
            uploaded = drive.files().create(body=meta, media_body=media, fields="id").execute()
            file_id = uploaded.get("id")
            url = make_drive_public_and_get_url(file_id)
            update_cell(f"{SHEET_NAME}!{COL_RESULT}{idx}", url)
            update_cell(f"{SHEET_NAME}!{COL_STATUS}{idx}", "completed")
            print(f"[Row {idx}] Completed → {url}")
        except Exception as e:
            print(f"[Row {idx}] Unexpected error: {e}")
            update_cell(f"{SHEET_NAME}!{COL_STATUS}{idx}", f"error: {str(e)[:120]}")
        finally:
            # cleanup local file
            try:
                Path(local_path).unlink(missing_ok=True)
            except Exception:
                pass

async def main_loop():
    await client.start()
    print("Telethon client started.")
    while True:
        try:
            await process_once()
        except Exception as e:
            print("Main loop error:", e)
        await asyncio.sleep(POLL_INTERVAL)

if __name__ == "__main__":
    asyncio.get_event_loop().run_until_complete(main_loop())
