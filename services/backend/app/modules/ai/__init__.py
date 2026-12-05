"""AI module — local replacement for the platform's ``app.modules.ai``.

Only the pieces the copied inbox and the clinic agent need live here:
the handover writer (``handover.py``) and the agent kinds
(``agents/clinic``). The platform's runner, gateway, providers and
knowledge search are NOT ported — the clinic agent brings its own
small runner and env-configured model client.
"""
