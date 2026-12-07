"""Single-worker Word-to-PDF service. Job IDs are temporary bearer tokens."""
import atexit
import os
import queue
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unicodedata
import uuid
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from flask import Flask, jsonify, render_template, request, send_file

app = Flask(__name__)
MIB = 1024 * 1024
MAX_FILE_SIZE = 50 * MIB
MAX_BATCH_SIZE = 100 * MIB
MAX_FILES = 10
MAX_ACTIVE = 10
MAX_JOBS = 32
MAX_PDF_SIZE = 80 * MIB
MAX_RESULT_BYTES = 256 * MIB
MAX_ZIP_SIZE = 120 * MIB
TTL = 3600
TIMEOUT = 120
ACTIVE = {"receiving", "queued", "converting"}
app.config.update(MAX_CONTENT_LENGTH=MAX_BATCH_SIZE + MIB,
                  MAX_FORM_PARTS=32, MAX_FORM_MEMORY_SIZE=500_000)

# Render/Gunicorn must run exactly one worker, without preload.
# No upload paths, document names, or converter stderr are written to logs.
runtime = tempfile.TemporaryDirectory(prefix="docx2pdf-")
ROOT = Path(runtime.name)
atexit.register(runtime.cleanup)
jobs = {}
lock = threading.RLock()
waiting = queue.Queue(maxsize=MAX_ACTIVE)


class ConversionError(Exception):
    pass


def safe_stem(name):
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    name = unicodedata.normalize("NFC", Path(name).stem)
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", name).strip(" .")
    name = name.encode("utf-8")[:160].decode("utf-8", "ignore").rstrip(" .")
    if not name:
        name = "document"
    if name.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *("COM"+str(i) for i in range(1,10)), *("LPT"+str(i) for i in range(1,10))}:
        name = "_" + name
    return name


def validate_document(path, ext):
    if ext == ".doc":
        with path.open("rb") as stream:
            if stream.read(8) != bytes.fromhex("D0CF11E0A1B11AE1"):
                raise ConversionError("Word形式の .doc ファイルではありません。")
        return
    try:
        with zipfile.ZipFile(path) as archive:
            entries = archive.infolist()
            names = {entry.filename for entry in entries}
            if not {"[Content_Types].xml", "word/document.xml"} <= names:
                raise ConversionError("Word形式の .docx ファイルではありません。")
            if len(entries) > 5000 or sum(e.file_size for e in entries) > 200 * MIB:
                raise ConversionError("文書の展開サイズが上限を超えています。")
            if len(names) != len(entries) or any(e.flag_bits & 1 for e in entries):
                raise ConversionError("暗号化・不正な構造の文書には対応していません。")
            for entry in entries:
                name = entry.filename
                if name.startswith("/") or "\\" in name or ".." in name.split("/"):
                    raise ConversionError("文書内に不正なファイル名があります。")
                if name.lower().endswith("vbaproject.bin"):
                    raise ConversionError("マクロ付き文書には対応していません。")
                if name.endswith(".rels"):
                    if entry.file_size > MIB:
                        raise ConversionError("文書内の参照情報が大きすぎます。")
                    raw = archive.read(entry)
                    # Reject DTD/entity declarations even in UTF-16 XML.
                    normalized = raw.replace(b"\x00", b"").upper()
                    if b"<!DOCTYPE" in normalized or b"<!ENTITY" in normalized:
                        raise ConversionError("文書内の参照情報が不正です。")
                    for rel in ElementTree.fromstring(raw):
                        if rel.get("TargetMode", "").lower() == "external" and not rel.get("Type", "").endswith("/hyperlink"):
                            raise ConversionError("外部画像・外部テンプレート等の参照を含む文書には対応していません。")
    except (zipfile.BadZipFile, ElementTree.ParseError, RuntimeError, NotImplementedError, OSError) as exc:
        raise ConversionError("破損または暗号化された Word 文書です。") from exc


def save_upload(file, target):
    size = 0
    with target.open("xb") as dest:
        while chunk := file.stream.read(256 * 1024):
            size += len(chunk)
            if size > MAX_FILE_SIZE:
                raise ConversionError("1ファイルの上限は50MBです。")
            dest.write(chunk)
    if size == 0:
        raise ConversionError("空のファイルは変換できません。")


def convert_document(source, work):
    profile = work / "profile"
    user = profile / "user"
    user.mkdir(parents=True)
    # Very-high macro security, isolated profile; not a security sandbox.
    (user / "registrymodifications.xcu").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<oor:items xmlns:oor="http://openoffice.org/2001/registry">'
        '<item oor:path="/org.openoffice.Office.Common/Security/Scripting">'
        '<prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop>'
        '</item></oor:items>', encoding="utf-8")
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
           "HOME": str(work), "TMPDIR": str(work), "LANG": "C.UTF-8",
           "SAL_USE_VCLPLUGIN": "svp"}
    args = ["soffice", "-env:UserInstallation=" + profile.as_uri(),
            "--headless", "--nologo", "--nodefault", "--nofirststartwizard",
            "--norestore", "--convert-to", "pdf:writer_pdf_Export",
            "--outdir", str(work), str(source)]
    try:
        with subprocess.Popen(args, env=env, cwd=work, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, start_new_session=True) as proc:
            try:
                code = proc.wait(timeout=TIMEOUT)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
                raise ConversionError("変換が時間内に完了しませんでした。文書を分割してお試しください。")
    except FileNotFoundError as exc:
        raise ConversionError("変換エンジンが利用できません。") from exc
    pdf = work / "source.pdf"
    if code or not pdf.is_file():
        raise ConversionError("PDFを生成できませんでした。保護設定や文書の破損をご確認ください。")
    with pdf.open("rb") as stream:
        if stream.read(5) != b"%PDF-":
            raise ConversionError("正常なPDFを生成できませんでした。")
    if not 0 < pdf.stat().st_size <= MAX_PDF_SIZE:
        raise ConversionError("変換後のPDFが80MBの上限を超えました。")
    return pdf


def expire_locked():
    now = time.time()
    for jid, job in list(jobs.items()):
        if job.get("expires_at", float("inf")) <= now:
            jobs.pop(jid)
            shutil.rmtree(ROOT / jid, ignore_errors=True)


def finish_error(jid, message):
    shutil.rmtree(ROOT / jid, ignore_errors=True)
    with lock:
        jobs[jid].update(status="error", error=message, expires_at=int(time.time()) + TTL)


def worker():
    while True:
        jid, source = waiting.get()
        work = ROOT / jid
        try:
            with lock:
                jobs[jid]["status"] = "converting"
            pdf = convert_document(source, work)
            size = pdf.stat().st_size
            # Retain only the generated PDF; delete source, profile and scratch data.
            for child in work.iterdir():
                if child != pdf:
                    if child.is_dir() and not child.is_symlink():
                        shutil.rmtree(child)
                    else:
                        child.unlink()
            with lock:
                expire_locked()
                used = sum(j.get("file_size", 0) for j in jobs.values())
                if used + size > MAX_RESULT_BYTES:
                    raise ConversionError("サーバーの保存容量が一時的に不足しています。時間をおいてお試しください。")
                jobs[jid].update(status="done", file_size=size, expires_at=int(time.time()) + TTL)
        except ConversionError as exc:
            finish_error(jid, str(exc))
        except Exception:
            # Do not expose exception text (may contain paths or document content).
            app.logger.error("Conversion failed")
            finish_error(jid, "変換処理に失敗しました。文書を確認して再試行してください。")
        finally:
            waiting.task_done()


def sweeper():
    while True:
        time.sleep(30)
        with lock:
            expire_locked()


threading.Thread(target=worker, daemon=True, name="conversion-worker").start()
threading.Thread(target=sweeper, daemon=True, name="job-cleanup").start()


@app.before_request
def reject_cross_site():
    if request.method in {"POST", "DELETE"} and request.headers.get("Sec-Fetch-Site") == "cross-site":
        return jsonify(error="別サイトからの操作はできません。"), 403


@app.after_request
def response_headers(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    if response.mimetype == "text/html":
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self'; base-uri 'none'; object-src 'none'; form-action 'self'"
    return response


@app.errorhandler(413)
def too_large(_):
    return jsonify(error="一度に10ファイル・合計100MBまで選択できます。"), 413


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/healthz")
def health():
    return jsonify(status="ok", version="2.0.0")


@app.post("/upload")
def upload():
    files = request.files.getlist("files")
    if not files or len(files) > MAX_FILES:
        return jsonify(error="1〜10ファイルを選択してください。"), 400
    results = []
    for file in files:
        original = (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1]
        ext = Path(original).suffix.lower()
        name = safe_stem(original) + ext
        if ext not in {".docx", ".doc"}:
            results.append(dict(name=name, error="DOCX/DOCのみ対応しています。"))
            continue
        jid = uuid.uuid4().hex
        work = ROOT / jid
        with lock:
            expire_locked()
            if len(jobs) >= MAX_JOBS or sum(j["status"] in ACTIVE for j in jobs.values()) >= MAX_ACTIVE:
                results.append(dict(name=name, error="変換が混み合っています。少し時間をおいて再試行してください。"))
                continue
            jobs[jid] = dict(status="receiving", original_name=name, output_name=safe_stem(original) + ".pdf")
        try:
            work.mkdir(mode=0o700)
            source = work / ("source" + ext)
            save_upload(file, source)
            validate_document(source, ext)
            with lock:
                jobs[jid]["status"] = "queued"
                waiting.put_nowait((jid, source))
            results.append(dict(name=name, job_id=jid))
        except ConversionError as exc:
            shutil.rmtree(work, ignore_errors=True)
            with lock:
                jobs.pop(jid, None)
            results.append(dict(name=name, error=str(exc)))
        except Exception:
            shutil.rmtree(work, ignore_errors=True)
            with lock:
                jobs.pop(jid, None)
            results.append(dict(name=name, error="ファイルを受け付けられませんでした。"))
    return jsonify(jobs=results)


@app.get("/status/<jid>")
def status(jid):
    with lock:
        expire_locked()
        job = jobs.get(jid)
        if not job:
            return jsonify(error="ファイルが見つからないか、保存期限が切れました。"), 404
        return jsonify(dict(job))


def pdf_response(jid, attachment):
    with lock:
        expire_locked()
        job = jobs.get(jid)
        if not job or job["status"] != "done":
            return jsonify(error="PDFが見つからないか、保存期限が切れました。"), 404
        try:
            stream = (ROOT / jid / "source.pdf").open("rb")
        except FileNotFoundError:
            return jsonify(error="PDFの保存期限が切れました。"), 410
        name = job["output_name"]
    try:
        return send_file(stream, as_attachment=attachment, download_name=name,
                         mimetype="application/pdf", conditional=False)
    except Exception:
        stream.close()
        raise


@app.get("/download/<jid>")
def download(jid):
    return pdf_response(jid, True)


@app.get("/preview/<jid>")
def preview(jid):
    return pdf_response(jid, False)


@app.delete("/jobs/<jid>")
def delete_job(jid):
    with lock:
        expire_locked()
        job = jobs.get(jid)
        if not job:
            return "", 204
        if job["status"] in ACTIVE:
            return jsonify(error="変換中は削除できません。"), 409
        jobs.pop(jid)
        shutil.rmtree(ROOT / jid, ignore_errors=True)
    return "", 204


def unique_name(name, used):
    stem = Path(name).stem
    candidate = name
    i = 2
    while candidate.casefold() in used:
        candidate = f"{stem} ({i}).pdf"
        i += 1
    used.add(candidate.casefold())
    return candidate


@app.post("/download-zip")
def download_zip():
    data = request.get_json(silent=True)
    ids = data.get("job_ids") if isinstance(data, dict) else None
    if not isinstance(ids, list) or not 1 <= len(ids) <= MAX_JOBS or not all(isinstance(i, str) and re.fullmatch("[0-9a-f]{32}", i) for i in ids) or len(set(ids)) != len(ids):
        return jsonify(error="保存対象が正しくありません。"), 400
    streams = []
    archive = None
    try:
        with lock:
            expire_locked()
            selected = [jobs.get(jid) for jid in ids]
            if any(not j or j["status"] != "done" for j in selected):
                return jsonify(error="保存期限切れのファイルがあります。"), 404
            if sum(j["file_size"] for j in selected) > MAX_ZIP_SIZE:
                return jsonify(error="ZIPは合計120MBまでです。個別に保存してください。"), 400
            for jid, job in zip(ids, selected):
                streams.append((job["output_name"], (ROOT / jid / "source.pdf").open("rb")))
        archive = tempfile.TemporaryFile(dir=ROOT)
        used = set()
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as zipped:
            for name, stream in streams:
                with zipped.open(unique_name(name, used), "w") as dest:
                    shutil.copyfileobj(stream, dest, length=256 * 1024)
        archive.seek(0)
        response = send_file(archive, as_attachment=True, download_name="converted-pdfs.zip",
                             mimetype="application/zip", conditional=False)
        archive = None  # response owns the stream
        return response
    except FileNotFoundError:
        return jsonify(error="保存期限切れのファイルがあります。"), 410
    finally:
        for _, stream in streams:
            stream.close()
        if archive is not None:
            archive.close()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=False)
