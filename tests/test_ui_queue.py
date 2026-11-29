import tempfile
import unittest
from pathlib import Path

import app


class UiQueueTests(unittest.TestCase):
    def setUp(self):
        self.old_jobs = list(app.jobs)

    def tearDown(self):
        app.jobs.clear()
        app.jobs.extend(self.old_jobs)

    def test_style_manager_precedes_flow_settings_and_has_two_columns(self):
        response = app.app.test_client().get("/")
        html = response.get_data(as_text=True)

        self.assertLess(html.index('class="panel styles-panel'), html.index('class="panel accounts-panel'))
        self.assertIn('class="style-workspace"', html)
        self.assertIn('class="style-column style-create-column"', html)
        self.assertIn('class="style-column style-library-column"', html)
        self.assertIn('id="account-image-active-bar"', html)
        self.assertIn('id="account-image-active-label"', html)
        self.assertIn('id="account-image-progress">0/0', html)
        self.assertNotIn('id="image-progress-percent"', html)
        self.assertIn('id="jobs" class="job-grid"', html)
        self.assertNotIn("Prompt Ring", html)
        self.assertNotIn('id="active-style"', html)
        self.assertIn('class="queue-toolbar"', html)
        self.assertLess(html.index('id="start"'), html.index('id="load-project"'))
        self.assertLess(html.index('id="export-video"'), html.index('id="jobs"'))

    def test_queue_image_endpoint_only_serves_current_job_results(self):
        with tempfile.TemporaryDirectory() as value:
            image = Path(value) / "result.png"
            image.write_bytes(
                b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR"
                + (1024).to_bytes(4, "big") + (1024).to_bytes(4, "big") + (b"x" * 10_000)
            )
            app.jobs.clear()
            app.jobs.append({"id": 7, "result": str(image), "results": [str(image)]})
            client = app.app.test_client()

            response = client.get("/api/jobs/7/images/0")
            missing = client.get("/api/jobs/7/images/1")
            unrelated = client.get("/api/jobs/8/images/0")

            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.data.startswith(b"\x89PNG"))
            self.assertEqual(response.headers.get("Cache-Control"), "no-store")
            self.assertEqual(missing.status_code, 404)
            self.assertEqual(unrelated.status_code, 404)
            response.close()

    def test_queue_places_result_images_beside_prompt_on_desktop(self):
        css = (Path(__file__).parents[1] / "static" / "style.css").read_text(encoding="utf-8")
        script = (Path(__file__).parents[1] / "static" / "app.js").read_text(encoding="utf-8")

        self.assertIn('grid-template-areas:"head head" "prompt images" "detail detail"', css)
        self.assertIn('grid-area:images', css)
        self.assertIn('height:112px', css)
        self.assertIn('.job-card.has-result{border-color:', css)
        self.assertIn('.job-card.no-result{border-color:', css)
        self.assertIn('grid-template-areas:"head" "prompt" "images" "detail"', css)
        self.assertIn("resultCount?'has-result':'no-result'", script)
        self.assertNotIn('>${esc(j.status)}</span>', script)


if __name__ == "__main__":
    unittest.main()
