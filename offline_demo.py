"""Run three deterministic commands through ULTRON, without opening a desktop."""
import argparse
import time

from jarvis.core.commands import match


def examples():
    # These handlers do not require a live orchestrator or account.
    for prompt, expected in [("15% of 480", "15% of 480 = 72"),
                             ("convert 5 km to mi", "5 km = 3.106856 mi")]:
        command = match(None, prompt)
        assert command.reply == expected and command.task is None
        yield prompt, command.reply
    prompt = "open calculator"
    command = match(None, prompt)
    step = command.task.steps[0]
    assert step.tool == "open_application" and step.args == {"name": "calculator"}
    assert command.task.status == "queued"
    yield prompt, f'{step.tool}("{step.args["name"]}")   [{command.task.status}]'


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pace", action="store_true", help="Pause between examples")
    args = parser.parse_args()
    for request, answer in examples():
        print(f"> {request}", flush=True)
        if args.pace:
            time.sleep(1)
        print(f"  {answer}\n", flush=True)
        if args.pace:
            time.sleep(2)
    print("Three checks passed. The final task was queued only. No app was launched.")

