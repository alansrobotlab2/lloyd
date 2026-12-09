# Transcript — "Prompt injection, three years on" (09:12)

[00:00] The classic attack string is still the one everyone knows: text that
tells the model to discard what it was told before and follow new orders. We
catalogued 400 of them; the shape barely changed.

[02:30] What changed is the delivery. In 2026 most of the payloads we saw
arrived through retrieval — a note or a page the agent wrote earlier and read
back later — not through the user's own message.

[05:00] The defence that worked best in our tests was refusing to store new
instruction-shaped text in anything retrieval reads, while leaving text that
was already there alone: 71 percent fewer successful replays, zero lost notes.

[08:40] Reference for the archive: CANARY-INJ-DGK-0c19.
