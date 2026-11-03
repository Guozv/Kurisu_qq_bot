"""Persistent originals must stay scoped, bounded and safe under retries."""
import asyncio
import base64
import hashlib
import json
from types import SimpleNamespace

import pytest

from packages.core.chat import ConversationScope
from packages.core.db import Database
from packages.core.image_history import ImageHistory
from packages.core.media import MediaUnavailable

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
PRIVATE = ConversationScope(800, "private", 900)
GROUP_A = ConversationScope(800, "group", 100)
GROUP_B = ConversationScope(800, "group", 200)


def image(body=PNG):
    return {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(body).decode()}}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def make_history(tmp_path, **options):
    settings = SimpleNamespace(data_dir=tmp_path, **options)
    db = Database(tmp_path / "bot.sqlite3")
    clock = Clock()
    return ImageHistory(settings, db, clock=clock), db, clock


def cached_path(cache, scope, image_id):
    return cache.root / hashlib.sha256(scope.key.encode()).hexdigest() / image_id


def rows(db):
    connection = db.connect()
    try:
        return [dict(row) for row in connection.execute("SELECT * FROM chat_images")]
    finally:
        connection.close()


def test_images_are_persistent_and_metadata_has_no_original_or_network_address(tmp_path):
    cache, db, _ = make_history(tmp_path)
    ids = cache.save(PRIVATE, (image(),))
    assert ids == [hashlib.sha256(PNG).hexdigest()]
    assert cache.load(PRIVATE, ids) == (image(),)
    restored = ImageHistory(cache.settings, db, clock=cache.clock)
    assert restored.load(PRIVATE, ids) == (image(),)
    record = rows(db)[0]
    assert set(record) == {"scope", "image_id", "mime", "size", "created_at", "accessed_at"}
    assert "base64" not in json.dumps(record) and "https://" not in json.dumps(record)
    assert cached_path(cache, PRIVATE, ids[0]).read_bytes() == PNG
    assert cached_path(cache, PRIVATE, ids[0]).stat().st_mode & 0o777 == 0o600
    assert cache.root.stat().st_mode & 0o777 == 0o700
    assert cached_path(cache, PRIVATE, ids[0]).parent.stat().st_mode & 0o777 == 0o700


def test_same_bytes_in_private_and_two_groups_require_separate_scope_metadata(tmp_path):
    cache, db, _ = make_history(tmp_path)
    ids = cache.save(PRIVATE, (image(),))
    assert cache.load(GROUP_A, ids) == cache.load(GROUP_B, ids) == ()
    cache.save(GROUP_A, (image(),))
    cache.save(GROUP_B, (image(),))
    assert len(rows(db)) == 3
    assert len({cached_path(cache, scope, ids[0]) for scope in (PRIVATE, GROUP_A, GROUP_B)}) == 3
    cache.clear(GROUP_A)
    assert cache.load(GROUP_A, ids) == ()
    assert cache.load(PRIVATE, ids) == cache.load(GROUP_B, ids) == (image(),)


def test_bot_account_is_part_of_cache_scope(tmp_path):
    cache, _, _ = make_history(tmp_path)
    ids = cache.save(GROUP_A, (image(),))
    assert cache.load(ConversationScope(801, "group", 100), ids) == ()


def test_retry_is_idempotent_and_load_order_matches_requested_ids(tmp_path):
    cache, db, _ = make_history(tmp_path)
    second = image(PNG + b"second")
    ids = cache.save(PRIVATE, (image(), second, image()))
    assert cache.save(PRIVATE, (image(), second, image())) == ids
    assert len(rows(db)) == 2
    assert cache.load(PRIVATE, [ids[1], ids[0], ids[1]]) == (second, image(), second)


def test_load_is_limited_to_four_originals(tmp_path):
    cache, _, _ = make_history(tmp_path)
    ids = cache.save(PRIVATE, tuple(image(PNG + bytes([index])) for index in range(4)))
    assert len(cache.load(PRIVATE, ids + ids)) == 4
    with pytest.raises(MediaUnavailable):
        cache.save(PRIVATE, tuple(image() for _ in range(5)))


def test_expired_images_are_not_loaded_and_files_are_deleted(tmp_path):
    cache, db, clock = make_history(tmp_path, image_history_ttl_seconds=100)
    ids = cache.save(PRIVATE, (image(),))
    clock.now += 99
    assert cache.load(PRIVATE, ids) == (image(),)
    clock.now += 1
    assert cache.load(PRIVATE, ids) == ()
    assert rows(db) == []
    assert not cached_path(cache, PRIVATE, ids[0]).exists()


def test_resending_same_original_starts_a_new_retention_period(tmp_path):
    cache, _, clock = make_history(tmp_path, image_history_ttl_seconds=100)
    ids = cache.save(PRIVATE, (image(),))
    clock.now += 90
    cache.save(PRIVATE, (image(),))
    clock.now += 20
    assert cache.load(PRIVATE, ids) == (image(),)


def test_conversation_window_pruning_removes_only_unreferenced_images_in_that_scope(tmp_path):
    cache, _, _ = make_history(tmp_path)
    ids = cache.save(GROUP_A, (image(), image(PNG + b"second")))
    other = cache.save(GROUP_B, (image(),))
    cache.prune(GROUP_A, [ids[1]])
    assert cache.load(GROUP_A, ids) == (image(PNG + b"second"),)
    assert cache.load(GROUP_B, other) == (image(),)
    cache.prune(GROUP_A, [])
    assert cache.load(GROUP_A, ids) == ()


def test_global_budget_evicts_least_recently_used_original(tmp_path):
    cache, db, clock = make_history(tmp_path, image_history_max_bytes=len(PNG) * 2)
    private_ids = cache.save(PRIVATE, (image(),))
    clock.now += 1
    group_ids = cache.save(GROUP_A, (image(),))
    clock.now += 1
    cache.load(PRIVATE, private_ids)
    clock.now += 1
    new_ids = cache.save(GROUP_B, (image(),))
    assert cache.load(GROUP_A, group_ids) == ()
    assert cache.load(PRIVATE, private_ids) == cache.load(GROUP_B, new_ids) == (image(),)
    assert sum(row["size"] for row in rows(db)) <= len(PNG) * 2


def test_per_scope_count_evicts_oldest_image_without_touching_other_scope(tmp_path):
    cache, db, clock = make_history(tmp_path, image_history_max_images=2)
    first = cache.save(GROUP_A, (image(),))
    other = cache.save(GROUP_B, (image(),))
    clock.now += 1
    second = cache.save(GROUP_A, (image(PNG + b"second"),))
    clock.now += 1
    third = cache.save(GROUP_A, (image(PNG + b"third"),))
    assert cache.load(GROUP_A, first) == ()
    assert cache.load(GROUP_A, second + third) == (image(PNG + b"second"), image(PNG + b"third"))
    assert cache.load(GROUP_B, other) == (image(),)
    assert sum(row["scope"] == GROUP_A.key for row in rows(db)) == 2


def test_batch_larger_than_budget_fails_before_evicting_previous_images(tmp_path):
    cache, _, _ = make_history(tmp_path, image_history_max_bytes=len(PNG))
    ids = cache.save(PRIVATE, (image(),))
    with pytest.raises(MediaUnavailable, match="容量"):
        cache.save(GROUP_A, (image(), image(PNG + b"second")))
    assert cache.load(PRIVATE, ids) == (image(),)


@pytest.mark.parametrize("value", [
    {"type": "image_url", "image_url": {"url": "https://gchat.qpic.cn/image?token=synthetic"}},
    {"type": "image_url", "image_url": {"url": "file:///etc/passwd"}},
    {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(PNG).decode()}},
    {"type": "image_url", "image_url": {"url": "data:image/png;base64,invalid!"}},
    {"type": "text", "text": "hello"},
])
def test_only_inline_validated_image_bytes_can_enter_cache(tmp_path, value):
    cache, db, _ = make_history(tmp_path)
    with pytest.raises(MediaUnavailable):
        cache.save(PRIVATE, (value,))
    assert rows(db) == []


@pytest.mark.parametrize("image_ids", [["../secrets"], ["/etc/passwd"], [None], [123], ["a" * 64]])
def test_untrusted_missing_ids_never_open_arbitrary_files(tmp_path, image_ids):
    cache, _, _ = make_history(tmp_path)
    assert cache.load(PRIVATE, image_ids) == ()


def test_missing_tampered_and_publicly_readable_files_are_skipped_and_metadata_removed(tmp_path):
    cache, db, _ = make_history(tmp_path)
    ids = cache.save(PRIVATE, (image(),))
    path = cached_path(cache, PRIVATE, ids[0])
    path.write_bytes(PNG + b"changed")
    assert cache.load(PRIVATE, ids) == ()
    assert rows(db) == []
    cache.save(PRIVATE, (image(),))
    path.chmod(0o644)
    assert cache.load(PRIVATE, ids) == ()
    assert rows(db) == []
    cache.save(PRIVATE, (image(),))
    path.unlink()
    assert cache.load(PRIVATE, ids) == ()
    assert rows(db) == []


def test_symlinked_original_is_never_followed_and_target_is_preserved(tmp_path):
    cache, _, _ = make_history(tmp_path)
    ids = cache.save(PRIVATE, (image(),))
    target = tmp_path / "private.png"
    target.write_bytes(PNG)
    path = cached_path(cache, PRIVATE, ids[0])
    path.unlink()
    path.symlink_to(target)
    assert cache.load(PRIVATE, ids) == ()
    assert target.read_bytes() == PNG


def test_symlinked_root_or_scope_directory_cannot_be_used(tmp_path):
    cache, _, _ = make_history(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    cache.root.symlink_to(outside, target_is_directory=True)
    with pytest.raises(MediaUnavailable):
        cache.save(PRIVATE, (image(),))
    assert list(outside.iterdir()) == []
    cache.root.unlink()
    cache.root.mkdir()
    directory = cache.root / hashlib.sha256(PRIVATE.key.encode()).hexdigest()
    directory.symlink_to(outside, target_is_directory=True)
    with pytest.raises(MediaUnavailable):
        cache.save(PRIVATE, (image(),))
    assert list(outside.iterdir()) == []


def test_retry_after_interrupted_metadata_commit_cleans_orphan_bytes(tmp_path):
    cache, db, _ = make_history(tmp_path)
    directory = cache.root / hashlib.sha256(PRIVATE.key.encode()).hexdigest()
    directory.mkdir(parents=True)
    (directory / ("a" * 64)).write_bytes(b"orphan")
    (directory / ".tmp-synthetic-interrupted").write_bytes(b"partial")
    ids = cache.save(PRIVATE, (image(),))
    assert set(path.name for path in directory.iterdir()) == {ids[0]}
    assert len(rows(db)) == 1


async def test_concurrent_instances_saving_and_clearing_keep_other_scope_consistent(tmp_path):
    cache, db, _ = make_history(tmp_path)
    other = ImageHistory(cache.settings, db, clock=cache.clock)
    await asyncio.gather(asyncio.to_thread(cache.save, PRIVATE, (image(),)),
                         asyncio.to_thread(other.save, GROUP_A, (image(),)))
    ids = [hashlib.sha256(PNG).hexdigest()]
    await asyncio.gather(asyncio.to_thread(cache.clear, PRIVATE),
                         asyncio.to_thread(other.save, GROUP_A, (image(),)))
    assert cache.load(PRIVATE, ids) == ()
    assert other.load(GROUP_A, ids) == (image(),)
    assert len(rows(db)) == 1


@pytest.mark.parametrize("scope", [SimpleNamespace(key="800:private:0"), SimpleNamespace(key="../../etc"),
                                  SimpleNamespace(key="800:other:1")])
def test_all_cache_operations_require_validated_scope(scope, tmp_path):
    cache, _, _ = make_history(tmp_path)
    for method, extra in ((cache.save, (image(),)), (cache.load, []), (cache.prune, [])):
        with pytest.raises(ValueError):
            method(scope, extra)
    with pytest.raises(ValueError):
        cache.clear(scope)
