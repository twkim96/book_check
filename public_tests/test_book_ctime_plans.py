"""Book and folder plans survive metadata changes but reject changed identity."""
import os
from pathlib import Path

import pytest

from public_tests.test_title_review import _fixture as title_fixture
from public_tests.test_library_organize import _fixture as folder_fixture
from title_review import apply_title_plan, build_title_plan, list_title_cases
from library_organize import apply_folder_quarantine, folder_quarantine_preview


def _chmod(path):
    before = path.stat()
    path.chmod(before.st_mode ^ 0o010)
    after = path.stat()
    assert after.st_ctime_ns != before.st_ctime_ns
    assert (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) == (
        before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns
    )


def test_title_plan_applies_after_file_metadata_change(tmp_path):
    db, house, temp, file_id, path = title_fixture(tmp_path)
    case = list_title_cases(db)["items"][0]
    changes = [{"file_id": file_id, "source_revision": case["source_revision"],
                "new_body": "미친년은 아니야 1-146"}]
    plan = build_title_plan(db, house_dir=house, temp_dir=temp, changes=changes)
    _chmod(path)
    after = build_title_plan(db, house_dir=house, temp_dir=temp, changes=changes)
    assert after["runnable"] and after["plan_sha256"] == plan["plan_sha256"]
    result = apply_title_plan(db, house_dir=house, temp_dir=temp, changes=changes,
                              confirm_count=plan["item_count"],
                              confirm_plan_sha256=plan["plan_sha256"])
    assert result["completed"] == 1


def test_folder_plan_applies_after_metadata_change(tmp_path):
    db, house, temp, index, source, _, _ = folder_fixture(tmp_path)
    folder = source.parent
    kwargs = dict(house_dir=house, temp_dir=temp, folder_path=str(folder))
    plan = folder_quarantine_preview(db, **kwargs)
    _chmod(source)
    _chmod(folder)
    after = folder_quarantine_preview(db, **kwargs)
    assert after["apply_available"] and after["plan_sha256"] == plan["plan_sha256"]
    result = apply_folder_quarantine(db, index_path=index, **kwargs,
                                     confirm_count=plan["item_count"],
                                     confirm_plan_sha256=plan["plan_sha256"])
    assert (Path(result["destination_path"]) / source.name).read_bytes() == b"synthetic epub bytes"


@pytest.mark.parametrize("change", ["size", "mtime", "inode"])
def test_folder_preview_blocks_changed_book(tmp_path, change):
    db, house, temp, index, source, _, _ = folder_fixture(tmp_path)
    kwargs = dict(house_dir=house, temp_dir=temp, folder_path=str(source.parent))
    original = folder_quarantine_preview(db, **kwargs)
    before = source.stat()
    if change == "size":
        source.write_bytes(b"changed length")
    elif change == "mtime":
        os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
    else:
        replacement = source.with_suffix(".replacement")
        replacement.write_bytes(source.read_bytes())
        os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
        os.replace(replacement, source)
    plan = folder_quarantine_preview(db, **kwargs)
    assert not plan["apply_available"]
    assert any("stale" in reason for reason in plan["blocked_reasons"])
    with pytest.raises(RuntimeError):
        apply_folder_quarantine(db, index_path=index, **kwargs,
                                confirm_count=original["item_count"],
                                confirm_plan_sha256=original["plan_sha256"])
    assert source.exists()
