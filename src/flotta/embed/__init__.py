"""An agent on a client's website, with no Flotta sign-in for its visitors (FLOTTA-288).

The agency turns an embed on for one agent; a snippet on the client's site
names the embed's public key; the embed host (flotta-cloud) mints a visitor
session with a held-alone `embed:ticket` token; and the visitor talks to the
agent's public persona. See `docs/EMBED.md`.

- `config`: what an embed may be set to, its sites, its caps, and the helpers
  that never let a raw address be stored.
- `admission`: whether one more visitor turn may run now, and why not.
- `public`: the routes the embed host calls. Mounted on the embed service
  (`flotta.embed.app`), never on the control plane, so a busy client site
  never shares a process with the console.
- `app`: the embed service, which serves those routes and nothing else.

Nothing here imports the control plane: the embed service is its own
deployable and must not pull in the console's routes.
"""
