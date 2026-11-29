import unittest

from scene_classifier import classify_scene, classify_scene_types, iter_scene_type_batches


class SceneClassifierTests(unittest.TestCase):
    def test_classifies_all_groups_in_priority_order(self):
        contents = (
            "Cô gái vừa chạy vừa KHÓC.",
            "Cô gái chạy trong rừng.",
            "Cô gái đứng bên bờ biển.",
            "Một CÔ GÁI.",
            "24 nhân 3 bằng 72.",
        )
        self.assertEqual(classify_scene_types(contents),
                         ("emotion", "action", "environment", "character", "general"))

    def test_normalizes_text_and_keeps_substring_matching(self):
        cases = {
            "ĐẦU tư dài hạn": "emotion",
            "Cảm&nbsp;thấy": "emotion",
            "<b>cô</b> gái": "character",
            "Cô, gái": "character",
            "Một con ong lao xuống": "character",
            "": "general",
        }
        for content, expected in cases.items():
            with self.subTest(content=content):
                self.assertEqual(classify_scene(content), expected)

    def test_batch_boundary_keeps_each_scene_independent(self):
        contents = ("Cô gái khóc.",) * 12 + ("Một ngọn núi.", "Mười đô.")
        self.assertEqual(list(iter_scene_type_batches(contents)),
                         [("emotion",) * 12, ("environment", "general")])


if __name__ == "__main__":
    unittest.main()
