"""Relay eligibility concerns whole messages, independent of image count."""

import pytest

from packages.core.relay_topics import cluster, eligible, text_candidate


@pytest.mark.parametrize("kind", ["forward", "image"])
def test_many_images_remain_one_complete_message(kind):
    node = dict(speaker="f:1" if kind == "forward" else "123", text="", images=[str(i) for i in range(37)])
    item = dict(kind=kind, at=1, nodes=[node])
    assert eligible(item) and cluster([item]) == [[item]]
    assert not text_candidate(item)
    assert not eligible(item | {"incomplete": True})
    assert not eligible(item | {"excluded": True})
    assert not eligible(item | {"nodes": [node | {"images": [*node["images"], ""]}]})
    if kind == "image":
        assert not eligible(item | {"nodes": [node | {"text": "现场配文"}]})


def test_forward_node_limit_is_independent_of_total_images():
    nodes = [dict(speaker="f:1", text="", images=[f"{i}a", f"{i}b"]) for i in range(51)]
    assert eligible(dict(kind="forward", nodes=nodes[:50]))
    assert not eligible(dict(kind="forward", nodes=nodes))


def test_game_placeholder_does_not_count_as_conversation():
    marker = dict(speaker="f:1", text="[QQ 游戏分享]", images=[])
    assert not eligible(dict(kind="forward", nodes=[marker, marker]))
    real = dict(speaker="f:1", text="一条消息本身不能算多轮对话", images=["a"])
    assert not text_candidate(dict(kind="forward", nodes=[real, marker]))
