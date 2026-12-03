import time

from jarvis.automation.tools import parse_when
from jarvis.core.tools import execute_tool


def test_memory_lifecycle(jarvis):
    st = jarvis.store
    mid = st.add_memory("User prefers dark mode interfaces", "preference", approved=False)
    assert st.search_memories("dark mode", approved_only=True) == []
    assert st.search_memories("dark mode", approved_only=False)[0]["id"] == mid
    st.update_memory(mid, approved=True)
    assert st.search_memories("interfaces")[0]["id"] == mid
    st.update_memory(mid, content="User prefers light mode")
    assert st.search_memories("light")[0]["id"] == mid
    assert st.search_memories("dark") == []
    assert st.delete_memory(mid)
    assert st.get_memory(mid) is None


def test_agent_memory_is_pending(jarvis):
    r = execute_tool(jarvis.services, "propose_memory", {"content": "Likes Python"}, "memory")
    assert r.ok and r.verified
    rows = jarvis.store.list_memories(approved=False)
    assert rows and rows[0]["source"] == "agent:memory"


def test_projects_and_todos(jarvis):
    execute_tool(jarvis.services, "update_project", {"name": "Channel", "description": "YT", "note": "first video"}, "t")
    assert "first video" in execute_tool(jarvis.services, "project_history", {"name": "channel"}, "t").output
    r = execute_tool(jarvis.services, "add_todo", {"title": "edit video"}, "t")
    tid = r.data["id"]
    assert execute_tool(jarvis.services, "complete_todo", {"id": tid}, "t").ok
    assert jarvis.store.list_todos() == []


def test_write_file_verified(jarvis, workdir):
    p = workdir / "notes" / "a.txt"
    r = execute_tool(jarvis.services, "write_text_file", {"path": str(p), "content": "hello"}, "t")
    assert r.ok and r.verified and p.read_text() == "hello"
    # overwriting requires the flag and counts as destructive (approval asked)
    r = execute_tool(jarvis.services, "write_text_file", {"path": str(p), "content": "new"}, "t")
    assert not r.ok and "overwrite" in r.output
    n = len(jarvis.approvals["seen"])
    r = execute_tool(jarvis.services, "write_text_file", {"path": str(p), "content": "new", "overwrite": True}, "t")
    assert r.ok and r.verified and len(jarvis.approvals["seen"]) == n + 1


def test_protected_write_refused(jarvis):
    r = execute_tool(jarvis.services, "write_text_file", {"path": r"C:\Windows\jarvis_test.txt", "content": "x"}, "t")
    assert not r.ok


def test_secret_file_read_refused(jarvis, workdir):
    (workdir / ".env").write_text("ANTHROPIC_API_KEY=x")
    r = execute_tool(jarvis.services, "read_text_file", {"path": str(workdir / ".env")}, "t")
    assert not r.ok


def test_organize_folder_preview_then_apply(jarvis, workdir):
    for n in ["a.jpg", "b.pdf", "c.mp3", "d.xyz"]:
        (workdir / n).write_text("x")
    r = execute_tool(jarvis.services, "organize_folder", {"path": str(workdir), "dry_run": True}, "t")
    assert r.ok and (workdir / "a.jpg").exists()
    r = execute_tool(jarvis.services, "organize_folder", {"path": str(workdir), "dry_run": False}, "t")
    assert r.ok and r.verified
    assert (workdir / "Images" / "a.jpg").exists() and (workdir / "Other" / "d.xyz").exists()


def test_move_and_delete(jarvis, workdir):
    (workdir / "x.txt").write_text("1")
    r = execute_tool(jarvis.services, "move_path", {"source": str(workdir / "x.txt"), "destination": str(workdir / "y.txt")}, "t")
    assert r.ok and r.verified
    r = execute_tool(jarvis.services, "delete_path", {"path": str(workdir / "y.txt")}, "t")
    assert r.ok and r.verified and not (workdir / "y.txt").exists()


def test_parse_when():
    now = time.time()
    assert abs(parse_when("in 10 minutes", now) - (now + 600)) < 1
    assert abs(parse_when("2h", now) - (now + 7200)) < 1
    assert parse_when("14:30", now) > now
    assert parse_when("tomorrow 9:00", now) > now + 3600


def test_scheduler_fires_reminder(jarvis):
    fired = []
    jarvis.services.scheduler.register_action("reminder", lambda p: fired.append(p["text"]))
    sid = jarvis.services.scheduler.at(time.time() - 1, "reminder", {"text": "stretch"})
    assert jarvis.services.scheduler.run_due() == 1
    assert fired == ["stretch"]
    assert not any(s["id"] == sid for s in jarvis.services.scheduler.list())
