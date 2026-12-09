"""Roche: a Muse custom connector that keeps a Muse persona resident in Discord.

Two ways to listen, one way to answer:

- gateway mode: a small daemon holds a Discord Gateway (WebSocket) session,
  so the bot shows as online and triggers arrive in real time.
- rest mode: the Muse hook polls the REST API, so the token can stay in
  Muse's credential vault (the bot shows as offline, replies lag ~30 s).

Either way triggers land in a queue file, a Muse hook wakes a worker chat
with them, and the worker answers through ``bin/roche reply``.
"""

__version__ = "0.14.0"
