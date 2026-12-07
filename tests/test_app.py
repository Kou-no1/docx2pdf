import io
import shutil
import subprocess
import threading
import time
import unittest
import zipfile
from unittest.mock import patch

import app as service


def word_file(external=False):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as z:
        z.writestr("[Content_Types].xml", """<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>""")
        z.writestr("_rels/.rels", """<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>""")
        z.writestr("word/document.xml", """<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>日本語の変換テスト</w:t></w:r></w:p><w:sectPr><w:pgSz w:w="11906" w:h="16838"/></w:sectPr></w:body></w:document>""")
        if external:
            z.writestr("word/_rels/document.xml.rels", """<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="https://example.invalid/a.png" TargetMode="External"/></Relationships>""")
    stream.seek(0)
    return stream


def fake_convert(source, work):
    path = work / "source.pdf"
    path.write_bytes(b"%PDF-1.7\nfake fixture")
    (work / "profile").mkdir()
    return path


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.client = service.app.test_client()
        self.ids = []

    def tearDown(self):
        for jid in self.ids:
            self.client.delete("/jobs/" + jid)

    def upload(self, pairs):
        response = self.client.post("/upload", data={"files": pairs})
        self.assertEqual(response.status_code, 200)
        result = response.json["jobs"]
        self.ids += [j["job_id"] for j in result if "job_id" in j]
        return result

    def wait(self, jid, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = self.client.get("/status/" + jid).json
            if result["status"] in {"done", "error"}:
                return result
            time.sleep(.03)
        self.fail("conversion did not finish")

    def test_health_and_ui(self):
        self.assertEqual(self.client.get("/healthz").json["status"], "ok")
        result = self.client.get("/")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.headers["Cache-Control"], "no-store")
        with self.client.get("/static/app.js") as script:
            self.assertEqual(script.status_code, 200)

    def test_invalid_and_external(self):
        results = self.upload([(io.BytesIO(b"bad"), "a.docx"),
                               (io.BytesIO(b""), "b.doc"),
                               (word_file(True), "c.docx"),
                               (io.BytesIO(b"abc"), "a.txt")])
        self.assertTrue(all("error" in r for r in results))

    def test_limit(self):
        response = self.client.post("/upload", data={"files": [(io.BytesIO(b"x"), f"{i}.doc") for i in range(11)]})
        self.assertEqual(response.status_code, 400)
        with patch.object(service, "MAX_FILE_SIZE", 16):
            self.assertIn("error", self.upload([(word_file(), "large.docx")])[0])

    def test_cross_site(self):
        self.assertEqual(self.client.post("/upload", headers={"Sec-Fetch-Site": "cross-site"}).status_code, 403)

    def test_conversion_download_zip_delete(self):
        with patch.object(service, "convert_document", fake_convert):
            rows = self.upload([(word_file(), "配布.docx"), (word_file(), "配布.docx")])
            ids = [r["job_id"] for r in rows]
            for jid in ids:
                result = self.wait(jid)
                self.assertEqual(result["status"], "done")
                self.assertNotIn("pdf_path", result)
                self.assertEqual([p.name for p in (service.ROOT / jid).iterdir()], ["source.pdf"])
                with self.client.get("/download/" + jid) as pdf:
                    self.assertTrue(pdf.data.startswith(b"%PDF-"))
                    self.assertIn("attachment", pdf.headers["Content-Disposition"])
                with self.client.get("/preview/" + jid) as preview:
                    self.assertIn("inline", preview.headers["Content-Disposition"])
            with self.client.post("/download-zip", json={"job_ids": ids}) as response:
                self.assertEqual(response.status_code, 200)
                with zipfile.ZipFile(io.BytesIO(response.data)) as z:
                    self.assertEqual(z.namelist(), ["配布.pdf", "配布 (2).pdf"])
            self.assertEqual(self.client.post("/download-zip", json={"job_ids": [ids[0], ids[0]]}).status_code, 400)
            self.assertEqual(self.client.delete("/jobs/" + ids[0]).status_code, 204)
            self.assertFalse((service.ROOT / ids[0]).exists())
            self.assertEqual(self.client.get("/download/" + ids[0]).status_code, 404)
            with service.lock:
                service.jobs[ids[1]]["expires_at"] = 0
            self.assertEqual(self.client.get("/status/" + ids[1]).status_code, 404)
            self.assertFalse((service.ROOT / ids[1]).exists())

    def test_failed_conversion_cleans_source(self):
        with patch.object(service, "convert_document", side_effect=service.ConversionError("変換失敗")):
            jid = self.upload([(word_file(), "test.docx")])[0]["job_id"]
            self.assertEqual(self.wait(jid)["status"], "error")
            self.assertFalse((service.ROOT / jid).exists())

    def test_bounded_queue_and_active_delete(self):
        entered = threading.Event()
        release = threading.Event()

        def blocked(source, work):
            entered.set()
            if not release.wait(10):
                raise service.ConversionError("test timeout")
            return fake_convert(source, work)

        with patch.object(service, "MAX_ACTIVE", 2), patch.object(service, "convert_document", blocked):
            try:
                first = self.upload([(word_file(), "first.docx")])[0]["job_id"]
                self.assertTrue(entered.wait(5))
                second = self.upload([(word_file(), "second.docx")])[0]["job_id"]
                self.assertEqual(self.client.get("/status/" + first).json["status"], "converting")
                self.assertEqual(self.client.get("/status/" + second).json["status"], "queued")
                self.assertEqual(self.client.delete("/jobs/" + second).status_code, 409)
                self.assertIn("error", self.upload([(word_file(), "third.docx")])[0])
            finally:
                release.set()
            self.assertEqual(self.wait(first)["status"], "done")
            self.assertEqual(self.wait(second)["status"], "done")

    @unittest.skipUnless(shutil.which("soffice"), "LibreOffice not installed")
    def test_real_japanese_docx(self):
        jid = self.upload([(word_file(), "日本語.docx")])[0]["job_id"]
        result = self.wait(jid, timeout=125)
        self.assertEqual(result["status"], "done", result)
        with self.client.get("/download/" + jid) as response:
            self.assertTrue(response.data.startswith(b"%PDF-"))
            self.assertGreater(len(response.data), 500)
            if shutil.which("pdftotext"):
                extracted = subprocess.run(["pdftotext", "-", "-"], input=response.data, capture_output=True, check=True).stdout.decode("utf-8")
                self.assertIn("日本語の変換テスト", "".join(extracted.split()))


if __name__ == "__main__":
    unittest.main()
