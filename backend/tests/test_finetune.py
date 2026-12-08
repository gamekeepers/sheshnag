"""Finetuning contract tests — /v1/fine_tuning/* (the user-facing API), the
dataset validator, and the /workers/finetune-* endpoints the runner uses.

Validation runs as a FastAPI background task, which TestClient completes
before returning; the fixtures below point it at the test DB and at a
whitespace token counter so no tokenizer is downloaded.
"""
import contextlib
import io
import json
import uuid
import zipfile

import pytest
from sqlalchemy.orm import sessionmaker

from models import (
    ApiKey, File as FileModel, FinetuneJob, FinetuneJobAssignment, Worker,
    Organization, OrganizationMembership,
)
from services import finetune_validator
from services.finetune_validator import validate_dataset


BASE = "qwen2-5-0-5b-instruct-hf"


def _ws_count(text):
    return len(text.split())


@pytest.fixture(autouse=True)
def seed_test_catalog(_engine):
    """Load the real catalogue manifest — same as test_models.py's fixture."""
    from catalog_seed import _load_manifest, _MANAGED_FIELDS
    from models import ModelCatalog

    db = sessionmaker(bind=_engine)()
    try:
        if db.query(ModelCatalog).count() > 0:
            return
        for entry in _load_manifest():
            if not entry.get("id"):
                continue
            fields = {k: entry.get(k) for k in _MANAGED_FIELDS}
            fields["enabled"] = bool(entry.get("enabled", True))
            db.add(ModelCatalog(id=entry["id"], **fields))
        db.commit()
    finally:
        db.close()


@pytest.fixture(autouse=True)
def release_finetune_assignments(_engine):
    """Other suites delete workers between tests; an assignment left behind
    here holds a foreign key to its worker and blocks that delete."""
    yield
    db = sessionmaker(bind=_engine)()
    try:
        db.query(FinetuneJobAssignment).delete()
        db.commit()
    finally:
        db.close()


@pytest.fixture(autouse=True)
def validator_uses_test_db(_engine, monkeypatch):
    monkeypatch.setattr(finetune_validator, "SessionLocal", sessionmaker(bind=_engine))
    monkeypatch.setattr(finetune_validator, "load_token_counter",
                        lambda ref, rev: (_ws_count, "test:whitespace"))


@pytest.fixture(autouse=True)
def no_active_job_limits(monkeypatch):
    """The suite's tests share one user and leave jobs unfinished, so the
    active-job limits would refuse most creates. Tests of the limits set them
    back with `job_limits`."""
    import routers.finetune as router
    monkeypatch.setattr(router, "MAX_ACTIVE_JOBS_PER_USER", 10**6)
    monkeypatch.setattr(router, "MAX_ACTIVE_JOBS_PER_ORG", 10**6)


@pytest.fixture
def job_limits(monkeypatch):
    """Set the active-job limits for one test: job_limits(user=1, org=2)."""
    import routers.finetune as router

    def set_limits(user=10**6, org=10**6):
        monkeypatch.setattr(router, "MAX_ACTIVE_JOBS_PER_USER", user)
        monkeypatch.setattr(router, "MAX_ACTIVE_JOBS_PER_ORG", org)
    return set_limits


def _example(user="hi there", assistant="hello, how can I help"):
    return {"messages": [{"role": "user", "content": user},
                         {"role": "assistant", "content": assistant}]}


def _jsonl(rows):
    return "".join((r if isinstance(r, str) else json.dumps(r)) + "\n" for r in rows)


@pytest.fixture
def make_file(_engine, _test_user, tmp_path):
    def make(content: str, purpose="fine-tune", user_id=None):
        path = tmp_path / f"{uuid.uuid4().hex}.jsonl"
        path.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)
        db = sessionmaker(bind=_engine, expire_on_commit=False)()
        try:
            rec = FileModel(user_id=user_id or _test_user.id, filename=path.name,
                            purpose=purpose, bytes=path.stat().st_size, filepath=str(path))
            db.add(rec)
            db.commit()
            return rec.id
        finally:
            db.close()
    return make


@pytest.fixture
def good_file(make_file):
    return make_file(_jsonl([_example() for _ in range(12)]))


def _create(client, file_id, **extra):
    """Names the client's default org, when it has one, unless the test names
    organization_id itself: other test modules add the shared test user to
    more orgs, and a caller in several orgs must name one."""
    default_org = getattr(client, "default_org", None)
    if default_org and "organization_id" not in extra:
        extra["organization_id"] = default_org
    return client.post("/v1/fine_tuning/jobs", json={"model": BASE, "training_file": file_id, **extra})


@pytest.fixture
def auth_client(auth_client, _engine, _test_user):
    auth_client.default_org = _own_org_id(_engine, _test_user)
    return auth_client


# ─── Creating a job ────────────────────────────────────────

def _own_org_id(engine, user):
    db = sessionmaker(bind=engine)()
    try:
        return db.query(OrganizationMembership).filter(
            OrganizationMembership.user_id == user.id,
        ).order_by(OrganizationMembership.org_id).first().org_id
    finally:
        db.close()


@contextlib.contextmanager
def _client_for(engine, user):
    """A client authenticated as `user` with a personal gk- key."""
    from main import app
    from auth import hash_api_key
    from database import get_db
    from fastapi.testclient import TestClient
    from tests.conftest import _make_override

    raw = f"gk-{uuid.uuid4().hex}"
    db = sessionmaker(bind=engine)()
    db.add(ApiKey(key_type="personal", created_by_user_id=user.id, name="t",
                  key_prefix=raw[:8], key_hash=hash_api_key(raw)))
    db.commit()
    db.close()
    app.dependency_overrides[get_db] = _make_override(engine)
    try:
        with TestClient(app) as client:
            client.headers["Authorization"] = f"Bearer {raw}"
            yield client
    finally:
        app.dependency_overrides.clear()


def _fresh_user(engine):
    from tests.conftest import _seed_user
    return _seed_user(engine, f"ft-{uuid.uuid4().hex[:8]}@example.com", "testpassword123", "Org Test")


def test_create_records_the_callers_only_org(_engine, make_file):
    user = _fresh_user(_engine)
    file_id = make_file(_jsonl([_example() for _ in range(12)]), user_id=user.id)
    with _client_for(_engine, user) as client:
        res = _create(client, file_id)
    assert res.status_code == 200, res.text
    assert res.json()["organization_id"] == _own_org_id(_engine, user)


def test_create_refuses_a_caller_in_several_orgs_who_names_none(_engine, make_file):
    """Only the job's org's runners can claim it, so a job needs an org."""
    user = _fresh_user(_engine)
    db = sessionmaker(bind=_engine, expire_on_commit=False)()
    second = Organization(name="Second org")
    db.add(second)
    db.flush()
    db.add(OrganizationMembership(org_id=second.id, user_id=user.id, role="admin"))
    db.commit()
    db.close()
    file_id = make_file(_jsonl([_example() for _ in range(12)]), user_id=user.id)
    with _client_for(_engine, user) as client:
        res = _create(client, file_id)
        assert res.status_code == 400
        assert "several organizations" in res.json()["detail"]
        res = _create(client, file_id, organization_id=second.id)
    assert res.status_code == 200, res.text
    assert res.json()["organization_id"] == second.id


def test_create_refuses_a_caller_in_no_org(_engine, make_file):
    user = _fresh_user(_engine)
    db = sessionmaker(bind=_engine)()
    db.query(OrganizationMembership).filter(OrganizationMembership.user_id == user.id).delete()
    db.commit()
    db.close()
    file_id = make_file(_jsonl([_example() for _ in range(12)]), user_id=user.id)
    with _client_for(_engine, user) as client:
        res = _create(client, file_id)
    assert res.status_code == 400
    assert "no organization" in res.json()["detail"]


def test_create_records_a_named_org_the_caller_belongs_to(auth_client, good_file, _engine, _test_user):
    org_id = _own_org_id(_engine, _test_user)
    res = _create(auth_client, good_file, organization_id=org_id)
    assert res.status_code == 200, res.text
    assert res.json()["organization_id"] == org_id


def test_create_refuses_an_org_the_caller_is_not_in(auth_client, good_file, _engine):
    db = sessionmaker(bind=_engine, expire_on_commit=False)()
    other = Organization(name="Another org")
    db.add(other)
    db.commit()
    try:
        res = _create(auth_client, good_file, organization_id=other.id)
        assert res.status_code == 403
        assert "not a member" in res.json()["detail"]
    finally:
        db.delete(other)
        db.commit()
        db.close()


def test_create_refuses_an_unknown_org(auth_client, good_file):
    res = _create(auth_client, good_file, organization_id="org-does-not-exist")
    assert res.status_code == 400
    assert "not found" in res.json()["detail"]


def test_create_validates_and_queues(auth_client, good_file):
    res = _create(auth_client, good_file, suffix="support-bot")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["object"] == "fine_tuning.job"
    assert body["status"] == "validating_files"
    assert body["base_model"]["source_ref"] == "Qwen/Qwen2.5-0.5B-Instruct"
    assert body["lora"] == {"rank": 16, "alpha": 32, "dropout": 0.05, "target_modules": "all-linear"}
    assert body["engine"]["name"] == "llamafactory"

    job = auth_client.get(f"/v1/fine_tuning/jobs/{body['id']}").json()
    assert job["status"] == "queued"
    stats = job["training_file_stats"]
    assert stats["n_examples"] == 12
    assert stats["token_count_method"] == "test:whitespace"
    assert sum(b["count"] for b in stats["histogram"]) == 12

    events = auth_client.get(f"/v1/fine_tuning/jobs/{body['id']}/events").json()["data"]
    messages = [e["message"] for e in events]
    assert messages[0] == "Job queued for training"  # newest first
    assert any("12 examples" in m for m in messages)


def test_personal_api_key_works(_engine, _test_user, good_file):
    """Same API key as /v1/files and /v1/batches — a personal gk- key."""
    from main import app
    from auth import hash_api_key
    from database import get_db
    from fastapi.testclient import TestClient
    from tests.conftest import _make_override

    raw = f"gk-{uuid.uuid4().hex}"
    db = sessionmaker(bind=_engine)()
    db.add(ApiKey(key_type="personal", created_by_user_id=_test_user.id, name="t",
                  key_prefix=raw[:8], key_hash=hash_api_key(raw)))
    db.commit()
    db.close()

    app.dependency_overrides[get_db] = _make_override(_engine)
    try:
        with TestClient(app) as client:
            client.headers["Authorization"] = f"Bearer {raw}"
            res = _create(client, good_file, organization_id=_own_org_id(_engine, _test_user))
            assert res.status_code == 200, res.text
            assert client.get("/v1/fine_tuning/jobs").status_code == 200
    finally:
        app.dependency_overrides.clear()


@pytest.mark.parametrize("payload, needle", [
    ({"lora": {"rank": 128}}, "max-lora-rank"),
    ({"lora": {"rank": 12}}, "rank must be one of"),
    ({"lora": {"rnk": 16}}, "Extra inputs are not permitted"),            # typos must not pass silently
    ({"hyperparameters": {"n_epoch": 3}}, "Extra inputs are not permitted"),
    ({"lora": {"target_modules": ["q_proj", "lm_head"]}}, "not servable"),
    ({"method": {"type": "dpo"}}, "supervised"),
    ({"suffix": "Has Spaces"}, "suffix"),
])
def test_create_rejects_bad_contract(auth_client, good_file, payload, needle):
    res = _create(auth_client, good_file, **payload)
    assert res.status_code == 422
    assert needle in res.text


def test_create_normalises_target_module_list(auth_client, good_file):
    res = _create(auth_client, good_file, lora={"target_modules": ["v_proj", "q_proj", "q_proj"]})
    assert res.json()["lora"]["target_modules"] == ["q_proj", "v_proj"]


def test_create_rejects_ollama_base_model(auth_client, good_file):
    res = auth_client.post("/v1/fine_tuning/jobs",
                           json={"model": "nuextract-3-8b-ollama", "training_file": good_file})
    assert res.status_code == 400
    assert "not a finetune-eligible" in res.json()["detail"]


def test_create_rejects_unpinned_base_model(auth_client, good_file, db_session):
    """A base on a branch ("main") could move under a trained adapter."""
    from models import ModelCatalog
    entry = db_session.query(ModelCatalog).filter(ModelCatalog.id == BASE).first()
    pinned = entry.source_revision
    assert len(pinned) == 40
    entry.source_revision = "main"
    db_session.commit()
    try:
        res = _create(auth_client, good_file)
        assert res.status_code == 400
        assert "not a commit SHA" in res.json()["detail"]
    finally:
        entry.source_revision = pinned
        db_session.commit()


def test_create_rejects_base_without_chat_template(auth_client, good_file, db_session):
    """forge-runner can only train bases with a curated chat template; a job
    on any other base must be refused here, not after queueing and a claim."""
    from models import ModelCatalog
    entry = db_session.query(ModelCatalog).filter(ModelCatalog.id == BASE).first()
    template = entry.chat_template
    assert template == "qwen"
    entry.chat_template = None
    db_session.commit()
    try:
        res = _create(auth_client, good_file)
        assert res.status_code == 400
        detail = res.json()["detail"]
        assert "no chat template" in detail
        assert "tinyllama-1-1b-chat-hf" in detail       # names what *is* trainable
        assert BASE not in detail.split("Finetunable bases:")[1]
    finally:
        entry.chat_template = template
        db_session.commit()


def test_create_rejects_wrong_file_purpose(auth_client, make_file):
    file_id = make_file(_jsonl([_example()] * 12), purpose="batch")
    res = _create(auth_client, file_id)
    assert res.status_code == 400
    assert "purpose='fine-tune'" in res.json()["detail"]


def test_create_rejects_unknown_file(auth_client):
    assert _create(auth_client, "file-nope").status_code == 400


def test_get_not_found(auth_client):
    assert auth_client.get("/v1/fine_tuning/jobs/ftjob-nope").status_code == 404


def test_list_paginates(auth_client, good_file):
    ids = [_create(auth_client, good_file).json()["id"] for _ in range(3)]
    seen, url = [], "/v1/fine_tuning/jobs?limit=2"
    while True:
        page = auth_client.get(url).json()
        assert len(page["data"]) <= 2
        seen += [j["id"] for j in page["data"]]
        if not page["has_more"]:
            break
        url = f"/v1/fine_tuning/jobs?limit=2&after={page['data'][-1]['id']}"
    assert set(ids) <= set(seen) and len(seen) == len(set(seen))


def test_cancel(auth_client, good_file):
    job_id = _create(auth_client, good_file).json()["id"]
    res = auth_client.post(f"/v1/fine_tuning/jobs/{job_id}/cancel")
    assert res.status_code == 200 and res.json()["status"] == "cancelled"
    assert auth_client.post(f"/v1/fine_tuning/jobs/{job_id}/cancel").status_code == 409


# ─── Validator: malformed files fail with a fix ────────────

@pytest.mark.parametrize("content, code, hint_needle", [
    (_jsonl([{"prompt": "a", "completion": "b"}] * 12), "wrong_format", '"role": "user", "content": <prompt>'),
    (_jsonl([{"conversations": [{"from": "human", "value": "a"}]}] * 12), "wrong_format", "human -> user"),
    (json.dumps([_example()] * 12), "json_array", "one JSON object per line"),
    (json.dumps(_example(), indent=2) + "\n", "invalid_json", "pretty-printed"),
    (_jsonl([{"messages": [{"role": "human", "content": "a"},
                           {"role": "assistant", "content": "b"}]}] * 12), "invalid_role", 'change "human" to "user"'),
    (_jsonl([{"messages": [{"role": "user", "content": "a"},
                           {"role": "assistant", "content": "b"},
                           {"role": "user", "content": "c"}]}] * 12), "last_not_assistant", "end each example"),
    (_jsonl([{"messages": [{"role": "user", "content": "a"},
                           {"role": "system", "content": "s"},
                           {"role": "assistant", "content": "b"}]}] * 12), "misplaced_system", "move the system"),
    (_jsonl([_example()] * 3), "too_few_examples", "10 is the minimum"),
    ("", "empty_file", "add at least"),
    ("\n".join(["{'messages': []}"] * 12), "invalid_json", "single quotes"),
])
def test_validator_rejects_with_hint(tmp_path, content, code, hint_needle):
    path = tmp_path / "d.jsonl"
    path.write_text(content, encoding="utf-8")
    result = validate_dataset(str(path), _ws_count)
    assert not result.valid
    err = result.errors[0]
    assert err.code == code, result.errors
    assert hint_needle in err.hint


def test_validator_rejects_non_utf8(tmp_path):
    path = tmp_path / "d.jsonl"
    path.write_bytes(_jsonl([_example()] * 12).encode("utf-8") + b"\xff\xfe bad\n")
    result = validate_dataset(str(path), _ws_count)
    assert result.errors[0].code == "not_utf8"
    assert "UTF-8" in result.errors[0].hint


def test_validator_accepts_bom_and_blank_lines(tmp_path):
    path = tmp_path / "d.jsonl"
    path.write_bytes(b"\xef\xbb\xbf" + (_jsonl([_example()] * 12) + "\n\n").encode("utf-8"))
    assert validate_dataset(str(path), _ws_count).valid


def test_validator_counts_tokens_and_builds_histogram(tmp_path):
    short = _example("a", "b")                  # 1 + 1 words + 2*5 template = 12 tokens
    long = _example("word " * 300, "b")         # 300 + 1 + 10 = 311 tokens
    path = tmp_path / "d.jsonl"
    path.write_text(_jsonl([short] * 10 + [long] * 2), encoding="utf-8")

    result = validate_dataset(str(path), _ws_count)
    assert result.valid
    stats = result.stats(max_seq_length=256, token_count_method="test")
    assert stats["n_examples"] == 12
    assert stats["total_tokens"] == 10 * 12 + 2 * 311
    assert (stats["min"], stats["max"]) == (12, 311)
    assert stats["n_truncated"] == 2
    buckets = {(b["gt"], b["le"]): b["count"] for b in stats["histogram"]}
    assert buckets[(0, 128)] == 10 and buckets[(256, 512)] == 2


def test_malformed_file_fails_job_with_actionable_error(auth_client, make_file):
    file_id = make_file(_jsonl([{"prompt": "a", "completion": "b"}] * 12))
    job_id = _create(auth_client, file_id).json()["id"]

    job = auth_client.get(f"/v1/fine_tuning/jobs/{job_id}").json()
    assert job["status"] == "failed"
    assert job["error"]["code"] == "invalid_training_file"
    assert job["error"]["param"] == "training_file"
    assert "line 1:" in job["error"]["message"] and "fix:" in job["error"]["message"]
    assert job["error"]["total_errors"] == 12
    assert job["error"]["details"][0]["hint"]


# ─── Tool-calling datasets (#194) ───────────────────────────

_TOOLS = [{"type": "function", "function": {
    "name": "get_weather",
    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}}}}]


def _tool_example(**patch):
    """The OpenAI tool-calling shape from the issue; `patch` mutates a copy."""
    ex = {"tools": json.loads(json.dumps(_TOOLS)), "messages": [
        {"role": "user", "content": "Weather in Paris?"},
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": "call_1", "type": "function",
            "function": {"name": "get_weather", "arguments": "{\"city\": \"Paris\"}"}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "{\"temp_c\": 18}"},
        {"role": "assistant", "content": "It's 18 °C in Paris."}]}
    for fn in patch.values():
        fn(ex)
    return ex


def _call(ex):
    return ex["messages"][1]["tool_calls"][0]


def test_validator_accepts_tool_calling(tmp_path):
    path = tmp_path / "d.jsonl"
    path.write_text(_jsonl([_tool_example()] * 6 + [_example()] * 6), encoding="utf-8")
    result = validate_dataset(str(path), _ws_count)
    assert result.valid, result.errors
    stats = result.stats(1024, "test")
    assert stats["n_examples"] == 12 and stats["n_tool_examples"] == 6


def test_tool_tokens_include_schemas_and_arguments(tmp_path):
    from services.finetune_validator import TOOL_PROMPT_TOKENS
    with_tools = tmp_path / "t.jsonl"
    with_tools.write_text(_jsonl([_tool_example()]), encoding="utf-8")
    calls = []
    validate_dataset(str(with_tools), lambda s: calls.append(s) or len(s.split()), min_examples=1)
    seen = " ".join(calls)
    assert '"parameters"' in seen                 # the tool schema was counted
    assert '"arguments": {"city": "Paris"}' in seen   # the call as the model sees it
    assert '{"temp_c": 18}' in seen               # the tool result
    total = validate_dataset(str(with_tools), lambda s: 1, min_examples=1).token_lengths[0]
    assert total > TOOL_PROMPT_TOKENS


@pytest.mark.parametrize("patch, code, hint_needle", [
    (lambda e: e["messages"][2].update(tool_call_id="call_9"), "unknown_tool_call_id", "id of the call"),
    (lambda e: _call(e)["function"].update(arguments="{city: Paris}"), "invalid_arguments", "JSON object encoded as a string"),
    (lambda e: _call(e)["function"].update(arguments={"city": "Paris"}), "invalid_arguments", "json.dumps(args)"),
    (lambda e: _call(e)["function"].update(arguments="[1, 2]"), "invalid_arguments", '"{}"'),
    (lambda e: _call(e)["function"].update(name="get_time"), "undeclared_function", 'add its schema to this line\'s "tools"'),
    (lambda e: e.pop("tools"), "undeclared_function", 'this line has no "tools"'),
    (lambda e: e["messages"].pop(2), "unanswered_tool_call", "one tool turn per call"),
    (lambda e: e["messages"].insert(1, {"role": "tool", "tool_call_id": "call_1", "content": "x"}),
     "misplaced_tool", "right after the assistant turn"),
    (lambda e: e["messages"][1].update(content="Let me check."), "text_with_tool_calls", "content to null"),
    (lambda e: _call(e).pop("id"), "missing_tool_call_id", "give every call an id"),
    (lambda e: e.update(tools={}), "invalid_tools", "set it to [], if this example calls none"),
    (lambda e: e["tools"].append(e["tools"][0]), "duplicate_tool", "declare each function once"),
    (lambda e: e["messages"][0].update(tool_calls=[]), "unknown_fields", "only assistant turns"),
    (lambda e: e["messages"][2].update(role="function"), "invalid_role", 'change "function" to "tool"'),
])
def test_tool_calling_errors_name_line_and_fix(tmp_path, patch, code, hint_needle):
    path = tmp_path / "d.jsonl"
    path.write_text(_jsonl([_example()] * 11 + [_tool_example(p=patch)]), encoding="utf-8")
    result = validate_dataset(str(path), _ws_count)
    assert not result.valid
    err = result.errors[0]
    assert (err.code, err.line) == (code, 12), result.errors
    assert hint_needle in err.message + " " + err.hint


def test_turns_must_alternate(tmp_path):
    """The engine silently drops an example whose turns don't alternate."""
    two_users = {"messages": [{"role": "user", "content": "a"}, {"role": "user", "content": "b"},
                              {"role": "assistant", "content": "c"}]}
    path = tmp_path / "d.jsonl"
    path.write_text(_jsonl([two_users] * 12), encoding="utf-8")
    err = validate_dataset(str(path), _ws_count).errors[0]
    assert err.code == "roles_not_alternating" and "merge consecutive user turns" in err.hint


def test_parallel_tool_results_count_as_one_turn(tmp_path):
    ex = _tool_example()
    ex["messages"][1]["tool_calls"].append({"id": "call_2", "type": "function", "function": {
        "name": "get_weather", "arguments": "{\"city\": \"Rome\"}"}})
    ex["messages"].insert(3, {"role": "tool", "tool_call_id": "call_2", "content": "{\"temp_c\": 24}"})
    path = tmp_path / "d.jsonl"
    path.write_text(_jsonl([ex] * 12), encoding="utf-8")
    result = validate_dataset(str(path), _ws_count)
    assert result.valid, result.errors


def test_job_refuses_tools_on_a_base_without_a_tool_format(auth_client, make_file):
    """TinyLlama's zephyr template has no tool-call format: refuse, naming the bases that do."""
    file_id = make_file(_jsonl([_example()] * 11 + [_tool_example()]))
    job_id = _create(auth_client, file_id, model="tinyllama-1-1b-chat-hf").json()["id"]
    job = auth_client.get(f"/v1/fine_tuning/jobs/{job_id}").json()
    assert job["status"] == "failed"
    detail = job["error"]["details"][0]
    assert detail["code"] == "tools_unsupported_base" and detail["line"] == 12
    assert BASE in detail["hint"] and "zephyr" in detail["hint"]


def test_tool_hint_names_no_other_orgs_private_base(auth_client, make_file, db_session):
    """The tools refusal lists tool-capable bases, scoped like /v1/models: a
    private qwen base in someone else's org is not offered as the fix."""
    from models import Organization
    other = Organization(name="Tool base owner")
    db_session.add(other)
    db_session.flush()
    private = _private_base(db_session, other.id, template="qwen")
    file_id = make_file(_jsonl([_example()] * 11 + [_tool_example()]))
    try:
        job_id = _create(auth_client, file_id, model="tinyllama-1-1b-chat-hf").json()["id"]
        hint = auth_client.get(f"/v1/fine_tuning/jobs/{job_id}").json()["error"]["details"][0]["hint"]
        assert BASE in hint
        assert private.id not in hint
    finally:
        db_session.delete(private)
        db_session.commit()


def test_tool_hint_names_no_base_when_the_owner_is_gone(db_session):
    """A user deleted between job creation and validation leaves no owner to
    scope by; the hint must not fall back to every org's catalogue."""
    from types import SimpleNamespace
    from models import Organization
    from services.finetune_validator import _tools_unsupported_hint
    other = Organization(name="Tool base owner, ownerless case")
    db_session.add(other)
    db_session.flush()
    private = _private_base(db_session, other.id, template="qwen")
    job = SimpleNamespace(chat_template="zephyr", user_id="user-that-was-deleted",
                          base_model_id="tinyllama-1-1b-chat-hf")
    try:
        hint = _tools_unsupported_hint(db_session, job)
        assert private.id not in hint and BASE not in hint
        assert "supports tool calls" in hint
    finally:
        db_session.delete(private)
        db_session.delete(other)
        db_session.commit()


@pytest.mark.parametrize("tools", [None, []])
def test_null_or_empty_tools_is_plain_chat(tmp_path, tools):
    """OpenAI exports write "tools": null or [] on lines that call no tool."""
    path = tmp_path / "d.jsonl"
    path.write_text(_jsonl([{**_example(), "tools": tools}] * 12), encoding="utf-8")
    result = validate_dataset(str(path), _ws_count)
    assert result.valid, result.errors
    assert result.first_tool_line is None and result.n_tool_examples == 0


def test_plain_chat_on_a_toolless_base_skips_the_tool_hint(auth_client, make_file, monkeypatch):
    """The hint costs an owner lookup and a catalogue query; a dataset that
    uses no tools never needs it."""
    import services.finetune_validator as fv

    def must_not_run(db, job):
        raise AssertionError("tool hint computed for a dataset without tools")
    monkeypatch.setattr(fv, "_tools_unsupported_hint", must_not_run)
    file_id = make_file(_jsonl([{**_example(), "tools": []}] * 12))
    job_id = _create(auth_client, file_id, model="tinyllama-1-1b-chat-hf").json()["id"]
    job = auth_client.get(f"/v1/fine_tuning/jobs/{job_id}").json()
    assert job["status"] != "failed", job["error"]


def test_tool_check_reads_the_template_pinned_on_the_job(
        auth_client, make_file, db_session, monkeypatch):
    """Tools are judged against the template the job will train with, not the
    catalogue's value at validation time."""
    from models import ModelCatalog
    import routers.finetune as router
    entry = db_session.query(ModelCatalog).filter(ModelCatalog.id == BASE).first()
    pinned = entry.chat_template
    file_id = make_file(_jsonl([_tool_example()] * 12))
    real = router.validate_finetune_job

    def edit_catalogue_then_validate(job_id, *a, **kw):
        entry.chat_template = "zephyr"   # edited after the job pinned "qwen"
        db_session.commit()
        return real(job_id, *a, **kw)

    monkeypatch.setattr(router, "validate_finetune_job", edit_catalogue_then_validate)
    try:
        job_id = _create(auth_client, file_id).json()["id"]
        job = auth_client.get(f"/v1/fine_tuning/jobs/{job_id}").json()
        assert job["status"] == "queued", job.get("error")
    finally:
        entry.chat_template = pinned
        db_session.commit()


def test_job_with_tools_on_qwen_queues(auth_client, make_file):
    file_id = make_file(_jsonl([_tool_example()] * 12))
    job = auth_client.get(f"/v1/fine_tuning/jobs/{_create(auth_client, file_id).json()['id']}").json()
    assert job["status"] == "queued", job.get("error")
    assert job["training_file_stats"]["n_tool_examples"] == 12


# ─── Worker side: poll -> progress -> adapter ──────────────

@pytest.fixture
def worker_client(_engine, _test_user):
    """TestClient with a worker gk- key, plus a registered worker in the test user's org."""
    from main import app
    from auth import hash_api_key
    from database import get_db
    from fastapi.testclient import TestClient
    from tests.conftest import _make_override

    org_id = _own_org_id(_engine, _test_user)
    db = sessionmaker(bind=_engine, expire_on_commit=False)()
    raw = f"gk-{uuid.uuid4().hex}"
    db.add(ApiKey(key_type="worker", org_id=org_id, created_by_user_id=_test_user.id,
                  name="w", key_prefix=raw[:8], key_hash=hash_api_key(raw)))
    worker = Worker(org_id=org_id, hostname="ft-worker", status="online",
                    vram_total_gb=48, vram_available_gb=48)
    db.add(worker)
    # Isolate from jobs other tests left queued.
    db.query(FinetuneJob).filter(FinetuneJob.status == "queued").update({"status": "cancelled"})
    db.commit()
    db.close()

    app.dependency_overrides[get_db] = _make_override(_engine)
    with TestClient(app) as client:
        client.headers["Authorization"] = f"Bearer {raw}"
        client.worker_id = worker.id
        yield client
    app.dependency_overrides.clear()


def _adapter_zip(**config_overrides):
    config = {"peft_type": "LORA", "r": 16, "lora_alpha": 32,
              "base_model_name_or_path": "Qwen/Qwen2.5-0.5B-Instruct",
              "target_modules": ["down_proj", "gate_proj", "k_proj", "o_proj", "q_proj", "up_proj", "v_proj"],
              "modules_to_save": None}
    config.update(config_overrides)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("adapter/adapter_config.json", json.dumps(config))
        zf.writestr("adapter/adapter_model.safetensors", b"weights")
    return buf.getvalue()


def _claim(auth_client, worker_client, file_id):
    job_id = _create(auth_client, file_id).json()["id"]
    job = worker_client.post("/workers/finetune-poll", json={"worker_id": worker_client.worker_id}).json()["job"]
    assert job["job_id"] == job_id
    return job


def _upload(worker_client, job_id, data):
    return worker_client.post(
        "/workers/finetune-upload-adapter",
        data={"job_id": job_id, "worker_id": worker_client.worker_id,
              "engine": "llamafactory", "engine_version": "0.9.5",
              "metrics": json.dumps({"train_loss": 2.4})},
        files={"file": ("adapter.zip", data, "application/zip")},
    )


def test_worker_full_run_produces_servable_adapter(auth_client, worker_client, good_file):
    job = _claim(auth_client, worker_client, good_file)
    assert job["source_ref"] == "Qwen/Qwen2.5-0.5B-Instruct"
    assert job["target_modules"] == "all-linear" and job["engine"] == "llamafactory"
    assert job["chat_template"] == "qwen"
    assert auth_client.get(f"/v1/fine_tuning/jobs/{job['job_id']}").json()["status"] == "running"

    # The worker can download its training file.
    assert worker_client.get(job["dataset_path"]).status_code == 200

    res = worker_client.post("/workers/finetune-progress", json={
        "job_id": job["job_id"], "worker_id": worker_client.worker_id,
        "current_step": 5, "total_steps": 29, "current_epoch": 0.17, "loss": 2.51})
    assert res.json()["stop"] is False

    res = _upload(worker_client, job["job_id"], _adapter_zip())
    assert res.status_code == 200, res.text
    assert res.json()["servable"] is True

    done = auth_client.get(f"/v1/fine_tuning/jobs/{job['job_id']}").json()
    assert done["status"] == "succeeded"
    assert done["fine_tuned_model"].startswith(f"ft:{BASE}:")
    assert done["result_files"] == [res.json()["output_adapter_file_id"]]
    assert done["trained_tokens"] == done["training_file_stats"]["total_tokens"] * 3

    art = auth_client.get(f"/v1/fine_tuning/jobs/{job['job_id']}/artifacts").json()["data"][0]
    assert art["lora_rank"] == 16 and art["servable"] is True
    assert art["base_model"]["source_ref"] == "Qwen/Qwen2.5-0.5B-Instruct"
    assert len(art["sha256"]) == 64 and art["metrics"] == {"train_loss": 2.4}

    events = auth_client.get(f"/v1/fine_tuning/jobs/{job['job_id']}/events?limit=100").json()["data"]
    metrics = [e for e in events if e["type"] == "metrics"]
    assert metrics[0]["data"]["loss"] == 2.51


@pytest.mark.parametrize("overrides, reason", [
    ({"r": 128}, "max-lora-rank"),
    ({"base_model_name_or_path": "Qwen/Qwen2.5-0.5B"}, "trained on"),   # shape-identical wrong base
    ({"target_modules": ["q_proj", "lm_head"]}, "not proven servable"),
    ({"modules_to_save": ["lm_head"]}, "modules_to_save"),
])
def test_unservable_adapter_fails_job(auth_client, worker_client, good_file, overrides, reason):
    job = _claim(auth_client, worker_client, good_file)
    res = _upload(worker_client, job["job_id"], _adapter_zip(**overrides))
    assert res.status_code == 200
    assert res.json()["servable"] is False

    done = auth_client.get(f"/v1/fine_tuning/jobs/{job['job_id']}").json()
    assert done["status"] == "failed"
    assert done["error"]["code"] == "unservable_adapter"
    assert reason in done["error"]["message"]
    assert done["fine_tuned_model"] is None


def test_upload_rejects_non_adapter_zip(auth_client, worker_client, good_file):
    job = _claim(auth_client, worker_client, good_file)
    res = _upload(worker_client, job["job_id"], b"not a zip")
    assert res.status_code == 400
    assert auth_client.get(f"/v1/fine_tuning/jobs/{job['job_id']}").json()["status"] == "running"


def _ft_body(file_id, **extra):
    return {"model": BASE, "training_file": file_id, **extra}


def test_user_limit_refuses_a_job_over_it_until_one_finishes(_engine, make_file, job_limits):
    job_limits(user=1)
    user = _fresh_user(_engine)
    file_id = make_file(_jsonl([_example() for _ in range(12)]), user_id=user.id)
    with _client_for(_engine, user) as client:
        first = client.post("/v1/fine_tuning/jobs", json=_ft_body(file_id))
        assert first.status_code == 200, first.text

        over = client.post("/v1/fine_tuning/jobs", json=_ft_body(file_id))
        assert over.status_code == 429
        assert over.json()["detail"].startswith("limit: you already have 1 unfinished")
        assert "cancel one" in over.json()["detail"]

        client.post(f"/v1/fine_tuning/jobs/{first.json()['id']}/cancel")
        again = client.post("/v1/fine_tuning/jobs", json=_ft_body(file_id))
        assert again.status_code == 200, again.text


def test_org_limit_counts_every_members_jobs(_engine, make_file, job_limits):
    """The org limit is shared: a second member submitting under the same org
    is refused, while their own org still has room."""
    job_limits(org=1)
    owner, member = _fresh_user(_engine), _fresh_user(_engine)
    shared_org, member_org = _own_org_id(_engine, owner), _own_org_id(_engine, member)
    db = sessionmaker(bind=_engine)()
    db.add(OrganizationMembership(user_id=member.id, org_id=shared_org, role="admin"))
    db.commit()
    db.close()
    owner_file = make_file(_jsonl([_example() for _ in range(12)]), user_id=owner.id)
    member_file = make_file(_jsonl([_example() for _ in range(12)]), user_id=member.id)

    with _client_for(_engine, owner) as client:
        assert client.post("/v1/fine_tuning/jobs", json=_ft_body(owner_file)).status_code == 200
    with _client_for(_engine, member) as client:
        over = client.post("/v1/fine_tuning/jobs",
                           json=_ft_body(member_file, organization_id=shared_org))
        assert over.status_code == 429
        assert f"organization '{shared_org}' already has 1 unfinished" in over.json()["detail"]
        ok = client.post("/v1/fine_tuning/jobs",
                         json=_ft_body(member_file, organization_id=member_org))
        assert ok.status_code == 200, ok.text


def _race(calls):
    """Run each call on its own thread at once; return their results in order."""
    import threading
    results = [None] * len(calls)

    def run(i, call):
        results[i] = call()
    threads = [threading.Thread(target=run, args=(i, c)) for i, c in enumerate(calls)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    return results


@pytest.fixture
def slow_limit_check(monkeypatch):
    """Hold every create for 0.5 s just after its limit check, so two
    concurrent creates both count before either commits unless the check
    serializes them."""
    import time
    import routers.finetune as router
    real = router._check_active_job_limits

    def slow(*args, **kwargs):
        real(*args, **kwargs)
        time.sleep(0.5)
    monkeypatch.setattr(router, "_check_active_job_limits", slow)


def test_concurrent_creates_cannot_pass_the_user_limit(_engine, make_file, job_limits,
                                                       slow_limit_check):
    job_limits(user=1)
    user = _fresh_user(_engine)
    file_id = make_file(_jsonl([_example() for _ in range(12)]), user_id=user.id)
    # Both clients open before either request starts: _client_for clears the
    # app's DB override on exit, which must not happen mid-request.
    with _client_for(_engine, user) as a, _client_for(_engine, user) as b:
        codes = sorted(r.status_code for r in _race([
            lambda: a.post("/v1/fine_tuning/jobs", json=_ft_body(file_id)),
            lambda: b.post("/v1/fine_tuning/jobs", json=_ft_body(file_id)),
        ]))
    assert codes == [200, 429]


def test_concurrent_creates_cannot_pass_the_org_limit(_engine, make_file, job_limits,
                                                      slow_limit_check):
    """Two members of one org, one slot left in it: exactly one job is created."""
    job_limits(org=1)
    owner, member = _fresh_user(_engine), _fresh_user(_engine)
    shared_org = _own_org_id(_engine, owner)
    db = sessionmaker(bind=_engine)()
    db.add(OrganizationMembership(user_id=member.id, org_id=shared_org, role="admin"))
    db.commit()
    db.close()
    owner_file = make_file(_jsonl([_example() for _ in range(12)]), user_id=owner.id)
    member_file = make_file(_jsonl([_example() for _ in range(12)]), user_id=member.id)
    with _client_for(_engine, owner) as a, _client_for(_engine, member) as b:
        codes = sorted(r.status_code for r in _race([
            lambda: a.post("/v1/fine_tuning/jobs",
                           json=_ft_body(owner_file, organization_id=shared_org)),
            lambda: b.post("/v1/fine_tuning/jobs",
                           json=_ft_body(member_file, organization_id=shared_org)),
        ]))
    assert codes == [200, 429]


def test_timeout_sweep_does_not_overwrite_a_cancel_that_landed_first(
        _engine, auth_client, worker_client, good_file, monkeypatch):
    """The sweep has listed the job as overrunning; the user cancels before
    the sweep writes. The job stays cancelled and gets no timeout event."""
    from sqlalchemy import event
    import sweeper
    from finetune_contract import MAX_TRAINING_SECONDS
    from models import unix_now
    job_id = _claim(auth_client, worker_client, good_file)["job_id"]

    db = sessionmaker(bind=_engine)()
    listed = []

    @event.listens_for(db, "do_orm_execute")
    def cancel_after_the_listing(state):
        """The sweep's first query lists the job as running; the cancel
        commits right after it, before the sweep writes anything."""
        if listed or not state.is_select:
            return None
        listed.append(True)
        rows = state.invoke_statement().freeze()
        assert auth_client.post(f"/v1/fine_tuning/jobs/{job_id}/cancel").status_code == 200
        return rows()
    try:
        # Other tests' running jobs may be swept too; only this job matters.
        sweeper.fail_overrunning_finetune_jobs(db, now=unix_now() + MAX_TRAINING_SECONDS + 60)
    finally:
        db.close()
    assert listed, "the sweep never listed the job"
    job = auth_client.get(f"/v1/fine_tuning/jobs/{job_id}").json()
    assert job["status"] == "cancelled" and job["error"] is None
    events = auth_client.get(f"/v1/fine_tuning/jobs/{job_id}/events?limit=100").json()["data"]
    assert not any("training limit" in e["message"] for e in events)


def test_timeout_sweep_waits_for_an_upload_in_flight_and_keeps_its_success(
        _engine, auth_client, worker_client, good_file, monkeypatch):
    """An upload has read the job as running and is still writing when the
    sweep runs: the sweep waits for the upload's commit, then leaves the
    succeeded job alone."""
    import threading
    import time
    import routers.workers as workers
    import sweeper
    from finetune_contract import MAX_TRAINING_SECONDS
    from models import unix_now
    job_id = _claim(auth_client, worker_client, good_file)["job_id"]
    reading = threading.Event()
    real_read = workers._read_adapter_zip

    def slow_read(path):
        reading.set()            # the upload holds the job's row from here
        time.sleep(1.0)
        return real_read(path)
    monkeypatch.setattr(workers, "_read_adapter_zip", slow_read)

    def sweep():
        assert reading.wait(30), "the upload never reached the adapter read"
        db = sessionmaker(bind=_engine)()
        try:   # other tests' running jobs may be swept too; only this job matters
            sweeper.fail_overrunning_finetune_jobs(db, now=unix_now() + MAX_TRAINING_SECONDS + 60)
        finally:
            db.close()
    upload, _ = _race([lambda: _upload(worker_client, job_id, _adapter_zip()), sweep])

    assert upload.status_code == 200, upload.text
    job = auth_client.get(f"/v1/fine_tuning/jobs/{job_id}").json()
    assert job["status"] == "succeeded" and job["error"] is None


def test_overrunning_job_fails_and_its_runner_is_told_to_stop(
        _engine, auth_client, worker_client, good_file):
    from finetune_contract import MAX_TRAINING_SECONDS
    from models import unix_now
    from sweeper import fail_overrunning_finetune_jobs
    job = _claim(auth_client, worker_client, good_file)
    job_id = job["job_id"]

    db = sessionmaker(bind=_engine)()
    fail_overrunning_finetune_jobs(db)                  # just started: inside the limit
    assert auth_client.get(f"/v1/fine_tuning/jobs/{job_id}").json()["status"] == "running"
    assert fail_overrunning_finetune_jobs(db, now=unix_now() + MAX_TRAINING_SECONDS + 60) >= 1
    db.close()

    done = auth_client.get(f"/v1/fine_tuning/jobs/{job_id}").json()
    assert done["status"] == "failed"
    assert done["error"]["code"] == "time_limit_exceeded"
    assert "8-hour" in done["error"]["message"]
    res = worker_client.post("/workers/finetune-progress", json={
        "job_id": job_id, "worker_id": worker_client.worker_id,
        "current_step": 900, "total_steps": 1000, "current_epoch": 2.7})
    assert res.json()["stop"] is True                   # the runner stops the engine
    assert _upload(worker_client, job_id, _adapter_zip()).status_code == 409


def _beat(worker_client, job_id):
    return worker_client.post(f"/workers/{worker_client.worker_id}/heartbeat", json={
        "activity": "busy", "current_job_id": job_id,
        "vram_total_gb": 48.0, "vram_available_gb": 40.0}).json()


def test_heartbeat_tells_the_runner_to_stop_an_ended_job(_engine, auth_client, worker_client, good_file):
    """A run hung between logged steps sends no progress report, so the
    heartbeat must carry the stop: after the time limit, and after a cancel."""
    from finetune_contract import MAX_TRAINING_SECONDS
    from models import unix_now
    from sweeper import fail_overrunning_finetune_jobs
    job_id = _claim(auth_client, worker_client, good_file)["job_id"]
    assert _beat(worker_client, job_id)["stop"] is False     # still running
    assert _beat(worker_client, None)["stop"] is False       # idle beat
    assert _beat(worker_client, "batch_not_a_job")["stop"] is False

    db = sessionmaker(bind=_engine)()
    fail_overrunning_finetune_jobs(db, now=unix_now() + MAX_TRAINING_SECONDS + 60)
    db.close()
    assert _beat(worker_client, job_id)["stop"] is True

    cancelled = _claim(auth_client, worker_client, good_file)["job_id"]
    auth_client.post(f"/v1/fine_tuning/jobs/{cancelled}/cancel")
    assert _beat(worker_client, cancelled)["stop"] is True


def test_models_flag_exactly_the_bases_create_accepts(auth_client, good_file, job_limits):
    """The dashboard's base picker lists `finetunable` models: every one must
    be accepted by create, and every other model refused."""
    job_limits()        # one create per flagged base; the active-job cap is not under test
    models = auth_client.get("/v1/models").json()["data"]
    flagged = {m["id"] for m in models if m["finetunable"]}
    assert BASE in flagged
    assert not any(m["finetunable"] for m in models if m["source_type"] != "huggingface")
    for m in models:
        res = _create(auth_client, good_file, model=m["id"])
        assert (res.status_code == 200) == (m["id"] in flagged), (m["id"], res.text)


def test_cancel_running_job_tells_worker_to_stop(auth_client, worker_client, good_file):
    job = _claim(auth_client, worker_client, good_file)
    auth_client.post(f"/v1/fine_tuning/jobs/{job['job_id']}/cancel")
    res = worker_client.post("/workers/finetune-progress", json={
        "job_id": job["job_id"], "worker_id": worker_client.worker_id,
        "current_step": 1, "total_steps": 29, "current_epoch": 0.03})
    assert res.json()["stop"] is True
    assert _upload(worker_client, job["job_id"], _adapter_zip()).status_code == 409


def test_failure_requeues_then_fails(auth_client, worker_client, good_file):
    job = _claim(auth_client, worker_client, good_file)
    job_id = job["job_id"]
    for attempt in (1, 2, 3):
        res = worker_client.post("/workers/finetune-report-failure", json={
            "job_id": job_id, "worker_id": worker_client.worker_id, "error": "CUDA out of memory"})
        assert res.json()["attempts"] == attempt
        if attempt < 3:
            assert res.json()["status"] == "queued"
            worker_client.post("/workers/finetune-poll", json={"worker_id": worker_client.worker_id})

    done = auth_client.get(f"/v1/fine_tuning/jobs/{job_id}").json()
    assert done["status"] == "failed"
    assert done["error"]["code"] == "training_failed"
    assert "CUDA out of memory" in done["error"]["message"]


def test_non_retryable_failure_fails_immediately(auth_client, worker_client, good_file):
    job = _claim(auth_client, worker_client, good_file)
    res = worker_client.post("/workers/finetune-report-failure", json={
        "job_id": job["job_id"], "worker_id": worker_client.worker_id,
        "error": "The engine rejected the generated config", "code": "runner_config_rejected",
        "retryable": False})
    assert res.json()["status"] == "failed" and res.json()["attempts"] == 1
    done = auth_client.get(f"/v1/fine_tuning/jobs/{job['job_id']}").json()
    assert done["error"]["code"] == "runner_config_rejected"


# ─── Training is never restarted from step 0 behind the user's back ───

def _age_worker(_engine, worker_id, seconds):
    from models import Worker, unix_now
    db = sessionmaker(bind=_engine)()
    db.query(Worker).filter(Worker.id == worker_id).update(
        {"last_heartbeat": unix_now() - seconds, "status": "online"})
    db.commit()
    db.close()


def test_worker_sweep_leaves_running_finetune_job_alone(_engine, auth_client, worker_client, good_file):
    from sweeper import sweep_stale_workers, HEARTBEAT_TIMEOUT_SECONDS
    job = _claim(auth_client, worker_client, good_file)
    _age_worker(_engine, worker_client.worker_id, HEARTBEAT_TIMEOUT_SECONDS + 60)

    db = sessionmaker(bind=_engine)()
    sweep_stale_workers(db)
    db.close()

    assert auth_client.get(f"/v1/fine_tuning/jobs/{job['job_id']}").json()["status"] == "running"


def test_lost_runner_fails_job_instead_of_requeueing(_engine, auth_client, worker_client, good_file):
    from sweeper import fail_lost_finetune_jobs, FINETUNE_RUNNER_LOST_SECONDS
    job = _claim(auth_client, worker_client, good_file)

    db = sessionmaker(bind=_engine)()
    assert fail_lost_finetune_jobs(db) == 0          # runner still heartbeating
    _age_worker(_engine, worker_client.worker_id, FINETUNE_RUNNER_LOST_SECONDS + 60)
    assert fail_lost_finetune_jobs(db) == 1
    db.close()

    done = auth_client.get(f"/v1/fine_tuning/jobs/{job['job_id']}").json()
    assert done["status"] == "failed"
    assert done["error"]["code"] == "runner_lost"
    assert "Resubmit" in done["error"]["message"]
    assert "ft-worker" not in done["error"]["message"]   # never the provider's hostname
    assert "ft-worker" not in json.dumps(
        auth_client.get(f"/v1/fine_tuning/jobs/{job['job_id']}/events?limit=100").json())


def test_lost_sweep_spares_a_job_claimed_again_after_its_listing(
        _engine, auth_client, worker_client, good_file):
    """The sweep lists a job whose worker went silent; before it writes, the
    job is requeued and claimed again (a new started_at). The new run is not
    the one the sweep found, so it is left running."""
    from sqlalchemy import event
    from sweeper import fail_lost_finetune_jobs, FINETUNE_RUNNER_LOST_SECONDS
    from models import FinetuneJob
    job_id = _claim(auth_client, worker_client, good_file)["job_id"]
    _age_worker(_engine, worker_client.worker_id, FINETUNE_RUNNER_LOST_SECONDS + 60)

    db = sessionmaker(bind=_engine)()
    listed = []

    @event.listens_for(db, "do_orm_execute")
    def reclaim_after_the_listing(state):
        if listed or not state.is_select:
            return None
        listed.append(True)
        rows = state.invoke_statement().freeze()
        other = sessionmaker(bind=_engine)()
        try:
            other.query(FinetuneJob).filter(FinetuneJob.id == job_id).update(
                {"started_at": FinetuneJob.started_at + 1})
            other.commit()
        finally:
            other.close()
        return rows()
    try:
        fail_lost_finetune_jobs(db)
    finally:
        db.close()
    assert listed, "the sweep never listed the job"
    job = auth_client.get(f"/v1/fine_tuning/jobs/{job_id}").json()
    assert job["status"] == "running" and job["error"] is None


def test_create_lock_does_not_block_foreign_key_inserts(
        _engine, make_file, job_limits, monkeypatch):
    """While a create holds its limit lock, another transaction can still
    take FOR KEY SHARE on the user row, as a foreign-key insert does."""
    import threading
    from sqlalchemy import text
    import routers.finetune as router
    from models import User
    job_limits()
    user = _fresh_user(_engine)
    file_id = make_file(_jsonl([_example() for _ in range(12)]), user_id=user.id)

    holding, release, responses = threading.Event(), threading.Event(), []
    real = router._check_active_job_limits

    def hold(db, user, org_id):
        real(db, user, org_id)
        holding.set()
        release.wait(10)
    monkeypatch.setattr(router, "_check_active_job_limits", hold)
    with _client_for(_engine, user) as client:
        t = threading.Thread(target=lambda: responses.append(
            client.post("/v1/fine_tuning/jobs", json=_ft_body(file_id))))
        t.start()
        try:
            assert holding.wait(10), responses and responses[0].text
            other = sessionmaker(bind=_engine)()
            try:
                other.execute(text("SET LOCAL lock_timeout = '2s'"))
                other.query(User.id).filter(User.id == user.id).with_for_update(
                    key_share=True, read=True).one()
            finally:
                other.rollback()
                other.close()
        finally:
            release.set()
            t.join(10)
    assert responses and responses[0].status_code == 200, responses and responses[0].text


@pytest.mark.parametrize("vram_free, claims", [
    (4.0, False),    # 48 GB card with 4 GB free: 1.5 GB x 3.2 = 4.8 GB needed
    (48.0, True),
    (0.0, False),    # a card with nothing free fits nothing
    (None, True),    # no heartbeat has reported free memory yet
])
def test_picker_vram_fit(_engine, auth_client, worker_client, good_file, vram_free, claims):
    """Fit is against free VRAM: the card's total says nothing about room
    for training on a shared GPU."""
    from models import Worker
    db = sessionmaker(bind=_engine)()
    db.query(Worker).filter(Worker.id == worker_client.worker_id).update(
        {"vram_total_gb": 48.0, "vram_available_gb": vram_free})
    db.commit()
    db.close()
    _create(auth_client, good_file)
    job = worker_client.post("/workers/finetune-poll", json={"worker_id": worker_client.worker_id}).json()["job"]
    assert (job is not None) == claims


# ─── A worker only sees its own org's jobs ─────────────────

def test_worker_from_another_org_is_never_offered_the_job(_engine, _test_user, auth_client, worker_client, good_file):
    """Training data stays on the job's own org's runners (#193)."""
    from auth import hash_api_key
    job_id = _create(auth_client, good_file).json()["id"]

    db = sessionmaker(bind=_engine, expire_on_commit=False)()
    other = Organization(name="Provider org")
    db.add(other)
    db.flush()
    raw = f"gk-{uuid.uuid4().hex}"
    db.add(ApiKey(key_type="worker", org_id=other.id, name="other", created_by_user_id=_test_user.id,
                  key_prefix=raw[:8], key_hash=hash_api_key(raw)))
    outsider = Worker(org_id=other.id, hostname="other-worker", status="online", vram_total_gb=80)
    db.add(outsider)
    db.commit()
    db.close()

    res = worker_client.post("/workers/finetune-poll", json={"worker_id": outsider.id},
                             headers={"Authorization": f"Bearer {raw}"})
    assert res.status_code == 200, res.text
    assert res.json()["job"] is None
    assert auth_client.get(f"/v1/fine_tuning/jobs/{job_id}").json()["status"] == "queued"
    assert _poll(worker_client)["job_id"] == job_id       # its own org's runner gets it


# ─── A runner that restarts mid-run ────────────────────────

def _poll(worker_client):
    return worker_client.post("/workers/finetune-poll",
                              json={"worker_id": worker_client.worker_id}).json()["job"]


def test_restarted_runner_requeues_a_job_that_never_trained(auth_client, worker_client, good_file):
    """Registration reuses the worker by hostname and heartbeats resume at
    once, so only the next poll can tell the job was abandoned."""
    job = _claim(auth_client, worker_client, good_file)

    again = _poll(worker_client)

    assert again["job_id"] == job["job_id"]          # requeued, then claimed afresh
    state = auth_client.get(f"/v1/fine_tuning/jobs/{job['job_id']}").json()
    assert state["status"] == "running"
    events = auth_client.get(f"/v1/fine_tuning/jobs/{job['job_id']}/events?limit=100").json()["data"]
    assert any("restarted before training began" in e["message"] for e in events)


def test_restarted_runner_fails_a_job_that_had_trained(auth_client, worker_client, good_file):
    job = _claim(auth_client, worker_client, good_file)
    worker_client.post("/workers/finetune-progress", json={
        "job_id": job["job_id"], "worker_id": worker_client.worker_id,
        "current_step": 5, "total_steps": 29, "current_epoch": 0.17, "loss": 2.5})

    assert _poll(worker_client) is None

    done = auth_client.get(f"/v1/fine_tuning/jobs/{job['job_id']}").json()
    assert done["status"] == "failed"
    assert done["error"]["code"] == "runner_restarted"
    assert "ft-worker" not in done["error"]["message"]


def test_poll_drops_the_assignment_of_a_job_cancelled_while_running(
        _engine, auth_client, worker_client, good_file):
    from models import FinetuneJobAssignment
    job = _claim(auth_client, worker_client, good_file)
    auth_client.post(f"/v1/fine_tuning/jobs/{job['job_id']}/cancel")

    assert _poll(worker_client) is None

    db = sessionmaker(bind=_engine)()
    left = db.query(FinetuneJobAssignment).filter(
        FinetuneJobAssignment.job_id == job["job_id"]).count()
    db.close()
    assert left == 0
    assert auth_client.get(f"/v1/fine_tuning/jobs/{job['job_id']}").json()["status"] == "cancelled"
@contextlib.contextmanager
def _worker_in_new_org(engine, member=None):
    """A worker client registered in a brand-new org (its own user and key).

    `member` joins that user to the new org as well, so they can submit jobs
    under it — which is how one dataset comes to be used by jobs in two orgs.
    """
    from main import app
    from auth import hash_api_key
    from database import get_db
    from fastapi.testclient import TestClient
    from tests.conftest import _make_override

    user = _fresh_user(engine)
    org_id = _own_org_id(engine, user)
    raw = f"gk-{uuid.uuid4().hex}"
    db = sessionmaker(bind=engine, expire_on_commit=False)()
    db.add(ApiKey(key_type="worker", org_id=org_id, created_by_user_id=user.id,
                  name="w2", key_prefix=raw[:8], key_hash=hash_api_key(raw)))
    worker = Worker(org_id=org_id, hostname="other-worker", status="online",
                    vram_total_gb=48, vram_available_gb=48)
    db.add(worker)
    if member is not None:
        db.add(OrganizationMembership(org_id=org_id, user_id=member.id, role="admin"))
    db.commit()
    db.close()
    app.dependency_overrides[get_db] = _make_override(engine)
    with TestClient(app) as client:
        client.headers["Authorization"] = f"Bearer {raw}"
        client.worker_id = worker.id
        client.org_id = org_id
        yield client


def test_shared_training_file_readable_by_each_assigned_worker(_engine, _test_user, auth_client,
                                                               worker_client, good_file):
    """One dataset, two jobs the owner submitted under two of their orgs: the
    worker holding either job reads it, and an unrelated org's worker cannot.
    Every assignment counts, so neither worker depends on being found first."""
    first = _claim(auth_client, worker_client, good_file)

    with _worker_in_new_org(_engine, member=_test_user) as second:
        created = _create(auth_client, good_file, organization_id=second.org_id, seed=7)
        assert created.status_code == 200, created.text
        claimed = second.post("/workers/finetune-poll",
                              json={"worker_id": second.worker_id}).json()["job"]
        assert claimed["job_id"] == created.json()["id"]
        assert claimed["dataset_path"] == first["dataset_path"]

        assert second.get(claimed["dataset_path"]).status_code == 200
        assert worker_client.get(first["dataset_path"]).status_code == 200

    with _worker_in_new_org(_engine) as stranger:
        assert stranger.get(first["dataset_path"]).status_code == 403


def test_queued_job_trains_with_the_template_it_was_created_with(
        auth_client, worker_client, good_file, db_session):
    """The template is pinned with the base, so editing the catalogue entry
    cannot reconfigure a job that has already queued."""
    from models import ModelCatalog
    _create(auth_client, good_file)
    entry = db_session.query(ModelCatalog).filter(ModelCatalog.id == BASE).first()
    pinned = entry.chat_template
    entry.chat_template = "llama3"
    db_session.commit()
    try:
        job = worker_client.post("/workers/finetune-poll",
                                 json={"worker_id": worker_client.worker_id}).json()["job"]
        assert job["chat_template"] == pinned
    finally:
        entry.chat_template = pinned
        db_session.commit()


def _private_base(db_session, org_id, template="qwen"):
    """A finetunable catalogue entry private to `org_id`."""
    from models import ModelCatalog
    entry = ModelCatalog(
        display_name="Private base", source_type="huggingface",
        source_ref="someone/private-7b", source_revision="b" * 40,
        runtime="vllm", runtime_model_id="someone/private-7b",
        enabled=True, status="active", chat_template=template, org_id=org_id,
    )
    db_session.add(entry)
    db_session.commit()
    return entry


def test_create_refuses_another_orgs_private_base(_engine, auth_client, good_file, db_session):
    """A private base answers as an id that names nothing: a caller holding it
    learns neither that it exists nor the source and revision it pins."""
    from models import Organization
    other = Organization(name="Someone else")
    db_session.add(other)
    db_session.flush()
    private = _private_base(db_session, other.id)
    try:
        res = _create(auth_client, good_file, model=private.id)
        assert res.status_code == 400
        detail = res.json()["detail"]
        assert "not a finetune-eligible catalogue entry" in detail
        assert private.source_ref not in detail
        assert private.source_revision not in detail
    finally:
        db_session.delete(private)
        db_session.commit()


def test_create_accepts_a_private_base_for_a_member_of_its_org(_engine, make_file, db_session):
    """The rule is visibility, not privacy: the owning org's members train it."""
    user = _fresh_user(_engine)
    private = _private_base(db_session, _own_org_id(_engine, user))
    file_id = make_file(_jsonl([_example() for _ in range(12)]), user_id=user.id)
    try:
        with _client_for(_engine, user) as client:
            res = client.post("/v1/fine_tuning/jobs",
                              json={"model": private.id, "training_file": file_id})
        assert res.status_code == 200, res.text
        assert res.json()["model"] == private.id
    finally:
        db_session.delete(private)
        db_session.commit()


def test_poll_pins_the_template_of_a_job_that_predates_the_column(
        _engine, auth_client, worker_client, good_file):
    """A job written before finetune_jobs.chat_template existed reads the
    catalogue entry once, and carries the template itself from then on."""
    from models import FinetuneJob
    job_id = _create(auth_client, good_file).json()["id"]
    db = sessionmaker(bind=_engine)()
    db.query(FinetuneJob).filter(FinetuneJob.id == job_id).update({"chat_template": None})
    db.commit()
    db.close()

    claimed = worker_client.post("/workers/finetune-poll",
                                 json={"worker_id": worker_client.worker_id}).json()["job"]
    assert claimed["chat_template"] == "qwen"

    db = sessionmaker(bind=_engine)()
    pinned = db.query(FinetuneJob).filter(FinetuneJob.id == job_id).first().chat_template
    db.close()
    assert pinned == "qwen"


def test_trainable_suggestions_name_no_other_orgs_private_bases(auth_client, good_file, db_session):
    """The refusal lists what the caller may train, so it cannot leak another
    org's catalogue ids."""
    from models import ModelCatalog, Organization
    entry = db_session.query(ModelCatalog).filter(ModelCatalog.id == BASE).first()
    pinned = entry.chat_template
    other = Organization(name="Someone else")
    db_session.add(other)
    db_session.flush()
    private = _private_base(db_session, other.id)
    entry.chat_template = None
    db_session.commit()
    try:
        detail = _create(auth_client, good_file).json()["detail"]
        assert private.id not in detail
    finally:
        entry.chat_template = pinned
        db_session.delete(private)
        db_session.commit()
