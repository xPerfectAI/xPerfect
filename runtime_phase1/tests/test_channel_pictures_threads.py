"""A channel message's pictures and Teams thread reach the AI, and its answer goes back into that thread."""
from __future__ import annotations

import base64
import json
import struct
import zlib

from test_experts import app, connected_channel, create_expert, finish_turn, message, scalar  # noqa: F401


def _png() -> str:
    """A real one-pixel PNG, so the provider's own picture checks accept it."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    raw = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(b"\x00\xff\xff\xff\xff")) + chunk(b"IEND", b""))
    return base64.b64encode(raw).decode("ascii")


PNG = _png()
PICTURE = {"name": "synthetic-email.png", "content_type": "image/png", "data_base64": PNG}
THREAD = {"chat_id": "19:synthetic-chat@thread.v2", "root_id": "root-1"}


def post(client, binding_id, body):
    response = client.post(f"/v1/channels/{binding_id}/inbound", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def packet(application, turn_id):
    return json.loads(scalar(application, "SELECT payload_json FROM coordinator_turns WHERE turn_id=?", turn_id))


def test_a_picture_without_words_reaches_the_ai_as_a_picture(app):
    application, client = app
    channel = connected_channel(application, client, create_expert(client))
    sent = post(client, channel["binding_id"], {**message("act-picture", text=""), "pictures": [PICTURE]})
    assert sent["accepted"] is True
    current = packet(application, sent["turn_id"])["messages"][-1]
    assert current["role"] == "user"
    assert current["content"][0]["type"] == "text"
    assert "It comes with 1 picture, shown with it." in current["content"][0]["text"]
    assert current["content"][1] == {"type": "image_url", "image_url": {"url": "data:image/png;base64," + PNG}}


def test_a_message_with_neither_words_nor_a_picture_is_refused(app):
    application, client = app
    channel = connected_channel(application, client, create_expert(client))
    response = client.post(f"/v1/channels/{channel['binding_id']}/inbound", json=message("act-empty", text="  "))
    assert response.status_code == 422
    assert scalar(application, "SELECT count(*) FROM channel_inbox WHERE activity_id='act-empty'") == 0


def test_a_picture_that_could_not_be_read_is_told_not_hidden(app):
    application, client = app
    channel = connected_channel(application, client, create_expert(client))
    sent = post(client, channel["binding_id"], {**message("act-unread", text=""), "unreadable_pictures": 1})
    current = packet(application, sent["turn_id"])["messages"][-1]["content"]
    assert isinstance(current, str) and "1 picture sent with it could not be read or shown." in current


def test_a_thread_reply_sees_the_threads_first_message_and_its_answer_goes_back_into_the_thread(app):
    application, client = app
    channel = connected_channel(application, client, create_expert(client))
    binding = channel["binding_id"]
    # His sequence: a picture alone, then in its thread "draft my reply here", then a line in the chat.
    root = post(client, binding, {**message("root-1", text=""), "pictures": [PICTURE]})
    finish_turn(application, root["conversation_id"], root["turn_id"], "SYNTHETIC-SEEN")
    reply = post(client, binding, {**message("reply-1", text="draft my reply here"), "reply_chain": THREAD})
    assert reply["conversation_id"] == root["conversation_id"]  # one conversation: the thread keeps the chat's history
    messages = packet(application, reply["turn_id"])["messages"]
    current = messages[-1]["content"]
    assert "It is a reply in a Teams thread that starts with Synthetic Person's message of" in current[0]["text"]
    assert "(1 picture, shown with this message)" in current[0]["text"]
    assert current[0]["text"].endswith("draft my reply here")
    assert current[1]["image_url"]["url"] == "data:image/png;base64," + PNG
    # The earlier turn stays words in the history; they say a picture came with it.
    earlier = [item for item in messages[:-1] if item["role"] == "user"]
    assert all(isinstance(item["content"], str) for item in earlier)
    assert "It comes with 1 picture" in earlier[-1]["content"]

    finish_turn(application, reply["conversation_id"], reply["turn_id"], "SYNTHETIC-DRAFT")
    chat = post(client, binding, message("chat-1", text="and one more thing"))
    finish_turn(application, chat["conversation_id"], chat["turn_id"], "SYNTHETIC-CHAT")
    application.state.channels.reconcile_once()
    items = client.post(f"/v1/channels/{binding}/deliveries/claim").json()["items"]
    where = {item["text"]: item["thread_ref"] for item in items}
    assert where["SYNTHETIC-DRAFT"]["reply_chain_id"] == "root-1"
    assert where["SYNTHETIC-DRAFT"]["chat_id"] == THREAD["chat_id"]
    assert where["SYNTHETIC-DRAFT"]["conversation_id"] == "synthetic-chat"  # the chat stays the fallback
    for text in ("SYNTHETIC-SEEN", "SYNTHETIC-CHAT"):
        assert "reply_chain_id" not in where[text] and where[text]["conversation_id"] == "synthetic-chat"
    # The thread never became the conversation's address for its other answers.
    assert "reply_chain_id" not in json.loads(scalar(application, "SELECT thread_ref_json FROM expert_conversations "
                                                                  "WHERE conversation_id=?", reply["conversation_id"]))


def test_a_thread_on_a_message_from_another_chat_carries_none_of_it(app):
    application, client = app
    channel = connected_channel(application, client, create_expert(client))
    binding = channel["binding_id"]
    elsewhere = {**message("root-other", text="SYNTHETIC-OTHER-CHAT-WORDS"), "pictures": [PICTURE],
                 "thread_key": "person-synthetic-a:other-chat"}
    post(client, binding, elsewhere)
    reply = post(client, binding, {**message("reply-2", text="answer"),
                                   "reply_chain": {**THREAD, "root_id": "root-other"}})
    current = packet(application, reply["turn_id"])["messages"][-1]["content"]
    assert isinstance(current, str)
    assert "It is a reply in a Teams thread on an earlier message that is not in this conversation." in current
    assert "SYNTHETIC-OTHER-CHAT-WORDS" not in current


def test_the_same_picture_message_delivered_twice_makes_one_turn(app):
    application, client = app
    channel = connected_channel(application, client, create_expert(client))
    body = {**message("act-twice", text="look"), "pictures": [PICTURE]}
    first, second = post(client, channel["binding_id"], body), post(client, channel["binding_id"], body)
    assert second["duplicate"] is True and second["turn_id"] == first["turn_id"]
    assert scalar(application, "SELECT count(*) FROM coordinator_turns WHERE turn_id=?", first["turn_id"]) == 1


def thread_rig(application, client, **expert):
    channel = connected_channel(application, client, create_expert(client, **expert))
    binding = channel["binding_id"]
    root = post(client, binding, {**message("root-1", text=""), "pictures": [PICTURE]})
    finish_turn(application, root["conversation_id"], root["turn_id"], "SYNTHETIC-SEEN")
    reply = post(client, binding, {**message("reply-1", text="draft my reply here"), "reply_chain": THREAD})
    owner = scalar(application, "SELECT owner_id FROM expert_conversations")
    return binding, reply, owner


def claimed(client, binding):
    return {item["text"]: item["thread_ref"] for item in
            client.post(f"/v1/channels/{binding}/deliveries/claim").json()["items"]}


def in_thread(where):
    return where.get("reply_chain_id") == THREAD["root_id"] and where.get("chat_id") == THREAD["chat_id"]


def test_a_hand_offs_words_and_its_jobs_results_go_into_the_thread_they_answer(app):
    application, client = app
    binding, reply, owner = thread_rig(application, client, ask_me_first="off")
    experts, channels, cid = application.state.experts, application.state.channels, reply["conversation_id"]
    job = experts.hand_off("local", owner, cid, goal="Synthetic job", idempotency_key="k1",
                           source_turn_id=reply["turn_id"], tell="SYNTHETIC-TELL")
    assert in_thread(claimed(client, binding)["SYNTHETIC-TELL"])
    finish_turn(application, cid, reply["turn_id"], "SYNTHETIC-LATER-TEXT")
    # Meanwhile the person writes in the chat itself; the job's answer still belongs to the thread.
    chat = post(client, binding, message("chat-1", text="and one more thing"))
    finish_turn(application, cid, chat["turn_id"], "SYNTHETIC-CHAT")
    job_cid = experts._job(job["job_id"])["job_conversation_id"]
    with experts.store._connect() as conn:
        conn.execute("UPDATE coordinator_turns SET request_id='',blocker='' WHERE conversation_id=?", (job_cid,))
    finish_turn(application, job_cid, "job-brief", "SYNTHETIC-JOB-RESULT")
    experts.reconcile_once()
    results = scalar(application, "SELECT turn_id FROM coordinator_turns WHERE conversation_id=? AND origin='worker_results'", cid)
    assert results
    finish_turn(application, cid, results, "SYNTHETIC-RESULTS-REPLY")
    channels.reconcile_once()
    where = claimed(client, binding)
    assert in_thread(where["SYNTHETIC-RESULTS-REPLY"])
    assert "reply_chain_id" not in where["SYNTHETIC-CHAT"]


def test_an_answer_the_owner_approved_goes_into_the_thread_it_answers(app):
    application, client = app
    binding, reply, owner = thread_rig(application, client, ask_me_first="auto")
    experts, channels, cid = application.state.experts, application.state.channels, reply["conversation_id"]
    claimed(client, binding)  # the first answer, in the chat
    asked = experts.ask_owner("local", owner, cid, reason="Synthetic check", reply="SYNTHETIC-APPROVED",
                              idempotency_key="a1", source_turn_id=reply["turn_id"])
    review = next(item for item in experts.reviews("local", owner) if item["review_id"] == asked["review_id"])
    experts.decide("local", owner, review["review_id"], decision="approve", expected_digest=review["payload_digest"])
    channels.reconcile_once()
    assert in_thread(claimed(client, binding)["SYNTHETIC-APPROVED"])


def test_a_thread_on_the_experts_own_answer_is_told_what_that_answer_said(app):
    application, client = app
    channel = connected_channel(application, client, create_expert(client, ask_me_first="off"))
    binding = channel["binding_id"]
    first = post(client, binding, message("act-1", text="draft a note to the supplier"))
    finish_turn(application, first["conversation_id"], first["turn_id"], "SYNTHETIC-FIRST-DRAFT")
    application.state.channels.reconcile_once()
    item = client.post(f"/v1/channels/{binding}/deliveries/claim").json()["items"][0]
    client.post(f"/v1/channels/{binding}/deliveries/{item['delivery_id']}",
                json={"state": "sent", "platform_message_id": "1700000000300"})
    reply = post(client, binding, {**message("act-2", text="make it shorter"),
                                   "reply_chain": {**THREAD, "root_id": "1700000000300"}})
    current = packet(application, reply["turn_id"])["messages"][-1]["content"]
    assert "It is a reply in a Teams thread that starts with your own message of" in current
    assert '"SYNTHETIC-FIRST-DRAFT"' in current and "not in this conversation" not in current


def test_an_answer_sent_again_goes_into_the_thread_of_the_message_it_answers(app):
    application, client = app
    binding, reply, owner = thread_rig(application, client, ask_me_first="off")
    claimed(client, binding)
    cid = reply["conversation_id"]
    words = scalar(application, "SELECT message FROM coordinator_turns WHERE conversation_id=? AND turn_id=?", cid,
                   reply["turn_id"])
    with application.state.experts.store._connect() as conn:  # the copy "Send again" makes of a failed turn
        conn.execute("INSERT INTO coordinator_turns(conversation_id,turn_id,message,origin,retry_of_turn_id,created_at) "
                     "VALUES(?,?,?,?,?,datetime('now'))", (cid, "interactive-retry-synthetic", words, "interactive",
                                                          reply["turn_id"]))
    finish_turn(application, cid, "interactive-retry-synthetic", "SYNTHETIC-SENT-AGAIN")
    application.state.channels.reconcile_once()
    assert in_thread(claimed(client, binding)["SYNTHETIC-SENT-AGAIN"])
