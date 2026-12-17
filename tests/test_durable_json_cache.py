import json
import os
import time

import pytest

from utils.durable_paths import (
    invalidate_json_doc_cache,
    load_json_doc_cached,
    update_json_doc_cache,
)


def test_cached_json_doc_isolated_and_invalidated_by_file_change(tmp_path):
    path = tmp_path / "counter.json"
    path.write_text(json.dumps({"date": "2026-12-16", "count": 2}), encoding="utf-8")

    first = load_json_doc_cached(path)
    assert first["count"] == 2
    first["count"] = 999

    second = load_json_doc_cached(path)
    assert second["count"] == 2  # caller mutation cannot poison the cache

    path.write_text(json.dumps({"date": "2026-12-16", "count": 3}), encoding="utf-8")
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    third = load_json_doc_cached(path)
    assert third["count"] == 3


def test_update_json_doc_cache_matches_successful_write(tmp_path):
    path = tmp_path / "state.json"
    doc = {"date": "2026-12-16", "count": 7}
    path.write_text(json.dumps(doc), encoding="utf-8")
    update_json_doc_cache(path, doc)

    loaded = load_json_doc_cached(path)
    assert loaded == doc
    loaded["count"] = 100
    assert load_json_doc_cached(path)["count"] == 7


def test_malformed_json_raises_and_cache_can_be_invalidated(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text("{not-json", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        load_json_doc_cached(path)

    invalidate_json_doc_cache(path)
    path.write_text(json.dumps({"ok": True}), encoding="utf-8")
    assert load_json_doc_cached(path) == {"ok": True}
