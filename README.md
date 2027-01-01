![ULTRON · Windows voice and text assistant](overview.png)

[**Watch ULTRON on Windows**](https://inshal-rabbani.github.io/ultron-ai-os/) · [Windows release](https://github.com/Inshal-Rabbani/ultron-ai-os/releases/latest) · [Quick start](#quick-start) · [Technical guide](docs/technical-guide.md)

ULTRON is a Windows 11 assistant for voice and text. Ask for a calculation and the local command handler can answer directly. Ask it to open an app and it creates a task with a tool, arguments and a result to check.

[![Build checks](https://github.com/Inshal-Rabbani/ultron-ai-os/actions/workflows/ci.yml/badge.svg)](https://github.com/Inshal-Rabbani/ultron-ai-os/actions/workflows/ci.yml) · Python 3.11 · PySide6 · [MIT](LICENSE)

![ULTRON command center on Windows](docs/images/command-center.png)

## Quick start

For Windows, get the ZIP from [Releases](https://github.com/Inshal-Rabbani/ultron-ai-os/releases/latest). The package and Python module still use the original **JARVIS** name. The release notes include the checksum and installation instructions.

To run from source, open PowerShell with Python 3.11 installed.

```powershell
git clone https://github.com/Inshal-Rabbani/ultron-ai-os.git
cd ultron-ai-os
py -3.11 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python offline_demo.py
.venv\Scripts\python main.py --check
.venv\Scripts\python main.py
```

The [Windows recording](windows-demo.mp4) shows the actual Qt command center and conversation on a clean Windows runner. A [script](record_demo.py) types two offline questions and verifies both replies before the [workflow](.github/workflows/walkthrough.yml) saves the video. The microphone, language providers and screen attachments stay off. [See the recording run](https://github.com/Inshal-Rabbani/ultron-ai-os/actions/runs/53018914068).

The [offline demo](offline_demo.py) exercises the actual [command router](jarvis/core/commands.py). It checks two answers and inspects the last task before execution. It needs no API key.

| Request | Handler output |
| --- | --- |
| `15% of 480` | `15% of 480 = 72` |
| `convert 5 km to mi` | `5 km = 3.106856 mi` |
| `open calculator` | `open_application("calculator")` queued |

## Architecture

The [desktop app](jarvis/app.py) routes text and transcribed speech to the [orchestrator](jarvis/core/orchestrator.py). A specialist selects [tools](jarvis/core/tools.py). The permission layer checks proposed actions before execution, and the task engine examines the outcome.

- [Technical guide](docs/technical-guide.md) covers providers, features, project structure and packaging.
- [Permission model](SECURITY.md) describes approvals, protected actions and reporting.
- [Changelog](CHANGELOG.md) tracks release changes.

## Testing

Run `.venv\Scripts\python -m pip install -r requirements-dev.txt` and then `.venv\Scripts\python -m pytest tests` on a configured Windows development machine. Some tests require the offline voice models. The [CI workflow](.github/workflows/ci.yml) checks compilation and linting. The [test suite](tests/) uses fakes for desktop actions and external services.

[Contributing](CONTRIBUTING.md) · [License](LICENSE)
