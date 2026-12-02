# tieba-grab

ArchiveTeam-style warrior pipeline for [Baidu Tieba](https://tieba.baidu.com/)
(百度贴吧), one of the largest Chinese-language web forums. Companion
seeder: `tieba-items`.

## Scope

Every thread's full post history -- title, forum, author, every top-level
post across every page regardless of length, every post's "楼中楼"
(floor-within-floor) sub-replies, embedded images, thread-level video, and
each distinct post/comment author's avatar -- archived via the site's
real, anonymous, page-numbered **app-client API**, not the web frontend.
See "Why not the web UI" below for why that distinction matters and isn't
a shortcut.

## Why not the web UI

At some point in early-to-mid 2026, `tieba.baidu.com`'s own PC web
frontend replaced page-numbered pagination with infinite-scroll
("瀑布流") even for individual threads. Live Chinese-language user reports
(Stage1st forum, Zhihu, dated April-November 2026) describe the
old-version toggle being *actively removed*, not just deprecated, by that
point. Independently, as of this writing, the main `tieba.baidu.com` web
domain returns a hard WAF/CAPTCHA wall ("百度安全验证", HTTP 403) to every
plain request from this project's own development network, regardless of
path or User-Agent -- confirmed live, the same category of obstacle this
warrior's deviantart.com sibling documents for deviantart.com's own HTML.

Neither of those actually matters here, though: Tieba's official app-client
API (`https://tiebac.baidu.com/c/f/pb/page`) was **never** an
infinite-scroll interface. It has always been a clean, page-numbered
(`pn`) binary protobuf endpoint used by the real Android/iOS apps, and it
is still live, working, and anonymous (no login, no signing) as of this
writing -- confirmed by direct testing, not assumed. This project uses that
API directly, which makes the web frontend's pagination choice irrelevant:
a 1-reply thread and a million-reply thread are both just
`pn=1, 2, 3, ...` until an empty page.

The protobuf schemas this needs are vendored (not reimplemented) from
[aiotieba](https://github.com/Starry-OvO/aiotieba), the actively-maintained
reference client for this protocol (public domain) -- see `tbproto/README.md`
for exactly what was vendored and why.

## Content fragment types

A post's content is a list of typed fragments (confirmed against real
posts, matching aiotieba's own documented enum exactly):

| type(s) | meaning | handling |
|---|---|---|
| 0/9/18/27/40 | text (plain / phone / topic / baike / meme variants) | recorded as text |
| 2/11 | emoji | recorded as a text label |
| 3/20 | image | `origin_src` (full resolution) preferred, falling back to `big_cdn_src`/`cdn_src`; fetched |
| 1 | link | text + URL recorded; URL collected as an outlink |
| 4 | @mention | recorded as text |
| 5 | video (per-fragment) | no playable URL found in testing at the fragment level; thread-level `video_info.video_url` IS fetched when present |
| 10 | voice message | only a `voice_md5` identifier is exposed by this API; **no verified download URL pattern was found**, so the md5 is recorded but the audio is not fetched -- see "Known gaps" |
| 35/36/37 | "Tieba+" card | title/desc recorded, `jump_url` collected as an outlink |
| 34/52 | deprecated poll/tiebaplus | skipped (empty in practice) |

## Pre-2017 posts

Baidu officially announced on 2019-05-13 that posts from before
2017-01-01 were "temporarily" hidden site-wide during a "data system
upgrade." Years of user reports (2019-2020) describe at most a partial
restoration ("最远只恢复到2016年初期", "at most recovered back to early
2016") and no confirmed full fix. **This is not the same as "permanently
unreachable"**, though: live testing for this project found a real,
ordinary 2012-11-07 post (thread id `1970787152`) fully retrievable via
this exact API today. The honest, tested conclusion: some pre-2017 content
is reachable and some genuinely isn't (consistent with other old ids
returning "贴子可能已被删除"), with no reliable way to predict which from
the id alone -- so this project attempts every thread id it is given,
old or new, and records whatever the API actually says, rather than
skipping a range on an unverified assumption.

## Discovery: thread ids are one flat, global, sequential space

Confirmed live: three consecutive thread ids can belong to three
completely unrelated forums, and a very active forum's newest-thread id
matches the literal current date. `tieba-items` sweeps this id space
directly -- see that repo's README for the scale this implies (short
version: on the order of 1.8 billion real threads, estimated from a live
density sample -- not a corpus any single operator finishes quickly,
stated plainly rather than hidden).

## Corpus size: total bytes, not just thread count

A live sample of 15 real existing threads (actual WARC output size
measured, current code -- includes per-comment images and per-user
avatars) averaged ≈172 KB/thread (range: 7.3 KB – 1.1 MB). Times the
≈1.8 billion thread estimate above: **≈317 TB total** -- an
order-of-magnitude figure from a small sample, same as the count estimate
it's built on. See `SUBMISSION.md` §2a for the full methodology.

## What's archived per thread

Every top-level post and "楼中楼" (floor-within-floor) sub-reply, across
every page; every embedded image and external link in both posts and
comments; and each distinct post/comment author's avatar (`User.portrait`
appended to `https://himg.bdimg.com/sys/portrait/item/`), fetched once
per distinct user per thread and deduped against the API's own volatile
per-response `?t=<timestamp>` cache-busting suffix. A comment's own
top-level `author_id` field is never populated by the real API (always
`0`); the real id lives in the nested `author.id` field instead, which is
what this project reads.

The main pagination loop stops on the API's own authoritative
`page.total_page` field (with an empty-post-list backstop), not on any
content-comparison heuristic.

## Known gaps

* **Voice messages**: metadata (md5, duration) recorded; audio bytes not
  fetched (no verified download URL pattern -- see table above).
* **Forum-level metadata** (member count, category) beyond what's embedded
  in a thread's own response is out of scope for this project; Tieba's
  `get_square_forums`-equivalent forum-directory browse API requires a
  logged-in session (`BDUSS`), unlike everything else this project uses.
* No account/login is used or needed anywhere in this pipeline.

## Before you run this: concurrency and IP visibility

ArchiveTeam project channels conventionally state a recommended
concurrency and flag anything an operator should know; this project has no
channel to have stated them in, so: **recommended concurrency: 2** per
warrior instance, pending real-world reports -- not a measured ceiling.
Running this exposes your public IP to `tiebac.baidu.com` and to
ArchiveTeam's tracker/rsync target when reporting progress and uploading --
ordinary server-side connection logging, not something this project adds.

## Setup instructions

### Docker (recommended)

```
docker build -t tieba-grab .
docker run -d --name tieba-grab tieba-grab YOURNICKHERE
```

### Without Docker

```
pip install git+https://github.com/ArchiveTeam/seesaw-kit.git
pip install -r requirements.txt
```

seesaw-kit's own pinned `tornado` dependency and Python 3.10+ hit a real
compatibility wall (`collections.MutableMapping` was removed in 3.10) --
install it yourself before running anything that imports `seesaw`:

```
python3 -c "import sysconfig,shutil; p=sysconfig.get_paths()['purelib']; \
  shutil.copy('_py310_compat.py', p); \
  open(p+'/_py310_compat.pth','w').write('import _py310_compat')"
```

```
run-pipeline --concurrent 2 pipeline.py YOURNICKHERE
```

## Tests

```
pip install warcio zstandard protobuf
python3 tests/test_core.py tests/test_pipeline.py
```

Both fully offline (mocked protobuf responses / stubbed seesaw). Run
`tiebacore.py` directly against the live site to exercise the real network
path:

```
python3 -c "import tiebacore; print(tiebacore.archive_thread(1970787152, '/tmp/out', log=print))"
```

See `SUBMISSION.md` for the full reviewer brief: a corpus-size estimate,
why this project exists now, and end-to-end validation results.

## Other problems

This hasn't gone through ArchiveTeam's review process yet -- there is no
official channel for it. Open an issue here in the meantime.
