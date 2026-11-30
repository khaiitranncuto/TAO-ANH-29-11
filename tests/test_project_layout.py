import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app


class ProjectLayoutTests(unittest.TestCase):
    def test_manifest_write_retries_windows_lock_and_keeps_old_file_until_success(self):
        with tempfile.TemporaryDirectory() as value:
            target = Path(value) / "prompts.json"
            target.write_text('{"segments": []}', encoding="utf-8")
            original_replace = Path.replace
            attempts = []

            def replace(source, destination):
                attempts.append(source)
                if len(attempts) < 3:
                    self.assertEqual(target.read_text(), '{"segments": []}')
                    raise PermissionError("Windows sharing violation")
                return original_replace(source, destination)

            with patch.object(Path, "replace", replace), patch.object(app.time, "sleep"):
                app.write_project_manifest(self.manifest_data(), target)
            self.assertEqual(len(attempts), 3)
            self.assertEqual(app.read_project_manifest(target)["project_name"], "Demo")
            self.assertEqual(list(Path(value).glob("*.tmp")), [])

    def test_permanent_access_error_preserves_existing_manifest(self):
        with tempfile.TemporaryDirectory() as value:
            target = Path(value) / "prompts.json"
            target.write_text('{"segments": []}', encoding="utf-8")
            with patch.object(Path, "replace", side_effect=PermissionError("denied")), patch.object(app.time, "sleep"):
                with self.assertRaises(PermissionError):
                    app.write_project_manifest(self.manifest_data(), target)
            self.assertEqual(target.read_text(), '{"segments": []}')
            self.assertEqual(list(Path(value).glob("*.tmp")), [])

    def setUp(self):
        self.old_project_state = dict(app.project_state)
        self.old_last_manifest = app.config.get("last_project_manifest")

    def tearDown(self):
        app.project_state.clear()
        app.project_state.update(self.old_project_state)
        if self.old_last_manifest is None:
            app.config.pop("last_project_manifest", None)
        else:
            app.config["last_project_manifest"] = self.old_last_manifest

    @staticmethod
    def manifest_data():
        return {
            "version": 1,
            "project_name": "Demo",
            "segments": [{"id": 1, "content": "Một prompt", "prompt": ""}],
        }

    def test_new_project_has_two_folders_and_root_manifest(self):
        with tempfile.TemporaryDirectory() as value, patch.object(app, "save_config"):
            root = Path(value) / "Demo"
            manifest = root / "prompts.json"
            app.write_project_manifest(self.manifest_data(), manifest)
            data = app.activate_project(manifest)

            self.assertTrue((root / "01_AUDIO").is_dir())
            self.assertTrue((root / "02_IMAGE").is_dir())
            self.assertTrue(manifest.is_file())
            self.assertFalse((root / "02_PROMPT").exists())
            self.assertFalse((root / "03_IMAGE").exists())
            self.assertEqual(data["segments"][0]["image"], "02_IMAGE/1.png")

    def test_legacy_project_is_loaded_into_canonical_layout(self):
        with tempfile.TemporaryDirectory() as value, patch.object(app, "save_config"):
            root = Path(value) / "Legacy"
            legacy_manifest = root / "02_PROMPT" / "prompts.json"
            legacy_image = root / "03_IMAGE" / "1.png"
            legacy_image.parent.mkdir(parents=True)
            legacy_image.write_bytes(b"legacy-image")
            data = self.manifest_data()
            data["segments"][0]["image"] = "03_IMAGE/1.png"
            app.write_project_manifest(data, legacy_manifest)

            migrated = app.activate_project(legacy_manifest)

            canonical_manifest = root / "prompts.json"
            self.assertEqual(app.project_state["manifest"], str(canonical_manifest))
            self.assertTrue(canonical_manifest.is_file())
            self.assertEqual((root / "02_IMAGE" / "1.png").read_bytes(), b"legacy-image")
            self.assertFalse((root / "02_PROMPT").exists())
            self.assertFalse((root / "03_IMAGE").exists())
            saved = json.loads(canonical_manifest.read_text(encoding="utf-8"))
            self.assertEqual(saved["segments"][0]["image"], "02_IMAGE/1.png")
            self.assertEqual(migrated["segments"][0]["image"], "02_IMAGE/1.png")

    def test_quick_resume_keeps_existing_images_and_finishes_missing_work(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as value, patch.object(app, "save_config"), patch.object(app, "jobs", []):
            root = Path(value)
            manifest = root / "prompts.json"
            data = self.manifest_data()
            data["segments"] = [
                {"id": 1, "prompt": "First", "status": "DONE"},
                {"id": 2, "prompt": "Second", "status": "RUNNING"},
            ]
            app.write_project_manifest(data, manifest)
            image_dir = root / app.PROJECT_IMAGE_DIR
            image_dir.mkdir()
            first = image_dir / "1.png"
            Image.new("RGB", (512, 512)).save(first, compress_level=0)
            original = first.read_bytes()

            def start_images(_):
                self.assertEqual([job["status"] for job in app.jobs], ["DONE", "WAITING"])
                app.jobs[1]["status"] = "DONE"
                return app.jsonify(ok=True)

            def export_video():
                (root / "video_final.mp4").write_bytes(b"video")
                app.project_state["video_progress"] = 100
                return app.jsonify(ok=True)

            job = {"manifest": str(manifest), "project_root": str(root), "stage": "image"}
            with patch.dict(app.config["scheduler"], images_per_prompt=1), \
                    patch.object(app, "start_image_batch", side_effect=start_images), \
                    patch.object(app, "export_project_video", side_effect=export_video):
                app.run_automatic_render(job, lambda job, **fields: job.update(fields))

            self.assertEqual(job["stage"], "done")
            self.assertEqual(first.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
