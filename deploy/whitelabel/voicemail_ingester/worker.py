#!/usr/bin/env python3
"""Ingest FreeSWITCH voicemail recordings into the PBX Prisma database.

This worker does not create or alter call CDRs. It requires a shared local
VOICEMAIL_STORAGE_ROOT between FreeSWITCH and the PBX backend.
"""

from __future__ import annotations

from gevent import monkey
monkey.patch_all()

import logging
import os
import queue
import re
import signal
import smtplib
import subprocess
import time
import uuid
from contextlib import contextmanager
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import unquote, urlsplit

import gevent
import greenswitch
import psycopg2

# Automatically load local .env if present
_env_file = Path(__file__).resolve().parent / ".env"
if _env_file.is_file():
    for _line in _env_file.read_text(encoding="utf-8").splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _v = _line.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip().strip("'\""))

ROOT = Path(os.getenv("VOICEMAIL_STORAGE_ROOT", "/var/lib/pbx-voicemail")).resolve()
INCOMING = ROOT / "incoming"
UUID = re.compile(r"^[0-9a-fA-F-]{36}$")
ID_RE = re.compile(r"^[0-9a-zA-Z_-]{1,64}$")
LOG = logging.getLogger("voicemail-ingester")
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
PENDING: queue.Queue[tuple[Path, str, str]] = queue.Queue(maxsize=10000)
RUNNING = True


def db_connect():
    value = os.getenv("VOICEMAIL_DATABASE_URL")
    if not value:
        raise ValueError("VOICEMAIL_DATABASE_URL is not set in environment or .env")
    parsed = urlsplit(value)
    if parsed.scheme not in ("postgresql", "postgres"):
        raise ValueError("VOICEMAIL_DATABASE_URL must be PostgreSQL")
    return psycopg2.connect(
        host=parsed.hostname, port=parsed.port or 5432,
        dbname=unquote(parsed.path.lstrip("/")),
        user=unquote(parsed.username or ""), password=unquote(parsed.password or ""),
        application_name="voicemail-ingester", connect_timeout=5,
    )


@contextmanager
def database():
    connection = db_connect()
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def parse_path(raw: str):
    try:
        path = Path(raw.split(" ", 1)[0]).resolve(strict=False)
        relative = path.relative_to(INCOMING)
        if len(relative.parts) != 3:
            return None
        tenant_id, box_id, filename = relative.parts
        call_uuid = Path(filename).stem
        if not ID_RE.fullmatch(tenant_id) or not ID_RE.fullmatch(box_id) or not UUID.fullmatch(call_uuid) or Path(filename).suffix.lower() != ".wav":
            return None
        return path, tenant_id, box_id, call_uuid
    except (ValueError, OSError):
        return None


def on_event(event):
    headers = event.headers if hasattr(event, "headers") else event
    event_type = headers.get("Event-Name", "")
    if event_type == "CHANNEL_EXECUTE_COMPLETE" and headers.get("Application", "").lower() != "record":
        return
    raw = headers.get("Record-File-Path") or headers.get("Application-Data") or ""
    parsed = parse_path(raw)
    if parsed:
        try:
            PENDING.put_nowait((parsed[0], headers.get("Caller-Caller-ID-Number", ""), headers.get("Caller-Destination-Number", "")))
        except queue.Full:
            LOG.error("Voicemail queue full; reconciler will retry %s", parsed[0])


def probe_duration(path: Path):
    result = subprocess.run([os.getenv("FFPROBE_BINARY", "ffprobe"), "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)], capture_output=True, text=True, timeout=15, check=True)
    return round(float(result.stdout.strip()) * 1000)


def unlink_retired_files(rows):
    removed = []
    for message_id, tenant_id, box_id, *_ in rows:
        try:
            (ROOT / tenant_id / box_id / f"{message_id}.wav").unlink(missing_ok=True)
            removed.append(message_id)
        except OSError:
            LOG.exception("Could not remove retired voicemail %s", message_id)
    if removed:
        try:
            with database() as connection:
                with connection.cursor() as cursor:
                    cursor.execute('UPDATE voicemail_messages SET "audioKey"=NULL WHERE id=ANY(%s) AND "deletedAt" IS NOT NULL', (removed,))
        except Exception:
            LOG.exception("Removed retired audio, but could not clear its database file references")


def trim_old_messages():
    """Keep the newest 20 messages per mailbox and recover interrupted file deletions."""
    with database() as connection:
        with connection.cursor() as cursor:
            cursor.execute('''SELECT b.id, b."tenantId"
                              FROM voicemail_boxes b
                              JOIN voicemail_messages m ON m."boxId"=b.id AND m.status='READY' AND m."deletedAt" IS NULL
                              GROUP BY b.id, b."tenantId"
                              HAVING COUNT(*) > 20''')
            boxes = cursor.fetchall()
    for box_id, tenant_id in boxes:
        with database() as connection:
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_advisory_xact_lock(hashtext(%s))', (tenant_id,))
                cursor.execute('''SELECT id, "tenantId", "boxId" FROM voicemail_messages
                                  WHERE "boxId"=%s AND status='READY' AND "deletedAt" IS NULL
                                  ORDER BY "createdAt" DESC, id DESC OFFSET 20''', (box_id,))
                retired = cursor.fetchall()
                if retired:
                    cursor.execute('UPDATE voicemail_messages SET "deletedAt"=NOW() WHERE id=ANY(%s)',
                                   ([row[0] for row in retired],))
        unlink_retired_files(retired)
    with database() as connection:
        with connection.cursor() as cursor:
            cursor.execute('''SELECT id, "tenantId", "boxId" FROM voicemail_messages
                              WHERE "deletedAt" IS NOT NULL AND "audioKey" IS NOT NULL''')
            deleted = cursor.fetchall()
    unlink_retired_files(deleted)


def ingest(path: Path, caller: str, called: str):
    parsed = parse_path(str(path))
    if not parsed or not path.is_file():
        return
    _, tenant_id, box_id, call_uuid = parsed
    if time.time() - path.stat().st_mtime < 2:
        gevent.sleep(2)
    with database() as connection:
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1 FROM voicemail_boxes WHERE "id"=%s AND "tenantId"=%s', (box_id, tenant_id))
            if not cursor.fetchone():
                LOG.warning("Ignoring file for unknown box %s", box_id)
                return
            cursor.execute('SELECT "id", "status" FROM voicemail_messages WHERE "boxId"=%s AND "callUuid"=%s', (box_id, call_uuid))
            row = cursor.fetchone()
            if row and row[1] == "READY":
                path.unlink(missing_ok=True)
                return
            message_id = row[0] if row else str(uuid.uuid4())
            if not row:
                cursor.execute('INSERT INTO voicemail_messages ("id", "tenantId", "boxId", "callUuid", "callerId", "calledNumber", "status") VALUES (%s,%s,%s,%s,%s,%s,\'PROCESSING\')', (message_id, tenant_id, box_id, call_uuid, caller[:100] or None, called[:100] or None))

    final_dir = ROOT / tenant_id / box_id
    final_dir.mkdir(parents=True, exist_ok=True, mode=0o2770)
    final = final_dir / f"{message_id}.wav"
    temporary = final_dir / f"{message_id}.{uuid.uuid4()}.tmp.wav"
    try:
        subprocess.run([os.getenv("FFMPEG_BINARY", "ffmpeg"), "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", str(path), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(temporary)], check=True, timeout=45, capture_output=True)
        temporary.chmod(0o640)
        duration_ms = probe_duration(temporary)
        size = temporary.stat().st_size
        if duration_ms < 500 or duration_ms > 125000 or size < 1000:
            raise ValueError("Empty or invalid voicemail recording")
        retired = []
        with database() as connection:
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_advisory_xact_lock(hashtext(%s))', (tenant_id,))
                cursor.execute('SELECT "voicemailStorageLimitMb" FROM tenant_features WHERE "tenantId"=%s', (tenant_id,))
                setting = cursor.fetchone()
                limit = int(setting[0]) * 1024 * 1024 if setting else 0
                cursor.execute('''SELECT id, "tenantId", "boxId", "audioBytes" FROM voicemail_messages
                                  WHERE "boxId"=%s AND status='READY' AND "deletedAt" IS NULL
                                  ORDER BY "createdAt" DESC, id DESC OFFSET 19''', (box_id,))
                retired = cursor.fetchall()
                cursor.execute("SELECT COALESCE(SUM(\"audioBytes\"),0) FROM voicemail_messages WHERE \"tenantId\"=%s AND \"status\"='READY' AND \"deletedAt\" IS NULL", (tenant_id,))
                used = int(cursor.fetchone()[0]) - sum(int(row[3]) for row in retired)
                if limit and used + size > limit:
                    raise ValueError("Tenant voicemail storage quota reached")
                temporary.replace(final)
                cursor.execute('UPDATE voicemail_messages SET "status"=\'READY\', "durationMs"=%s, "audioBytes"=%s, "audioKey"=%s WHERE "id"=%s', (duration_ms, size, f"{tenant_id}/{box_id}/{message_id}.wav", message_id))
                if retired:
                    cursor.execute('UPDATE voicemail_messages SET "deletedAt"=NOW() WHERE id=ANY(%s)',
                                   ([row[0] for row in retired],))
        path.unlink(missing_ok=True)
        unlink_retired_files(retired)
        LOG.info("Ingested voicemail %s for box %s", message_id, box_id)
        gevent.spawn(send_notification, message_id)
    except Exception:
        LOG.exception("Failed to ingest voicemail %s", path)
        with database() as connection:
            with connection.cursor() as cursor:
                cursor.execute('UPDATE voicemail_messages SET "status"=\'FAILED\' WHERE "id"=%s AND "status"<>\'READY\'', (message_id,))
        raise
    finally:
        temporary.unlink(missing_ok=True)


def send_notification(message_id: str):
    host = os.getenv("VOICEMAIL_SMTP_HOST", "")
    sender = os.getenv("VOICEMAIL_SMTP_FROM", "")
    if not host or not sender:
        return
    with database() as connection:
        with connection.cursor() as cursor:
            cursor.execute('''SELECT m."tenantId", m."boxId", m."callerId", m."notificationSentAt",
                                  b."name", b."notifyByEmail", b."notifyEmail"
                           FROM voicemail_messages m JOIN voicemail_boxes b ON b.id=m."boxId"
                           WHERE m.id=%s AND m.status='READY' AND m."deletedAt" IS NULL''', (message_id,))
            row = cursor.fetchone()
    if not row or row[3] or not row[5] or not row[6]:
        return
    path = ROOT / row[0] / row[1] / f"{message_id}.wav"
    if not path.is_file() or path.stat().st_size > 5 * 1024 * 1024:
        LOG.warning("Notification attachment unavailable or too large for %s", message_id)
        return
    email = EmailMessage()
    email["From"] = sender
    email["To"] = row[6]
    email["Subject"] = f"New voicemail in {row[4]}"
    email.set_content(f"A new voicemail from {row[2] or 'an unknown caller'} arrived in {row[4]}.")
    email.add_attachment(path.read_bytes(), maintype="audio", subtype="wav", filename=f"voicemail-{message_id}.wav")
    port = int(os.getenv("VOICEMAIL_SMTP_PORT", "587"))
    user = os.getenv("VOICEMAIL_SMTP_USER", "")
    password = os.getenv("VOICEMAIL_SMTP_PASSWORD", "")
    if port == 465:
        smtp = smtplib.SMTP_SSL(host, port, timeout=20)
    else:
        smtp = smtplib.SMTP(host, port, timeout=20)
        smtp.starttls()
    try:
        if user:
            smtp.login(user, password)
        smtp.send_message(email)
    finally:
        smtp.quit()
    with database() as connection:
        with connection.cursor() as cursor:
            cursor.execute('UPDATE voicemail_messages SET "notificationSentAt"=NOW() WHERE id=%s AND "notificationSentAt" IS NULL', (message_id,))


def processing_loop():
    while RUNNING:
        try:
            path, caller, called = PENDING.get(timeout=1)
            ingest(path, caller, called)
        except queue.Empty:
            pass
        except Exception:
            LOG.exception("Voicemail processing failed; file remains for reconciliation")


def reconcile_loop():
    last_trim = 0
    while RUNNING:
        try:
            if time.time() - last_trim >= 86400:
                trim_old_messages()
                last_trim = time.time()
            for path in INCOMING.glob("*/*/*.wav"):
                if time.time() - path.stat().st_mtime > 180:
                    try:
                        PENDING.put_nowait((path, "", ""))
                    except queue.Full:
                        break
            if os.getenv("VOICEMAIL_SMTP_HOST"):
                with database() as connection:
                    with connection.cursor() as cursor:
                        cursor.execute('''SELECT m.id FROM voicemail_messages m JOIN voicemail_boxes b ON b.id=m."boxId"
                                       WHERE m.status='READY' AND m."deletedAt" IS NULL AND m."notificationSentAt" IS NULL
                                       AND b."notifyByEmail"=true AND b."notifyEmail" IS NOT NULL
                                       ORDER BY m."createdAt" LIMIT 20''')
                        pending_notifications = [row[0] for row in cursor.fetchall()]
                for message_id in pending_notifications:
                    try: send_notification(message_id)
                    except Exception: LOG.exception("Notification failed for %s", message_id)
        except Exception:
            LOG.exception("Voicemail reconciliation failed")
        gevent.sleep(60)


def stop(*_):
    global RUNNING
    RUNNING = False


def main():
    os.umask(0o007)
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    INCOMING.mkdir(parents=True, exist_ok=True)
    gevent.spawn(processing_loop)
    gevent.spawn(reconcile_loop)
    while RUNNING:
        esl = None
        try:
            esl = greenswitch.InboundESL(
                host=os.getenv("FS_ESL_HOST", "127.0.0.1"),
                port=int(os.getenv("FS_ESL_PORT", "8021")),
                password=os.getenv("FS_ESL_PASSWORD", "ClueCon"),
            )
            esl.connect()
            esl.register_handle("*", on_event)
            esl.send("event plain RECORD_STOP CHANNEL_EXECUTE_COMPLETE")
            if hasattr(esl, "start"):
                esl.start()
            LOG.info("Listening for FreeSWITCH voicemail recording events")
            while RUNNING:
                if esl.send("api status") is None:
                    raise ConnectionError("ESL disconnected")
                gevent.sleep(30)
        except Exception:
            LOG.exception("ESL listener disconnected")
        finally:
            if esl:
                try: esl.stop()
                except Exception: pass
        gevent.sleep(5)


if __name__ == "__main__":
    main()
