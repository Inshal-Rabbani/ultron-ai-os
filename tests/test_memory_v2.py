"""V2.5: memory domains, semantic search, source attribution, updates, deletion, no credentials in memory."""
import sqlite3

import numpy as np
import pytest

from jarvis.core.tools import execute_tool
from jarvis.memory.domains import DOMAINS, infer_domain, normalise
from jarvis.memory.semantic import MemoryIndex, get_index
from jarvis.memory.store import Store
from jarvis.security.secrets import SecretInMemory, find_secret, redact_secrets

# -- credentials ----------------------------------------------------------------------------------
SECRETS = [
    "my gmail password is Tiger@2024", "mera password abc123 hai", "password is: Hunter2!",
    "API key: sk-ant-api03-AbCdEfGhIjKlMnOpQrStUvWxYz012345", "token = ghp_" + "a" * 36,
    "AKIAIOSFODNN7EXAMPLE is the AWS key", "postgres://admin:hunter22@db.local/app",
    "card 4111 1111 1111 1111 expires 12/27", "my aadhaar is 2345 6789 0123", "PAN ABCDE1234F",
    "-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----", "the otp is 482913",
    "use this key Zx9QwE7rT2yU8iO1pA5sD3fG6hJ4kL0m",
]
CLEAN = [
    "I prefer dark mode and Python", "my password is in the drawer", "I changed my password yesterday",
    "the OTP is sent by SMS", "call me at 9876543210", "token budget is 4096 tokens per call",
    "sha256 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
    "https://docs.python.org/3/library/csv.html", "I want 100k YouTube subscribers by 2027",
    r"D:\Jarvis\data\sandbox\projects\skill_reading_csv_to_dict_v3",
]


@pytest.mark.parametrize("text", SECRETS)
def test_credentials_are_detected_and_redacted(text):
    assert find_secret(text)
    red = redact_secrets(text)
    assert "[REDACTED]" in red
    for value in ("Tiger@2024", "abc123", "Hunter2!", "hunter22", "4111 1111", "482913", "Zx9QwE7"):
        assert value not in red


@pytest.mark.parametrize("text", CLEAN)
def test_ordinary_text_is_not_mistaken_for_a_credential(text):
    assert find_secret(text) == "" and redact_secrets(text) == text


def test_store_refuses_credentials_everywhere(jarvis):
    st = jarvis.store
    with pytest.raises(SecretInMemory):
        st.add_memory("my bank password is Bank#9921", approved=True)
    mid = st.add_memory("I like tea", approved=True)
    with pytest.raises(SecretInMemory):
        st.update_memory(mid, content="pin: 4821")
    assert st.get_memory(mid)["content"] == "I like tea"
    assert not st.query("SELECT 1 FROM memories WHERE content LIKE '%9921%' OR content LIKE '%4821%'")
    cid = st.new_conversation()
    st.add_message(cid, "user", "my wifi password is Sunny2024! please connect")
    assert st.recent_messages(cid)[0]["content"] == "my wifi password is [REDACTED] please connect"


# -- domains, migration, updates, deletion -----------------------------------------------------------
def test_domains_are_inferred_and_normalised():
    assert infer_domain("fact", "My goal is to reach 100k subscribers by 2027") == "objectives"
    assert infer_domain("preference", "I prefer dark mode") == "preferences"
    assert infer_domain("knowledge", "csv.DictReader returns dicts") == "technical"
    assert infer_domain("fact", "Project Atlas deadline is Friday") == "projects"
    assert infer_domain("fact", "Nifty RSI above 70 means overbought") == "trading"
    assert infer_domain("fact", "My shop's best customers are students") == "business"
    assert infer_domain("lesson", "anything") == "skills"
    assert normalise("Trading research") == "trading" and normalise("project") == "projects" and normalise("x") is None
    assert len(DOMAINS) == 8


def test_old_database_is_migrated_in_place(tmp_path):
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.executescript("""CREATE TABLE memories (id TEXT PRIMARY KEY, kind TEXT NOT NULL DEFAULT 'fact',
        content TEXT NOT NULL, tags TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT 'user',
        approved INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL, updated REAL NOT NULL);
        CREATE VIRTUAL TABLE memories_fts USING fts5(content, tags, content='memories', content_rowid='rowid');
        CREATE TRIGGER memories_ai AFTER INSERT ON memories BEGIN
            INSERT INTO memories_fts(rowid, content, tags) VALUES (new.rowid, new.content, new.tags); END;
        INSERT INTO memories VALUES ('a1','preference','I prefer dark mode','','user',1,1,1);
        INSERT INTO memories VALUES ('a2','project','Atlas uses FastAPI','','user',1,1,1);""")
    con.commit()
    con.close()
    st = Store(db)
    try:
        assert {r["id"]: r["domain"] for r in st.query("SELECT id, domain FROM memories")} == {
            "a1": "preferences", "a2": "projects"}
        assert st.search_memories("dark mode")[0]["id"] == "a1"       # FTS index survived
    finally:
        st.close()


def test_updates_replace_only_after_approval_and_domains_can_be_deleted(jarvis):
    st = jarvis.store
    old = st.add_memory("Project Atlas deploys to Heroku", "project", approved=True)
    new = st.add_memory("Project Atlas deploys to Railway", "project", approved=False, supersedes=old)
    assert st.get_memory(old) and not st.get_memory(new)["approved"]
    st.approve_memory(new)
    assert st.get_memory(old) is None and st.get_memory(new)["approved"] and st.get_memory(new)["supersedes"] == ""
    st.add_memory("RSI above 70 is overbought", "knowledge", approved=True)
    st.add_memory("MACD crossover is a momentum signal", "knowledge", approved=True)
    assert st.domain_counts()["trading"] == 2
    assert st.delete_domain("Trading research") == 2 and st.domain_counts()["trading"] == 0
    assert st.get_memory(new) is not None                                 # other domains untouched
    with pytest.raises(ValueError):
        st.delete_domain("everything")


def test_keyword_search_ignores_stop_words_and_filters_domains(jarvis):
    st = jarvis.store
    st.add_memory("I am allergic to peanuts", approved=True)
    st.add_memory("Project Atlas uses FastAPI", "project", approved=True)
    assert st.search_memories("what am I working on") == []              # "am", "I" are not evidence
    assert [r["content"] for r in st.search_memories("FastAPI", domains=["projects"])] == ["Project Atlas uses FastAPI"]
    assert st.search_memories("FastAPI", domains=["preferences"]) == []


# -- semantic search ------------------------------------------------------------------------------
CONCEPTS = [
    {"dark", "mode", "theme", "colour", "color", "look"},
    {"goal", "towards", "subscribers", "aim", "achieve", "ambition"},
    {"peanuts", "allergic", "food", "avoid", "eat"},
    {"railway", "deploy", "hosted", "server", "hosting"},
    {"customers", "buy", "weekends", "sales", "shop"},
]


class FakeEmbedder:
    """Deterministic 'meaning': each text is a mix of the concepts its words belong to."""

    model = "fake-embed"

    def __init__(self):
        self.calls, self.up = 0, True

    def available(self):
        return self.up

    def embed(self, texts, query=False, timeout=120):
        self.calls += 1
        out = []
        for t in texts:
            words = {w.strip(".,?!'").lower() for w in t.split()}
            v = np.array([len(words & c) for c in CONCEPTS] + [0.3], dtype=np.float32)
            out.append(v / np.linalg.norm(v))
        return np.vstack(out)


@pytest.fixture
def idx(jarvis):
    jarvis.settings.set("memory.semantic", True, persist=False)
    i = MemoryIndex(jarvis.services)
    i.embedder = FakeEmbedder()
    jarvis.services.extras["memory_index"] = i
    st = jarvis.store
    st.add_memory("I prefer dark mode in every app", "preference", approved=True)
    st.add_memory("My long-term goal is 100k YouTube subscribers by 2027", approved=True)
    st.add_memory("I am allergic to peanuts", approved=True)
    st.add_memory("Project Atlas: deploy target is Railway", "project", approved=True,
                  source_ref="https://atlas.example/docs")
    st.add_memory("Customers of my shop buy on weekends", approved=False)       # pending
    return i


def test_semantic_search_finds_meaning_without_shared_words(idx):
    hits, mode = idx.search("which colour theme suits me", include=("memory",))
    assert mode.startswith("semantic") and hits[0].text == "I prefer dark mode in every app"
    assert hits[0].domain == "preferences" and any(h.startswith("semantic") for h in hits[0].how)
    hits, _ = idx.search("food I should avoid", include=("memory",))
    assert hits[0].text == "I am allergic to peanuts"
    hits, _ = idx.search("where is it hosted", include=("memory",))
    assert hits[0].source_ref == "https://atlas.example/docs" and "source: https://atlas.example/docs" in hits[0].line()


def test_semantic_search_respects_domains_and_approval(idx):
    hits, _ = idx.search("what am I aiming to achieve", ["objectives"], include=("memory",))
    assert [h.domain for h in hits] == ["objectives"]
    assert idx.search("when do customers buy", include=("memory",))[0] == []          # pending is excluded
    hits, _ = idx.search("when do customers buy", approved_only=False, include=("memory",))
    assert hits[0].text.startswith("Customers") and not hits[0].approved and "pending" in hits[0].line()


def test_index_embeds_only_changes_and_drops_deleted_items(idx, jarvis):
    assert idx.sync() == 5
    calls = idx.embedder.calls
    assert idx.sync() == 0 and idx.embedder.calls == calls                       # nothing changed, no calls
    mid = jarvis.store.list_memories(domain="preferences")[0]["id"]
    jarvis.store.update_memory(mid, content="I prefer a light theme now")
    assert idx.sync() == 1
    jarvis.store.delete_memory(mid)
    idx.sync()
    assert not jarvis.store.query("SELECT 1 FROM embeddings WHERE item_id=?", (mid,))


def test_skills_and_task_history_are_searchable(idx, jarvis):
    from jarvis.learning.library import SkillLibrary

    SkillLibrary(jarvis.store).save("deploy to railway", "Deploy a web app to Railway hosting", instructions="1. push")
    jarvis.store.save_task("t1", "Deploy Atlas to the server", "completed", {"result": "Deployed v1.2", "agent": "engineer"})
    hits, _ = idx.search("hosting deploy", limit=10)
    kinds = {h.type: h for h in hits}
    assert kinds["skill"].domain == "skills" and kinds["task"].domain == "task_history"
    assert kinds["task"].source_ref == "task t1"


def test_falls_back_to_keyword_search_and_says_so(idx):
    idx.embedder.up = False
    hits, mode = idx.search("peanuts", include=("memory",))
    assert mode.startswith("keyword only") and hits[0].text == "I am allergic to peanuts"
    assert idx.search("food I should avoid", include=("memory",))[0] == []      # no meaning without the model


def test_old_credential_memories_are_never_returned(idx, jarvis):
    jarvis.store.execute("INSERT INTO memories(id, kind, content, approved, created, updated, domain) "
                         "VALUES ('oldsecret01', 'fact', 'my gmail password is Tiger@2024', 1, 1, 1, 'preferences')")
    idx.sync()
    assert not jarvis.store.query("SELECT 1 FROM embeddings WHERE item_id='oldsecret01'")
    hits, _ = idx.search("gmail password", approved_only=False, include=("memory",))
    assert all(h.id != "oldsecret01" for h in hits)


# -- tools, commands, agents -------------------------------------------------------------------------
def test_agent_tools_attribute_refuse_and_propose_updates(idx, jarvis):
    r = execute_tool(jarvis.services, "propose_memory",
                     {"content": "csv.DictReader leaves missing fields as None", "kind": "knowledge",
                      "source": "https://docs.python.org/3/library/csv.html"}, "research")
    m = jarvis.store.get_memory(r.data["id"])
    assert r.ok and m["domain"] == "technical" and m["source_ref"].startswith("https://docs.python.org")
    assert not m["approved"] and m["source"] == "agent:research"
    r = execute_tool(jarvis.services, "propose_memory", {"content": "the user's api key is sk-ant-" + "x1Y2" * 8},
                     "research")
    assert not r.ok and "credential" in r.output
    assert jarvis.store.query("SELECT 1 FROM audit_log WHERE action='memory.refused_secret'")

    old = jarvis.store.list_memories(domain="projects")[0]
    r = execute_tool(jarvis.services, "propose_memory_update",
                     {"id": old["id"], "content": "Project Atlas: deploy target is Fly.io", "reason": "moved"}, "engineer")
    assert r.ok and jarvis.store.get_memory(old["id"])            # still in use until approved
    jarvis.store.approve_memory(r.data["id"])
    assert jarvis.store.get_memory(old["id"]) is None

    r = execute_tool(jarvis.services, "search_memory", {"query": "what am I aiming to achieve"}, "assistant")
    assert r.ok and "[Long-term objectives]" in r.output and "Search: semantic" in r.output


def test_remember_and_forget_commands(jarvis):
    o = jarvis.orchestrator
    o.handle("remember that my gmail password is Tiger@2024", "chat")
    assert "won't store that" in jarvis.store.recent_messages(o.conversation_id)[-1]["content"]
    assert not jarvis.store.list_memories()
    o.handle("remember that my goal is to run a marathon by 2027", "chat")
    assert jarvis.store.list_memories()[0]["domain"] == "objectives"
    o.handle("remember that I like masala tea", "chat")
    o.handle("remember that I like green tea", "chat")
    o.handle("forget that I like tea", "chat")                    # ambiguous: two teas -> nothing deleted
    assert len(jarvis.store.list_memories()) == 3
    assert "haven't deleted anything" in jarvis.store.recent_messages(o.conversation_id)[-1]["content"]
    o.handle("forget that I like masala tea", "chat")
    assert [m["content"] for m in jarvis.store.list_memories() if "tea" in m["content"]] == ["I like green tea"]
    mid = jarvis.store.list_memories(domain="objectives")[0]["id"]
    o.handle(f"forget memory {mid}", "voice")
    assert jarvis.store.get_memory(mid) is None
    assert len(jarvis.store.query("SELECT 1 FROM audit_log WHERE action='memory.delete'")) == 2


def test_agent_prompt_shows_domain_and_source_of_relevant_memories(idx, jarvis):
    from jarvis.agents.base import system_prompt
    from jarvis.agents.registry import AGENTS

    p = system_prompt(jarvis.services, AGENTS["engineer"], "where is my web app hosted?")
    assert "[Project knowledge] Project Atlas: deploy target is Railway (source: https://atlas.example/docs)" in p
    assert "[Personal preferences & facts] I prefer dark mode" in p
    assert "Customers of my shop" not in p                        # pending memories are never used


def test_get_index_is_shared(jarvis):
    assert get_index(jarvis.services) is get_index(jarvis.services)


def test_memory_changes_resync_the_index_without_a_handler_error(jarvis, monkeypatch, caplog):
    """Regression (improvement 764620b3): the MEMORY_CHANGED handler took no positional argument, so every memory
    change logged a TypeError and the semantic index never re-synced while JARVIS was running."""
    import logging
    import threading

    from jarvis.core import events

    synced = threading.Event()
    calls = []
    monkeypatch.setattr(jarvis.memory_index, "sync_in_background",
                        lambda *a, **k: (calls.append(1), synced.set() if len(calls) > 1 else None))
    jarvis._start_memory_index()                      # first sync at start
    with caplog.at_level(logging.ERROR, logger="jarvis.core.events"):
        jarvis.bus.publish(events.MEMORY_CHANGED)
        assert synced.wait(6), "the index was not re-synced after a memory change"
    assert not [r for r in caplog.records if "Event handler failed" in r.getMessage()]
