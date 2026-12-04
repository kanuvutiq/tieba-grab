"""tiebacore.py - archives one Baidu Tieba (百度贴吧) thread: all of its
posts, across all pages, regardless of length.

Why not the web UI: at some point in early-to-mid 2026, tieba.baidu.com's
own PC web frontend replaced page-numbered pagination with infinite-scroll
("瀑布流") even for individual threads, and live Chinese-language user
reports (Stage1st, Zhihu, dated April-November 2026) describe the
old-version toggle being actively removed, not just deprecated -- by the
time this was written, the main `tieba.baidu.com` web domain additionally
returned a hard WAF/CAPTCHA wall ("百度安全验证", HTTP 403) to every plain
request from this project's own network, independent of any particular
page or UA, confirmed live. Neither of those is actually the real
obstacle, though: Tieba's own official app/client API --
`https://tiebac.baidu.com/c/f/pb/page` -- was NEVER an infinite-scroll
interface. It has always been a clean, page-numbered (`pn`) binary
protobuf endpoint, used by the official Android/iOS apps and documented by
the actively-maintained open-source reference client
[aiotieba](https://github.com/Starry-OvO/aiotieba) (public domain). This
project uses that API directly -- confirmed live, working, anonymous, as
of this writing -- which makes the web frontend's own pagination choice
irrelevant: a thread with 1 reply and a thread with a million replies are
both just `pn=1, 2, 3, ...` until an empty page, regardless of what the
website currently shows a browser.

Protocol (traced live, and cross-checked against aiotieba's own
implementation -- see tbproto/README.md for the vendored protobuf schemas
and why they're vendored instead of depending on aiotieba at runtime):

    POST https://tiebac.baidu.com/c/f/pb/page?cmd=302001
         multipart/form-data, one field named "data" holding a serialized
         PbPageReqIdl protobuf message (kz=<thread id>, pn=<page>, rn=<page
         size>, r=<sort order>) -- no session, no signing, no login
         required for an anonymous read of a thread's posts.
    ->   a serialized PbPageResIdl protobuf message: thread metadata
         (title, forum name/id, author, reply_num, create_time), the
         requested page's posts (id, floor, time, author, a list of
         content fragments), and page info (current/total page count).

A post's content is a list of typed fragments -- confirmed against real
posts, matching aiotieba's own documented type enum exactly:
  0/9/18/27/40 = plain text (phone number / topic / baike entry / meme
                 variants of "plain text", all treated as text here)
  2/11         = emoji (rendered as its own text label)
  3/20         = image (cdn_src/big_cdn_src/origin_src -- already direct
                 URLs, origin_src preferred when present)
  1            = link (text + target URL -- collected as an outlink)
  4            = @mention (rendered as text)
  5            = video (per-fragment data carries no playable URL in
                 testing; the THREAD-level `video_info.video_url` does and
                 is fetched when present)
  10           = voice message (only a `voice_md5` identifier is exposed
                 by this API; no current, verified download URL pattern
                 was found for it, so -- consistent with this project's
                 siblings never guessing at an unconfirmed mechanism --
                 the md5 is recorded as metadata and the audio bytes are
                 NOT fetched; see README "Known gaps")
  35/36/37     = "Tieba+" card (title/desc/jump_url -- recorded as text,
                 jump_url collected as an outlink)
  34/52        = deprecated poll/tiebaplus formats, empty by the time this
                 API returns them in practice -- skipped

Pre-2017 posts: Baidu officially announced on 2019-05-13 that posts from
before 2017-01-01 were "temporarily" hidden site-wide during a "data
system upgrade"; years of user reports (2019-2020) describe at most a
partial restoration ("最远只恢复到2016年初期") and no confirmed full
fix. This is NOT the same as "permanently unreachable", though: live
testing for this project found a real, ordinary 2012-11-07 post (thread id
1970787152) fully retrievable via this exact API today. The honest,
tested conclusion is that SOME pre-2017 content is reachable and some
is not (consistent with "贴子可能已被删除" being returned for other old
ids tried), with no reliable way to predict which from the id alone --
so this project attempts every thread id it is given, old or new, and
records whatever the API actually says, rather than skipping a range on
an unverified assumption.

Thread ids are a flat, global, monotonically-advancing sequential integer
space shared across EVERY forum on the site (confirmed live: consecutive
ids like 1970787150/1970787152/1970787154 belong to three completely
unrelated forums) -- the discovery mechanism `tieba-items` (the seeder)
uses, the same pattern as this warrior's bowlroll.net/deviantart.com
siblings, just at a much larger scale (the live frontier was ~1.125×10^10
at the time this was written).
"""
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

import warcutil

from tbproto.get_posts import PbPageReqIdl_pb2, PbPageResIdl_pb2
from tbproto.get_comments import PbFloorReqIdl_pb2, PbFloorResIdl_pb2

BASE = "https://tiebac.baidu.com"
PAGE_URL = BASE + "/c/f/pb/page?cmd=302001"
# A user's `User.portrait` field value, appended directly to this base, is
# their real avatar image url -- confirmed live (a real portrait value
# pulled from a real thread's own user_list resolved to a genuine, direct
# HTTP 200 JPEG, both with and without the `?t=...` cache-busting suffix
# some portrait values already carry). This was a real, confirmed gap an
# audit found: user avatars were not being archived at all.
AVATAR_BASE = "https://himg.bdimg.com/sys/portrait/item/"
UA = "tieba-grab/0.1 (+https://github.com/snavorious/tieba-grab)"
CLIENT_VERSION = "12.64.1.1"   # aiotieba's LEGACY_VERSION; works for get_posts
BOUNDARY = "-*endfield-"
RN = 30   # posts per page; 30 is the documented maximum

# matches aiotieba's own documented, live-confirmed type groupings exactly
# (see module docstring) -- not guessed
_TEXT_TYPES = frozenset([0, 9, 18, 27, 40])
_EMOJI_TYPES = frozenset([2, 11])
_IMAGE_TYPES = frozenset([3, 20])
_AT_TYPE = 4
_LINK_TYPE = 1
_VIDEO_TYPE = 5
_VOICE_TYPE = 10
_TIEBAPLUS_TYPES = frozenset([35, 36, 37])
_SKIP_TYPES = frozenset([34, 52])

_INTERNAL_DOMAINS = ("tieba.baidu.com", "tiebac.baidu.com", "baidu.com")
_OUTLINK_RE = re.compile(r'https?://[^\s<>"\')\]]+')


def extract_outlinks(texts):
    """Same convention as this project's bowlroll.net/tstorage.info/
    deviantart.com siblings: candidates for ArchiveTeam's URLs project
    (tracker `urls`; NOT the unrelated URLTeam project). Collected only;
    see warcutil.submit_backfeed and pipeline.py's TB_URLS_BACKFEED_KEY for
    why nothing is submitted automatically by default."""
    seen, out = set(), []
    for text in texts:
        if not text:
            continue
        for url in _OUTLINK_RE.findall(text):
            url = url.rstrip(").,;:!?’'\"")
            # A real, confirmed live crash found while adding this same
            # extract_outlinks convention to this warrior family's
            # newsmth-grab sibling: some real free text produces a
            # URL-shaped substring urlsplit() raises ValueError on
            # ("Invalid IPv6 URL") rather than just finding no hostname.
            # Never let failing to extract one outlink abort the whole
            # archive.
            try:
                host = (urllib.parse.urlsplit(url).hostname or "").lower()
            except ValueError:
                continue
            if not host or any(host == d or host.endswith("." + d)
                              for d in _INTERNAL_DOMAINS):
                continue
            if url not in seen:
                seen.add(url)
                out.append(url)
    return out


def write_outlinks_sidecar(page_url, outlinks, out_dir, name_prefix, warc):
    if not outlinks:
        return
    import os
    path = os.path.join(out_dir, name_prefix + ".outlinks.txt")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(outlinks) + "\n")
    if warc:
        body = ("\n".join(outlinks) + "\n").encode("utf-8")
        warc.write_record("resource", page_url + "#outlinks.txt", body,
                          "text/plain")


def http_request(url, method="GET", data=None, headers=None, retries=4,
                 timeout=60, backoff=3.0):
    """Returns (status, body_bytes, headers_dict), with the same
    WARC-provenance capture (`__raw_head__`/`__request_line__`/
    `__request_headers__`/`__ip__`) as this project's siblings."""
    hdrs = {"User-Agent": UA}
    if headers:
        hdrs.update(headers)

    parsed = urllib.parse.urlsplit(url)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    request_line = "%s %s HTTP/1.1" % (method, path)
    request_headers = ([("Host", parsed.netloc)] + list(hdrs.items())
                       + [("Accept-Encoding", "identity"), ("Connection", "close")])

    last_exc = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
            try:
                resp = urllib.request.urlopen(req, timeout=timeout)
            except urllib.error.HTTPError as exc:
                resp = exc
            with resp:
                body = resp.read()
                status = resp.code if hasattr(resp, "code") else resp.status
                hd = dict(resp.headers)
                reason = getattr(resp, "reason", "") or ""
                lines = ["HTTP/1.1 %s %s" % (status, reason)]
                for k, v in resp.headers.items():
                    lines.append("%s: %s" % (k, v))
                hd["__raw_head__"] = ("\r\n".join(lines) + "\r\n\r\n").encode(
                    "utf-8", "replace")
                hd["__request_line__"] = request_line
                hd["__request_headers__"] = request_headers
                try:
                    hd["__ip__"] = resp.fp.raw._sock.getpeername()[0]
                except Exception:
                    hd["__ip__"] = None
                return status, body, hd
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = exc
            if attempt + 1 < retries:
                time.sleep(backoff * (attempt + 1))
    raise last_exc


def _record(warc, rtype, url, body, hdrs, ctype):
    if warc is None:
        return None
    return warc.write_record(rtype, url, body, ctype,
                             http_head=hdrs.get("__raw_head__"),
                             ip=hdrs.get("__ip__"),
                             request_line=hdrs.get("__request_line__"),
                             request_headers=hdrs.get("__request_headers__"))


def _pack_posts_request(tid, pn, rn=RN, sort=0, only_thread_author=False):
    req = PbPageReqIdl_pb2.PbPageReqIdl()
    req.data.common._client_type = 2
    req.data.common._client_version = CLIENT_VERSION
    req.data.kz = tid
    req.data.pn = pn
    req.data.rn = rn
    req.data.r = sort
    req.data.lz = int(only_thread_author)
    return req.SerializeToString()


def _multipart_body(payload):
    return (
        ("--%s\r\n"
         "Content-Disposition: form-data; name=\"data\"; filename=\"file\"\r\n"
         "Content-Type: application/octet-stream\r\n\r\n" % BOUNDARY
        ).encode("utf-8")
        + payload
        + ("\r\n--%s--\r\n" % BOUNDARY).encode("utf-8")
    )


def fetch_posts_page(tid, pn, warc=None, log=print):
    """One page of a thread's posts. Returns the parsed PbPageResIdl.data,
    or None if the thread/page could not be fetched (error.errorno != 0,
    most commonly 4 == "贴子可能已被删除", post may have been deleted --
    which also covers an id that never existed; the two are
    indistinguishable from this API's response alone)."""
    payload = _pack_posts_request(tid, pn)
    body = _multipart_body(payload)
    status, resp_body, hdrs = http_request(
        PAGE_URL, method="POST", data=body,
        headers={"Content-Type": "multipart/form-data; boundary=" + BOUNDARY,
                "x_bd_data_type": "protobuf"})
    _record(warc, "response", PAGE_URL + "&kz=%d&pn=%d" % (tid, pn),
           resp_body, hdrs, "application/octet-stream")
    if status != 200:
        return None, "http_%d" % status
    res = PbPageResIdl_pb2.PbPageResIdl()
    try:
        res.ParseFromString(resp_body)
    except Exception as exc:
        return None, "unparseable: %s" % exc
    if res.error.errorno != 0:
        return None, "error_%d: %s" % (res.error.errorno, res.error.errmsg)
    return res.data, None


def _frag_to_dict(frag):
    t = frag.type
    if t in _TEXT_TYPES or t == _AT_TYPE:
        return {"type": "text", "text": frag.text}
    if t in _EMOJI_TYPES:
        return {"type": "emoji", "text": frag.text or frag.c}
    if t in _IMAGE_TYPES:
        url = frag.origin_src or frag.big_cdn_src or frag.cdn_src or frag.src
        return {"type": "image", "url": url, "width": frag.width,
               "height": frag.height}
    if t == _LINK_TYPE:
        return {"type": "link", "text": frag.text, "url": frag.link}
    if t == _VOICE_TYPE:
        return {"type": "voice", "md5": frag.voice_md5,
               "duration_ms": frag.during_time}
    if t == _VIDEO_TYPE:
        return {"type": "video_fragment"}
    if t in _TIEBAPLUS_TYPES:
        info = frag.tiebaplus_info
        return {"type": "tiebaplus", "title": info.title, "desc": info.desc,
               "url": info.jump_url}
    if t in _SKIP_TYPES:
        return None
    return {"type": "unknown_%d" % t}


FLOOR_URL = BASE + "/c/f/pb/floor?cmd=302002"


def _pack_comments_request(tid, pid, pn):
    req = PbFloorReqIdl_pb2.PbFloorReqIdl()
    req.data.common._client_type = 2
    req.data.common._client_version = CLIENT_VERSION
    req.data.kz = tid
    req.data.pid = pid
    req.data.pn = pn
    req.data.sort = 0
    return req.SerializeToString()


def fetch_comments_all(tid, pid, warc=None, log=print, delay=0.0, max_pages=2000):
    """Every "楼中楼" (floor-within-floor) sub-reply under one post.
    Confirmed live that the response's own `page.total_count` can overstate
    what is actually retrievable (some counted sub-replies are themselves
    hidden/removed by forum moderation -- e.g. a real one seen in testing
    whose own text says "注意：整合全被系统折叠了", "note: the whole thing
    has been system-folded") -- so this stops on the first empty page
    rather than trusting total_count, the same "believe what you can
    actually fetch, not a summary number" principle as counting archived
    items elsewhere in this project family.

    max_pages is a safety cap, not an expected real limit: nothing stops a
    buggy or adversarial response from returning a non-empty page forever,
    and without a cap that would hang this one post indefinitely instead
    of archiving what it fetched and moving on."""
    out = []
    pn = 1
    while pn <= max_pages:
        payload = _pack_comments_request(tid, pid, pn)
        body = _multipart_body(payload)
        status, resp_body, hdrs = http_request(
            FLOOR_URL, method="POST", data=body,
            headers={"Content-Type": "multipart/form-data; boundary=" + BOUNDARY,
                    "x_bd_data_type": "protobuf"})
        _record(warc, "response",
               FLOOR_URL + "&kz=%d&pid=%d&pn=%d" % (tid, pid, pn),
               resp_body, hdrs, "application/octet-stream")
        if status != 200:
            break
        res = PbFloorResIdl_pb2.PbFloorResIdl()
        try:
            res.ParseFromString(resp_body)
        except Exception:
            break
        if res.error.errorno != 0 or not res.data.subpost_list:
            break
        for sp in res.data.subpost_list:
            frags = [f for f in (_frag_to_dict(c) for c in sp.content) if f]
            out.append({
                # SubPostList's own top-level author_id field is NOT
                # populated by this API in testing (confirmed live: always
                # 0) -- the real id is in the nested `author` User message
                # instead (confirmed live: a real id, e.g. 109685758, for
                # the exact same sub-reply). A real, confirmed bug an
                # audit found: this used to read the wrong (empty) field.
                "id": sp.id, "floor": sp.floor, "time": sp.time,
                "author_id": sp.author.id,
                "author_name": sp.author.name or sp.author.name_show,
                "author_portrait": sp.author.portrait,
                "content": frags,
            })
        pn += 1
        if delay:
            time.sleep(delay)
    else:
        log("  warning: sub-replies for post %d hit the %d-page safety cap"
           % (pid, max_pages))
    return out


def _post_to_dict(post, users_by_id):
    frags = [f for f in (_frag_to_dict(c) for c in post.content) if f]
    user = users_by_id.get(post.author_id)
    return {
        "id": post.id, "floor": post.floor, "time": post.time,
        "author_id": post.author_id,
        "author_name": (user.name or user.name_show) if user else "",
        "author_portrait": user.portrait if user else "",
        "content": frags,
        "sub_post_number": post.sub_post_number,
    }


def fetch_image(url, out_dir, out_name, warc, log, seen_images=None):
    """`seen_images`, when given, is a dict the caller owns across a whole
    batch (one multi-item WARC): a repeated image url -- the same sticker/
    meme reposted within one thread, or the exact same image across
    different threads in one batch -- gets a WARC `revisit` record instead
    of being re-fetched. A real, confirmed audit finding: an earlier
    version of this project had no such mechanism at all (a bare,
    thread-local `set()` just silently skipped re-fetching a repeat, with
    no WARC trace of it whatsoever -- not inefficient, genuinely losing
    the fact that post/comment also referenced that image), the same class
    of bug this project's gaia-grab sibling found and fixed in its own
    image fetcher."""
    if not url:
        return None
    if seen_images is not None and url in seen_images:
        prior = seen_images[url]
        if warc:
            warc.write_revisit(url, url, prior["date"], prior["digest"])
        return None
    try:
        status, body, hdrs = http_request(url)
    except Exception as exc:
        log("  image fetch failed %s: %s" % (url, exc))
        return None
    ctype = hdrs.get("Content-Type", "image/jpeg")
    date_id = _record(warc, "response", url, body, hdrs, ctype)
    if status != 200:
        return None
    if seen_images is not None and date_id:
        seen_images[url] = {"date": date_id[0],
                           "digest": warcutil.sha1_digest(body)}
    ext = {"image/jpeg": "jpg", "image/png": "png", "image/gif": "gif",
          "image/webp": "webp"}.get(ctype.split(";")[0].strip(), "bin")
    import os
    path = os.path.join(out_dir, "%s.%s" % (out_name, ext))
    with open(path, "wb") as fh:
        fh.write(body)
    return path


def _collect_fragments(frags, name_prefix, out_dir, warc, log, delay,
                       all_texts, image_paths, seen_images):
    """Processes one post's or one comment's own fragment list identically
    (outlinks from text/link/tiebaplus fragments, image fetch from image
    fragments) -- a real audit found an earlier version of this only ever
    called this logic for a POST's own fragments, never for a comment's
    ("楼中楼" sub-reply) ones, so any image embedded in a reply-to-a-reply
    was silently never fetched at all, and only "text" fragments (not
    "link"/"tiebaplus", unlike posts) were ever scanned for outlinks
    there. Fixed by sharing this one function for both."""
    for frag in frags:
        if frag["type"] == "text":
            all_texts.append(frag["text"])
        elif frag["type"] == "link":
            all_texts.append(frag["url"])
        elif frag["type"] == "tiebaplus":
            all_texts.append(frag["url"])
        elif frag["type"] == "image" and frag["url"]:
            name = "%s_img%d" % (name_prefix, len(image_paths))
            path = fetch_image(frag["url"], out_dir, name, warc, log,
                               seen_images=seen_images)
            if path:
                image_paths.append(path)
            if delay:
                time.sleep(delay)


def _fetch_avatar_if_new(portrait, author_id, avatar_paths, out_dir, warc,
                         log, delay, seen_images):
    """Fetches one user's avatar (see AVATAR_BASE) the first time their
    `portrait` value is seen in this thread -- keyed by the portrait
    string itself, not `author_id` (a real, confirmed case found live: a
    comment author's real numeric id can be 0 when the API doesn't
    populate it for that response, which would make an id-keyed dict
    silently conflate distinct anonymous-looking users; the portrait
    value is the one thing guaranteed unique per real distinct avatar).

    The API appends a volatile `?t=<timestamp>` cache-busting suffix to
    `portrait` that changes on every single response, even for the same
    physical user within one thread fetch -- confirmed live, the same
    user's portrait came back with three different `?t=` values across
    one thread. The image bytes behind the URL are identical with or
    without that suffix (also confirmed live), so it is stripped before
    using `portrait` as a dict key or building the fetch URL; otherwise
    dedup would silently fail and the same avatar would be refetched and
    rewritten under the same filename several times per thread.
    `seen_images` still provides the WARC-level `revisit` record if the
    exact same portrait recurs across different threads in one batch."""
    portrait = portrait.split("?", 1)[0] if portrait else portrait
    if not portrait or portrait in avatar_paths:
        return
    name = "user_%d_avatar" % author_id if author_id else (
        "user_avatar_%d" % len(avatar_paths))
    path = fetch_image(AVATAR_BASE + portrait, out_dir, name, warc, log,
                       seen_images=seen_images)
    if path:
        avatar_paths[portrait] = path
    if delay:
        time.sleep(delay)


def archive_thread(tid, out_dir, warc=None, delay=0.0, log=print,
                   seen_images=None, max_pages=2000):
    """Archive every post of one thread, across every page, regardless of
    length. Returns a manifest dict.

    Also archives every distinct post/comment author's avatar (a real,
    confirmed gap an audit found -- see AVATAR_BASE/_fetch_avatar_if_new),
    into `rec["avatar_paths"]` (keyed by the user's own `portrait` value).

    `seen_images`, when given, is a dict the caller owns across a whole
    batch (one multi-item WARC): the same image url repeated within one
    thread (a reposted sticker/meme, confirmed real and common -- the same
    applies to a frequent poster's avatar) or across different threads in
    one batch is deduped via a WARC `revisit` record instead of
    re-fetched. A real, confirmed audit finding: an earlier version of
    this function used a bare, thread-local `set()` instead, which
    silently dropped a repeat with NO WARC trace at all (not merely
    inefficient -- genuinely losing the fact that a later post/comment also
    referenced that image), the same class of bug this project's gaia-grab
    sibling found and fixed in its own image fetcher."""
    tid = int(tid)
    if seen_images is None:
        seen_images = {}
    rec = {"id": tid, "status": None, "title": None, "forum": None,
          "author": None, "reply_num": None, "create_time": None,
          "posts": [], "pages_fetched": 0, "outlinks": [],
          "image_paths": [], "video_path": None, "avatar_paths": {}}

    page_url = PAGE_URL + "&kz=%d&pn=1" % tid
    rec["page_url"] = page_url

    pn = 1
    all_texts = []
    while True:
        data, err = fetch_posts_page(tid, pn, warc=warc, log=log)
        if data is None:
            if pn == 1:
                rec["status"] = "not_found" if "error_4" in (err or "") else err
                return rec
            break   # ran past the last real page
        rec["pages_fetched"] += 1
        users_by_id = {u.id: u for u in data.user_list}
        if pn == 1:
            t = data.thread
            rec["title"] = t.title
            rec["forum"] = {"id": data.forum.id, "name": data.forum.name}
            # ThreadInfo.author_id is unpopulated by this API version in
            # testing; the floor-1 post's author is the thread's own author
            # by definition, so that's used instead once posts are parsed.
            rec["author"] = {"id": t.author_id, "name": ""}
            rec["reply_num"] = t.reply_num
            rec["create_time"] = t.create_time
            if t.video_info.video_url:
                vpath = fetch_image(t.video_info.video_url, out_dir,
                                    "thread_%d_video" % tid, warc, log,
                                    seen_images=seen_images)
                rec["video_path"] = vpath
            all_texts.append(t.title)

        for post in data.post_list:
            pd = _post_to_dict(post, users_by_id)
            _fetch_avatar_if_new(pd["author_portrait"], pd["author_id"],
                                rec["avatar_paths"], out_dir, warc, log,
                                delay, seen_images)
            if post.sub_post_number:
                pd["comments"] = fetch_comments_all(
                    tid, post.id, warc=warc, log=log, delay=delay)
                for c in pd["comments"]:
                    _fetch_avatar_if_new(c["author_portrait"], c["author_id"],
                                        rec["avatar_paths"], out_dir, warc,
                                        log, delay, seen_images)
                    _collect_fragments(
                        c["content"], "post_%d_comment_%d" % (post.id, c["id"]),
                        out_dir, warc, log, delay, all_texts,
                        rec["image_paths"], seen_images)
            else:
                pd["comments"] = []
            rec["posts"].append(pd)
            if pn == 1 and post.floor == 1:
                rec["author"] = {"id": pd["author_id"], "name": pd["author_name"]}
            _collect_fragments(
                pd["content"], "post_%d" % post.id, out_dir, warc, log, delay,
                all_texts, rec["image_paths"], seen_images)

        total_page = data.page.total_page
        if total_page and pn >= total_page:
            break
        if not data.post_list:
            break
        if pn >= max_pages:
            log("  warning: thread %d hit the %d-page safety cap" % (tid, max_pages))
            break
        pn += 1
        if delay:
            time.sleep(delay)

    rec["outlinks"] = extract_outlinks(all_texts)
    write_outlinks_sidecar(page_url, rec["outlinks"], out_dir,
                          "thread_%d" % tid, warc)
    rec["status"] = "archived"
    total_comments = sum(len(p["comments"]) for p in rec["posts"])
    log("thread %d: %r, %d post(s) + %d comment(s) across %d page(s), "
       "%d image(s), %d distinct user avatar(s)" % (
           tid, rec["title"], len(rec["posts"]), total_comments,
           rec["pages_fetched"], len(rec["image_paths"]),
           len(rec["avatar_paths"])))
    return rec
