# Contributing to ULTRON

Thanks for your interest! Bug reports, ideas and pull requests are welcome.

## Set up

```powershell
git clone https://github.com/Inshal-Rabbani/ultron-ai-os.git
cd ultron-ai-os
py -3.11 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt -r requirements-dev.txt
.venv\Scripts\python main.py --check      # environment, providers and voice report
```

Windows 11 and Python 3.11 are required. AI keys are optional for development (a local Ollama model works) and are
stored in Windows Credential Manager, never in files.

## Before you open a pull request

1. **Run the tests:** `.venv\Scripts\python -m pytest tests`. Tests use fakes only: never a real screen, app, account,
   network service or spend.
2. **Lint:** `.venv\Scripts\ruff check --select E9,F63,F7,F82 jarvis tests main.py` (CI runs this on every push).
3. **Keep the safety model intact.** New tools declare an honest risk level; anything that sends, spends, publishes,
   deletes or changes security settings must go through the approval gate. Treat web, email and file content as
   untrusted data. See [SECURITY.md](SECURITY.md).
4. **Update the docs:** README for user-visible features, SECURITY.md for anything that touches permissions, and
   [CHANGELOG.md](CHANGELOG.md).
5. **Never commit secrets.** Keys, tokens, `.env` files and personal data stay out of git.

## Commit messages

Short, imperative summary line (`Add zip extraction checks`), then details if needed. Keep one logical change per
pull request.

## Reporting security problems

Please don't open a public issue; see [SECURITY.md](SECURITY.md#reporting-a-vulnerability).
