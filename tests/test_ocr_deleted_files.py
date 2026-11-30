"""A deleted file cannot block an OCR review (6d: removing the reviewers.py
shim made OCR's preview mark it `exclude_reason: "deleted"`, and the strict
file-set check held the whole review). Only files git reports deleted are
exempt; other exclusions still block."""
import unittest

from agent_harness.plugins.ocr.reviewers import _preview_blockers


def preview(*entries):
    return {"files": [dict(path=path, will_review=review, **({"exclude_reason": reason} if reason else {}))
                      for path, review, reason in entries]}


class OcrDeletedFileTests(unittest.TestCase):
    def test_a_deleted_changed_file_does_not_block(self):
        document = preview(("app.py", True, None), ("old_shim.py", False, "deleted"))
        self.assertEqual(_preview_blockers(document, ["app.py", "old_shim.py"], ["old_shim.py"]), [])

    def test_a_preview_deleted_label_alone_does_not_exempt(self):
        # Only git's deleted set exempts a file, never the preview's own label.
        document = preview(("app.py", True, None), ("kept.py", False, "deleted"))
        self.assertEqual(len(_preview_blockers(document, ["app.py", "kept.py"])), 1)

    def test_other_exclusions_still_block(self):
        document = preview(("app.py", True, None), ("blob.bin", False, "binary_file"))
        blockers = _preview_blockers(document, ["app.py", "blob.bin"])
        self.assertEqual(len(blockers), 1)
        self.assertIn("binary_file", blockers[0])


if __name__ == "__main__":
    unittest.main()
