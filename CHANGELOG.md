# Changelog

All notable changes to ULTRON (Project JARVIS). Versions follow [semantic versioning](https://semver.org/);
dates are release dates.

## [2.20.0] - 2026-12-06
### Added
- Everyday tools (17 new, 154 total): safe calculator, unit and currency conversion, world time, date maths,
  dictionary, Wikipedia, news headlines, image editing, QR codes, zip / unzip with path-traversal and zip-bomb
  checks, disk usage, duplicate finder, file checksums, startup apps.
- Instant offline answers for maths and unit conversions ("15% of 480", "5 km to miles").

## [2.19.0] - 2026-12-06
### Changed
- Responsiveness: a rate-limited Gemini model is skipped at once (cool-down, no retry waits); background jobs use the
  light model; the orchestrator gets only the tool groups a request needs; a strong free backup (Groq gpt-oss) is
  preferred while Gemini cools down.
- Prompt rules: fewer tool rounds, no speculative searching on unclear voice fragments, critical checking of results.

## [2.18.0] - 2026-12-06
### Added
- Gmail and Google Calendar: OAuth sign-in with PKCE (tokens in Credential Manager), read / draft / send mail, labels,
  attachments, events and invitations. Sending always asks, even in obey mode. The briefing adds calendar and unread
  count.

## [2.17.0] - 2026-12-06
### Added
- Screen understanding: offline OCR (read, find, click and wait for screen text), one-step "look at my screen" answers,
  OCR for images and scanned PDFs.

## [2.16.0] - 2026-12-06
### Added
- Documents: read PDF / Word / Excel / PowerPoint / CSV, search inside documents, create Word / PDF / Excel from Markdown
  or rows, edit Word and Excel with backups, PDF merge / extract / rotate, documents agent.

## [2.15.0] - 2026-12-06
### Added
- Coding tools: browse, search and exactly edit code in sandbox projects or the user's folders, backups and undo,
  per-project virtual environments, developer programs without a shell.

## [2.14.x] - 2026-12-06
### Added
- ULTRON personality, name, red HUD theme and voice effect; "Ultron" wake word.
- Obey mode (the user's own commands run without prompts; money, the blocklist, injected content and unattended jobs
  stay protected).
- System control (volume, media, brightness, power, clipboard, windows, processes, network), winget app manager,
  weather, barge-in ("stop" cuts the voice mid-sentence), hard jobs on a stronger model with a monthly budget cap.

## [2.13.0] - 2026-12-06
### Added
- Objectives (long, multi-phase goals), typo-tolerant opening of apps and sites, database backups.

## [2.12.0] - 2026-12-06
### Added
- Providers and credentials: Gemini, OpenAI, Groq, Tavily, ElevenLabs; Windows Credential Manager; usage and budgets.

## [2.7.0 - 2.11.0] - 2026-12-04
### Added
- Self-improvement engine, business intelligence, trading lab (simulation only), proactive insights, command center.

## [1.0.0 - 2.6.0] - 2026-12-03
### Added
- The core: voice pipeline, orchestrator and specialist agents, security gate with audit log and emergency stop,
  approved memory, skills, research reports, packaging and installer.

[2.20.0]: https://github.com/Inshal-Rabbani/ultron-ai-os/releases/tag/v2.20.0
