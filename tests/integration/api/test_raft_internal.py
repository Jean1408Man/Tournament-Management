"""Rutas internas de Raft en un coordinador real cuyos compañeros no responden."""

import pytest

TOKEN = "t" * 32
# Puerto 1: nadie escucha, la conexión se rechaza al momento.
MEMBERS = "c1=http://127.0.0.1:1,c2=http://127.0.0.1:1,c3=http://127.0.0.1:1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
VOTE = {"term": 1, "candidate_id": "c2", "last_log_index": 0, "last_log_term": 0}


@pytest.fixture
def lonely(api_factory):
    return api_factory(node_id="c1", raft_members=MEMBERS, coordinator_token=TOKEN)


def test_empty_node_waits_without_voting_until_it_hears_everyone(lonely):
    status, _, body = lonely.request("GET", "/internal/raft/status")
    assert status == 200
    assert body["role"] == "joining"
    assert (body["term"], body["leader_id"], body["last_index"]) == (0, None, 0)
    assert TOKEN not in str(body) and "127.0.0.1" not in str(body)
    status, _, reply = lonely.request("POST", "/internal/raft/vote", body=VOTE, headers=AUTH)
    assert (status, reply) == (200, {"term": 0, "granted": False})


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer otro-token-cualquiera"}])
def test_raft_messages_require_the_coordinator_token(lonely, headers):
    for path, body in (("/internal/raft/vote", VOTE), ("/internal/raft/test-command", {})):
        assert lonely.request("POST", path, body=body, headers=headers)[0] == 401


def test_malformed_message_is_400(lonely):
    status, _, _ = lonely.request(
        "POST", "/internal/raft/vote", body={"term": "1"}, headers=AUTH
    )
    assert status == 400


def test_test_command_outside_the_leader_is_503(lonely):
    status, _, body = lonely.request(
        "POST", "/internal/raft/test-command", body={"n": 1}, headers=AUTH
    )
    assert status == 503
    assert body["error"]["code"] == "not_leader"


def test_raft_routes_are_404_without_members_and_not_public(api):
    assert api.request("GET", "/internal/raft/status")[0] == 404
    schema = api.request("GET", "/api/v1/openapi.json")[2]
    assert not any(path.startswith("/internal") for path in schema["paths"])
