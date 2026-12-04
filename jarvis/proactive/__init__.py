"""V2.10 proactive intelligence (Module 8).

A periodic, read-only scan turns the state of projects, to-dos, scheduled jobs, watchers, tasks, health checks,
self-improvement proposals, skills, business records and the paper-trading lab into *insights*: each with a
category, a level, the evidence it is based on and, sometimes, a suggested action. Insights are deduplicated by a
stable key, resolve themselves when the condition goes away, and can be dismissed or snoozed by the user.

Notifications follow the user's preferences (``proactive`` settings: on/off, categories, minimum level, quiet
hours, a daily cap, speaking). Nothing is done automatically: a suggested action runs only when the user accepts
it, and then through the normal command path, so every permission and approval rule still applies.
"""
