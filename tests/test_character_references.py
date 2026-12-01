import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image

import app
from local_style import compose_local_prompts, normalize_local_style


class CharacterReferenceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.patches = [
            patch.object(app, "CHARACTER_REFERENCE_DIR", self.root / "references"),
            patch.object(app, "save_config"),
            patch.dict(app.config, {"styles": [], "selected_style_id": 0}),
        ]
        for current in self.patches:
            current.start()
        self.client = app.app.test_client()

    def tearDown(self):
        for current in reversed(self.patches):
            current.stop()
        self.directory.cleanup()

    def upload(self):
        image = io.BytesIO()
        Image.new("RGB", (32, 48), "teal").save(image, "PNG")
        image.seek(0)
        response = self.client.post("/api/styles/reference-images",
                                    data={"image": (image, "portrait.png")})
        self.assertEqual(response.status_code, 200)
        return response.json["image"]

    def test_uploaded_image_round_trips_through_style_and_restored_project(self):
        image = self.upload()
        local = {"guide": "2D", "camera": "rear", "characters": [
            {"name": "Jack", "description": "", "reference_images": [image]},
        ]}
        response = self.client.post("/api/styles", json={"name": "Story", "local": local})
        self.assertEqual(response.status_code, 200)
        style = response.json["style"]
        self.assertEqual(style["local"]["characters"][0]["reference_images"], [image])
        plan = {"presence": "people", "framing": "Medium", "scene": "Jack waits by the door."}
        with patch("local_style.request_scene", return_value=plan):
            prompt = compose_local_prompts(["Jack waits"], style["local"], lambda count: None)[0]
        self.assertIn("CAMERA: Rear view", prompt)
        self.assertIn("CHARACTER REFERENCES:", prompt)
        data = {"style": style, "segments": [{"id": 3, "content": "Jack waits", "prompt": prompt}]}
        restored = app.read_project_image_jobs(data, self.root, 1)
        self.assertEqual(restored[0]["character_references"], [{"character": "Jack", "image": image}])
        served = self.client.get(f"/api/styles/reference-images/{image}")
        self.assertEqual(served.status_code, 200)
        served.close()

    def test_bad_upload_and_missing_image_are_rejected(self):
        response = self.client.post("/api/styles/reference-images",
                                    data={"image": (io.BytesIO(b"not an image"), "bad.png")})
        self.assertEqual(response.status_code, 400)
        local = {"guide": "2D", "characters": [
            {"name": "Jack", "reference_images": ["a" * 64 + ".png"]},
        ]}
        self.assertEqual(self.client.post("/api/styles", json={"name": "Story", "local": local}).status_code, 400)
        local["characters"][0]["reference_images"] = ["../../secret.png"]
        with self.assertRaises(ValueError):
            normalize_local_style(local)

    def test_empty_scene_and_hand_insert_do_not_attach_character_portraits(self):
        image = self.upload()
        style = {"guide": "2D", "characters": [
            {"slot": 0, "name": "Jack", "description": "Teal shirt", "reference_images": [image]},
        ]}
        for presence in ("none", "partial"):
            with self.subTest(presence=presence), patch("local_style.request_scene", return_value={
                "presence": presence, "framing": "Close-up", "scene": "Jack's wallet on the table.",
            }):
                prompt = compose_local_prompts(["Wallet"], style, lambda count: None)[0]
                self.assertNotIn("CHARACTER REFERENCES:", prompt)
                self.assertNotIn("Teal shirt", prompt)

    def test_generation_passes_job_references_and_camera_to_flow(self):
        image = self.upload()
        controller = Mock(page=SimpleNamespace(url=app.FLOW_URL))
        with (
            patch.object(app, "jobs", [{"id": 1, "camera": "high",
                                      "character_references": [{"character": "Jack", "image": image}]}]),
            patch.object(app, "enforce_browser_display_mode"),
            patch.object(app.flow_direct, "run_task", return_value=[{"key": "image"}]) as run,
            patch.object(app, "persist_result_images", return_value=["result.png"]),
        ):
            app._generate_one_locked({"id": 7}, "CAMERA: Medium shot\nJack waits.", 1, prepared=controller)
        self.assertEqual(run.call_args.kwargs["reference_images"], [str(app.CHARACTER_REFERENCE_DIR / image)])
        self.assertIn("CAMERA: High-angle shot", run.call_args.args[1])
        self.assertIn("Reference image 1: Jack", run.call_args.args[1])

    def test_camera_edit_persists_and_rejects_in_flight_job(self):
        manifest = self.root / "prompts.json"
        manifest.write_text('{"segments":[{"id":1,"content":"Jack waits"}]}', encoding="utf-8")
        job = {"id": 1, "prompt": "Jack waits", "status": "WAITING"}
        with (
            patch.object(app, "jobs", [job]),
            patch.dict(app.project_state, {"root": str(self.root), "manifest": str(manifest)}),
        ):
            response = self.client.patch("/api/jobs/1/camera", json={"camera": "pov"})
            self.assertEqual(response.status_code, 200)
            data = app.read_project_manifest(manifest)
            restored = app.read_project_image_jobs(data, self.root, 1)
            self.assertEqual(restored[0]["camera"], "pov")
            job["status"] = "RUNNING"
            self.assertEqual(self.client.patch("/api/jobs/1/camera", json={"camera": "rear"}).status_code, 409)
            self.assertEqual(job["camera"], "pov")


if __name__ == "__main__":
    unittest.main()
