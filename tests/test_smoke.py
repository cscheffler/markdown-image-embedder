import base64
import tempfile
import unittest
from pathlib import Path

import embed_images


PNG_BASE64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR4nGMAAQAABQABDQottAAAAABJRU5ErkJggg=="
)


def write_sample_png(path: Path) -> None:
    path.write_bytes(base64.b64decode(PNG_BASE64))


class EmbedImagesSmokeTest(unittest.TestCase):
    def test_embeds_local_image(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            image_path = tmp_path / "sample.png"
            write_sample_png(image_path)

            md_path = tmp_path / "doc.md"
            md_path.write_text("![Logo](sample.png)\n", encoding="utf-8")

            exit_code = embed_images.main([str(md_path)])
            self.assertEqual(exit_code, 0)

            output = md_path.read_text(encoding="utf-8")
            self.assertIn("data:image/png;base64,", output)

            backup = md_path.with_suffix(md_path.suffix + ".bak")
            self.assertTrue(backup.exists())

    def test_second_run_is_noop(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            image_path = tmp_path / "sample.png"
            write_sample_png(image_path)

            md_path = tmp_path / "doc.md"
            md_path.write_text("![Logo](sample.png)\n", encoding="utf-8")

            embed_images.main([str(md_path)])
            first_pass = md_path.read_text(encoding="utf-8")

            backup = md_path.with_suffix(md_path.suffix + ".bak")
            backup.unlink()

            embed_images.main([str(md_path)])
            second_pass = md_path.read_text(encoding="utf-8")

            self.assertEqual(first_pass, second_pass)


if __name__ == "__main__":
    unittest.main()
