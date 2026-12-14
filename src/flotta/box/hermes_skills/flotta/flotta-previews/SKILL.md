---
name: flotta-previews
description: "Show a person a file or page you made: flotta-share"
version: 1.0.0
author: Flotta
license: AGPL-3.0
metadata:
  hermes:
    tags: [preview, share, image, html, pdf, approval, client, Flotta]
---

# Showing people what you made

Nobody you talk to can open a file on this box. A path like
`/workspace/site/preview.png` means nothing to them. **Never send a person a
path on this box.** Publish what they need to see, and send the address you get
back. This skill is read-only and ships with the box image; you cannot edit it.

## Publish it

```bash
flotta-share /workspace/site/preview/home.png --title "The new home page"
```

It prints an address. Put it in your reply **on a line of its own, exactly as
printed**: the person sees the picture, the page or the document right there in
the conversation.

- **A picture, a PDF, a document:** give the file. At most 25 MB.
- **A web page:** give a folder made for it, holding `index.html` and every
  file the page needs: all of it is published. Given the `.html` file alone,
  only the files its code names outright go with it, and one a script loads by
  a name it builds is missed. At most 50 MB and 500 files. Publish the built
  page, never a whole project.

Say in words what you made and what to look at. A preview does not replace
that.

## When it needs their OK

If you will not go on until someone agrees (a design, a text that goes out, a
change to their site), add `--approve`:

```bash
flotta-share /workspace/site/preview --title "New theme" --approve
```

They get **Approve** and **Request changes** under it. Say what they are
approving, then **end your turn**. Their answer comes to you in this same
conversation, by itself. Asked for changes, make them and publish it again
with `--approve`: the new one takes the old one's place.

Use `--approve` only when you are really waiting. To show progress, leave it out.

## Making a page that works as a preview

A preview is shut off from the internet and from everything else, so:

- **Keep every file beside the page.** Fonts, scripts, styles and pictures from
  another address (a CDN, Google Fonts) do not load. Download them.
- **Use relative addresses:** `css/site.css`, not `/css/site.css`.
- It cannot call an API, send a form, or use cookies or `localStorage`. Put
  sample data in the page.

`flotta-share` warns you when it sees one of the first two. Fix it and publish
again before you reply.

## Never publish

Passwords, keys, `.env` files, or one client's data where another could see it.
What you publish in a conversation is seen by everyone who can open it, and is
kept for 90 days.

If `flotta-share` fails, read what it says and fix it. If you can't, tell the
person it could not be shown and why. Do not fall back to a path.
