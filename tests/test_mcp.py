"""Protocol contracts, workflow parity, authorization, and durable retry failures."""

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import random
from threading import Event, RLock, Thread
from types import SimpleNamespace

import jsonschema
import pytest

import main
import session_reviews
import storage_policy
import utilities
from zb_mcp import server as adapter
from zb_mcp.auth import principal
from zb_mcp.operations import OperationStore, STALE_AFTER
from zb_services import ServiceError, conversations

REAL_MODEL_REPLY = utilities.get_model_reply


class MemoryFirestore:
    """Transactional test double supporting both operation and conversation storage."""

    def __init__(self):
        self.data = {}
        self.lock = RLock()

    def collection(self, name):
        return SimpleNamespace(document=lambda key: Document(self, name + "/" + key))

    def transaction(self):
        return Transaction(self)


class Document:
    def __init__(self, db, path):
        self.db, self.path = db, path
        self.id = path.rsplit("/", 1)[-1]

    def get(self, **kwargs):
        value = deepcopy(self.db.data.get(self.path))
        return SimpleNamespace(exists=value is not None, to_dict=lambda: value)

    def set(self, value, merge=False):
        self.db.data[self.path] = (
            {**self.db.data.get(self.path, {}), **deepcopy(value)}
            if merge
            else deepcopy(value)
        )

    def delete(self):
        self.db.data.pop(self.path, None)


class Transaction:
    def __init__(self, db):
        self.db = db
        self.pending = []

    def set(self, ref, value):
        self.pending.append(lambda: ref.set(value))

    def delete(self, ref):
        self.pending.append(ref.delete)


@pytest.fixture
def db(monkeypatch):
    from zb_mcp import operations

    def transactional(function):
        def call(transaction):
            with transaction.db.lock:
                result = function(transaction)
                for mutation in transaction.pending:
                    mutation()
                return result

        return call

    monkeypatch.setattr(operations.firestore, "transactional", transactional)
    return MemoryFirestore()


@pytest.fixture
def runtime(monkeypatch, fake_bucket, db):
    monkeypatch.setattr(utilities, "DB", db)
    monkeypatch.setattr(utilities, "REDIS", None)
    monkeypatch.setattr(utilities, "BUCKET", fake_bucket)
    monkeypatch.setattr(utilities.config, "HOT_STATE_BACKEND", "firestore")
    monkeypatch.setattr(utilities.config, "ZB_API_STRICT_AUTH", False)
    monkeypatch.setattr(utilities.config, "ACTION_API_TOKEN", "test-token")
    monkeypatch.setattr(utilities, "_utc_now", lambda: "2026-09-23T12:00:00Z")
    monkeypatch.setattr(conversations, "_utc_now", lambda: "2026-09-23T12:00:00Z")
    monkeypatch.setattr(utilities, "get_cid", lambda *args: "new-session")
    monkeypatch.setattr(
        utilities, "get_model_reply", lambda *args, **kwargs: "  Mumon says nothing.\n"
    )
    monkeypatch.setattr(
        utilities, "submit_background_session_critic", lambda *args: "critic-123"
    )
    fake_bucket.blob(utilities.config.MEMORY_LOGBOOK).upload_from_string(
        json.dumps([memory_entry()])
    )
    cid = conversations.start_case("1")["conversation_id"]
    conversations.chat("dog nature", cid)
    conversations.archive(cid)
    rows = session_reviews.load_review_state()
    rows[0] = session_reviews.apply_reviewer_decision(rows[0], "ZB", "Use")
    rows[0] = session_reviews.apply_reviewer_decision(rows[0], "CM", "Use")
    session_reviews.save_review_state(rows)
    conversations.start_case("1")
    token = SimpleNamespace(
        claims={
            "sub": "chief-sub",
            "email": "chief@example.com",
            "email_verified": True,
        }
    )
    monkeypatch.setattr(adapter, "get_access_token", lambda: token)
    operations = OperationStore(db)
    server = adapter.create_server(operations, frozenset({"chief@example.com"}))
    return SimpleNamespace(
        server=server, operations=operations, bucket=fake_bucket, db=db, token=token
    )


def memory_entry():
    return {
        "date": "2026-09-23",
        "time": "12:00",
        "serial_number": "001",
        "title": "Test memory",
        "koans_used": ["1"],
        "user_problem_or_questions": "dog nature",
        "response_summary": "test",
        "session_evaluations": [],
        "key_insights": [],
        "lessons_learned": [],
        "final_outcome": "test",
        "user_instructions": [],
    }


def call(runtime, name, arguments=None):
    return asyncio.run(runtime.server.call_tool(name, arguments or {}))


PARITY = [
    ("zbApiChatOptions", "get", "/zb_api/chat/options", {}),
    (
        "zbApiChat",
        "post",
        "/zb_api/chat",
        {"message": "dog nature", "conversation_id": "new-session"},
    ),
    ("zbApiChatCase", "post", "/zb_api/chat_case/1", {"case_id": "1"}),
    ("zbApiSaveChat", "post", "/zb_api/save_chat", {"conversation_id": "new-session"}),
    ("listConversations", "get", "/zb_api/conversations/list", {}),
    (
        "getConversation",
        "get",
        "/zb_api/conversations/new-session",
        {"conversation_id": "new-session"},
    ),
    ("searchExemplars", "get", "/zb_api/exemplars/search", {"query": "dog"}),
    ("loadMemoryLogbook", "get", "/zb_api/load_memory_logbook", {}),
    (
        "getMemoryLogbookEntry",
        "get",
        "/zb_api/load_memory_entry/001",
        {"serial_number": "001"},
    ),
    (
        "saveMemoryCandidate",
        "post",
        "/zb_api/memory/candidates",
        {"entry": memory_entry()},
    ),
    (
        "commitMemoryEntry",
        "post",
        "/zb_api/update_memory_logbook",
        {"entry": memory_entry()},
    ),
    ("getRandomKoan", "get", "/zb_api/get_random_koan", {}),
    ("getKoanByTitle", "get", "/zb_api/koans/by-title", {"title": "Joshu's Dog"}),
    ("getKoanById", "get", "/zb_api/koans/1", {"case_id": "1"}),
    ("getSessionEvaluationSummary", "get", "/zb_api/session-evaluations/summary", {}),
    (
        "getSessionEvaluationRecord",
        "get",
        "/zb_api/session-evaluations/record/0",
        {"index": 0},
    ),
    (
        "listSessionEvaluationsNeedingZbReview",
        "get",
        "/zb_api/session-evaluations/needs-zb-review",
        {},
    ),
    (
        "getRandomSessionEvaluationForZbReview",
        "get",
        "/zb_api/session-evaluations/random-zb-review",
        {},
    ),
    (
        "enqueueReview",
        "post",
        "/zb_api/session-evaluations/review-requests",
        {"conversation_id": "new-session"},
    ),
    (
        "setSessionEvaluationDecision",
        "post",
        "/zb_api/session-evaluations/record/0/decision",
        {"index": 0, "conversation_id": "new-session", "evaluation": "Alter"},
    ),
    (
        "getRandomSessionEvaluationSample",
        "get",
        "/zb_api/session-evaluations/random-sample",
        {},
    ),
    ("getNextSessionEvaluationRecord", "get", "/zb_api/session-evaluations/next", {}),
    (
        "reportRuntimeStatus",
        "post",
        "/zb_api/runtime/status-events",
        {"stage": "test", "detail": "private detail"},
    ),
]


@pytest.mark.parametrize("name,method,path,args", PARITY)
def test_every_api_operation_matches_mcp(runtime, name, method, path, args):
    before_db, before_bucket = deepcopy(runtime.db.data), deepcopy(
        runtime.bucket.storage
    )
    random.seed(42)
    response = main.app.test_client().open(
        path,
        method=method.upper(),
        headers={"Authorization": "Bearer test-token"},
        **({"json": args} if method == "post" else {"query_string": args}),
    )
    assert response.status_code == 200
    expected, expected_bucket = response.get_json(), deepcopy(runtime.bucket.storage)
    expected_conversations = {
        k: v for k, v in runtime.db.data.items() if k.startswith("conversations/")
    }
    runtime.db.data, runtime.bucket.storage = before_db, before_bucket
    random.seed(42)
    arguments = {**args, **({"operation_id": "op-parity"} if method == "post" else {})}
    result = call(runtime, name, arguments)
    assert not result.is_error, result
    assert result.structured_content == expected
    jsonschema.validate(result.structured_content, adapter.output_schema(name))
    assert runtime.bucket.storage == expected_bucket
    assert {
        k: v for k, v in runtime.db.data.items() if k.startswith("conversations/")
    } == expected_conversations


def test_discovery_and_schema_snapshot(runtime):
    tools = {tool.name: tool for tool in asyncio.run(runtime.server.list_tools())}
    names = {name for name, _, _, _ in PARITY}
    assert set(tools) == names | {
        "replaceMemoryLogbook",
        "getOperationStatus",
        "prepareZenbotSession",
    }
    for name, method, _, _ in PARITY:
        assert tools[name].annotations.read_only_hint == (method == "get")
        if method == "post":
            assert "operation_id" in tools[name].parameters["required"]
    assert tools["replaceMemoryLogbook"].annotations.destructive_hint
    assert tools["zbApiSaveChat"].annotations.destructive_hint
    assert tools["zbApiSaveChat"].annotations.open_world_hint
    assert tools["zbApiChat"].annotations.open_world_hint
    assert (
        "conversation_id"
        in tools["setSessionEvaluationDecision"].parameters["required"]
    )


def test_dokusan_tool_schema_matches_live_session_setup(runtime):
    tools = {tool.name: tool for tool in asyncio.run(runtime.server.list_tools())}
    chat = tools["zbApiChat"].parameters["properties"]
    settings = chat["settings"]["anyOf"][0]["properties"]
    options = call(runtime, "zbApiChatOptions").structured_content
    browser_options = main.app.test_client().get("/chat/options").get_json()

    assert {key for key in settings} == set(options["defaults"])
    token_limit = settings["max_output_tokens"]["anyOf"]
    assert (
        next(branch for branch in token_limit if branch["type"] == "integer")["maximum"]
        == 4096
    )
    assert "function" in settings["enable_function_tools"]["description"]
    assert "canonical" in chat["conversation_id"]["description"].lower()
    archive = adapter.output_schema("getConversation")
    assert "case_id" in archive["properties"]["messages"]["description"]
    assert options == {"status": "success", **browser_options}
    assert [model["id"] for model in options["models"]] == [
        "gpt-5.6-sol",
        "gpt-6-sol",
        "gpt-6.1-sol",
    ]


def test_mcp_first_turn_case_continuity_and_complete_archive(runtime, monkeypatch):
    monkeypatch.setattr(utilities, "get_cid", lambda *args: "case-session")
    settings = {
        "preset_id": "austere_abbot",
        "model_name": "gpt-6-sol",
        "reasoning_effort": "low",
        "max_output_tokens": 777,
        "enable_function_tools": False,
    }
    first = call(
        runtime,
        "zbApiChat",
        {
            "operation_id": "case-turn-1",
            "message": "  Where is the gate?\n",
            "case_id": "1",
            "student": "A visitor",
            "settings": settings,
        },
    ).structured_content
    assert first["conversation_status"] == "created"
    assert first["conversation_id"] == "case-session"
    assert all(
        first["session_settings"][key] == value for key, value in settings.items()
    )

    for operation_id, message in (
        ("case-turn-2", "I cannot find it."),
        ("case-closing", "(bows)"),
    ):
        result = call(
            runtime,
            "zbApiChat",
            {
                "operation_id": operation_id,
                "conversation_id": first["conversation_id"],
                "message": message,
            },
        ).structured_content
        assert result["conversation_status"] == "continued"
        assert result["conversation_id"] == first["conversation_id"]
        assert result["session_settings"] == first["session_settings"]

    hot_messages, hot_metadata = utilities.get_conversation_state("case-session")
    assert hot_metadata["case_id"] == "1"
    assert hot_metadata["student"] == "A visitor"
    assert [m["content"] for m in hot_messages if m["role"] == "user"][-3:] == [
        "  Where is the gate?\n",
        "I cannot find it.",
        "(bows)",
    ]

    archived = call(
        runtime,
        "zbApiSaveChat",
        {"operation_id": "case-archive", "conversation_id": "case-session"},
    ).structured_content
    assert archived["conversation_id"] == "case-session"
    assert archived["archived"] is True
    fetched = call(
        runtime, "getConversation", {"conversation_id": "case-session"}
    ).structured_content
    assert fetched["conversation_id"] == "case-session"
    assert fetched["messages"][0]["conversation_id"] == "case-session"
    assert fetched["messages"][0]["case_id"] == "1"
    assert fetched["messages"][0]["session_settings"] == first["session_settings"]
    assert fetched["messages"][1:] == hot_messages
    listed = call(runtime, "listConversations", {"case_id": "1"}).structured_content
    assert "case-session" in listed["conversation_ids"]
    assert not utilities.get_conversation_state("case-session")[1]


def test_mcp_case_start_locks_configuration_and_rejects_change(runtime, monkeypatch):
    monkeypatch.setattr(utilities, "get_cid", lambda *args: "started-case")
    started = call(
        runtime,
        "zbApiChatCase",
        {
            "operation_id": "start-case",
            "case_id": "1",
            "settings": {"preset_id": "fierce_barrier"},
        },
    ).structured_content
    assert started["conversation_id"] == "started-case"
    assert started["case_id"] == "1"
    assert started["session_settings"]["preset_id"] == "fierce_barrier"

    assert started["session_settings"]["enable_function_tools"] is True
    for index, changed_settings in enumerate(
        (
            {"preset_id": "balanced"},
            {"model_name": "gpt-6-sol"},
            {"reasoning_effort": "high"},
            {"max_output_tokens": 999},
            {"enable_function_tools": False},
        )
    ):
        mismatch = call(
            runtime,
            "zbApiChat",
            {
                "operation_id": f"wrong-settings-{index}",
                "conversation_id": "started-case",
                "message": "First turn",
                "settings": changed_settings,
            },
        )
        assert mismatch.is_error
        assert mismatch.structured_content["error"] == "settings_locked"
        assert (
            mismatch.structured_content["session_settings"]
            == started["session_settings"]
        )

    turn = call(
        runtime,
        "zbApiChat",
        {
            "operation_id": "start-case-turn",
            "conversation_id": "started-case",
            "message": "First turn",
        },
    ).structured_content
    assert turn["conversation_id"] == "started-case"
    assert turn["session_settings"] == started["session_settings"]
    messages, metadata = utilities.get_conversation_state("started-case")
    assert metadata["case_id"] == "1"
    assert [m["content"] for m in messages if m["role"] == "user"][-1:] == [
        "First turn"
    ]


def test_mcp_recreated_session_returns_id_to_use_for_continuation(runtime, monkeypatch):
    monkeypatch.setattr(utilities, "get_cid", lambda *args: "replacement-case")
    first = call(
        runtime,
        "zbApiChat",
        {
            "operation_id": "unknown-first",
            "conversation_id": "missing-case",
            "case_id": "1",
            "message": "The first question",
        },
    ).structured_content
    assert first["conversation_status"] == "recreated_from_unknown_id"
    assert first["requested_conversation_id"] == "missing-case"
    assert first["conversation_id"] == "replacement-case"

    second = call(
        runtime,
        "zbApiChat",
        {
            "operation_id": "unknown-second",
            "conversation_id": first["conversation_id"],
            "message": "The second question",
        },
    ).structured_content
    assert second["conversation_status"] == "continued"
    assert second["conversation_id"] == first["conversation_id"]
    assert second["session_settings"] == first["session_settings"]
    assert not utilities.get_conversation_state("missing-case")[1]
    assert utilities.get_conversation_state("replacement-case")[1]["case_id"] == "1"


@pytest.mark.parametrize(
    "claims",
    [
        {},
        {"sub": "a", "email": "chief@example.com", "email_verified": False},
        {"sub": "a", "email": "visitor@example.com", "email_verified": True},
    ],
)
def test_unauthorized_calls_have_no_effect(runtime, claims):
    runtime.token.claims = claims
    before = deepcopy(runtime.db.data), deepcopy(runtime.bucket.storage)
    result = call(
        runtime,
        "commitMemoryEntry",
        {"operation_id": "denied", "entry": memory_entry()},
    )
    assert result.is_error and result.structured_content["error"] == "forbidden"
    assert (runtime.db.data, runtime.bucket.storage) == before


def test_empty_allowlist_denies_verified_account(runtime):
    with pytest.raises(ServiceError):
        principal(runtime.token, frozenset())


def test_dokusan_and_duplicate_turn_preserve_exact_text(runtime):
    args = {
        "operation_id": "turn-1",
        "message": "  dog nature\n",
        "conversation_id": "new-session",
    }
    first = call(runtime, "zbApiChat", args)
    second = call(runtime, "zbApiChat", args)
    assert first.structured_content == second.structured_content
    assert first.content[0].text == "  Mumon says nothing.\n"
    messages, _ = utilities.get_conversation_state("new-session")
    assert [m["content"] for m in messages].count(args["message"]) == 1
    call(runtime, "zbApiChat", {**args, "operation_id": "closing", "message": "(bows)"})
    archived = call(
        runtime,
        "zbApiSaveChat",
        {"operation_id": "archive-1", "conversation_id": "new-session"},
    )
    repeated = call(
        runtime,
        "zbApiSaveChat",
        {"operation_id": "archive-1", "conversation_id": "new-session"},
    )
    assert archived.structured_content == repeated.structured_content
    transcript = call(
        runtime, "getConversation", {"conversation_id": "new-session"}
    ).structured_content["messages"]
    assert transcript[-2]["content"] == "(bows)"
    assert not utilities.get_conversation_state("new-session")[1]


@pytest.mark.parametrize(
    "name,args",
    [
        ("zbApiChat", {"operation_id": "blank", "message": " \n"}),
        ("loadMemoryLogbook", {"limit": 26}),
        (
            "setSessionEvaluationDecision",
            {"operation_id": "review", "index": 0, "evaluation": "Use"},
        ),
    ],
)
def test_invalid_tool_inputs_do_not_claim_operations(runtime, name, args):
    before = deepcopy(runtime.db.data)
    with pytest.raises(Exception):
        call(runtime, name, args)
    assert runtime.db.data == before


def test_changed_arguments_reject_reused_id(runtime):
    args = {"operation_id": "commit-1", "entry": memory_entry()}
    assert not call(runtime, "commitMemoryEntry", args).is_error
    result = call(
        runtime,
        "commitMemoryEntry",
        {**args, "entry": {**memory_entry(), "title": "changed"}},
    )
    assert result.structured_content["error"] == "operation_id_conflict"
    assert len(utilities.load_memory_logbook()) == 2


def test_interruption_blocks_replay_and_competing_writes(db):
    clock = [datetime.now(timezone.utc)]
    store = OperationStore(db, clock=lambda: clock[0])
    effects = []

    def interrupted():
        effects.append("external write")
        raise SystemExit("process died")

    with pytest.raises(SystemExit):
        store.execute("chief", "interrupted", "write", {}, ["memory"], interrupted)
    clock[0] += STALE_AFTER + timedelta(seconds=1)
    restarted = OperationStore(db, clock=lambda: clock[0])
    assert restarted.status("chief", "interrupted")["state"] == "uncertain"
    with pytest.raises(ServiceError, match="Inspect"):
        restarted.execute("chief", "interrupted", "write", {}, ["memory"], interrupted)
    with pytest.raises(ServiceError, match="owns this resource"):
        restarted.execute("chief", "new-id", "write", {}, ["memory"], interrupted)
    assert effects == ["external write"]


def test_concurrent_duplicates_execute_once(db):
    store = OperationStore(db)
    entered, finish = Event(), Event()
    effects = []

    def action():
        effects.append("write")
        entered.set()
        assert finish.wait(5)
        return {"status": "success"}

    thread = Thread(
        target=lambda: store.execute(
            "chief", "same-id", "write", {}, ["memory"], action
        )
    )
    thread.start()
    assert entered.wait(5)
    try:
        with pytest.raises(ServiceError):
            store.execute("chief", "same-id", "write", {}, ["memory"], action)
    finally:
        finish.set()
        thread.join(5)
    assert effects == ["write"]
    assert store.execute("chief", "same-id", "write", {}, ["memory"], action) == {
        "status": "success"
    }


def test_receipt_failure_does_not_repeat_effects(db, monkeypatch):
    store = OperationStore(db)
    effects = []
    monkeypatch.setattr(
        store,
        "finish",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("offline")),
    )
    with pytest.raises(ServiceError, match="receipt"):
        store.execute(
            "chief",
            "receipt-failure",
            "write",
            {},
            ["memory"],
            lambda: effects.append(1) or {},
        )
    with pytest.raises(ServiceError):
        store.execute(
            "chief",
            "receipt-failure",
            "write",
            {},
            ["memory"],
            lambda: effects.append(2) or {},
        )
    assert effects == [1]


def test_strict_storage_does_not_change_legacy_fallback(monkeypatch):
    monkeypatch.setattr(utilities, "DB", None)
    monkeypatch.setattr(utilities, "REDIS", None)
    monkeypatch.setattr(utilities, "_LOCAL_CONVERSATIONS", {})
    monkeypatch.setattr(utilities.config, "HOT_STATE_BACKEND", "firestore")
    with (
        storage_policy.durable_storage(),
        pytest.raises(storage_policy.StorageUnavailable),
    ):
        utilities.save_messages_to_firestore("strict", [], {})
    assert not utilities._LOCAL_CONVERSATIONS
    utilities.save_messages_to_firestore("legacy", [], {})
    assert "legacy" in utilities._LOCAL_CONVERSATIONS


def test_full_replacement_and_operation_receipt(runtime):
    result = call(
        runtime, "replaceMemoryLogbook", {"operation_id": "replace", "full_logbook": []}
    )
    assert result.structured_content["count"] == 0
    receipt = call(runtime, "getOperationStatus", {"operation_id": "replace"})
    assert receipt.structured_content["state"] == "completed"
    assert receipt.structured_content["result"] == result.structured_content
    jsonschema.validate(
        receipt.structured_content, adapter.output_schema("getOperationStatus")
    )


def test_stale_review_rejection_keeps_error_and_releases_lock(runtime):
    result = call(
        runtime,
        "setSessionEvaluationDecision",
        {
            "operation_id": "stale-index",
            "index": 0,
            "conversation_id": "wrong-conversation",
            "evaluation": "Reject",
        },
    )
    assert result.is_error
    assert result.structured_content["error"] == "review_record_mismatch"
    assert runtime.operations.status("chief-sub", "stale-index")["state"] == "completed"
    assert not call(
        runtime, "reportRuntimeStatus", {"operation_id": "after-error", "stage": "test"}
    ).is_error


def test_streamable_http_oauth_discovery_and_authenticated_tools(runtime, monkeypatch):
    from fastmcp.server.auth import AccessToken
    from fastmcp.server.auth.providers.google import GoogleProvider
    from key_value.aio.stores.memory import MemoryStore
    from starlette.testclient import TestClient

    oauth = GoogleProvider(
        client_id="test-client",
        client_secret="test-secret",
        base_url="http://localhost:8000",
        jwt_signing_key="test-signing-key" * 3,
        client_storage=MemoryStore(),
        required_scopes=["openid", "email"],
    )

    async def verify(token):
        if token != "valid":
            return None
        return AccessToken(
            token=token,
            client_id="test-client",
            scopes=["openid", "https://www.googleapis.com/auth/userinfo.email"],
            claims=runtime.token.claims,
        )

    monkeypatch.setattr(oauth, "verify_token", verify)
    # Use the actual request's auth context for this test, not the unit-test token shim.
    from fastmcp.server.dependencies import get_access_token

    monkeypatch.setattr(adapter, "get_access_token", get_access_token)
    server = adapter.create_server(
        runtime.operations, frozenset({"chief@example.com"}), auth=oauth
    )
    headers = {
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-06-18",
    }
    initialize = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "zenbot-test", "version": "1"},
        },
    }
    with TestClient(
        server.http_app(path="/mcp", stateless_http=True, json_response=True)
    ) as client:
        discovery = client.get("/.well-known/oauth-authorization-server")
        assert discovery.status_code == 200
        assert "S256" in discovery.json()["code_challenge_methods_supported"]
        assert client.post("/mcp", headers=headers, json=initialize).status_code == 401
        headers["Authorization"] = "Bearer invalid"
        assert client.post("/mcp", headers=headers, json=initialize).status_code == 401
        headers["Authorization"] = "Bearer valid"
        response = client.post("/mcp", headers=headers, json=initialize)
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("application/json")
        assert "instructions" in response.json()["result"]
        listing = client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        )
        assert len(listing.json()["result"]["tools"]) == 26
        tool = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "getKoanById", "arguments": {"case_id": "1"}},
            },
        )
        assert tool.json()["result"]["structuredContent"]["id"] == 1


def test_contract_export_matches_checked_in_snapshot():
    import runpy

    root = Path(__file__).parents[1]
    build_snapshot = runpy.run_path(str(root / "scripts/export_mcp_output_schemas.py"))[
        "build_snapshot"
    ]
    source = root.parent / "zenbot_knowledge/action_schemas.json"
    if not source.exists():
        pytest.skip("Actions schema lives in the sibling knowledge repository")
    assert build_snapshot(json.loads(source.read_text(encoding="utf-8"))) == json.loads(
        (root / "zb_mcp/output_schemas.json").read_text(encoding="utf-8")
    )


def test_plugin_source_matches_deployed_startup_bundle():
    import runpy

    app_root = Path(__file__).parents[1]
    source_root = app_root.parent
    builder = source_root / "scripts/build_zenbot_plugin.py"
    if not builder.exists():
        pytest.skip("Plugin source lives in the sibling repository")
    outputs = runpy.run_path(str(builder))["build_outputs"](source_root)
    target = app_root / "zb_mcp/data/startup_bundle.json"
    assert outputs == {target: target.read_bytes()}


def test_reconciliation_preserves_receipt_and_releases_only_owned_locks(db):
    now = datetime.now(timezone.utc)
    store = OperationStore(db, clock=lambda: now)
    store.claim("chief", "interrupted", "write", {}, ["memory"])
    row = store.reference("chief", "interrupted").get().to_dict()
    assert "expires_at" not in row
    with pytest.raises(ServiceError, match="No operation"):
        store.status("visitor", "interrupted")
    with pytest.raises(ValueError):
        store.reconcile("visitor", "interrupted", {"status": "success"}, "checked")
    result = {
        "status": "failure",
        "error": "operator_reconciled",
        "message": "Verified partial work repaired",
    }
    store.reconcile(
        "chief",
        "interrupted",
        result,
        "Worker stopped; verified archive and repaired review export",
    )
    reconciled = store.reference("chief", "interrupted").get().to_dict()
    assert reconciled["expires_at"] == now + timedelta(days=7)
    assert reconciled["reconciliation"]["previous_state"] == "running"
    assert (
        store.execute(
            "chief",
            "interrupted",
            "write",
            {},
            ["memory"],
            lambda: pytest.fail("replayed"),
        )
        == result
    )
    assert store.claim("chief", "next", "write", {}, ["memory"])[0]
    with pytest.raises(ValueError):
        store.reconcile("chief", "interrupted", result, "again")


def test_missing_recovery_lock_cannot_be_released(db):
    store = OperationStore(db)
    store.claim("chief", "interrupted", "write", {}, ["memory"])
    for key, value in db.data.items():
        if key.startswith("zenbot_mcp_locks/"):
            value["operation"] = "different-operation"
    with pytest.raises(ValueError, match="owned by another"):
        store.reconcile("chief", "interrupted", {"status": "success"}, "checked")
    assert store.status("chief", "interrupted")["state"] == "running"


def test_claim_outage_performs_no_work(runtime, monkeypatch):
    def offline(*args, **kwargs):
        raise OSError("Firestore offline")

    monkeypatch.setattr(runtime.operations, "claim", offline)
    before = deepcopy(runtime.bucket.storage), deepcopy(runtime.db.data)
    result = call(
        runtime,
        "commitMemoryEntry",
        {"operation_id": "outage", "entry": memory_entry()},
    )
    assert result.structured_content["error"] == "storage_unavailable"
    assert (runtime.bucket.storage, runtime.db.data) == before


@pytest.mark.parametrize("backend", ["firestore", "redis"])
@pytest.mark.parametrize("operation", ["read", "write", "delete"])
def test_strict_conversation_outages_never_fall_back(
    runtime, monkeypatch, backend, operation
):
    def offline(*args, **kwargs):
        raise OSError("Storage unavailable")

    if backend == "firestore":
        monkeypatch.setattr(
            Document,
            {"read": "get", "write": "set", "delete": "delete"}[operation],
            offline,
        )
    else:
        monkeypatch.setattr(utilities.config, "HOT_STATE_BACKEND", "redis")
        monkeypatch.setattr(
            utilities,
            "REDIS",
            SimpleNamespace(get=offline, setex=offline, delete=offline),
        )
    before = deepcopy(runtime.db.data), deepcopy(utilities._LOCAL_CONVERSATIONS)
    action = {
        "read": lambda: utilities.get_conversation_state("new-session"),
        "write": lambda: utilities.save_messages_to_firestore("new-session", [], {}),
        "delete": lambda: utilities.delete_messages_from_firestore("new-session"),
    }[operation]
    with (
        storage_policy.durable_storage(),
        pytest.raises(storage_policy.StorageUnavailable),
    ):
        action()
    assert (runtime.db.data, utilities._LOCAL_CONVERSATIONS) == before


@pytest.mark.parametrize(
    "payload", ["[{broken", '{"title":"first"}\nnot-json\n', "[null]"]
)
def test_corrupt_memory_cannot_be_silently_overwritten(runtime, payload):
    blob = runtime.bucket.blob(utilities.config.MEMORY_LOGBOOK)
    blob.upload_from_string(payload)
    result = call(
        runtime,
        "commitMemoryEntry",
        {"operation_id": "corrupt", "entry": memory_entry()},
    )
    assert (
        result.is_error and result.structured_content["error"] == "operation_uncertain"
    )
    assert blob.download_as_text() == payload


def test_internal_storage_failure_propagates_in_strict_context(runtime, monkeypatch):
    def offline(*args, **kwargs):
        raise OSError("Storage unavailable")

    monkeypatch.setattr(utilities, "_write_jsonl_record", offline)
    with storage_policy.durable_storage(), pytest.raises(OSError):
        utilities._dispatch_function_tool(
            "enqueue_review", '{"conversation_id":"test"}'
        )
    assert not utilities._dispatch_function_tool(
        "enqueue_review", '{"conversation_id":"test"}'
    )["ok"]


def test_model_failure_after_internal_write_is_never_retried(runtime, monkeypatch):
    # Exercise the real tool loop, bypassing only request construction and the model network.
    monkeypatch.setattr(utilities, "get_model_reply", REAL_MODEL_REPLY)
    calls, options = [], []

    def create(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return SimpleNamespace(
                id="response-1",
                output=[
                    SimpleNamespace(
                        type="function_call",
                        call_id="call-1",
                        name="enqueue_review",
                        arguments='{"conversation_id":"new-session"}',
                    )
                ],
            )
        raise TimeoutError("model response lost after queue write")

    client = SimpleNamespace(responses=SimpleNamespace(create=create))
    client.with_options = lambda **kwargs: options.append(kwargs) or client
    monkeypatch.setattr(utilities, "BOTLING", client)
    monkeypatch.setattr(
        utilities, "_response_request_kwargs", lambda *args, **kwargs: {}
    )
    args = {
        "operation_id": "model-interruption",
        "message": "dog nature",
        "conversation_id": "new-session",
    }
    result = call(runtime, "zbApiChat", args)
    assert (
        result.is_error and result.structured_content["error"] == "operation_uncertain"
    )
    assert call(runtime, "zbApiChat", args).is_error
    assert len(calls) == 2 and options == [{"max_retries": 0}]
    queued = runtime.bucket.blob(
        utilities.config.REVIEW_REQUESTS_BLOB
    ).download_as_text()
    assert len(queued.splitlines()) == 1


def test_production_factory_health_and_fail_closed_configuration(runtime, monkeypatch):
    from cryptography.fernet import Fernet
    from fastmcp.server.auth.providers.google import GoogleProvider
    from key_value.aio.stores.memory import MemoryStore
    from starlette.testclient import TestClient
    from zb_mcp import app as production
    from zb_mcp.settings import Settings

    settings = Settings(
        "test-project",
        "http://localhost:8000",
        frozenset({"chief@example.com"}),
        "test-client",
        "test-secret",
        "test-signing-key" * 3,
        Fernet.generate_key().decode(),
    )
    monkeypatch.setattr(Settings, "from_environment", classmethod(lambda cls: settings))
    monkeypatch.setattr(
        production,
        "provider",
        lambda value: GoogleProvider(
            client_id=value.google_client_id,
            client_secret=value.google_client_secret,
            base_url=value.base_url,
            jwt_signing_key=value.signing_key,
            client_storage=MemoryStore(),
        ),
    )
    blob_type = type(runtime.bucket.blob(""))
    monkeypatch.setattr(
        blob_type, "exists", lambda self, **kwargs: self.name in self.bucket.storage
    )
    with TestClient(production.create_app(), base_url=settings.base_url) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        assert client.get("/readyz").json() == {"status": "ready"}
        assert client.get("/.well-known/oauth-authorization-server").status_code == 200
        assert client.post("/mcp", json={}).status_code == 401
        monkeypatch.setattr(
            Document,
            "get",
            lambda *args, **kwargs: (_ for _ in ()).throw(OSError("offline")),
        )
        assert client.get("/readyz").status_code == 503
        assert client.get("/healthz").status_code == 200
    monkeypatch.setattr(utilities, "BUCKET", None)
    with pytest.raises(RuntimeError, match="Firestore and GCS"):
        production.create_app()


@pytest.mark.parametrize(
    "name",
    [
        "MCP_GOOGLE_CLIENT_ID",
        "MCP_GOOGLE_CLIENT_SECRET",
        "MCP_SIGNING_KEY",
        "MCP_ENCRYPTION_KEY",
    ],
)
def test_production_requires_secret_manager(monkeypatch, name):
    from google.cloud import secretmanager
    from zb_mcp.settings import Settings

    monkeypatch.setenv("GAE_ENV", "standard")
    monkeypatch.setenv("MCP_BASE_URL", "https://example.com")
    monkeypatch.setenv(name, "plaintext-not-allowed-in-production")
    for key in (
        "MCP_GOOGLE_CLIENT_ID",
        "MCP_GOOGLE_CLIENT_SECRET",
        "MCP_SIGNING_KEY",
        "MCP_ENCRYPTION_KEY",
    ):
        monkeypatch.setenv(key + "_SECRET_NAME", "test-secret")
    monkeypatch.delenv(name + "_SECRET_NAME", raising=False)
    monkeypatch.setattr(
        secretmanager,
        "SecretManagerServiceClient",
        lambda: SimpleNamespace(
            access_secret_version=lambda **kwargs: SimpleNamespace(
                payload=SimpleNamespace(data=b"test-value")
            ),
        ),
    )
    with pytest.raises(ValueError, match=name + "_SECRET_NAME"):
        Settings.from_environment()


@pytest.mark.parametrize(
    "path,payload,message",
    [
        (
            "/zb_api/memory/candidates",
            {},
            "Memory candidate payload failed validation.",
        ),
        (
            "/zb_api/session-evaluations/review-requests",
            {},
            "Review request payload failed validation.",
        ),
        (
            "/zb_api/runtime/status-events",
            {},
            "Runtime status payload failed validation.",
        ),
    ],
)
def test_rest_validation_messages_remain_unchanged(runtime, path, payload, message):
    response = main.app.test_client().post(
        path, json=payload, headers={"Authorization": "Bearer test-token"}
    )
    assert response.status_code == 400
    assert response.get_json()["message"] == message


def test_runtime_status_does_not_log_private_content(runtime, caplog):
    with caplog.at_level("INFO"):
        call(
            runtime,
            "reportRuntimeStatus",
            {
                "operation_id": "status-log",
                "stage": "private-stage",
                "detail": "private-transcript",
            },
        )
    assert "status-log" in caplog.text
    assert (
        "private-stage" not in caplog.text and "private-transcript" not in caplog.text
    )


def test_oauth_state_is_encrypted_namespaced_and_shared_across_instances(monkeypatch):
    from cryptography.fernet import Fernet
    from key_value.aio.stores.memory import MemoryStore
    from zb_mcp import auth
    from zb_mcp.settings import Settings

    backend = MemoryStore()
    monkeypatch.setattr(auth, "FirestoreStore", lambda **kwargs: backend)
    settings = Settings(
        "test-project",
        "https://zenbot.example.com",
        frozenset({"chief@example.com"}),
        "test-client",
        "test-secret",
        "shared-signing-key" * 3,
        Fernet.generate_key().decode(),
    )
    first, second = auth.provider(settings), auth.provider(settings)

    async def exercise():
        sensitive = {"refresh_token": "private-refresh-credential"}
        await first._client_storage.put(
            "oauth-state", sensitive, collection="test-state", ttl=60
        )
        stored = await backend.get(
            "oauth-state", collection="zenbot_mcp_oauth___test-state"
        )
        assert stored and "private-refresh-credential" not in json.dumps(stored)
        assert await backend.get("oauth-state", collection="test-state") is None
        assert (
            await second._client_storage.get("oauth-state", collection="test-state")
            == sensitive
        )

    asyncio.run(exercise())


@pytest.fixture
def prepared_runtime(runtime):
    """Provide a complete canonical history without relying on production storage."""
    from zb_services import preparation

    selected_entries = preparation.load_bundle()["memory_policy"]["formative_memories"]
    latest = max(93, *(int(entry["serial_number"]) for entry in selected_entries))
    rows = [
        {**memory_entry(), "serial_number": f"{i:03}", "title": f"Memory {i}"}
        for i in range(1, latest + 1)
    ]
    for selected in selected_entries:
        rows[int(selected["serial_number"]) - 1]["title"] = selected["expected_title"]
    runtime.bucket.blob(utilities.config.MEMORY_LOGBOOK).upload_from_string(
        json.dumps(rows)
    )
    return runtime


def test_preparation_is_complete_read_only_and_independent_of_write_lock(
    prepared_runtime, monkeypatch
):
    runtime = prepared_runtime
    from zb_services import koans

    def forbidden(*args, **kwargs):
        pytest.fail("Preparation must not call a model or write canonical storage")

    monkeypatch.setattr(utilities, "get_model_reply", forbidden)
    monkeypatch.setattr(utilities, "save_logbook", forbidden)
    runtime.operations.claim("chief-sub", "held", "zbApiChat", {}, ["monastery"])
    before = deepcopy(runtime.db.data), deepcopy(runtime.bucket.storage)
    koan = koans.by_id("1")
    monkeypatch.setattr(koans, "random_koan", lambda: koan)
    result = call(runtime, "prepareZenbotSession")
    assert not result.is_error, result
    value = result.structured_content
    jsonschema.validate(value, adapter.output_schema("prepareZenbotSession"))
    assert value["loaded_memory_serials"] == ["081", "084", "090", "099", "098"]
    assert value["latest_memory_serial"] == "099"
    assert len(value["memory_summaries"]) == 12
    assert value["koan"] == koan
    assert len(value["documents"]) == 5
    assert all(row["content"] and row["sha256"] for row in value["documents"])
    assert value["loaded_document_names"] == [r["name"] for r in value["documents"]]
    assert [r["serial_number"] for r in value["memories"]] == value[
        "loaded_memory_serials"
    ]
    datetime.fromisoformat(value["retrieved_at"])
    assert (runtime.db.data, runtime.bucket.storage) == before


def test_preparation_reads_new_canonical_entries(prepared_runtime):
    runtime = prepared_runtime
    rows = utilities.load_memory_logbook()
    rows.append({**memory_entry(), "serial_number": "100", "title": "New live entry"})
    runtime.bucket.blob(utilities.config.MEMORY_LOGBOOK).upload_from_string(
        json.dumps(rows)
    )
    value = call(runtime, "prepareZenbotSession").structured_content
    assert value["latest_memory_serial"] == "100"
    assert value["loaded_memory_serials"] == ["081", "084", "090", "099", "100"]
    assert value["memories"][-1]["title"] == "New live entry"


@pytest.mark.parametrize(
    "damage",
    ["missing_file", "missing_document", "bad_hash", "empty_document", "bad_json"],
)
def test_preparation_rejects_incomplete_bundle(
    prepared_runtime, monkeypatch, tmp_path, damage
):
    from zb_services import preparation

    bundle = preparation.load_bundle()
    target = tmp_path / "bundle.json"
    if damage == "missing_document":
        bundle["documents"].pop()
    elif damage == "bad_hash":
        bundle["documents"][0]["sha256"] = "0" * 64
    elif damage == "empty_document":
        bundle["documents"][0]["content"] = ""
    if damage != "missing_file":
        target.write_text(
            "{" if damage == "bad_json" else json.dumps(bundle), encoding="utf-8"
        )
    monkeypatch.setattr(preparation, "BUNDLE_PATH", target)
    result = call(prepared_runtime, "prepareZenbotSession")
    assert result.is_error
    assert result.structured_content["error"] == "preparation_incomplete"
    assert "memories" not in result.structured_content


@pytest.mark.parametrize("damage", ["missing", "renamed"])
def test_preparation_rejects_changed_formative_identity(prepared_runtime, damage):
    rows = utilities.load_memory_logbook()
    if damage == "missing":
        rows = [r for r in rows if r["serial_number"] != "081"]
    else:
        rows[80]["title"] = "Different memory at the same serial"
    prepared_runtime.bucket.blob(utilities.config.MEMORY_LOGBOOK).upload_from_string(
        json.dumps(rows)
    )
    result = call(prepared_runtime, "prepareZenbotSession")
    assert result.is_error
    assert result.structured_content["error"] == "preparation_incomplete"


def test_preparation_refuses_changed_logbook_during_read(prepared_runtime, monkeypatch):
    from zb_services import memories

    original = memories.summaries
    calls = []

    def changing(*args, **kwargs):
        value = original(*args, **kwargs)
        calls.append(True)
        if len(calls) > 1:
            value["total_count"] += 1
        return value

    monkeypatch.setattr(memories, "summaries", changing)
    result = call(prepared_runtime, "prepareZenbotSession")
    assert result.is_error
    assert result.structured_content["error"] == "preparation_incomplete"


def test_preparation_fails_when_storage_unavailable(prepared_runtime, monkeypatch):
    monkeypatch.setattr(utilities, "BUCKET", None)
    result = call(prepared_runtime, "prepareZenbotSession")
    assert result.is_error
    assert result.structured_content["error"] == "storage_unavailable"


def test_preparation_fails_when_koan_unavailable(prepared_runtime, monkeypatch):
    from zb_services import ServiceError, koans

    def unavailable():
        raise ServiceError("koan_not_found", "No random koan is available.", 404)

    monkeypatch.setattr(koans, "random_koan", unavailable)
    result = call(prepared_runtime, "prepareZenbotSession")
    assert result.is_error and result.structured_content["error"] == "koan_not_found"


def test_preparation_requires_authorization_before_reading(runtime, monkeypatch):
    from zb_services import preparation

    runtime.token.claims = {}

    def forbidden():
        pytest.fail("Unauthorised caller must not read preparation data")

    monkeypatch.setattr(preparation, "prepare", forbidden)
    result = call(runtime, "prepareZenbotSession")
    assert result.is_error and result.structured_content["error"] == "forbidden"


def test_preparation_tool_has_no_arguments_and_is_read_only(runtime):
    tools = {tool.name: tool for tool in asyncio.run(runtime.server.list_tools())}
    tool = tools["prepareZenbotSession"]
    assert tool.annotations.read_only_hint
    assert not tool.annotations.destructive_hint
    assert not tool.parameters.get("properties")


def test_version_smoke_host_preserves_host_and_oauth_guards(runtime, monkeypatch):
    from fastmcp.server.auth.providers.google import GoogleProvider
    from key_value.aio.stores.memory import MemoryStore
    from starlette.testclient import TestClient
    from zb_mcp import app as application
    from zb_services import preparation

    origin = "https://mcp-dot-zenbot-434517.uw.r.appspot.com"
    version_origin = "https://smoke-v1-dot-mcp-dot-zenbot-434517.uw.r.appspot.com"
    monkeypatch.setenv("GAE_ENV", "standard")
    monkeypatch.setenv("GAE_VERSION", "smoke-v1")
    monkeypatch.setenv("GAE_SERVICE", "mcp")
    settings = SimpleNamespace(
        base_url=origin,
        allowed_emails=frozenset({"chief@example.com"}),
        namespace="zenbot_mcp",
    )
    monkeypatch.setattr(application.Settings, "from_environment", lambda: settings)
    oauth = GoogleProvider(
        client_id="test-client",
        client_secret="test-secret",
        base_url=origin,
        jwt_signing_key="test-signing-key" * 3,
        client_storage=MemoryStore(),
        required_scopes=["openid", "email"],
    )
    monkeypatch.setattr(application, "provider", lambda settings: oauth)
    monkeypatch.setattr(
        application, "OperationStore", lambda *args, **kwargs: runtime.operations
    )
    with TestClient(application.create_app(), base_url=origin) as client:
        assert client.get("/healthz").status_code == 200
        assert (
            client.get(
                "/healthz", headers={"Host": version_origin.removeprefix("https://")}
            ).status_code
            == 200
        )
        assert (
            client.get(
                "/healthz",
                headers={"Host": "other-dot-mcp-dot-zenbot-434517.uw.r.appspot.com"},
            ).status_code
            == 421
        )
        response = client.post(
            version_origin + "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"Accept": "application/json, text/event-stream"},
        )
        assert response.status_code == 401

        def missing():
            raise RuntimeError("Missing startup bundle")

        monkeypatch.setattr(preparation, "load_bundle", missing)
        assert client.get(version_origin + "/readyz").status_code == 503


@pytest.mark.parametrize("version", ["", "*", "../escape", "a.b"])
def test_smoke_host_never_expands_invalid_versions(monkeypatch, version):
    from zb_mcp.app import allowed_hosts

    monkeypatch.setenv("GAE_ENV", "standard")
    monkeypatch.setenv("GAE_SERVICE", "mcp")
    monkeypatch.setenv("GAE_VERSION", version)
    host = "mcp-dot-zenbot-434517.uw.r.appspot.com"
    assert allowed_hosts("https://" + host) == [host]
