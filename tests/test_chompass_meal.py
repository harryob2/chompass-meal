"""Offline tests: a fake WebDAV server and a stubbed Gemini. Run: python3 -m unittest discover tests"""

import base64
import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="chompass-meal-test-"))
MEDIA = TMP / "media"
(MEDIA / "inbound").mkdir(parents=True)


class FakeDav(BaseHTTPRequestHandler):
    doc = None
    puts = 0
    fail_next_put_with_412 = False

    def log_message(self, *a):
        pass

    def _etag(self):
        return '"' + hashlib.sha256(json.dumps(FakeDav.doc, sort_keys=True).encode()).hexdigest()[:16] + '"'

    def _authed(self):
        want = "Basic " + base64.b64encode(b"tester:s3cret").decode()
        if self.headers.get("Authorization") != want:
            self.send_response(401)
            self.end_headers()
            return False
        return True

    def do_GET(self):
        if not self._authed():
            return
        body = json.dumps(FakeDav.doc).encode()
        self.send_response(200)
        self.send_header("ETag", self._etag())
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_PUT(self):
        if not self._authed():
            return
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if FakeDav.fail_next_put_with_412:
            FakeDav.fail_next_put_with_412 = False
            # someone else (the phone) changed the file in between
            FakeDav.doc["water"].append({"id": "phone-change", "updated_at": "2026-01-01T00:00:00Z"})
        if self.headers.get("If-Match") != self._etag():
            self.send_response(412)
            self.end_headers()
            return
        FakeDav.doc = json.loads(body)
        FakeDav.puts += 1
        self.send_response(204)
        self.end_headers()


SERVER = ThreadingHTTPServer(("127.0.0.1", 0), FakeDav)
threading.Thread(target=SERVER.serve_forever, daemon=True).start()

os.environ.update({
    "CHOMPASS_MEAL_ENV": str(TMP / "none.env"),
    "CHOMPASS_WEBDAV_URL": f"http://127.0.0.1:{SERVER.server_port}/dav/Chompass-sync.json",
    "CHOMPASS_WEBDAV_USER": "tester",
    "CHOMPASS_WEBDAV_PASSWORD": "s3cret",
    "CHOMPASS_TZ": "Europe/London",
    "CHOMPASS_STATE_DIR": str(TMP / "state"),
    "CHOMPASS_MEDIA_DIRS": str(MEDIA),
    "GEMINI_API_KEY": "test-key-not-used",
})
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import chompass_meal as cm  # noqa: E402

FIXTURE = {
    "export": {"app": "Chompass", "kind": "sync", "format_version": "1.5", "generated_at": "2026-12-01T00:00:00Z"},
    "food_entries": [], "weights": [], "body_fat": [], "measurements": [], "water": [],
    "favorites": [], "recipes": [],
}

PORRIDGE = {
    "name": "Granola Porridge", "emoji": "🥣", "meal_type": "breakfast", "date": "2026-12-10", "time": "08:30",
    "quantity_g": 999, "calories": 999, "protein_g": 1, "carbs_g": 1, "fat_g": 1, "kind": "mixed_dish",
    "confidence": "medium", "assumptions": "60 g oats, 50 g granola, 120 g yogurt",
    "constituents": [
        {"name": "Oats", "quantity_g": 60, "calories": 227, "protein_g": 8, "carbs_g": 36, "fat_g": 4, "fiber_g": 5.5},
        {"name": "Water", "quantity_g": 200, "calories": 0, "protein_g": 0, "carbs_g": 0, "fat_g": 0, "fiber_g": None},
        {"name": "Granola", "quantity_g": 50, "calories": 242, "protein_g": 5, "carbs_g": 30, "fat_g": 10, "fiber_g": 3.5},
    ],
}
BAR = {"name": "Protein Bar", "emoji": "🍫", "meal_type": "snack", "date": "2026-12-10", "time": "23:00",
       "quantity_g": 55, "calories": 225, "protein_g": 15.4, "carbs_g": 14, "fat_g": 11, "kind": "packaged_or_chain",
       "constituents": [], "confidence": "high", "assumptions": "one bar"}


def run(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cm.main(list(argv))
    return code, (json.loads(out.getvalue()) if out.getvalue() else None), err.getvalue()


class ChompassMealTests(unittest.TestCase):
    def setUp(self):
        FakeDav.doc = json.loads(json.dumps(FIXTURE))
        FakeDav.puts = 0
        self.calls = []
        self.answers = []

        def fake_gemini(prompt, parts=None, retries=2):
            self.calls.append((prompt, parts or []))
            return self.answers.pop(0), ["fake query"]

        cm.gemini = fake_gemini

    def test_log_writes_full_chompass_rows(self):
        self.answers = [{"items": [PORRIDGE, BAR]}]
        code, out, err = run("log", "porridge for breakfast and a protein bar", "--date", "2026-12-10")
        self.assertEqual(code, 0, err)
        rows = FakeDav.doc["food_entries"]
        self.assertEqual(len(rows), 2)
        porridge = rows[0]
        # dish totals come from the constituents; a null (water fibre) does not blank the total
        self.assertEqual(porridge["calories"], 469)
        self.assertEqual(porridge["fiber_g"], 9.0)
        self.assertEqual(porridge["quantity_g"], 310)
        self.assertEqual(len(porridge["constituents"]), 3)
        self.assertTrue(porridge["updated_at"].endswith("Z"))
        self.assertIsNone(porridge["deleted_at"])
        self.assertEqual(porridge["timestamp"], "2026-12-10T08:30:00Z")  # London = UTC in December
        self.assertIn("60 g oats", porridge["note"])
        for k in cm.NUTRIENTS + ["id", "source", "serving_unit_options", "constituents", "grounding"]:
            self.assertIn(k, porridge)
        self.assertEqual(porridge["source"], "ai_estimated")
        self.assertEqual(out["day_totals"]["2026-12-10"]["calories"], 469 + 225)

    def test_repair_pass_when_mixed_dish_lacks_constituents(self):
        flat = dict(PORRIDGE, constituents=[])
        self.answers = [{"items": [flat]}, {"items": [PORRIDGE]}]
        code, out, err = run("log", "porridge", "--date", "2026-12-10", "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.calls), 2)
        self.assertIn("Fix required", self.calls[1][0])
        self.assertEqual(FakeDav.puts, 0)  # dry run never writes

    def test_retry_on_412(self):
        self.answers = [{"items": [BAR]}]
        FakeDav.fail_next_put_with_412 = True
        code, out, err = run("log", "a protein bar", "--date", "2026-12-10")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(FakeDav.doc["food_entries"]), 1)
        self.assertEqual(FakeDav.doc["water"][0]["id"], "phone-change")  # the other writer's change survives

    def test_delete_is_a_tombstone_and_update_scales(self):
        self.answers = [{"items": [PORRIDGE]}]
        run("log", "porridge", "--date", "2026-12-10")
        eid = FakeDav.doc["food_entries"][0]["id"]
        code, out, err = run("update", eid[:8], '{"quantity_g": 620}', "--scale-to-grams")
        self.assertEqual(code, 0, err)
        row = FakeDav.doc["food_entries"][0]
        self.assertEqual(row["calories"], 938)
        self.assertEqual(row["source"], "manually_edited")
        code, out, err = run("delete", eid[:8])
        self.assertEqual(code, 0, err)
        row = FakeDav.doc["food_entries"][0]
        self.assertIsNotNone(row["deleted_at"])  # row kept: removing it would be undone by the app's merge
        self.assertEqual(row["deleted_at"], row["updated_at"])
        code, out, _ = run("day", "2026-12-10")
        self.assertEqual(out["entries"], [])

    def test_media_is_confined_and_sniffed(self):
        jpg = MEDIA / "inbound" / "a.jpg"
        jpg.write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 100)
        ogg = MEDIA / "inbound" / "v.ogg"
        ogg.write_bytes(b"OggS" + b"0" * 100)
        self.answers = [{"items": [BAR], "transcript": "a protein bar"}]
        code, out, err = run("log", "--image", "media://inbound/a.jpg", "--audio", "media://inbound/v.ogg",
                             "--date", "2026-12-10")
        self.assertEqual(code, 0, err)
        mimes = [p["inlineData"]["mimeType"] for p in self.calls[0][1]]
        self.assertEqual(mimes, ["image/jpeg", "audio/ogg"])
        self.assertIn("from a photo and a voice note", FakeDav.doc["food_entries"][0]["note"])
        self.assertEqual(out["transcript"], "a protein bar")
        outside = TMP / "secret.jpg"
        outside.write_bytes(b"\xff\xd8\xff\xe0")
        code, _, err = run("log", "--image", str(outside))
        self.assertEqual(code, 1)
        self.assertIn("must be under", err)

    def test_wrong_password_is_reported(self):
        os.environ["CHOMPASS_WEBDAV_PASSWORD"] = "wrong"
        try:
            code, _, err = run("day", "2026-12-10")
        finally:
            os.environ["CHOMPASS_WEBDAV_PASSWORD"] = "s3cret"
        self.assertEqual(code, 1)
        self.assertIn("401", err)

    def test_real_environment_wins_over_env_file(self):
        # The MCP server sets CHOMPASS_NOTE per call; an env file that also sets it must not override it.
        import subprocess
        env_file = TMP / "note.env"
        env_file.write_text("CHOMPASS_NOTE=from the env file\nCHOMPASS_REGION=UK\n")
        env = dict(os.environ, CHOMPASS_MEAL_ENV=str(env_file), CHOMPASS_NOTE="Logged via Test (MCP)")
        env.pop("CHOMPASS_REGION", None)
        code = "import chompass_meal as cm; print(cm.NOTE); print(cm.REGION)"
        out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True,
                             cwd=Path(__file__).resolve().parents[1], check=True).stdout.splitlines()
        self.assertEqual(out, ["Logged via Test (MCP)", "UK"])

    def test_prompt_has_no_personal_defaults(self):
        self.assertNotIn("name is", cm.system_prompt())  # no CHOMPASS_USER_NAME set
        self.assertIn("food composition", cm.system_prompt())


if __name__ == "__main__":
    unittest.main()
