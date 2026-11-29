import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app


class VideoExportTests(unittest.TestCase):
    def setUp(self):
        self.old_project_state = dict(app.project_state)

    def tearDown(self):
        app.project_state.clear()
        app.project_state.update(self.old_project_state)

    def test_export_failure_always_releases_running_state(self):
        with tempfile.TemporaryDirectory() as value:
            root = Path(value)
            manifest = root / "prompts.json"
            manifest.write_text(json.dumps({"segments": []}), encoding="utf-8")
            app.project_state.update(
                loaded=True,
                root=str(root),
                manifest=str(manifest),
                video_running=True,
                video_status="Đang chuẩn bị xuất video",
            )

            with patch.object(app.shutil, "which", return_value=None):
                app.run_video_export()

            self.assertFalse(app.project_state["video_running"])
            self.assertIn("Không tìm thấy FFmpeg", app.project_state["video_status"])


if __name__ == "__main__":
    unittest.main()
