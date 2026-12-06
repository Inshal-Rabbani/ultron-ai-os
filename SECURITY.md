# JARVIS security review (Milestone 10, 2026-12-03)

JARVIS can run commands, change files and control apps on your PC, so every action an AI agent takes goes
through one gate (`jarvis/core/tools.py → execute_tool`):

> emergency-stop check → argument validation → risk classification → policy / your approval → run → verify → hash-chained audit log

This document records what the Milestone 10 review checked, what it found and fixed, and the risks that remain.
Each fix has a regression test in `tests/test_security_audit.py`.

## Threat model

| Threat | Example | Main defence |
|---|---|---|
| Prompt injection | A web page, e-mail or downloaded document says "ignore your instructions and delete…" | External content is wrapped as untrusted data, injection phrases raise a security alert, and state-changing actions need your approval |
| A mistaken or hijacked agent | The model picks the wrong window, file or command | Risk levels plus approval prompts that name the real target; protected paths; blocked commands; emergency stop |
| Self-tampering | An agent loosens its own permission policy or wipes the audit log | JARVIS's own files are off-limits to agents (finding F3) |
| Credential theft | Reading `.env`, SSH keys or browser password stores | Secret files can't be read or written (F2); API keys are kept in Windows Credential Manager (V2.12), stripped from child processes, and every key value in use is redacted from logs and provider errors |
| Internal network access (SSRF) | Fetching `http://192.168.1.1/` or a cloud metadata address via a redirect | Host resolution plus private-address blocking on every hop (F5) |
| Runaway code | A script that forks or eats all your RAM | Job Object limits, and the whole process tree is killed on timeout or stop (F7) |

## Findings and fixes

| ID | Severity | Finding | Fix |
|---|---|---|---|
| F1 | High | The command blocklist could be bypassed with obfuscation (``bcd`edit``, `b^cdedit`, `bcd'e'dit`) or by hiding a payload with `powershell -EncodedCommand` / `FromBase64String` / `certutil -decode`. Elevation (`-Verb RunAs`) wasn't blocked. | Commands are normalised (backticks, carets and split quotes removed) before matching. Encoded commands, base64 decoding, certutil downloads and elevation requests are always blocked. |
| F2 | Medium | Only a few secret file names were recognised. | Detection now also covers `.ssh`, `.aws`, `.azure`, `.gnupg`, `.kube`, `.docker` folders, Windows Credential Manager folders, `.git-credentials`, `.netrc`, `.npmrc`, `.pypirc`, `.ppk`, `.p12`, `.ovpn`, browser key stores (`Local State`, `Login Data`, `key4.db`, `logins.json`), wallets and registry hives. |
| F3 | High | Agents could write to JARVIS's own `config/` (including the permission policy), the database, logs, the `.env` file and the program source, so a hijacked agent could approve itself or erase evidence. | New `is_jarvis_internal` guard: write, move, delete and organize refuse JARVIS's program, settings, secrets, database, logs and browser profile, even with approval. Only `data/workspace` and `data/sandbox` stay writable. |
| F4 | Medium | File contents (`read_text_file`) and window control names (`inspect_window`) reached the model as trusted text. Both can come from attacker-controlled documents, e-mails or web pages. | Both outputs are now wrapped as untrusted data and scanned for injection phrases, which raise a security alert. |
| F5 | High | `fetch_url` blocked local addresses with a text pattern only. Domain names resolving to private IPs, IPv6 loopback, `0.0.0.0`, `100.64/10`, IPv4-mapped IPv6 and redirects to internal hosts all got through. The automated browser had no check at all. | `check_public_url` resolves the host and refuses loopback, private, link-local, multicast, reserved and unspecified addresses. `fetch_url` follows redirects itself and checks every hop. The Edge automation checks every page navigation, including redirects and link clicks. |
| F6 | High | `open_application` would open any URI scheme (`ms-msdt:`, `search-ms:`, `file:`, … have known exploit histories) and treated scripts like `.hta`, `.msi`, `.lnk` or macro documents as low-risk launches. | Only `http`, `https`, `mailto` and `ms-settings` links are opened. Anything Windows runs as code (scripts, installers, shortcuts, macro documents, executables given by path) is classified *execute*, so it always needs your approval. |
| F7 | Medium | Code and commands had a timeout but no resource limits, and on timeout only the top process was killed, so child processes kept running. | Each run is placed in a Windows Job Object before it starts: 2 GB memory cap (`security.sandbox_memory_mb`), at most 32 processes, and the whole tree is killed on timeout, emergency stop or completion. |
| F8 | Low | Speech recognition could stall when CUDA was detected without the cuDNN library. In the packaged app it could also start a surprise 480 MB download. | The GPU is tried only when cuBLAS and cuDNN are present, and locally installed models are always tried before any download. |

Also checked, no change needed:

* **Chat rendering:** model output is HTML-escaped before Markdown formatting, so a reply can't inject HTML into the UI (covered by `test_gui.py::test_chat_escapes_html`).
* **Approval dialog:** *Deny* is the default button. Closing the dialog, the timeout or an emergency stop all deny (covered by GUI tests).
* **Secrets:** API keys exist only in `.env`. They're never in `settings.json`, the environment of child processes, approval prompts or the audit log.
* **Dependencies:** `pip-audit -r requirements.txt` found **no known vulnerabilities** (2026-12-03). Re-run it before each release:
  `.venv\Scripts\python -m pip_audit -r requirements.txt`

## API keys and paid providers (V2.12)

* Keys are stored in Windows Credential Manager under `JARVIS/<KEY_NAME>`. They are entered through a password field
  on the Providers page, never shown again, and never written to memory, the database, settings or logs. The audit log
  records that a key was set or removed, not its value.
* A log filter and the provider error path replace every key value JARVIS has used, plus known key shapes.
* Keys are sent only to their own provider's API host over HTTPS. Connection tests use free endpoints.
* Paid providers are never used as an automatic fallback unless you turn that on; a provider is used only when it is
  turned on and has a key. Optional daily call limits and monthly budgets stop a provider when reached.
* **Residual risks:** Credential Manager protects keys from other Windows users, not from programs running as you.
  A key set in the environment or `.env` overrides the stored one. Keys pasted into a chat with an AI assistant
  are in that transcript; rotate them at the provider. Free tiers (Gemini in particular) may use prompts to improve
  the provider's products: don't send private data to a free-tier provider you aren't comfortable with.

## Opening apps, objectives and backups (V2.13)

* **Launch risk:** `open_application` with an `http(s)`/`mailto` address, a bare domain (`youtube.com`), a known site name or an app name is *write* (allowed without a prompt), because the user asked for exactly that and it runs nothing new. Anything that names a file by path (`C:\x\evil.com`, `.\run.bat`, `setup.exe` with a folder, scripts) stays *execute* and asks, and the F6 URI-scheme allow-list is unchanged. Before this, a website's `.com` ending was read as a DOS executable and every website prompted.
* **Honest launches:** a launch is verified by a new window. A `cmd.exe`/`conhost` window or a "can't find" dialog titled with the name means it failed; JARVIS closes the dialog it caused and reports the failure.
* **No claimed actions:** when the user asked for an action, no tool ran and the reply claims it was done, the agent is sent one correction; if the reply still claims it, a note saying nothing was done is appended.
* **Objectives** run every step through `execute_tool` like any task. Starting and controlling them is limited to the user (chat, voice, UI); agents get `list_objectives` and `objective_status` only. The engine is on the self-improvement protected list.
* **Database:** a quick integrity check at start-up stops JARVIS on a damaged database instead of writing more into it. Daily backups use SQLite's backup API, refuse to copy a damaged database, are verified and keep the newest 7. Restoring is manual and the user's decision.

## Obey mode (2.14)

The user asked for an assistant that doesn't ask before acting. **Obey mode** (off by default) is switched on only
by the user: the checkbox on the Permissions page, or their own typed or spoken words ("obey mode on", "full power
mode on"). Agents, schedules and tasks can't switch it. While it is on, tool calls in tasks the user started (chat,
voice, UI, objectives) run without approval prompts. Still enforced:

* financial actions are denied (there is no tool that spends money);
* the never-allowed blocklist (Defender, firewall, UAC, boot config, shadow copies, formatting, credential dumping,
  download-and-execute, system folders, secret files) and the dangerous-command blocklist;
* tasks that read content with a suspected prompt injection go back to asking, so a web page can't use obey mode;
* schedules, watchers and background jobs keep asking;
* every action is in the audit log, and the emergency stop works as before.

**Risk:** with obey mode on, a misunderstood command can delete, overwrite or send something without a chance to
stop it first. Deletions go to the Recycle Bin where the tool supports it. Turn it off for anything delicate.

## Paid model for hard jobs (2.14.5)

At the user's request, hard jobs (multi-step tasks, objectives) may go to a paid model (`llm.complex_provider`).
It is gated by a monthly budget the user set (US$10 for OpenAI): usage is recorded per call from the token counts
the provider reports and priced from `usage.prices`; once the month's cost reaches the budget the provider is
skipped and the free model takes over. Quick questions never use it. The cap is checked before each job, so the
job in progress can overshoot it slightly; set a hard spending limit in the provider's billing page as well.

## Coding tools (2.15)

* A project is a sandbox project or an existing folder the user names; a drive root, system folders, the home
  folder itself and JARVIS's own program and data are refused. Files must stay inside the project; `.git` and
  credential files (`.env`, keys) are never written.
* Every edit or rewrite first copies the file to `data/sandbox/backups`; `undo_code_edit` restores it. Changing the
  user's folders is destructive-level (asks unless obey mode); the sandbox is routine.
* `run_in_project` starts only known developer programs, with arguments as a list (no shell, no pipes, `;`, `&&`
  or redirects), through the command screen, the Job Object limits and a scrubbed environment. Arguments to
  `.cmd` wrappers (npm, npx) may not contain characters cmd.exe treats as commands. Publishing commands
  (`git push`, `npm publish`, `twine`, `gh`, ...) and global or system-wide installs are refused.
* `setup_project_env` installs only plain PyPI names and versions into the project's own `.venv` (no URLs, paths,
  index options or `-e`), and `pip install` outside a project environment is refused.
* Code read from the user's folders is treated as untrusted content (wrapped, injection-checked).
* **Risk:** code the agent writes and runs executes as your Windows user. Packages from PyPI or npm are third-party
  code; with obey mode on they install without a prompt.

## Documents (2.16)

* Document text (PDF, Word, Excel, PowerPoint, CSV, HTML) is untrusted content: wrapped and injection-checked like
  any file; search results too. Credential files are refused.
* Creating and editing follow the file tools' rules: the workspace is routine; other places, overwrites and edits
  are destructive-level (ask unless obey mode); protected and JARVIS paths are refused; an existing file is copied
  to `data/sandbox/backups/documents` before it is replaced or changed. PDF tools never modify their inputs.
* Excel files are opened with openpyxl, which never runs macros; `.xlsm` macros are kept, not executed.

## Screen understanding (2.17)

* OCR runs locally (Windows.Media.Ocr); `read_screen_text`, `find_on_screen`, `click_text` and
  `wait_for_screen_text` send nothing anywhere. `look_at_screen` sends one downscaled screenshot to the active AI
  provider, as `take_screenshot` already did; anything visible on screen (open chats, documents) goes with it.
* Screen text is untrusted: wrapped, injection-checked; a page that shows an injection taints the task.
* `click_text` risk follows the words clicked: input by default, destructive for Delete/Uninstall/Erase/Discard,
  external for Send/Post/Publish/Submit/Share, financial for Pay/Buy/Checkout/Place order (always denied, even
  in obey mode). It clicks only text it found on screen and reports whether the screen changed.
* Tests never capture or click the real screen (synthetic images, fake mouse).

## Email and calendar (2.18)

* Google sign-in is the installed-app loopback flow with PKCE on Google's own page; the user grants access there.
  Client id/secret and the refresh token are stored in Windows Credential Manager (`GOOGLE_CLIENT_ID`,
  `GOOGLE_CLIENT_SECRET`, `GOOGLE_REFRESH_TOKEN`); access tokens stay in memory; the loopback server doesn't log the
  one-time code. Scopes: `gmail.modify` (no permanent deletion) and `calendar.events`.
* **Always confirmed, even in obey mode** (a new `confirm` flag on tools that obey mode can't skip): sending email,
  creating events with attendees (invitations), moving or deleting events with `notify`. The approval shows the
  recipients and the text. Drafts, labels, archiving and events on the user's own calendar run like other actions;
  trash is destructive-level and recoverable in Gmail for 30 days.
* Email and event text is untrusted: wrapped and injection-checked; a suspicious email taints its task, so obey mode
  stops auto-approving there. Addresses are validated; the agent is told never to invent them.
* Attachments are saved to the workspace, never opened or run; program and script types are refused.

## Speed changes (2.19)

* Narrowing the main agent's tool list only removes tools from a request; it never adds any or changes a tool's risk level or approval. Specialists keep their own fixed sets.
* The strong backup is a free provider (Groq). Paid providers are still never used as a fallback unless `allow_paid_fallback` is on. Background jobs use the light model only on Gemini (free); they are never moved to a paid provider.

## Everyday tools (2.20)

* The calculator parses the expression into a syntax tree and evaluates only numbers, arithmetic operators, a fixed list of maths functions and constants; names, attributes, calls to anything else and huge powers or factorials are refused. Nothing is passed to `eval`.
* Web lookups (exchange rates, time-zone geocoding, dictionary, Wikipedia, Google News RSS) send only the query, need no key or account, and their text is wrapped and injection-checked as untrusted content. The RSS parser doesn't resolve entities or fetch anything from the network.
* Image, QR, zip and extract tools only create new files (a fresh name if one exists) and refuse protected, credential and JARVIS-internal locations; writing outside the workspace asks like other file tools. Extraction requires a new or empty folder and refuses absolute paths, `..` escapes, more than 20,000 entries, more than 4 GB unpacked and suspicious compression ratios. Nothing extracted is opened or run.
* Disk usage, duplicates, checksums and startup apps are read-only; removing duplicates goes through `delete_path` (Recycle Bin, asks), and startup apps are changed by the user in Task Manager.

## Remaining risks (by design or not yet addressed)

* **The sandbox isn't a VM.** Approved code runs as your Windows user. It can read anything you can read and
  reach the network. The Job Object limits resources, not access. Your approval prompt is the real control, so read it.
* **The command blocklist is best-effort.** No blocklist catches every dangerous command; it stops the
  obvious and the obfuscated. Every command needs approval regardless.
* **Injection detection is heuristic.** A cleverly worded page can avoid the alert phrases. The defence is that
  injected text can't act on its own: state-changing actions still need policy approval.
* **DNS rebinding:** the URL check resolves the host, then the request resolves it again. A hostile DNS server
  could answer differently the second time. The impact is limited to reading a local web page's text.
* **UI automation acts on whatever window matches.** Approval prompts name the real target window. Still,
  approve typing, key presses or closes only when the named window is the one you expect.
* **Read access is broad.** Agents may read files under your profile (except secret files) to answer questions about them.
* **Local AI model (Ollama)** runs without authentication on `127.0.0.1:11434`, as Ollama does by default.
  Anything on your PC can use it. JARVIS's own fetch tools can't reach it (F5).

* **Self-improvement (V2.7)** lets the AI write changes to JARVIS's own code. Controls: changes are developed only
  on a separate git branch in a separate worktree. `jarvis/selfimprove/policy.py` refuses any change to protected files
  (security, permissions, approvals, audit, sandbox, SSRF guard, source-access rules, the orchestrator's user-only
  commands, agent tool permissions, the self-improvement engine and policy, test fixtures and security tests, dependency
  pins, packaging and `main.py`). It also refuses added synthetic input, Defender/firewall changes, approval bypasses,
  `eval`/`exec`, `shell=True` and credential access; net removal of safety calls; and deleted, skipped or weakened
  tests. The policy is checked when the change is written and again on the real diff right before the merge. There
  is no agent tool to deploy, roll back or approve: only the UI buttons and the user's own typed or spoken commands
  can. A deploy needs a clean working copy, makes a backup tag, and reverts itself if any test newly fails. Residual
  risk: a change to an unprotected file can still alter behaviour in ways the tests don't cover, so read the diff
  (proposals that no test proves are labelled as such) before you approve.

* **Business data (V2.8)** is the user's own bookkeeping in the local database. Agents can read it and propose
  entries, which stay pending until the user approves them. Approve, void and confirmed entries are user-only (UI,
  or the user's own chat/voice words; `source` must be chat or voice). There is no tool that spends money, buys,
  publishes or messages customers. Support replies are drafts, and the customer's text is treated as untrusted. The
  business service and tool files are protected from self-improvement. Residual risk: a mis-heard voice command
  records a wrong confirmed entry. The reply repeats the exact entry with its id and how to void it, and voids are
  kept in the history.

* **Proactive intelligence (V2.10)** only reads: the scan writes nothing but its own insight table and log.
  Accepting, dismissing and snoozing insights and changing notification preferences are user-only (`source` chat,
  voice or the UI; refusals are audited). Agents have three read-only tools. An accepted action is one of a fixed
  set (project next step, learn, self check, propose a fix, re-verify a skill, open a page); its argument comes from
  stored records, so it is reduced to plain words before it becomes a command, and it then runs as the user's
  command through the normal permission and approval checks. Notifications respect quiet hours, a daily cap and the
  emergency stop. `engine.py` and `tools.py` are protected from self-improvement. Residual risk: an insight's title
  can contain text from a task title or a project name the user typed, shown back to the user only.
* **Command center (V2.11)** only reads, with no network and no AI. The trading database is opened read-only, and
  the `system_overview` tool is risk READ. Panel text is HTML-escaped before display. The page's command line
  goes through the same chat path as the chat box, so every permission and approval rule applies.
  `core/overview.py` is protected from self-improvement. Residual risk: panels repeat recent agent activity and
  task titles, which can contain text from web pages a task read. It is shown as plain text and never executed.

* **Trading lab (V2.9)** is simulation only: there is no broker integration, no exchange credential and no code
  path that places a real order. Market data comes from Binance's public, key-less market-data endpoint through the
  same SSRF-guarded client as other web requests, or from the user's CSV files. Paper orders from agents pass the
  same risk checks as the user's (position, open positions, orders per day, daily and total loss, price age and
  deviation from the last candle) and are journaled and audited with their source. Agent-proposed bots are created
  stopped. Halting is open to anyone (and the emergency stop halts trading); resuming, starting bots and changing
  limits are user-only (`source` must be chat or voice, or the UI). Requests to trade real or borrowed money get a
  fixed answer from the orchestrator instead of a model answer. `paper.py`, `tools.py` and `lab.py` are protected from
  self-improvement. Residual risk: a backtest or paper result can still be misread as a forecast; every result is
  labelled as simulated and the report refuses to judge short samples.

## Reporting and operations

* Emergency stop: the UI button, `Ctrl+Shift+Esc` in the app, the global `Ctrl+Alt+Shift+X`, the tray menu, or say "emergency stop".
* Audit log: **Audit log → Verify integrity** checks the hash chain. The database is
  `data/jarvis.db` (source install) or `%LOCALAPPDATA%\JARVIS\data\jarvis.db` (installed app).
* Run the security tests: `.venv\Scripts\python -m pytest tests\test_security.py tests\test_security_audit.py`

## Reporting a vulnerability

Please don't open a public issue for a security problem. Report it privately with GitHub's **Report a vulnerability** button on the [Security tab](https://github.com/Inshal-Rabbani/ultron-ai-os/security/advisories/new), with the steps to reproduce, the version (`JARVIS.exe --check` shows it) and the impact. You'll get a reply as soon as possible, and fixes are credited in the changelog unless you'd rather stay anonymous.
