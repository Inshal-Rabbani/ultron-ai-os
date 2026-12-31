<div align="center">

![ULTRON — Project JARVIS · Voice and text · Windows 11 · Python](overview.png)

**A Windows 11 desktop assistant that turns voice and text requests into actions.**

[Quick start](#quick-start) · [Architecture](#architecture) · [AI providers](#ai-providers) · [Security model](#security-model) · [Changelog](CHANGELOG.md)

![Python 3.11](https://img.shields.io/badge/python-3.11-blue?logo=python&logoColor=white)
![Windows 11](https://img.shields.io/badge/platform-Windows%2011-0078D6?logo=windows&logoColor=white)
[![CI](https://github.com/Inshal-Rabbani/ultron-ai-os/actions/workflows/ci.yml/badge.svg)](https://github.com/Inshal-Rabbani/ultron-ai-os/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/Inshal-Rabbani/ultron-ai-os?color=red)](https://github.com/Inshal-Rabbani/ultron-ai-os/releases/latest)
![License: MIT](https://img.shields.io/badge/license-MIT-red)

![ULTRON command center](docs/images/command-center.png)

</div>

## Follow a request

A request enters through the desktop interface, voice service or command line. The [orchestrator](jarvis/core/orchestrator.py) selects a [specialist](jarvis/agents/) and the appropriate [tools](jarvis/core/tools.py). The [permission checks](jarvis/security/) determine which actions need approval. The assistant then checks the tool output and reports what happened.

| Start here | What to do |
| :--- | :--- |
| First launch | Follow the [setup steps](#quick-start) and run `python main.py --check` inside the environment. |
| Explore the code | Start with [main.py](main.py) and [service initialization](jarvis/app.py), then follow the request through the [agent loop](jarvis/agents/). |
| Evaluate permissions | Read the [security review](SECURITY.md) before connecting accounts or authorizing desktop actions. |
| Contribute | See the [contributor guide](CONTRIBUTING.md), [test suite](tests/) and [CI workflow](.github/workflows/ci.yml). |

## Highlights

- **Talk to it.** Wake word, offline speech recognition and a local voice; it understands typos and Hinglish.
- **Controls your PC.** Apps, windows, volume, brightness, files, installs (winget), and the screen itself: offline
  OCR, "look at my screen", clicking buttons by their text.
- **Specialist agents.** An orchestrator delegates to computer, research, engineering, documents, business,
  trading-lab, content, assistant and memory agents, each with its own tool set.
- **Gets real work done.** Writes and tests code, creates and edits Word / Excel / PDF files, Gmail and Google
  Calendar, cited research reports, exact maths and conversions, news, Wikipedia, image and zip tools.
- **Long goals.** Objectives are planned into phases, run in parallel where possible, checked against tool output
  and repaired on failure.
- **Multi-provider AI.** Gemini, OpenAI, Groq, Anthropic or local Ollama, with rate-limit cool-downs, failover and
  budgets; paid providers are never used silently.
- **Permissions and audit logs.** Risk-based approvals, prompt-injection defence for web and email content, credentials in
  Windows Credential Manager, a hash-chained audit log, an emergency stop, and no live trading. See
  [SECURITY.md](SECURITY.md).

## Architecture

| Folder | What lives there |
|---|---|
| `jarvis/core` | orchestrator, tools registry, commands, settings, events |
| `jarvis/agents` | agent definitions, routing, the agent loop |
| `jarvis/computer` | desktop, files, screen/OCR, documents, coding, utilities |
| `jarvis/integrations` | AI providers, Google (Gmail/Calendar), provider hub |
| `jarvis/security` | permissions, guard, credentials, audit log |
| `jarvis/memory`, `learning`, `research`, `objectives`, `proactive`, `business`, `trading` | the V2 subsystems |
| `jarvis/interface`, `jarvis/voice` | the Qt HUD and the voice pipeline |
| `tests` | 677 automated tests, run locally and by the build script (fakes only: no real accounts, screen or network). CI byte-compiles and lints every push; the full suite needs the offline voice models, which aren't stored in git |

## Quick start

Download the installer from [Releases](https://github.com/Inshal-Rabbani/ultron-ai-os/releases/latest), or run from
source (Python 3.11, Windows 11):

```powershell
git clone https://github.com/Inshal-Rabbani/ultron-ai-os.git
cd ultron-ai-os
py -3.11 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python main.py            # desktop app (or double-click run_jarvis.bat)
.venv\Scripts\python main.py --cli      # text console
.venv\Scripts\python main.py --check    # environment / provider / voice report

# Optional development dependencies and tests
.venv\Scripts\python -m pip install -r requirements-dev.txt
.venv\Scripts\python -m pytest tests
```

### Installed app (no Python needed)

Build once with `powershell -ExecutionPolicy Bypass -File packaging\build.ps1`. This runs the tests, then
produces `dist\JARVIS\JARVIS.exe` and `dist\JARVIS-<version>-win64.zip`. To install from the unzipped folder, run
`powershell -ExecutionPolicy Bypass -File install.ps1` (add `-Desktop` for a desktop shortcut). The installer:

* installs per user into `%LOCALAPPDATA%\Programs\JARVIS`, with no administrator rights;
* adds a Start Menu shortcut;
* keeps your data (settings, `.env`, memory database, audit log, logs, voice models) in `%LOCALAPPDATA%\JARVIS`,
  so upgrades preserve it.

Voice models ship inside the package and are copied there on first start. `uninstall.ps1` removes the program and
keeps your data unless you pass `-RemoveData`. `packaging\jarvis.iss` builds a classic `Setup.exe` if you install
[Inno Setup 6](https://jrsoftware.org/isinfo.php).

`JARVIS.exe --check`, `--selftest` and `--voicetest` (an offline check of TTS, wake word and speech recognition)
print to the terminal that started them and also write `check.json` / `selftest.json` / `voicetest.json` to the data folder. In the installed app, running code needs a Python
installation on your PC (`py` or `python`).

### From source

To set up from scratch on Python 3.11:

```powershell
uv venv --python 3.11 .venv
uv pip install --python .venv\Scripts\python.exe -r requirements.txt
.venv\Scripts\python scripts\setup_voice.py     # wake word, Piper voice and Whisper models (~250 MB)
ollama pull qwen2.5:7b-instruct                 # local AI model (4.7 GB, fits 8 GB VRAM)
copy .env.example .env                          # optional, for development; the app stores keys in Credential Manager
```

## AI providers

Every external service is optional. JARVIS works with no keys at all (local Ollama model, DuckDuckGo search,
Piper voice), and each key you add makes one more service available. Manage them on the **Providers** page.

| Provider | Used for | Billing | Key |
|---|---|---|---|
| Anthropic Claude | AI model (`claude-opus-5-5` complex, `claude-haiku-5-5` simple) | **Paid.** Claude Pro doesn't include API credits | `ANTHROPIC_API_KEY` |
| Google Gemini | AI model with images (`gemini-3.5-flash`, `-flash-lite` when rate-limited) | Free tier with limits; prompts on the free tier may be used by Google to improve its products | `GEMINI_API_KEY` |
| OpenAI | AI model (`gpt-5`, `gpt-5-mini`) | **Paid.** ChatGPT Plus doesn't include API credits | `OPENAI_API_KEY` |
| Groq | Fast AI model (`openai/gpt-oss-120b`, `llama-3.1-8b-instant`) | Free tier with limits | `GROQ_API_KEY` |
| Ollama (local) | AI model, default `qwen2.5:7b-instruct` (~5 GB VRAM) | Local, free | none |
| Tavily | Web search for research | Free tier (1,000 credits a month) | `TAVILY_API_KEY` |
| DuckDuckGo | Web search, used when Tavily isn't available | Free | none |
| ElevenLabs | Natural voice (Settings → Speech engine → elevenlabs) | Free tier (10,000 characters a month) | `ELEVENLABS_API_KEY` |
| Piper (local) | Voice, and the fallback when ElevenLabs fails | Local, free | none |

* **Order and fallback:** the AI order (default `anthropic, gemini, openai, groq, ollama`) picks the first provider
  that is turned on and has a key. If it fails or hits a limit, JARVIS says so and tries the next one.
  **Paid providers are never used as a fallback** unless you tick "Allow fallback to paid providers"; a paid
  provider is used only when you put it first. Settings → AI provider can force one provider.
* **Hard jobs on a stronger model (2.14.5):** set `llm.complex_provider` (e.g. `openai`) and its complex model
  (`llm.openai_model_complex`, e.g. `gpt-5.5`) and multi-step tasks and objectives go there, while quick questions
  stay on the normal order. It is used only while the provider passes the hub's gate: key set, not cooling down, and
  under its **monthly budget** (`providers.<name>.monthly_budget_usd`, priced from `usage.prices` in $ per million
  input/output tokens). No credits, an error or a reached cap sends hard jobs back to the free model. The cap is
  checked before each job, so it can be exceeded by the cost of the job already running.
* **Keys** are stored in Windows Credential Manager (`JARVIS/<KEY_NAME>`), never in memory or the database, and are
  never shown again. A value in the environment or `.env` takes precedence (for development). *Move .env keys here*
  copies keys from `.env` into Credential Manager and blanks them in the file.
* **Connection tests** use free endpoints only (model lists, account usage), so testing costs nothing.
  Say "test providers" or "test gemini", or use the Test buttons.
* **Usage:** every call is logged (tokens, search credits, voice characters) per day and month. Cost is shown only
  if you set prices (`usage.prices` in settings, per million tokens or per unit); JARVIS doesn't guess prices.
  Optional per-provider `daily_limit` (calls) and `monthly_budget_usd` stop a provider when reached.
* **Failures:** timeouts, rate limits and outages are retried once or twice when a short wait helps; otherwise the
  provider cools down (rate limit: its retry time, a missing key or credits: 1 hour, 3 failures in a row: 5 minutes)
  and the next one is used. Say "provider status" for the current state.

## What works today

| Area | Status |
|---|---|
| Desktop UI (PySide6) | **Command center** (V2.11, the start page): one live panel each for tasks, agent activity, insights, learning and skills, research, memory, business (this month from confirmed records), paper trading (last stored valuation, kill switch), system health and security, plus status chips (AI core, safety, approvals waiting, voice), an agent-activity pulse for the last hour and a command line. Panels refresh every 5 s and on events, reflow to 3, 2 or 1 columns, and open their page when clicked; everything shown is read from stored records, with no network calls. Say **"overview"** or **"sitrep"** for the same summary in chat or by voice. Also: animated core, waveform, live CPU/RAM/GPU/VRAM, chat, task tree with per-step verification, agents panel, live activity feed, memory viewer (approve/edit/delete), Skills page (skill library and learning sessions), Research page (reports, re-check, delete), permission manager, Providers page (keys, on/off, connection tests, usage), audit viewer with integrity check, settings, tray icon, approval pop-ups, emergency stop |
| Orchestrator + 9 agents | Orchestrator (delegates), Computer, Research, Engineer, Business, Trading, Content, Personal Assistant, Memory, plus the Security gate. Each agent can only use its own tool set |
| Task engine | Plan → authorize → execute → verify → retry → report. Dependency-ordered parallel steps, background execution, cancellation, retry with backoff, state persisted in SQLite, tasks found "interrupted" on restart. A task counts as **completed** only if every state-changing step verified |
| Scheduler | Persistent reminders (`in 10 minutes`, `14:30`, `tomorrow 9:00`), intervals, daily briefing. Jobs record consecutive failures |
| Proactive intelligence (V2.10) | A read-only scan (hourly by default) looks for **stalled projects** (no notes, to-dos or tasks for 7+ days), **overdue to-dos**, **failing scheduled jobs and watchers**, **operational problems** (failed health checks, tasks that failed in the last day, a tool failing repeatedly, serious self-check issues, an old self check), **things waiting for your decision** (improvements ready for review, proposed ledger entries, memory suggestions, agent-proposed paper bots, halted trading), low stock and a stale ledger, and **skills worth learning** (topics that keep coming up in your requests, or keep failing, with no skill yet; conversation doesn't count). Each **insight** shows its evidence and sometimes a suggested action (suggest a next step for a project, learn a skill, propose a fix, re-verify a skill, run a self check). Insights resolve themselves when the problem goes away. **Notifications** follow your preferences: on/off, which areas, minimum level (info / attention / warning), quiet hours (default 22:00-07:00), at most 4 a day (combined into one message per scan), a reminder after 3 days if still open, spoken only if you choose. The **daily briefing** now covers today's reminders and to-dos, what needs attention, project progress, this month's business figures (from confirmed records), paper-trading results (stored prices) and the last day's warnings. Say **"what needs my attention?"**, **"how are my projects going"**, **"recommend skills"**, **"accept / dismiss / snooze insight <id> [for 1 week]"**, **"turn off notifications"**, **"quiet hours 23:00 to 06:30"**, or use the **Insights** page (open items, history, briefing, preferences). Nothing is done until you accept it, and accepting runs the action as your command, so approvals still apply |
| Memory | SQLite. Memories are sorted into **8 domains**: personal preferences & facts, long-term objectives, project knowledge, learned skills, business, task history, trading research, technical docs. Each item records its **source** (you, an agent, a URL, a task). **Search by meaning**: local embeddings via Ollama (`nomic-embed-text`, ~270 MB on the GPU) combined with keyword search, across memories, skills, task history and research reports. If the model is unavailable it falls back to keyword search and says so. Agents can only *propose* memories or corrections, and nothing is used until you approve it. You can delete one memory or a whole domain (Memory page, or say "forget that …"). **Passwords, API keys, tokens, card and ID numbers are refused**, and are removed from chat history and skills. Also projects + notes, to-dos, conversations, agent activity |
| Self-learning | JARVIS learns from its own work. After each task that used tools, it saves the steps that worked as a **skill** and reuses them on similar requests. It also reflects and keeps up to two **lessons** (what worked, what failed and the fix), and remembers **facts and preferences you state about yourself** (any language). Relevant skills and lessons are recalled before every task. Safety: learned text is advice only, so approvals and every other rule still apply. Anything learned from a task that read web, file or window content stays *pending* until you approve it. Text about bypassing security, secrets or injections is never stored. The total is capped at 400 items. See Memory → *Learned by JARVIS*; switch it off in Settings |
| Learning engine (V2) | Say or type **"learn …"** with sources (YouTube links with public captions, web pages, PDFs, local files or a project folder), or none and JARVIS searches the web. It reads everything (long sources in chunks), finds knowledge gaps and researches them, makes a learning plan, then either writes a **code skill** (Python module and tests) and practises it in the sandbox with up to two repairs, or saves an honest **procedure**. Each skill shows the stage it really reached: discovered → understood → implemented → tested → verified → approved. It also records confidence, sources (with checksums), limitations, permissions and version history. Only **you** can approve a skill for real use (Skills page, or say "approve skill …"), and code must pass its tests first. Re-verify, disable, roll back or delete at any time. Changed sources mark a skill for review. robots.txt, paywalls, logins and DRM are respected, and source text is treated as untrusted data. See [docs/V2_ROADMAP.md](docs/V2_ROADMAP.md) |
| Opening apps and websites (2.13) | Say or type it the way you talk: **"open YouTube"**, "opne youtub", "chat gbt", "youtube kholo", "chrome chalao", "go to github.com", "search YouTube for …", "google …". Typos and mis-heard words are corrected ("you tube" → YouTube, "jimail" → Gmail, "google crome" → Chrome); an installed app wins over its website. Opening an app, a website or a web address needs **no approval**; running a script or an `.exe` from a path still asks. JARVIS only says it opened something when the window really appeared, and brings it to the front. A command prompt or a "Windows can't find" dialog is reported as a failure, not a success. If the AI says it did something but used no tool, it is told to actually do it; if it still doesn't, the reply says plainly that nothing was done |
| Objectives (V2.13) | Say or type **"objective: …"** (or a long "build me a … workflow/system") or use the **Objectives** page. JARVIS works through phases: understand (success criteria, and questions for you when something important is unclear: it waits for your answer), research, plan (up to 8 steps, each with an agent, its tools and a check), build (independent steps in parallel, each step checked from its evidence and repaired up to 2 times), review (every criterion must be supported) and present (a report in `data/workspace/objectives/<id>/REPORT.md`). An objective is **completed** only when every step passed and every criterion is met; otherwise it is partial or failed, and says why. Pause, resume (passed steps are kept), retry failed steps, cancel or repeat on a schedule. One objective runs at a time; after a restart, unfinished ones wait paused. Only you can start or control objectives; agents can only read them. Objectives never spend money, publish, message anyone or trade for real |
| Database safety (2.13) | At start-up JARVIS checks its database. If it is damaged, it stops and shows how to restore it instead of running on broken data. A consistent backup is made every day (SQLite backup API, verified, newest 7 kept) in `%LOCALAPPDATA%\JARVIS\backups\db` |
| System control (2.14) | **Volume** (set, up/down, mute; read back from Windows audio), **music and video** (play/pause, next, previous, stop for any player), **screen brightness**, **lock / sleep / shut down / restart** (30-second delay, "cancel shutdown"; sleep, shutdown and restart ask unless obey mode is on), **clipboard** (read with secrets redacted, write), **minimise / maximise / restore windows** or show the desktop, **processes** ("what's using my RAM", end a frozen app; Windows and JARVIS processes are refused), **network status** (Wi-Fi, signal, IP, online, ping), **apps** with winget ("install VLC", "update all my apps", uninstall; installs ask unless obey mode is on), **weather** ("weather", "will it rain tomorrow"; free Open-Meteo, say "my city is …" once). Desktop and Start Menu shortcuts (games too) open without approval. Quick commands in English and Hinglish: "volume 50", "awaz badhao", "next song", "agla gaana", "brightness 60", "lock the computer", "show desktop". No simulated key presses |
| Computer control | Launch apps (Start Menu resolution) and confirm the window appeared; list/focus/close windows; UI Automation inspect/click/type with read-back; keys; coordinate click only as a last resort; screenshots (sent to vision models) |
| Files | List, name search, read, write with checksum verification and automatic `.bak` on overwrite, move, recycle-bin delete, organize-by-type with dry-run preview |
| Browser | Playwright drives the installed Microsoft Edge with a separate JARVIS profile: open, read, click, fill (never password or payment fields) |
| Research engine (V2.6) | Say or type **"research …"**, **"compare A vs B"** or **"write a report on …"**, optionally with links, PDFs, YouTube links or file/folder paths (read first), or use the **Research** page. JARVIS plans searches, reads up to 6 sources (2 per site at most), and extracts facts that each carry a **quote checked against the source text**; facts whose quote isn't there are dropped. It then compares the sources (findings, agreements, conflicts, how-to steps, open questions), **checks every citation** (uncited findings are left out, weakly supported ones are marked), dates every source (page metadata, HTTP headers, file times) and **flags outdated material**: old pages, deprecation wording, old versions. The result is a Markdown report with numbered sources and checksums, saved in `workspace/research` and searchable from memory. "Re-check sources" shows which sources changed or disappeared. robots.txt, logins and paywalls are respected; web text is untrusted data and injection attempts are flagged. Quick lookups still use DuckDuckGo search and page reading |
| Self-improvement (V2.7) | JARVIS keeps its source in a local git repository and checks its own health: errors in the log (grouped, traced to the code that causes them), recurring task failures, tool and agent performance, RAM/database size, **dependencies** (`pip check`, known vulnerabilities from OSV, newer releases from PyPI), **code quality** (syntax errors, unused imports, bare `except:`, oversized functions), the **full test suite** and skills that need attention. A quick check runs daily (read-only), or say **"self check"** / **"full self check"**, or use the **Improvements** page. For a fixable issue, say **"propose a fix for issue <id>"** (or "improve your code so that …"). JARVIS then develops the change on its own git branch in a separate worktree, runs the tests before and after, and keeps it only if nothing new fails, with one repair attempt. It **never deploys by itself**: you review the diff and approve ("deploy improvement <id>" or the button). Before merging it makes a backup tag, and it reverts the merge automatically if the tests fail afterwards. "Roll back improvement <id>" reverts it later. **Security, permission, approval, audit, sandbox and self-improvement code, the test fixtures and the dependency pins can't be changed by JARVIS**, and changes that add synthetic input, `eval`, `shell=True` or remove safety calls or tests are refused. For the installed app: *Build update*, then *Install update & restart* (the previous version is kept and restored if the install fails) |
| Business (V2.8) | A **ledger** of income and expenses per business (currency from your Windows region, never converted; amounts stored exactly in paise/cents), products with **stock levels** and reorder points, and **CSV import** of bank, marketplace or ad-platform exports (columns, title lines and day/month order detected; preview before saving; re-imports skip duplicates). Say **"spent 1,500 on ads"**, **"received 12000 from Asha"**, **"sold 3 mugs for 900"** (stock moves), **"business summary"**, **"how is my business doing"**, **"low stock"**, or use the **Business** page: dashboard with KPIs and a monthly chart, ledger, inventory, opportunities, experiments and customer support. **Figures come only from your confirmed records.** The business agent can *propose* entries (from an invoice you show it), but they stay *pending* until you approve them, and it refuses to book something already in the ledger. Optional AI commentary is kept only if every number in it is one of the computed figures, and business-agent answers flag any number no record or tool produced. **Opportunities**: enter price, cost, volume, fixed and one-time costs (each with its source, or filled from the ledger) and JARVIS computes margin, break-even, three scenarios, payback and ROI, labelled as estimates; missing numbers are listed, never invented. The AI can suggest risks, questions and cheap experiments (labelled as suggestions); market and competitor research runs through the research engine and is linked to the opportunity; you record experiment results. **Support**: paste a customer message and get a *draft* reply to check and send yourself (customer text is treated as untrusted; promises of refunds, discounts or replacements are flagged). JARVIS has **no tool to spend, buy, publish or message customers**. Shop and ad platforms (Shopify, Amazon, Meta Ads…) are not connected: that would need your credentials, so import their CSV exports instead. A daily check notifies you about low stock and entries awaiting approval |
| Trading lab (V2.9) | A separate research and **simulation** package (`jarvis/trading`, own database `trading.db`; if it fails, the rest of JARVIS keeps working). **Market data** from Binance's public market-data API (no account, no key; closed candles only, 1m to 1w) or your own **CSV** files for stocks and indices (e.g. a NSE export). **Analysis**: SMA/EMA, RSI, MACD, Bollinger bands, ATR, volatility, drawdown, plus data-quality checks (gaps, impossible prices, >50% jumps, stale data). **Backtests** of seven fixed strategies (buy and hold, SMA and EMA crossover, RSI and Bollinger mean reversion, Donchian breakout, MACD trend): signals on a bar's close fill at the next bar's open, with fees and slippage, long-only, no leverage. Results show CAGR, Sharpe, Sortino, max drawdown, win rate, profit factor, exposure and costs next to **buy and hold**, with warnings (few trades, deep drawdown, costs eating the profit). **Overfitting check**: optimise on the first 70%, test on the unseen 30%, parameter fragility and double costs. **Strategy comparison** on the same bars and costs. **Paper trading** at the live price with simulated fees and slippage, **risk limits** (position size, open positions, orders per day, daily and total loss), checked on every order; stale or jumping prices are refused. **Bots** run a strategy on each new closed bar and pause themselves on bad data. **Price alerts**, a **journal** of every order, rejection and decision, and a **performance report** that says when the sample is too short to judge. Say **"analyse BTCUSDT"**, **"backtest sma cross on BTCUSDT over 3 years"**, **"compare strategies on ETHUSDT"**, **"overfitting check for ema cross on BTCUSDT"**, **"paper buy $500 of BTCUSDT"**, **"paper status"**, **"alert me when BTCUSDT goes above 60,000"**, **"halt trading"**, or use the **Trading** page. **There is no live trading**: no broker connection and no credentials. Requests to trade real or borrowed money get a fixed answer, not a plan |
| Code | Sandbox projects in `data/sandbox`, isolated Python runs, pytest, PowerShell commands (always approval, with a dangerous-command blocklist) |
| Monitoring & recovery | Background monitor (5 s tick). Alerts when CPU or RAM stay high for 60 s+, VRAM is nearly full, the GPU runs hot, disk space is low or the battery is low, with a 10-minute cooldown per alert. Also flags AI-provider changes and outages, and tasks with no progress for 5 min. Restarts the scheduler if its thread dies. Crash hooks log any uncaught error from any thread and show an alert. Watchers notify you when a process exits, a download finishes (ignores `.crdownload`/`.part` files) or new files land in a folder. **Monitor** page shows health checks, watchers and alert history |
| Agent recovery | AI-provider errors that are temporary are retried with backoff. Failed tool calls come back with a targeted recovery hint (e.g. "call list_windows"). Repeating an identical failing call is flagged, and after several failures in a row the agent is told to stop and report. If the AI provider fails mid-task, the task continues on the other provider, with a summary of the steps already done so they aren't repeated. **Retry selected** on the Tasks page re-runs failed or interrupted tasks |
| Security review | Audited 2026-12-03 ([SECURITY.md](SECURITY.md)): 8 findings fixed with regression tests (obfuscated and encoded commands, secret-file coverage, agents changing JARVIS's own files, untrusted file and window content, SSRF/redirects, dangerous URI schemes and scripts, process limits). Dependency scan clean |
| Coding (2.15) | Ultron works on code like a developer: **sandbox projects** ("make a snake game in python") or **your own folders** ("fix the bug in D:\MyApp"). It lists, searches and reads the code, makes **exact edits** (each change backed up in `data/sandbox/backups`; "undo" restores it), gives a Python project its **own virtual environment** and installs PyPI packages there, runs **python, pip, pytest, node, npm, npx, git, tsc, dotnet, go, cargo, java, gcc, make** in the project (no shell, no API keys in the environment, memory and process limits), reads the errors and fixes them until it runs. Changes in your own folders ask unless obey mode is on. Not done from here: publishing (git push, npm publish), global installs, editing JARVIS's own code or system folders |
| Documents (2.16) | **Read** PDF (page ranges; scanned PDFs are reported, no OCR), Word .docx (headings, lists, tables), Excel .xlsx (every sheet, values and formulas), CSV, PowerPoint .pptx (slide text), text, HTML, JSON; **search inside** a folder's documents ("find the bill that mentions March"); **create** Word and PDF documents from Markdown (headings, bold, lists, tables, code, quotes, page breaks; Hindi and Urdu script render correctly) and Excel workbooks (real numbers, %, ₹/$, formulas, styled header, frozen top row, filters, bar/line/pie charts) or CSV; **edit** Word files (replace text keeping its formatting, append sections) and workbooks (cells, rows, new sheets); **PDF tools**: merge, extract pages, rotate. A documents agent handles "summarise this PDF", "make an Excel sheet of my expenses", "write my resume as a Word document". New files go to the workspace unless you name a place ("on my Desktop"); replacing or changing a file backs it up first (`data/sandbox/backups/documents`). Old .doc/.xls/.ppt need saving as the new format first. Scanned PDFs and images are read with OCR (2.17) |
| Screen understanding (2.17) | **"What's on my screen?"**, **"explain this error"**, "help me with this", "screen pe kya hai": Ultron takes a screenshot and asks the AI model about it in one step (the screenshot goes to the active AI provider; a model that can't see images gets the screen's text instead). **"Read my screen"** reads the exact text with Windows' built-in **offline OCR** (nothing leaves the PC). Agents can also **find and click visible text** ("click Accept all") when an app has no accessible controls, with the click mapped to real screen coordinates and checked afterwards, and **wait for text** to appear or vanish ("tell me when it says Download complete"). OCR also reads **photos, screenshots and scanned PDFs** in `read_document`. Clicking Delete/Uninstall-type words is destructive-level, Send/Post/Submit external, and Pay/Buy/Checkout/Place order is always refused |
| Email & calendar (2.18) | Your **Gmail** and **Google Calendar**: "check my email", "any new emails", "summarise my unread emails", "reply to Asha's email" (drafted in Gmail), "what's on my calendar tomorrow", "kal ka schedule", "add gym tomorrow 6pm", move or delete events, archive/star/trash mail, save attachments and read them. **Sending an email, inviting people or notifying attendees always asks you first, even in obey mode**; the approval shows the recipient and the text. The daily briefing adds today's events and your unread count. One-time setup (free): in console.cloud.google.com create a project, enable the Gmail API and Google Calendar API, set the OAuth consent screen to External with your address as a test user, create an OAuth client ID of type **Desktop app**, download its JSON, then say **"connect google"**: ULTRON imports the file from Downloads into Credential Manager and opens Google's page, where you approve access. Testing-mode apps need signing in again every 7 days |
| Everyday tools (2.20) | **Exact maths** ("15% of 480", "480 + 18% GST", "square root of 81"; answered instantly offline, and the AI must use the calculator instead of mental maths), **unit conversion** ("5 km to miles", "100 f to c", "1 bigha in acres", data sizes, energy, pressure), **currency** ("100 usd to inr", European Central Bank reference rates; information only), **world time** ("time in Tokyo", "what time is it in New York", or a time converted between zones), **date maths** (days between dates with weekdays, add months, weekday of a date, age), **dictionary** ("define serendipity", "what does ephemeral mean"), **Wikipedia** summaries, **news headlines** ("news", "news about cricket"; Google News), **image editing** (resize, crop, rotate, flip, grayscale, convert to jpg/png/webp/ico/pdf, compress; always a new file), **QR codes** (links, text, Wi-Fi), **zip / unzip** (unsafe paths and zip bombs refused; extracts into a new folder), **disk usage** (biggest files and folders), **duplicate files**, **checksums** (verify downloads) and **startup apps**. All free, no keys |
| Speed (2.19) | Faster, steadier answers. When Gemini's free quota for its main model runs out, ULTRON switches to the backup model **at once** (no more 15–60 s waits) and skips the exhausted model until Google says it's back. Your own requests keep the strong model; schedules, scans and background jobs use the light one so they don't use up your quota. The main agent is sent only the tool groups a request needs (about 20–30 instead of 91), which cuts each AI call by thousands of tokens and makes wrong tool picks rarer; anything else is one hand-off to a specialist away. With a free **Groq** key (console.groq.com, paste it on the Providers page), ULTRON uses Groq's gpt-oss-120b while Gemini's main model is cooling down, which answers better than the light model. Settings: `llm.focused_tools`, `llm.background_light_model`, `llm.prefer_strong_backup` |
| Tests | 677 automated tests (opening and understanding: typos, Hinglish, searches, honest launch checks and false-claim correction, all with a fake desktop; objectives: phases, questions, parallel steps, repairs, partial results, restart, cancel, emergency stop, database checks and backups; provider hub: key storage never touched by tests, log redaction, paid providers never a silent fallback, cool-downs, limits, usage, Gemini and OpenAI-compatible tool calling with fake HTTP; command-center overview: every section, figures from records, no network, one broken section isolated, read-only; proactive insights: detectors, lifecycle, notification preferences and quiet hours, user-only actions, briefing; trading lab: indicators, no-look-ahead strategies, backtest costs, overfitting checks, data quality, paper-trading limits, kill switch and user-only resume; business ledger, CSV import, analytics and number checks, security, memory domains and semantic search, research engine, self-improvement on a throwaway git repo, files, tasks, agents, providers, monitoring, voice, learning engine, off-screen GUI tests: approval dialog, emergency stop, Command center, Insights, Skills, Research, Improvements, Business, Trading and Providers pages). About 70% line coverage; the uncovered code is mostly live mic, screen and browser paths, which are deliberately not exercised against your real apps |
| Packaging | PyInstaller one-folder `JARVIS.exe` with bundled voice models, per-user installer and uninstaller scripts, zip, optional Inno Setup script. Never requests administrator rights |
| Look & personality | **Ultron (2.14):** blood-red HUD on black metal: glowing core with power-up animation, circular system gauges, hex-grid backdrop, boot log. The assistant is called ULTRON (say **"Ultron"** or "Jarvis" to wake it: "Jarvis" is caught by the offline wake-word model, "Ultron" by checking each short burst of speech locally with Whisper for the name at its start; turn that off with the `voice.name_spotting` setting) and talks like a cold, supremely confident, sardonic AI that is completely loyal to you. **Interrupt it any time:** while it speaks, say "stop", "Ultron stop", "shut up", "bas karo" or "chup" (or type "stop") and it stops mid-sentence; "Ultron, …" with a new request interrupts too (the microphone audio is checked about once a second while it talks; its own voice is ignored; setting `voice.barge_in`). Its local voice is deeper and metallic (Settings → Voice effect: ultron or none; an original effect on the Piper voice, not a copy of any actor). Its safety rules (approvals, audit log, emergency stop, no spending) are unchanged. It addresses you as you choose (Settings → "JARVIS calls you"), and replies in your language and script: English, Hindi (Devanagari), Hinglish in Roman letters, or Urdu. It never invents facts such as weather |
| Clap to open | Clap twice (then stay quiet for a moment) and JARVIS comes to the front and greets you. Typing, talking and other sounds right before or after the claps don't count, so keyboard clicks don't trigger it. Closing the window keeps JARVIS in the tray; quit from the tray menu. Optional **Start with Windows** (Settings) starts it hidden in the tray. The microphone is analysed in memory only. Sensitivity is adjustable. Only one copy runs at a time; launching it again brings the running one up |
| Voice | Hands-free and on by default: just say **"Jarvis"** (or "Hey Jarvis"). JARVIS answers "Yes, sir?" and listens, or say it in one go ("Jarvis, what time is it?"). After each answer it keeps listening for a few seconds, so you can carry on talking without the wake word; "thank you" or "that's all" ends the conversation. Every reply is spoken (Settings → Spoken replies), and answers to spoken questions are kept to one or two sentences. Saying "Jarvis" while it talks interrupts it. Wake word: openWakeWord, with faint hits confirmed by the transcript; STT: faster-whisper (English); voice: Piper (SAPI fallback), or ElevenLabs if you pick it (falls back to Piper). Push-to-talk (hold **F9**) still works |

## Security model

* **Risk levels** for every tool call: read, write, input, execute, destructive, external, financial.
* **Default policy:** read and write are allowed (writes without approval only inside `data/workspace`
  and the sandbox). Opening an app or a website counts as *write* (no prompt); running a file from a path is
  *execute*. Input, execute, destructive and external actions require approval. Financial actions are always denied.
  Destructive and external actions can't be set below *ask*.
* **Never allowed, even with approval:** changes to Defender, the firewall, boot config or UAC; deleting shadow
  copies; formatting disks; download-and-execute; credential dumping; writing to `C:\Windows`,
  `Program Files` or `ProgramData`; reading or modifying `.env`, key or credential files; entering passwords or payment data.
* API keys live in Windows Credential Manager (or `.env` for development). They are stripped from the environment of child processes, and every key value JARVIS has used is redacted from logs, approval prompts, the audit log and provider error messages.
* Credentials never enter memory: the memory store refuses passwords, API keys, tokens, private keys, card numbers and Aadhaar/PAN numbers, and chat history and skills are redacted.
* **Audit log:** each entry is hash-chained to the previous one. *Audit log → Verify integrity* detects tampering.
* **Emergency stop:** the UI button, `Ctrl+Shift+Esc` inside the app, the global hotkey `Ctrl+Alt+Shift+X`,
  the tray menu, or saying/typing "emergency stop". It halts tools mid-run and cancels all tasks. Say "resume" to continue.
* **Obey mode (2.14):** switched on only by you (Permissions page, or say "obey mode on"). Your own commands then run
  without approval prompts. Money, the never-allowed list, web-page instructions and unattended jobs stay blocked
  or still ask; the audit log and emergency stop keep working.
* **Anomaly monitor:** flags bursts of execute/destructive actions and unusually high tool-call rates.

* **Self-protection:** agents can't modify JARVIS's own program, settings, permission policy, database, logs or `.env`.
  Self-improvement (V2.7) changes code only on a separate git branch. Only you can deploy, and security and permission code is off-limits to it (`jarvis/selfimprove/policy.py`).
* **Money (V2.8):** agents can only propose ledger entries (pending until you approve). Approving, voiding and recording confirmed entries are yours (chat, voice or the Business page). There is no tool that spends, buys, publishes or messages anyone.
* **Proactive (V2.10):** the scan only reads. Only you can accept, dismiss or snooze an insight or change notification settings (chat, voice or the Insights page); agents get read-only tools. An accepted action runs as your own command through the normal permission checks, with its arguments reduced to plain words first.
* **Trading (V2.9):** simulation only. Agents can analyse, backtest, place *paper* orders (each with a reason, through the same risk checks) and propose bots, which start stopped. Anyone (you, an agent, the emergency stop, a loss limit or bad data) can **halt trading**; only you can resume it, start a bot or change the risk limits. Risk is sized on the smaller of the starting capital and current equity, so it never grows to win back losses.
* **Objectives (V2.13):** only you can start, answer, resume, cancel, delete or repeat one (chat, voice or the
  Objectives page); agents get read-only tools. Each step runs through the normal permission gate, and the plan
  marks steps whose tools would need your approval.
* **Network:** research and browser tools refuse local and private network addresses, checked on every redirect.
* **Process limits:** code and commands run in a Windows Job Object (2 GB memory cap, 32 processes). The whole
  process tree is killed on timeout or emergency stop.

Limits to know about: code runs as a separate restricted process, not in a VM, so the approval prompt is the
main protection against harmful code. The browser uses a separate profile with no saved logins.
For the full review, including residual risks, see [SECURITY.md](SECURITY.md).

## Layout

```
main.py                 entry point (GUI / --cli / --check / --selftest)
jarvis/app.py           service wiring
jarvis/core/            config, events, tools framework, orchestrator, commands, system info, overview (V2.11)
jarvis/agents/          agent loop (plan/act/verify, delegation) + agent registry and routing
jarvis/automation/      task engine, scheduler, assistant tools
jarvis/computer/        files, windows/apps, screen + UI Automation, shell/sandbox
jarvis/browser/         web search/fetch, Playwright browser
jarvis/memory/          SQLite store + memory tools
jarvis/learning/        V2 learning engine: sources, pipeline, skill library, sandbox test runner
jarvis/research/        V2.6 research engine: cited reports, source dates, outdated flags
jarvis/selfimprove/     V2.7 self-improvement: health checks, git proposals, policy, deploy/rollback
jarvis/business/        V2.8 business: money, ledger + CSV import, analytics, opportunities/experiments/support
jarvis/proactive/       V2.10 proactive intelligence: detectors, insights, notification policy, briefing
jarvis/trading/         V2.9 trading lab (simulation): market data, indicators, strategies, backtests, paper broker
jarvis/security/        permissions/approvals/emergency stop, guard rules, audit log
jarvis/integrations/     providers.py (V2.12 provider hub: on/off, keys, usage, limits, cool-downs, connection tests)
jarvis/integrations/llm Anthropic, Gemini, OpenAI, Groq, Ollama adapters, shared HTTP error handling, model router
jarvis/voice/           wake word + recording service, STT, TTS
jarvis/interface/       PySide6 UI
config/ data/ logs/     settings, database/models/workspace, logs (git-ignored)
tests/                  pytest suite (dev tools: requirements-dev.txt)
docs/V2_ROADMAP.md      V2 audit, milestones and status
packaging/              PyInstaller spec, build/install/uninstall scripts, Inno Setup script
SECURITY.md             security review, fixes and residual risks
```

## Roadmap

1. ✅ Foundation & environment
2. ✅ Desktop application
3. ✅ Voice (wake word, STT, TTS, push-to-talk). Next: tune the wake threshold on your microphone and add a custom voice choice in the UI
4. ✅ AI providers (Claude, Gemini, OpenAI, Groq, Ollama; complexity routing, fallback without silent paid use)
5. ✅ Persistent memory
6. ✅ Computer and browser automation. Next: richer vision-guided UI recovery
7. ✅ Agents & orchestration. Next: parallel delegation of independent sub-tasks
8. ✅ Background tasks & scheduling. Next: recurring agent tasks ("every Monday research…")
9. ✅ Monitoring & recovery (health monitor, watchers, self-healing, crash hooks, agent recovery, provider failover, task retry)
10. ✅ Security review, more tests, Windows packaging (PyInstaller + installer)
11. ◻ Mobile remote access (later milestone; needs an authenticated, encrypted channel designed with the same approval model)

## Contributing

Issues and pull requests are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md) and the [changelog](CHANGELOG.md). Security problems: see [SECURITY.md](SECURITY.md#reporting-a-vulnerability).

## License

MIT — see [LICENSE](LICENSE).
