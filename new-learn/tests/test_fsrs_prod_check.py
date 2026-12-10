"""check_fsrs_prod.py 的单测：真库通过、缺库失败。"""

import sys
import unittest
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from core import fsrs_adapter  # noqa: E402
from scripts.check_fsrs_prod import check_fsrs  # noqa: E402


class _MissingLibraryAdapter:
    """模拟生产解释器缺 py-fsrs 的适配器。"""

    HAS_PY_FSRS = False

    def new_card_json(self, *args, **kwargs):
        return "{}"

    def review_card(self, *args, **kwargs):
        raise RuntimeError("py-fsrs 未安装，拒绝评分")


class TestFsrsProdCheck(unittest.TestCase):
    def test_pass_with_real_adapter(self) -> None:
        ok, detail = check_fsrs(fsrs_adapter)
        self.assertTrue(ok, detail)

    def test_fail_when_library_missing(self) -> None:
        ok, detail = check_fsrs(_MissingLibraryAdapter())
        self.assertFalse(ok)
        self.assertIn("HAS_PY_FSRS=False", detail)


if __name__ == "__main__":
    unittest.main()
