"""Escaping of recipe text and validation of uploaded images. Run: python -m unittest discover -s tests"""
import io
import os
import unittest

import generate_recipe as gr


class Escaping(unittest.TestCase):
    def test_recipe_text_cannot_inject_markup(self):
        html = gr.build_html(
            'Soup <script>alert(1)</script> & "Q"',
            ["a <img src=x onerror=1> & b"],
            ["Step <b>1</b>\n**bold** ok"],
            "d <i>x</i>",
            lang="en",
        )
        for bad in ("<script>alert", "<img src=x", "<b>1</b>", "<i>x</i>"):
            self.assertNotIn(bad, html)
        self.assertIn("&amp;", html)

    def test_bold_markdown_still_works(self):
        html = gr.build_html("T", ["**salt** 1 tsp"], ["Mix **well**"], "d", lang="en")
        self.assertIn("<strong>salt</strong>", html)
        self.assertIn("<strong>well</strong>", html)

    def test_print_page_escapes_title(self):
        html = gr.build_print("A <b>x</b>", ["i"], ["s"], "d", lang="he")
        self.assertNotIn("<b>x</b>", html)


class UploadedImages(unittest.TestCase):
    def _app(self):
        os.environ.pop("RENDER", None)
        import importlib
        import app
        return importlib.reload(app)

    def _storage(self, data, name):
        from werkzeug.datastructures import FileStorage
        return FileStorage(stream=io.BytesIO(data), filename=name)

    def test_real_png_is_accepted_and_text_renamed_png_is_rejected(self):
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (4, 4), "red").save(buf, "PNG")
        mod = self._app()
        self.assertTrue(mod._is_real_image(self._storage(buf.getvalue(), "a.png")))
        self.assertFalse(mod._is_real_image(self._storage(b"<script>alert(1)</script>", "a.png")))
        self.assertFalse(mod._is_real_image(self._storage(b"", "a.jpg")))


if __name__ == "__main__":
    unittest.main()
