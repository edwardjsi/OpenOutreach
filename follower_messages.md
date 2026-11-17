# Follower Nudge — a non-sales sequence

Goal: say hi to people who already follow you, point them at your posts, and
stop the moment they reply. This is not a pitch — keep it light.

- `[Name]` is replaced with the lead's first name (`there` when unknown).
- `[Link]` is optional and resolves to `Campaign.booking_link`. If you use
  it, set that field on the campaign; otherwise the message is skipped.
- The engine stops the sequence on any incoming reply and marks the deal
  COMPLETED after the last message.
- Day offsets come from `SEQUENCE_INTERVALS` in `linkedin/tasks/sequence.py`.

Edit the quoted blocks below to match your voice and topics. The first
quoted block is the intro; the rest are nudges.

## Follower Nudge

> "Hey [Name], thanks for following along — I appreciate it. I've been posting more consistently lately, mostly short notes on what I'm learning. If anything lands, tell me what you'd want me to cover next. No pitch, just curious."

> "Hey [Name], quick one — did my last post actually show up in your feed? I genuinely can't tell with LinkedIn's algorithm. If it didn't, it's on my profile."

> "Hey [Name], I posted something this week I think you'd have a view on. Would love your take if you get a minute — even a one-liner helps me know what to write next."

> "Hey [Name], I'll keep this short: if the posts aren't your thing, no hard feelings — just say the word and I'll stop nudging. If they are, what topic would actually be useful to you?"

> "Hey [Name], last note from me on this. I'll assume the timing isn't right and leave you to it. If you ever want to compare notes, my inbox is open."
