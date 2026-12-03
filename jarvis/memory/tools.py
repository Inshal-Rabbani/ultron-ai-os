"""Memory, project and to-do tools exposed to agents."""
from __future__ import annotations

from jarvis.core import events
from jarvis.core.tools import ToolContext, ToolRegistry, ToolResult, tool
from jarvis.memory.domains import DOMAINS, label
from jarvis.security.secrets import SecretInMemory
from jarvis.security.permissions import Risk


def register(reg: ToolRegistry) -> None:
    @tool(reg, "propose_memory",
          "Propose a long-term memory. It is stored as PENDING until the user approves it. Pick the domain and give "
          "the source (URL, file path, 'user said', task id) so the user can see where it came from. Never store "
          "passwords, API keys, tokens, card or ID numbers: they are refused.",
          {"content": {"type": "string"},
           "kind": {"type": "string", "enum": ["preference", "fact", "objective", "project", "knowledge"]},
           "domain": {"type": "string", "enum": list(DOMAINS)},
           "source": {"type": "string", "description": "where this information came from"},
           "tags": {"type": "string"}}, ["content"], risk=Risk.WRITE)
    def propose_memory(ctx: ToolContext, content: str, kind: str = "fact", domain: str = "", source: str = "",
                       tags: str = "") -> ToolResult:
        try:
            mid = ctx.services.store.add_memory(content, kind, tags, source=f"agent:{ctx.agent}", approved=False,
                                                domain=domain or None, source_ref=source)
        except SecretInMemory as e:
            ctx.services.audit.record(ctx.agent, "memory.refused_secret", e.what, "write", "refused")
            return ToolResult(False, str(e), recoverable=False)
        ctx.services.bus.publish(events.MEMORY_CHANGED)
        row = ctx.services.store.get_memory(mid)
        return ToolResult(True, f"Memory proposed in '{label(row['domain'])}' (id {mid}); it will be used once the "
                                "user approves it on the Memory page.", {"id": mid}, row is not None, "stored as pending")

    @tool(reg, "propose_memory_update",
          "Propose a corrected version of an existing memory (by id). The old one stays in use until the user "
          "approves the update, which then replaces it. Use this when information changed; never delete memories.",
          {"id": {"type": "string"}, "content": {"type": "string"}, "reason": {"type": "string"},
           "source": {"type": "string"}}, ["id", "content"], risk=Risk.WRITE)
    def propose_memory_update(ctx: ToolContext, id: str, content: str, reason: str = "",  # noqa: A002
                              source: str = "") -> ToolResult:
        st = ctx.services.store
        old = st.get_memory(id)
        if not old:
            return ToolResult(False, f"No memory with id '{id}'. Use search_memory to find ids.", recoverable=True)
        try:
            mid = st.add_memory(content, old["kind"], old["tags"], source=f"agent:{ctx.agent}", approved=False,
                                domain=old["domain"], source_ref=source or old.get("source_ref", ""), supersedes=id)
        except SecretInMemory as e:
            return ToolResult(False, str(e), recoverable=False)
        ctx.services.bus.publish(events.MEMORY_CHANGED)
        return ToolResult(True, f"Update proposed (id {mid}, replaces {id}){': ' + reason if reason else ''}. "
                                "It takes effect when the user approves it.", {"id": mid}, True, "stored as pending")

    @tool(reg, "search_memory",
          "Search JARVIS's memory by meaning and keywords: approved memories, learned skills, task history and research reports. "
          "Each result shows its domain and source. Optionally limit to one domain.",
          {"query": {"type": "string"}, "domain": {"type": "string", "enum": ["all", *DOMAINS]},
           "limit": {"type": "integer"}}, ["query"])
    def search_memory(ctx: ToolContext, query: str, domain: str = "all", limit: int = 8) -> ToolResult:
        from jarvis.memory.semantic import get_index

        doms = None if domain in ("", "all") else [domain]
        hits, mode = get_index(ctx.services).search(query, doms, approved_only=True, limit=max(1, min(int(limit), 20)))
        if not hits:
            return ToolResult(True, f"No matching memories. (search: {mode})")
        return ToolResult(True, f"Search: {mode}\n" + "\n".join(f"- {h.line()}" for h in hits))

    @tool(reg, "recent_learnings", "List what JARVIS has learned by itself recently (skills, lessons, facts about the user).",
          {"limit": {"type": "integer"}})
    def recent_learnings(ctx: ToolContext, limit: int = 15) -> ToolResult:
        rows = ctx.services.store.query(
            "SELECT * FROM memories WHERE source='learned' ORDER BY created DESC LIMIT ?", (int(limit),))
        if not rows:
            return ToolResult(True, "Nothing learned yet.")
        return ToolResult(True, "\n".join(f"- ({r['kind']}{'' if r['approved'] else ', pending approval'}) {r['content']}"
                                          for r in rows))

    @tool(reg, "list_projects", "List tracked projects with status.")
    def list_projects(ctx: ToolContext) -> ToolResult:
        rows = ctx.services.store.list_projects()
        if not rows:
            return ToolResult(True, "No projects yet.")
        return ToolResult(True, "\n".join(f"- {r['name']} [{r['status']}]: {r['description']}" for r in rows))

    @tool(reg, "update_project", "Create/update a project and optionally append a progress note.",
          {"name": {"type": "string"}, "description": {"type": "string"},
           "status": {"type": "string", "enum": ["active", "paused", "done"]}, "note": {"type": "string"}},
          ["name"], risk=Risk.WRITE)
    def update_project(ctx: ToolContext, name: str, description: str = "", status: str = "active", note: str = "") -> ToolResult:
        st = ctx.services.store
        pid = st.upsert_project(name, description, status)
        if note:
            st.add_project_note(name, note)
        ok = any(p["id"] == pid for p in st.list_projects())
        ctx.services.bus.publish(events.MEMORY_CHANGED)
        return ToolResult(True, f"Project '{name}' saved" + (" with note" if note else ""), {"id": pid}, ok, "project row exists")

    @tool(reg, "project_history", "Get the progress notes of a project.", {"name": {"type": "string"}}, ["name"])
    def project_history(ctx: ToolContext, name: str) -> ToolResult:
        notes = ctx.services.store.project_notes(name)
        if not notes:
            return ToolResult(True, f"No notes for '{name}'.")
        import time
        return ToolResult(True, "\n".join(f"- {time.strftime('%Y-%m-%d', time.localtime(n['ts']))}: {n['note']}" for n in notes))

    @tool(reg, "add_todo", "Add a to-do item.", {"title": {"type": "string"}, "project": {"type": "string"}},
          ["title"], risk=Risk.WRITE)
    def add_todo(ctx: ToolContext, title: str, project: str = "") -> ToolResult:
        tid = ctx.services.store.add_todo(title, project or None)
        ok = any(t["id"] == tid for t in ctx.services.store.list_todos())
        ctx.services.bus.publish(events.MEMORY_CHANGED)
        return ToolResult(True, f"Added to-do #{tid}: {title}", {"id": tid}, ok, "to-do stored")

    @tool(reg, "list_todos", "List open to-do items.")
    def list_todos(ctx: ToolContext) -> ToolResult:
        rows = ctx.services.store.list_todos()
        if not rows:
            return ToolResult(True, "No open to-dos.")
        return ToolResult(True, "\n".join(f"#{r['id']} {r['title']}" + (f" [{r['project']}]" if r["project"] else "") for r in rows))

    @tool(reg, "complete_todo", "Mark a to-do item done by id.", {"id": {"type": "integer"}}, ["id"], risk=Risk.WRITE)
    def complete_todo(ctx: ToolContext, id: int) -> ToolResult:  # noqa: A002
        ok = ctx.services.store.complete_todo(int(id))
        ctx.services.bus.publish(events.MEMORY_CHANGED)
        return ToolResult(ok, f"To-do #{id} marked done" if ok else f"No open to-do #{id}", {}, ok if ok else None, "row updated")
