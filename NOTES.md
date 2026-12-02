# Internal development notes (not part of the project submission)

Bug/discovery history kept here for future-project lessons, not because a
reviewer or operator of *this* project needs it. See README.md/SUBMISSION.md
for the current, factual state of the project.

## Bugs found and fixed (post-release, cross-project audit)

Found during a cross-project audit prompted by a real pagination bug
gaia-grab (a sibling project) found in its own codebase -- checking every
sibling project for the same classes of mistake:

* **Images embedded in comments ("楼中楼" sub-replies) were never fetched
  at all**, only images in a thread's own top-level posts -- the
  image-fetch/outlink-collection logic was only ever called on a post's
  own `content` fragments, never on a comment's. A comment's own
  link/tiebaplus fragments were similarly never collected as outlinks
  (only "text" fragments were, unlike posts). Fixed by sharing one
  fragment-processing function for both posts and comments.
* **A repeated image url within one thread was silently dropped from the
  WARC entirely on its second occurrence**, with no trace of it at all --
  not merely re-fetched inefficiently, genuinely lost. The original code
  used a bare, thread-local `set()` just to skip a second download, with
  no revisit mechanism and no cross-batch sharing at all. Fixed:
  `fetch_image` now accepts a `seen_images` dict (shared across a whole
  multi-item batch via `pipeline.py`) and writes a proper WARC `revisit`
  record for a real repeat instead.
* **User avatars were never archived at all.** A user's `User.portrait`
  field, appended to `https://himg.bdimg.com/sys/portrait/item/`, is
  their real avatar image url. Fixed to fetch once per distinct user per
  thread, for both post authors and comment authors. Finding this
  surfaced two more real bugs:
  * A comment's own top-level `author_id` field is never populated by
    the real API (confirmed live, always `0`); the real id lives in the
    nested `author.id` field instead. Dedup is keyed on the portrait
    value, not `author_id`, as a result.
  * `User.portrait` carries a volatile `?t=<timestamp>` cache-busting
    suffix that the API changes on every response, even for the very
    same physical user within one thread -- confirmed live, the same
    real user's avatar was fetched 3 separate times under 3 different
    portrait+suffix keys in one single-page thread. The image bytes
    behind the url are identical with or without the suffix (confirmed
    live), so it's stripped before being used as a dedup key or as part
    of the fetch url. After the fix, a live rerun of the same thread
    recorded exactly 7 distinct avatars, matching the 7 real distinct
    users, down from 13 redundant fetches beforehand.

General lesson: when adding a new fetch path (avatars), check for
dedup-key stability explicitly -- an API field that looks like a stable
identifier can carry a volatile component (cache-busting query strings
are a common case) that only shows up when you look at more than one
occurrence of the same real-world entity.

Checked and found clean (not a bug): the main pagination loop stops on
the API's own authoritative `page.total_page` field (with an
empty-post-list backstop), not on any content-comparison heuristic --
structurally immune to the self-referential-link class of bug gaia-grab
found in its own HTML-scraped pagination, since this project talks to a
structured protobuf API instead.
