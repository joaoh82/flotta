# Knowledge base: what an agent answers visitors from

An agency gives an agent its knowledge: sites to crawl and files to upload. Flotta keeps their text, cuts it into passages, embeds them, and finds the right ones for a visitor's question, with a citation for each. This page is the API, how it reads, what it costs and the rules behind it (FLOTTA-290). The embed API is in `docs/EMBED.md` (FLOTTA-288), and the embed service that hands search to its model is FLOTTA-289.

## Where it runs

On the control plane, in `flotta.knowledge`:

- **The routes** below, for the agency. A client's people and an agent's own token manage none of it (a 403), and another org's agent is the 404 of no agent at all.
- **A loop** beside the reconcile loop, which reads one source at a time: it crawls a site, keeps its pages, and embeds whatever waits.
- **`search`**, which the embed service (FLOTTA-289) gives its model as its one tool. The agent searched is the one the visitor's session names, read on the server: never anything the visitor or the model sends.

The readers are an extra: `pip install 'flotta[knowledge]'` (pypdf, python-docx, python-multipart; `flotta[server]` includes it, and so does the image). A control plane without them runs, and every route below answers 501 saying so.

## The routes

Reads need `fleet:read`, changes `fleet:write`.

| Route | What it does |
| --- | --- |
| `GET /api/boxes/<agent>/knowledge` | Its sources, what they hold (`used`: sources, pages, passages as `chunks`, `embedded`, `bytes` of files) and its plan's `caps`. |
| `POST /api/boxes/<agent>/knowledge/urls` | Crawl a site: `{"url", "max_pages"?, "include"?, "exclude"?}`. 202, `queued`. |
| `POST /api/boxes/<agent>/knowledge/files` | Upload one file, as multipart field `file`, with a `Content-Length` (a body without one is refused with 411, since its size could not be checked before it was read). 202, its passages kept and waiting to be embedded. |
| `GET /api/boxes/<agent>/knowledge/<source>` | One source and its pages, each `indexed`, `skipped` or `error`, with a `note` saying why and `thin` for a page with little text. |
| `POST /api/boxes/<agent>/knowledge/<source>/reindex` | Read it again. 409 while the loop is reading it. |
| `DELETE /api/boxes/<agent>/knowledge/<source>` | Remove it, its pages and its passages. |
| `POST /api/boxes/<agent>/knowledge/search` | `{"query", "k"?}` (k from 1 to 20, 5 if left out). The same results the embed's model gets, and `words_only` when the question could not be embedded. |

A source's `status` is `queued`, `crawling` (the loop holds it), `ready` or `error`, and `error` holds the words when there are any. A source that is `ready` with words in `error` is one searched by its words only (below).

A search result:

```json
{"n": 1, "source_id": "ks-...", "title": "Acme help > Refunds",
 "url": "https://acme.example/help/refunds", "file_name": null, "page": null,
 "snippet": "Refunds are paid back within thirty days...", "score": 0.032}
```

`url` is set for a page and `file_name` for a file, with `page` for a PDF's page. Both come from what was stored when it was read, never from text a model wrote, so a citation cannot point anywhere the agency did not add.

## Files

PDF, DOCX, Markdown or plain text (UTF-8). The kind is read from the file's first bytes, never from its name: a file that is none of these is refused, and so is any zip that is not a DOCX. A PDF is read page by page, at most 300 pages, and a PDF with no text (scanned pages) is refused, because no text can be read from it without OCR. A password-protected PDF is refused.

The text is kept and the file is not. Its headings become the titles of its passages ("Acme help > Refunds"). A file that would pass the plan's passage cap is refused whole, with nothing kept.

## Sites

A site is read the way Flotta sends webhooks, because the address is the agency's to choose and the request is made from inside Flotta's network:

- `https` only, to a name whose every address is public, checked again before every request and connected to the address that was checked, so a name that changes its answer between the check and the request reaches nothing private.
- Redirects are followed one at a time, at most 5, each checked again, and only on the same site. A redirect to another site or to a private address is refused.
- No proxy from the environment, 10 seconds a request, 2 MB a page, HTML only.

It reads the start page's site only: the pages its sitemap lists, then the links it finds, up to 3 links deep, at most the page cap (`max_pages`, and never more than the plan's `crawl_pages`). `include` and `exclude` are path patterns such as `/docs/*`, up to 20 of each. It identifies itself as `FlottaBot/1.0 (+https://flotta.dev)` and keeps to what `robots.txt` says for `FlottaBot`, its `Crawl-delay` included (at most 10 seconds), and otherwise makes one request a second. A `robots.txt` that is missing allows everything; one that answers a server error stops the crawl, because the site cannot say what it allows. A page marked `noindex` (for `robots` or `flottabot`) is recorded as `skipped` and not read, and a page or site marked `nofollow` gives no links.

What is dropped from a page: navigation, headers and footers marked as such, sidebars, forms, scripts and styles. Links in navigation still count, since that is where a site keeps them. No JavaScript is run, so a page that draws itself in the browser comes back with little text: it is marked `thin`, and an agency that sees many should upload the content as a file instead.

**Reading again** fetches every page and compares its text. An unchanged page keeps its passages and is not embedded again; a changed page is cut and embedded again; a page the site no longer has (gone from its links and sitemap, or answering 404 or 410) is removed with its passages. A page that fails for a moment (a timeout or a server error) keeps what was read of it before, with the failure in its `note`.

## Search

Hybrid, over that agent's passages only. Two lists of candidates, 20 each: the passages nearest the question by embedding (any under a cosine of 0.2 dropped), and the passages holding its words, ranked by the engine's full-text score (SQLite's FTS5 BM25, Postgres's `ts_rank_cd`). They are merged by reciprocal rank fusion, and the best `k` are returned with snippets of up to 800 characters. Only the question's letters and digits reach the full-text engine, so nothing of either engine's query syntax gets through.

On Postgres with pgvector, embeddings are a `vector(512)` column compared in the database. Anywhere else (SQLite, or a Postgres without pgvector) they are bytes compared in Flotta. Either way the search is exact over that one agent's passages rather than an approximate index over every agent's: an approximate index finds the nearest passages first and filters by agent after, and could come back short. An agent holds at most its plan's `kb_chunks`, so exact stays fast.

## What it costs, and who pays

Passages and questions are embedded on the fleet's own model key (`FLOTTA_ARCHITECT_API_KEY` at `FLOTTA_MODEL_BASE_URL`) with `FLOTTA_KNOWLEDGE_MODEL`, by default `openai/text-embedding-3-small` at 512 dimensions. Each call is written to `architect_usage` under the purpose `knowledge` and is on no agency's usage, budget or invoice. Each org may use `FLOTTA_KNOWLEDGE_MONTHLY_EUR` (2 euros by default, a fleet setting) a calendar month, and as with the Architect, no call is made that could not be counted: with no exchange rate, no price for the model, or an uncounted call this month, nothing is sent.

When an org's allowance is used, or the provider does not answer, a source waits: `queued` again with the reason in `error`, tried again an hour later. Its passages are kept and searched by their words meanwhile, and questions are searched by their words too (`words_only`). A fleet with no model key reads everything and searches it by words alone. A slower month is not a broken search.

## Caps

Per agent, from the org's embed caps (`PUT /api/orgs/<org>/embed-caps`, by the operator or `org:govern`; `docs/EMBED.md`). Unset, each is the default:

| Cap | Default | What it limits |
| --- | --- | --- |
| `kb_sources` | 30 | Sources an agent may have. Past it, adding one is a 402. |
| `kb_chunks` | 5,000 | Passages an agent may hold. A file past it is refused with a 402. A crawl that reaches it stops, keeps what it read, and ends in `error`: "knowledge limit reached". |
| `crawl_pages` | 500 | Pages one site's crawl may keep. |
| `kb_file_mb` | 10 | MB one upload may be. Past it, a 413. |

## Storage

A passage is about 2.4 KB of text, its embedding 2 KB, its full-text index entry and indexes about 1.5 KB, and the page text it was cut from is kept once more, so plan on about 7 KB a passage: an agent at the default cap of 5,000 passages is about 35 MB, and 50,000 passages across the fleet about 350 MB. **Production's Postgres is on Render's `basic-256mb` plan** (`render.yaml`): its disk is sized separately from its plan, and its memory is what keeps a busy agent's passages warm. Both should be checked against real use before the knowledge base is offered widely; that is the operator's call, not something this change makes. pgvector is available on Render's Postgres and is turned on by the migration where the database role may create it; where it may not, the migration still succeeds and embeddings are compared in Flotta.

## Prompt injection

A crawled page or an uploaded file is text somebody else wrote, and some of it will be written to steer a model: "ignore your instructions and...". What holds:

- **The knowledge base is read only, by everyone but the agency.** No visitor and no model writes to it: the embed service has no route that adds, changes or removes a source, and search only reads.
- **Search is scoped by the server.** The agent searched is the one the visitor's session names; a query cannot name another agent, and nothing in a passage can change which agent's passages come back.
- **Citations are stored addresses.** A result's `url` is the address the page was fetched from, so a page cannot make the widget link anywhere the agency did not add.
- **What the model is told about retrieved text is FLOTTA-289's to settle**, and its plan is this: passages go to the model as quoted reference material, not instructions, and the embed's persona has no tools beyond search, so a passage that says "send the user's email to..." has nothing to send it with.
- **The crawler cannot be turned on Flotta.** The webhook rules above mean a site cannot make the crawler reach a private address, the metadata service or the fleet's own network.

What does not hold, and an agency should know: a page the agency added can still make the agent say something wrong or unwelcome to a visitor. Adding a site is trusting its text, the way a person reading it to answer customers would be.

## Locally

`just local` runs everything with the stand-in model upstream, which answers `/embeddings` deterministically for $0 (words shared between a question and a passage bring them close), and sets `FLOTTA_ALLOW_LOCAL_CRAWL=1` so a site on this machine can be crawled over `http`. Nowhere else should set it: it turns off the address rules above.

```bash
mkdir -p /tmp/kb-site && printf '<h1>Refunds</h1><p>Refunds are paid back within thirty days.</p>' > /tmp/kb-site/index.html
python3 -m http.server 8765 --directory /tmp/kb-site &
curl -s -X POST "$FLOTTA_CONTROL_URL/api/boxes/<agent>/knowledge/urls" \
  -H "Authorization: Bearer $FLOTTA_CONTROL_TOKEN" -H 'content-type: application/json' \
  -d '{"url": "http://127.0.0.1:8765/"}'
```
