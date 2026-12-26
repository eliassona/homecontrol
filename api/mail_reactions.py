"""
Reactions to incoming e-mail (the Verisure notifications).

react() is called by api/mailwatch.py for every NEW message, normally within a few seconds of its arrival. Mail that
is older than max_age_minutes (e.g. arrived while HomeControl was down) is recorded but does not reach this function.

`mail` (dict): uid, received, subject, from, from_addr, to, date, body, message_id, trusted, auth, stale
`ctx`:         ctx.registry  (devices: ctx.registry.get("reolink") ...),
               ctx.automator (rules), ctx.cfg (config.json)

Return a short text describing what was done: it is shown next to the mail on the dashboard.

IMPORTANT for anything physical (sirens, lights ...): check mail["trusted"] first. It is True only when the sender
matches "allowed_senders" in config.json (None while that list is empty, False for other senders).

Nothing is done yet: it only writes the mail to the log. Tell me how HomeControl should react to which mail.
"""

import logging

log = logging.getLogger("mail_reactions")


async def react(mail: dict, ctx) -> str:
    log.info("e-mail: %r from %s (trusted=%s)", mail["subject"], mail["from_addr"], mail["trusted"])
    return ""
