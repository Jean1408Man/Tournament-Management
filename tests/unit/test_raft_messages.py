"""Forma JSON de los mensajes de Raft: ida y vuelta, tamaño y rechazo de lo mal formado."""

import json

import pytest

from tournament_management.consensus.messages import (
    AppendReply,
    AppendRequest,
    Entry,
    VoteReply,
    VoteRequest,
)


def test_messages_survive_a_json_round_trip():
    entries = (Entry(4, 2, {"type": "test"}), Entry(5, 2, {"type": "bot"}, b"\x00bytes\xff"))
    messages = [
        VoteRequest(3, "c1", 5, 2),
        VoteReply(3, True),
        AppendRequest(2, "c1", 3, 1, entries, 4),
        AppendReply(2, False, 3),
    ]
    for message in messages:
        assert type(message).from_dict(json.loads(json.dumps(message.to_dict()))) == message


def test_entry_size_is_its_encoded_size():
    entry = Entry(1, 1, {"type": "bot"}, b"x" * 300)
    assert entry.size() == len(json.dumps(entry.to_dict()))
    assert entry.size() > 400  # base64 ocupa 4/3 de los bytes


@pytest.mark.parametrize(
    "kind,data",
    [
        (VoteRequest, {"term": "1", "candidate_id": "c1", "last_log_index": 0, "last_log_term": 0}),
        (VoteReply, {"term": 1, "granted": 1}),
        (AppendReply, {"term": True, "success": True, "index": 0}),
        (Entry, {"index": 1, "term": 1, "command": {}, "blob": "no es base64!"}),
        (
            AppendRequest,
            {
                "term": 1, "leader_id": "c1", "prev_log_index": 0, "prev_log_term": 0,
                "entries": [{"index": 2, "term": 1, "command": {}, "blob": None}],
                "leader_commit": 0,
            },
        ),
        (VoteReply, ["no", "es", "un", "objeto"]),
    ],
)
def test_malformed_messages_are_rejected(kind, data):
    with pytest.raises(ValueError):
        kind.from_dict(data)
