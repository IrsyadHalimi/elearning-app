import os
import tempfile
from pathlib import Path

_tmp = tempfile.mkdtemp()
os.environ.update({"DATABASE_URL": f"sqlite:///{_tmp}/stream.db", "UPLOAD_DIR": f"{_tmp}/uploads", "APP_ENV": "test"})

from app.api.v1.endpoints.elearning import _parse_range  # noqa: E402


def test_parse_range_variants():
    assert _parse_range("bytes=0-99", 1000) == (0, 99)
    assert _parse_range("bytes=500-", 1000) == (500, 999)
    assert _parse_range("bytes=-200", 1000) == (800, 999)
    assert _parse_range("bytes=900-5000", 1000) == (900, 999)  # end clamped to file size
    assert _parse_range("bytes=1000-", 1000) is None  # start beyond end of file
    assert _parse_range("bytes=5-2", 1000) is None
    assert _parse_range("bytes=-0", 1000) is None
    assert _parse_range("items=0-1", 1000) is None
    assert _parse_range("bytes=0-1,5-9", 1000) is None  # multi-range not supported
