"""2.14: the assistant is Ultron: name, personality, wake-name stripping, red theme. Safety rules are unchanged."""
from jarvis.agents.base import system_prompt
from jarvis.agents.registry import specialists
from jarvis.core.config import Settings


def test_old_default_name_becomes_ultron(tmp_path):
    f = tmp_path / "settings.json"
    f.write_text('{"assistant_name": "JARVIS"}', encoding="utf-8")
    assert Settings(f).get("assistant_name") == "ULTRON"
    f.write_text('{"assistant_name": "Friday"}', encoding="utf-8")
    assert Settings(f).get("assistant_name") == "Friday"                  # a name the user chose is kept


def test_ultron_personality_keeps_the_rules(jarvis):
    jarvis.services.settings.set("assistant_name", "ULTRON", persist=False)
    p = system_prompt(jarvis.services, specialists()[0], "hello")
    assert "You are ULTRON" in p and "completely loyal" in p and "never threaten" in p
    assert "Never invent facts" in p and "same language" in p             # honesty and language rules stay


def test_ultron_name_is_stripped_from_commands(jarvis):
    from jarvis.core import commands
    from jarvis.voice.wake_phrase import split_wake

    r = commands.safe_match(jarvis.orchestrator, "Ultron, open youtube")
    assert r and r.task.steps[0].args["name"] == "youtube"
    assert split_wake("Ultron, what time is it?") == (True, "what time is it?")


def test_theme_is_red():
    from jarvis.interface import theme

    r, g, b = (int(theme.ACCENT[i:i + 2], 16) for i in (1, 3, 5))
    assert r > 200 and g < 80 and b < 80 and "34, 211, 255" not in theme.QSS
