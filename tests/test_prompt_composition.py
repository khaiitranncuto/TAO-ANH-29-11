import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import patch

import app
from local_style import compose_local_prompts


class PromptCompositionTests(unittest.TestCase):
    def test_local_storyboard_parallelizes_independent_lines_and_keeps_their_order(self):
        style = {"guide": "Muted 2D colors", "characters": [
            {"slot": 0, "name": "Jack", "description": "Dusty teal shirt"},
        ]}
        plans = {
            "Street": {"framing": "Wide shot", "presence": "none",
             "scene": "Rain glistens on the empty street."},
            "Meal box": {"framing": "Insert shot", "presence": "partial",
             "scene": "Jack's hand places a meal box on the shelf."},
            "Reaction": {"framing": "Reaction close-up", "presence": "people",
             "scene": "Jack frowns."},
        }
        other_prompt_finished = Event()
        progress = []

        def scene(source):
            narration = source["CURRENT"]
            if narration == "Street":
                self.assertTrue(other_prompt_finished.wait(3))
            return plans[narration]

        def report(completed):
            progress.append(completed)
            other_prompt_finished.set()

        with patch("local_style.request_scene", side_effect=scene) as plan:
            prompts = compose_local_prompts(list(plans), style, report, threads=2)
        self.assertEqual(progress, [1, 2, 3])
        self.assertCountEqual([call.args[0] for call in plan.call_args_list],
                              [{"CURRENT": narration} for narration in plans])
        self.assertIn("No people", prompts[0])
        self.assertIn("Keep faces and full figures out of frame", prompts[1])
        self.assertTrue(all("Dusty teal shirt" not in prompt for prompt in prompts[:2]))
        self.assertIn("Jack: Dusty teal shirt", prompts[2])

    def test_configured_prompt_threads_are_saved_and_used_for_local_style(self):
        with (
            patch.dict(app.config["scheduler"]),
            patch.object(app, "save_config"),
            patch.object(app, "compose_local_prompts") as compose,
        ):
            client = app.app.test_client()
            response = client.post("/api/settings", json={"prompt_threads": "3"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json["scheduler"]["prompt_threads"], 3)
            self.assertEqual(client.post("/api/settings", json={"prompt_threads": 5}).status_code, 400)
            style = {"guide": "Muted 2D colors", "characters": []}
            progress = []
            app.compose_prompts_for_style(["Street"], {"local": style}, progress.append)
            compose.assert_called_once_with(["Street"], style, progress.append, threads=3)

    def test_reopen_and_start_images_use_saved_prompts_without_classification(self):
        old_jobs = list(app.jobs)
        saved_prompt = "AUDIO CONTENT:\nScene type: emotion\nLời dẫn đã phân loại"
        data = {"segments": [
            {"id": 1, "content": "Lời dẫn", "prompt": saved_prompt, "status": "RUNNING"},
            {"id": 2, "content": "Chưa tạo prompt", "prompt": "", "status": "AUDIO_WAITING"},
            {"id": 3, "content": "Lượt trước lỗi", "prompt": "Prompt đã tạo", "status": "FAILED"},
        ]}
        try:
            with (
                tempfile.TemporaryDirectory() as folder,
                patch.dict(app.project_state),
                patch.dict(app.config, {"accounts": []}),
                patch.dict(app.batch_timing),
                patch.object(app, "stop_event"),
                patch.object(app, "save_config"),
                patch.object(app, "add_log"),
                patch.object(app, "eligible_accounts", return_value=[{"id": 1}]),
                patch.object(app.threading, "Thread") as thread,
                patch.object(app, "iter_scene_type_batches") as classify,
            ):
                path = Path(folder) / "prompts.json"
                app.write_project_manifest(data, path)
                app.config["last_project_manifest"] = str(path)
                self.assertTrue(app.restore_last_project())
                response = app.app.test_client().post("/api/jobs/start", json={})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json["pending"], 2)
                self.assertEqual([(job["prompt"], job["status"]) for job in app.jobs],
                                 [(saved_prompt, "WAITING"), ("Prompt đã tạo", "RETRY")])
                classify.assert_not_called()
                thread.return_value.start.assert_called_once()
        finally:
            app.jobs[:] = old_jobs

    def test_style_is_separated_from_content_with_explicit_instruction(self):
        prompt = app.compose_flow_prompt(
            "A shop owner reviews falling sales.",
            "Simple hand-drawn 2D economics explainer.",
            scene_type="action",
        )

        self.assertTrue(prompt.startswith("AUDIO CONTENT:\nScene type: action\nCurrent narration sentence: A shop owner"))
        self.assertIn(app.STYLE_BRIDGE_INSTRUCTION, prompt)
        self.assertIn("AUDIO CONTENT as the only source of truth", prompt)
        self.assertIn("must not change the meaning", prompt)
        self.assertTrue(
            prompt.endswith(
                "VISUAL STYLE:\nSimple hand-drawn 2D economics explainer."
            )
        )
        self.assertLess(prompt.index("A shop owner"), prompt.index("IMAGE CONTENT INSTRUCTION:"))
        self.assertLess(prompt.index("IMAGE CONTENT INSTRUCTION:"), prompt.index("VISUAL STYLE:"))

    def test_prompt_without_style_is_not_changed(self):
        self.assertEqual(app.compose_flow_prompt("  A clear scene  ", ""), "A clear scene")

    def test_scene_type_has_one_label_above_narration(self):
        for scene_type in ("emotion", "action", "environment", "character", "general"):
            prompt = app.compose_flow_prompt("Lời dẫn mẫu", "Phong cách mẫu", scene_type)
            self.assertIn(f"Scene type: {scene_type}\nCurrent narration sentence: Lời dẫn mẫu", prompt)
            self.assertEqual(prompt.count("Scene type:"), 1)

    def test_style_prompt_finds_scene_from_original_narration(self):
        prompt = app.compose_flow_prompt("Một cô gái.", "Watercolor")
        self.assertIn("Scene type: character\nCurrent narration sentence: Một cô gái.", prompt)

    def test_load_classifies_narration_without_style_and_keeps_order(self):
        old_jobs = list(app.jobs)

        def review_batches():
            self.assertEqual(app.prompt_progress, {"active": True, "completed": 0, "total": 2})
            yield ("emotion",)
            self.assertEqual(app.prompt_progress["completed"], 1)
            yield ("general",)

        try:
            with (
                patch.dict(app.project_state, {"loaded": False, "manifest": ""}),
                patch.dict(app.config, {"styles": [{"id": 991, "name": "Test", "content": "Watercolor"}]}),
                patch.object(app, "iter_scene_type_batches", return_value=review_batches()) as classify,
                patch.object(app.threading, "enumerate", return_value=[]),
                patch.object(app, "save_config"),
                patch.object(app, "add_log"),
            ):
                response = app.app.test_client().post("/api/jobs/load", json={
                    "prompts": "Tôi nhớ quê nhà.\nTiền là phương tiện trao đổi.", "style_id": 991})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(app.prompt_progress, {"active": False, "completed": 2, "total": 2})
                classify.assert_called_once_with(("Tôi nhớ quê nhà.", "Tiền là phương tiện trao đổi."))
                first, second = (job["prompt"] for job in app.jobs)
                self.assertIn("Scene type: emotion\nCurrent narration sentence: Tôi nhớ quê nhà.", first)
                self.assertIn("Next sentence: Tiền là phương tiện trao đổi.", first)
                self.assertNotIn("Previous sentence:", first)
                self.assertIn("Scene type: general\nCurrent narration sentence: Tiền là phương tiện trao đổi.", second)
                self.assertIn("Previous sentence: Tôi nhớ quê nhà.", second)
                self.assertNotIn("Next sentence:", second)
        finally:
            app.jobs[:] = old_jobs


if __name__ == "__main__":
    unittest.main()
