#!/usr/bin/env python3
"""Unit tests for tiebacore.py (no network needed)."""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir))
import tiebacore
import warcutil
from warcutil import WarcWriter
from tbproto.get_posts import PbPageReqIdl_pb2, PbPageResIdl_pb2
from tbproto.get_comments import PbFloorReqIdl_pb2, PbFloorResIdl_pb2


def _build_page_response(title="Test Thread", fname="testforum", fid=123,
                         posts=None, total_page=1, current_page=1):
    res = PbPageResIdl_pb2.PbPageResIdl()
    res.error.errorno = 0
    res.data.forum.id = fid
    res.data.forum.name = fname
    res.data.thread.title = title
    res.data.thread.reply_num = len(posts or [])
    res.data.thread.create_time = 1600000000
    res.data.page.current_page = current_page
    res.data.page.total_page = total_page
    users = {}
    for p in (posts or []):
        post_proto = res.data.post_list.add()
        post_proto.id = p["id"]
        post_proto.floor = p["floor"]
        post_proto.time = p["time"]
        post_proto.author_id = p["author_id"]
        post_proto.sub_post_number = p.get("sub_post_number", 0)
        for frag in p.get("content", []):
            c = post_proto.content.add()
            c.type = frag["type"]
            if "text" in frag:
                c.text = frag["text"]
            if "link" in frag:
                c.link = frag["link"]
            if "cdn_src" in frag:
                c.cdn_src = frag["cdn_src"]
        users[p["author_id"]] = (p.get("author_name", ""),
                                 p.get("author_portrait", ""))
    for uid, (name, portrait) in users.items():
        u = res.data.user_list.add()
        u.id = uid
        u.name = name
        u.portrait = portrait
    return res.SerializeToString()


def _build_error_response(errorno=4, errmsg="贴子可能已被删除"):
    res = PbPageResIdl_pb2.PbPageResIdl()
    res.error.errorno = errorno
    res.error.errmsg = errmsg
    return res.SerializeToString()


def _fake_response(status, body, extra_headers=None):
    hdrs = {"__raw_head__": b"HTTP/1.1 %d X\r\n\r\n" % status,
           "__request_line__": "POST / HTTP/1.1",
           "__request_headers__": [("Host", "tiebac.baidu.com")],
           "__ip__": "127.0.0.1"}
    if extra_headers:
        hdrs.update(extra_headers)
    return status, body, hdrs


def test_single_page_thread():
    body = _build_page_response(title="Hello", posts=[
        {"id": 1, "floor": 1, "time": 1600000000, "author_id": 10,
         "author_name": "alice", "content": [{"type": 0, "text": "Hello world"}]},
    ])

    def fake_http_request(url, method="GET", data=None, headers=None, **kw):
        return _fake_response(200, body)

    real = tiebacore.http_request
    tiebacore.http_request = fake_http_request
    tmp = tempfile.mkdtemp()
    try:
        rec = tiebacore.archive_thread(42, tmp, warc=None, delay=0, log=lambda *_: None)
    finally:
        tiebacore.http_request = real

    assert rec["status"] == "archived"
    assert rec["title"] == "Hello"
    assert rec["forum"] == {"id": 123, "name": "testforum"}
    assert len(rec["posts"]) == 1
    assert rec["posts"][0]["author_name"] == "alice"
    assert rec["posts"][0]["content"] == [{"type": "text", "text": "Hello world"}]
    assert rec["pages_fetched"] == 1
    print("test_core: archive_thread parses a single-page thread, forum, "
          "and post author via the user_list cross-reference")


def test_multi_page_thread_stops_at_total_page():
    page1 = _build_page_response(posts=[
        {"id": i, "floor": i, "time": 1600000000, "author_id": 1,
         "author_name": "a", "content": [{"type": 0, "text": "p%d" % i}]}
        for i in range(1, 31)
    ], total_page=2, current_page=1)
    page2 = _build_page_response(posts=[
        {"id": 31, "floor": 31, "time": 1600000000, "author_id": 1,
         "author_name": "a", "content": [{"type": 0, "text": "p31"}]},
    ], total_page=2, current_page=2)
    calls = []

    def fake_http_request(url, method="GET", data=None, headers=None, **kw):
        calls.append(1)
        return _fake_response(200, page1 if len(calls) == 1 else page2)

    real = tiebacore.http_request
    tiebacore.http_request = fake_http_request
    try:
        rec = tiebacore.archive_thread(42, tempfile.mkdtemp(), warc=None,
                                       delay=0, log=lambda *_: None)
    finally:
        tiebacore.http_request = real
    assert rec["pages_fetched"] == 2
    assert len(rec["posts"]) == 31
    assert len(calls) == 2   # stopped at total_page, did not request pn=3
    print("test_core: archive_thread pages through a multi-page thread and "
          "stops exactly at total_page, however long the thread is")


def test_archive_thread_stops_at_page_safety_cap_when_total_page_is_unusable():
    """A scaling safety net, not an expected real case: if total_page were
    ever 0/missing and post_list never came back empty, this must still
    terminate instead of hanging the whole thread indefinitely."""
    calls = []

    def fake_http_request(url, method="GET", data=None, headers=None, **kw):
        calls.append(1)
        pn = len(calls)
        page = _build_page_response(posts=[
            {"id": pn, "floor": pn, "time": 1600000000, "author_id": 1,
             "author_name": "a", "content": [{"type": 0, "text": "p%d" % pn}]},
        ], total_page=0, current_page=pn)
        return _fake_response(200, page)

    real = tiebacore.http_request
    tiebacore.http_request = fake_http_request
    try:
        rec = tiebacore.archive_thread(42, tempfile.mkdtemp(), warc=None,
                                       delay=0, log=lambda *_: None,
                                       max_pages=3)
    finally:
        tiebacore.http_request = real
    assert len(calls) == 3
    assert rec["pages_fetched"] == 3
    print("test_core: archive_thread stops at its page safety cap when "
          "total_page is unusable and post_list never comes back empty")


def test_deleted_thread():
    body = _build_error_response()

    def fake_http_request(url, method="GET", data=None, headers=None, **kw):
        return _fake_response(200, body)

    real = tiebacore.http_request
    tiebacore.http_request = fake_http_request
    try:
        rec = tiebacore.archive_thread(999, tempfile.mkdtemp(), warc=None,
                                       delay=0, log=lambda *_: None)
    finally:
        tiebacore.http_request = real
    assert rec["status"] == "not_found"
    print("test_core: archive_thread recognizes error_4 ('贴子可能已被删除') "
          "as a deleted/nonexistent thread")


def test_comments_fetched_for_posts_with_subposts():
    """A post with sub_post_number > 0 gets its "楼中楼" sub-replies fetched
    via a separate /c/f/pb/floor call -- this is what makes reply_num
    actually match top-level-posts + comments, confirmed live."""
    page = _build_page_response(posts=[
        {"id": 1, "floor": 1, "time": 1600000000, "author_id": 1,
         "author_name": "a", "content": [{"type": 0, "text": "op"}],
         "sub_post_number": 2},
    ])

    floor_res = PbFloorResIdl_pb2.PbFloorResIdl()
    floor_res.error.errorno = 0
    sp = floor_res.data.subpost_list.add()
    sp.id = 100
    sp.floor = 1
    sp.time = 1600000001
    sp.author_id = 2
    sp.author.name = "bob"
    c = sp.content.add()
    c.type = 0
    c.text = "a reply"
    floor_body = floor_res.SerializeToString()

    empty_floor_res = PbFloorResIdl_pb2.PbFloorResIdl()
    empty_floor_res.error.errorno = 0
    empty_floor_body = empty_floor_res.SerializeToString()

    calls = []

    def fake_http_request(url, method="GET", data=None, headers=None, **kw):
        calls.append(url)
        if "pb/floor" in url:
            return _fake_response(
                200, floor_body if len(calls) == 2 else empty_floor_body)
        return _fake_response(200, page)

    real = tiebacore.http_request
    tiebacore.http_request = fake_http_request
    try:
        rec = tiebacore.archive_thread(42, tempfile.mkdtemp(), warc=None,
                                       delay=0, log=lambda *_: None)
    finally:
        tiebacore.http_request = real
    assert len(rec["posts"]) == 1
    assert len(rec["posts"][0]["comments"]) == 1
    assert rec["posts"][0]["comments"][0]["author_name"] == "bob"
    assert rec["posts"][0]["comments"][0]["content"] == [
        {"type": "text", "text": "a reply"}]
    print("test_core: archive_thread fetches a post's sub-replies "
          "('楼中楼') via a separate call when sub_post_number > 0")


def test_fetch_comments_all_stops_at_page_safety_cap():
    """A scaling safety net, not an expected real case: if a response ever
    kept returning a non-empty subpost_list forever, this must still
    terminate instead of hanging indefinitely."""
    calls = []

    def fake_http_request(url, method="GET", data=None, headers=None, **kw):
        calls.append(1)
        res = PbFloorResIdl_pb2.PbFloorResIdl()
        res.error.errorno = 0
        sp = res.data.subpost_list.add()
        sp.id = len(calls)
        sp.floor = 1
        sp.time = 1600000000
        sp.author_id = 2
        sp.author.name = "bob"
        c = sp.content.add()
        c.type = 0
        c.text = "reply %d" % len(calls)
        return _fake_response(200, res.SerializeToString())

    real = tiebacore.http_request
    tiebacore.http_request = fake_http_request
    try:
        out = tiebacore.fetch_comments_all(42, 1, warc=None,
                                           log=lambda *_: None, delay=0,
                                           max_pages=3)
    finally:
        tiebacore.http_request = real
    assert len(calls) == 3
    assert len(out) == 3
    print("test_core: fetch_comments_all stops at its page safety cap "
          "instead of looping forever on an always-non-empty response")


def test_comment_images_and_links_get_the_same_treatment_as_post_fragments():
    """A real, confirmed audit finding: an earlier version of this project
    only ever fetched images and collected link/tiebaplus outlinks from a
    POST's own fragments, never from a comment's ("楼中楼" sub-reply) ones
    -- so an image embedded in a reply-to-a-reply was silently never
    archived at all, and a link/tiebaplus card in one never became an
    outlink candidate either. Fixed by sharing one fragment-processing
    function (_collect_fragments) for both."""
    page = _build_page_response(posts=[
        {"id": 1, "floor": 1, "time": 1600000000, "author_id": 1,
         "author_name": "a", "content": [{"type": 0, "text": "op"}],
         "sub_post_number": 1},
    ])

    floor_res = PbFloorResIdl_pb2.PbFloorResIdl()
    floor_res.error.errorno = 0
    sp = floor_res.data.subpost_list.add()
    sp.id = 100
    sp.floor = 1
    sp.time = 1600000001
    sp.author_id = 2
    sp.author.name = "bob"
    c_img = sp.content.add()
    c_img.type = 3
    c_img.cdn_src = "https://imgsrc.baidu.com/comment_image.jpg"
    c_link = sp.content.add()
    c_link.type = 1
    c_link.text = "see this"
    c_link.link = "https://example.com/from-a-comment"
    floor_body = floor_res.SerializeToString()

    empty_floor_res = PbFloorResIdl_pb2.PbFloorResIdl()
    empty_floor_res.error.errorno = 0
    empty_floor_body = empty_floor_res.SerializeToString()

    calls = []

    def fake_http_request(url, method="GET", data=None, headers=None, **kw):
        calls.append(url)
        if "pb/floor" in url:
            return _fake_response(
                200, floor_body if len(calls) == 2 else empty_floor_body)
        if "imgsrc.baidu.com" in url:
            return _fake_response(200, b"\xff\xd8\xff-jpeg-bytes",
                                  {"Content-Type": "image/jpeg"})
        return _fake_response(200, page)

    real = tiebacore.http_request
    tiebacore.http_request = fake_http_request
    tmp = tempfile.mkdtemp()
    try:
        rec = tiebacore.archive_thread(42, tmp, warc=None, delay=0,
                                       log=lambda *_: None)
    finally:
        tiebacore.http_request = real
    assert len(rec["image_paths"]) == 1
    assert rec["image_paths"][0].endswith(".jpg")
    assert "https://example.com/from-a-comment" in rec["outlinks"]
    print("test_core: a comment's own image gets fetched and its own "
          "link gets collected as an outlink, exactly like a post's do")


def test_repeated_image_gets_a_revisit_record_not_silently_dropped():
    """A real, confirmed audit finding: an earlier version of this project
    used a bare, thread-local set() to skip re-fetching a repeated image
    url, with NO WARC record at all for the repeat -- not merely
    inefficient, genuinely losing the fact that a later post also
    referenced that image. seen_images must produce a proper `revisit`
    record instead."""
    page = _build_page_response(posts=[
        {"id": 1, "floor": 1, "time": 1600000000, "author_id": 1,
         "author_name": "a",
         "content": [{"type": 3, "cdn_src": "https://imgsrc.baidu.com/same.jpg"}]},
        {"id": 2, "floor": 2, "time": 1600000000, "author_id": 1,
         "author_name": "a",
         "content": [{"type": 3, "cdn_src": "https://imgsrc.baidu.com/same.jpg"}]},
    ])
    calls = []

    def fake_http_request(url, method="GET", data=None, headers=None, **kw):
        calls.append(url)
        if "imgsrc.baidu.com" in url:
            return _fake_response(200, b"\xff\xd8\xff-jpeg-bytes",
                                  {"Content-Type": "image/jpeg"})
        return _fake_response(200, page)

    real = tiebacore.http_request
    tiebacore.http_request = fake_http_request
    tmp = tempfile.mkdtemp()
    warc_path = os.path.join(tmp, "test.warc.gz")
    warc = WarcWriter(warc_path, compress="gzip")
    try:
        rec = tiebacore.archive_thread(42, tmp, warc=warc, delay=0,
                                       log=lambda *_: None)
    finally:
        tiebacore.http_request = real
        warc.close()
    # Only the FIRST occurrence is a real image fetch; the second must be
    # a revisit, not silently skipped with no trace at all.
    image_fetches = [c for c in calls if "imgsrc.baidu.com" in c]
    assert len(image_fetches) == 1
    assert len(rec["image_paths"]) == 1
    import re as _re
    records = list(warcutil.read_records(warc_path))
    types = [_re.search(r"WARC-Type:\s*(\S+)", r[0]).group(1) for r in records]
    assert types.count("revisit") == 1
    print("test_core: a repeated image url gets a WARC revisit record on "
          "its second occurrence, not silently dropped with no trace")


def test_avatars_fetched_for_post_and_comment_authors_deduped_by_portrait():
    """A real, confirmed gap an audit found: user avatars were not being
    archived at all. A user's `User.portrait` value appended to
    AVATAR_BASE is their real avatar url (confirmed live). Fetched for
    both post authors (via the user_list cross-reference) and comment
    authors (via their own embedded User message) -- a real, separate bug
    this same audit found: a comment's own top-level `author_id` field is
    NOT populated by this API (confirmed live, always 0); the real id is
    in the nested `author.id` instead, which is why dedup here is keyed
    by portrait value, not author_id."""
    page = _build_page_response(posts=[
        {"id": 1, "floor": 1, "time": 1600000000, "author_id": 10,
         "author_name": "alice", "author_portrait": "tb.1.alice",
         "content": [{"type": 0, "text": "op"}], "sub_post_number": 1},
        {"id": 2, "floor": 2, "time": 1600000000, "author_id": 10,
         "author_name": "alice", "author_portrait": "tb.1.alice",
         "content": [{"type": 0, "text": "second post, same author"}]},
    ])

    floor_res = PbFloorResIdl_pb2.PbFloorResIdl()
    floor_res.error.errorno = 0
    sp = floor_res.data.subpost_list.add()
    sp.id = 100
    sp.floor = 1
    sp.time = 1600000001
    # Confirmed-live quirk: the top-level author_id is left at its
    # protobuf default (0) here deliberately, matching the real API.
    sp.author.id = 20
    sp.author.name = "bob"
    sp.author.portrait = "tb.1.bob"
    c = sp.content.add()
    c.type = 0
    c.text = "a reply"
    floor_body = floor_res.SerializeToString()

    empty_floor_res = PbFloorResIdl_pb2.PbFloorResIdl()
    empty_floor_res.error.errorno = 0
    empty_floor_body = empty_floor_res.SerializeToString()

    calls = []
    floor_calls = []

    def fake_http_request(url, method="GET", data=None, headers=None, **kw):
        calls.append(url)
        if "pb/floor" in url:
            floor_calls.append(url)
            return _fake_response(
                200, floor_body if len(floor_calls) == 1 else empty_floor_body)
        if "himg.bdimg.com" in url:
            return _fake_response(200, b"\xff\xd8\xff-avatar-bytes",
                                  {"Content-Type": "image/jpeg"})
        return _fake_response(200, page)

    real = tiebacore.http_request
    tiebacore.http_request = fake_http_request
    tmp = tempfile.mkdtemp()
    try:
        rec = tiebacore.archive_thread(42, tmp, warc=None, delay=0,
                                       log=lambda *_: None)
    finally:
        tiebacore.http_request = real

    assert rec["posts"][0]["comments"][0]["author_id"] == 20
    # alice's avatar fetched once for two posts (deduped), bob's once.
    avatar_calls = [c for c in calls if "himg.bdimg.com" in c]
    assert len(avatar_calls) == 2
    assert set(rec["avatar_paths"].keys()) == {"tb.1.alice", "tb.1.bob"}
    print("test_core: avatars are fetched for both post and comment "
          "authors, deduped by portrait value (not the comment's own "
          "unreliable author_id field)")


def test_avatar_dedup_survives_the_api_s_volatile_cache_busting_suffix():
    """A second real bug this same audit found, via a live end-to-end run:
    `User.portrait` carries a `?t=<timestamp>` suffix that the API changes
    on every single response -- even for the very same physical user
    within one thread -- so naive dedup keyed on the raw portrait string
    re-fetches and re-saves the same avatar several times per thread
    (confirmed live). The image bytes are identical with or without the
    suffix (confirmed live), so it must be stripped before use as a key."""
    page = _build_page_response(posts=[
        {"id": 1, "floor": 1, "time": 1600000000, "author_id": 10,
         "author_name": "alice", "author_portrait": "tb.1.alice?t=111",
         "content": [{"type": 0, "text": "op"}]},
        {"id": 2, "floor": 2, "time": 1600000000, "author_id": 10,
         "author_name": "alice", "author_portrait": "tb.1.alice?t=222",
         "content": [{"type": 0, "text": "second post, same author, "
                      "different cache-busting suffix"}]},
    ])

    calls = []

    def fake_http_request(url, method="GET", data=None, headers=None, **kw):
        calls.append(url)
        if "himg.bdimg.com" in url:
            return _fake_response(200, b"\xff\xd8\xff-avatar-bytes",
                                  {"Content-Type": "image/jpeg"})
        return _fake_response(200, page)

    real = tiebacore.http_request
    tiebacore.http_request = fake_http_request
    tmp = tempfile.mkdtemp()
    try:
        rec = tiebacore.archive_thread(42, tmp, warc=None, delay=0,
                                       log=lambda *_: None)
    finally:
        tiebacore.http_request = real

    avatar_calls = [c for c in calls if "himg.bdimg.com" in c]
    assert len(avatar_calls) == 1
    assert set(rec["avatar_paths"].keys()) == {"tb.1.alice"}
    assert avatar_calls[0].endswith("tb.1.alice")
    print("test_core: avatar dedup strips the API's volatile cache-busting "
          "suffix, so the same user's avatar is only fetched once per "
          "thread even when the API varies the suffix across responses")


def test_extract_outlinks():
    outlinks = tiebacore.extract_outlinks(
        ["see https://example.com/ref and https://tieba.baidu.com/p/1"])
    assert outlinks == ["https://example.com/ref"]
    print("test_core: extract_outlinks collects external links and "
          "excludes tieba/baidu's own domains")


def test_extract_outlinks_survives_an_unparseable_url_shaped_string():
    """A real, confirmed live crash found on this warrior family's
    newsmth-grab sibling: some real free text produces a URL-shaped
    substring urlsplit() raises ValueError on ('Invalid IPv6 URL')
    instead of just finding no hostname -- this must never abort
    extraction of the other, real outlinks in the same text."""
    outlinks = tiebacore.extract_outlinks(
        ["bad http://example.com·[FROM: 1.2.3.4] but good https://real.example/x"])
    assert outlinks == ["https://real.example/x"]
    print("test_core: extract_outlinks skips a URL-shaped string urlsplit "
          "can't parse, instead of crashing the whole extraction")


def test_frag_type_mapping():
    """Every documented content-fragment type (confirmed live against
    aiotieba's own type enum) maps to the right structured representation."""
    class FakeFrag:
        def __init__(self, type, **kw):
            self.type = type
            self.text = kw.get("text", "")
            self.c = kw.get("c", "")
            self.link = kw.get("link", "")
            self.cdn_src = kw.get("cdn_src", "")
            self.big_cdn_src = kw.get("big_cdn_src", "")
            self.origin_src = kw.get("origin_src", "")
            self.src = kw.get("src", "")
            self.width = kw.get("width", 0)
            self.height = kw.get("height", 0)
            self.voice_md5 = kw.get("voice_md5", "")
            self.during_time = kw.get("during_time", 0)

            class TiebaPlusInfo:
                title = kw.get("tp_title", "")
                desc = kw.get("tp_desc", "")
                jump_url = kw.get("tp_url", "")
            self.tiebaplus_info = TiebaPlusInfo()

    assert tiebacore._frag_to_dict(FakeFrag(0, text="hi")) == {"type": "text", "text": "hi"}
    assert tiebacore._frag_to_dict(FakeFrag(4, text="@bob")) == {"type": "text", "text": "@bob"}
    img = tiebacore._frag_to_dict(FakeFrag(3, origin_src="https://x/o.jpg",
                                           big_cdn_src="https://x/b.jpg"))
    assert img["type"] == "image" and img["url"] == "https://x/o.jpg"
    link = tiebacore._frag_to_dict(FakeFrag(1, text="click", link="https://x.com"))
    assert link == {"type": "link", "text": "click", "url": "https://x.com"}
    voice = tiebacore._frag_to_dict(FakeFrag(10, voice_md5="abc123", during_time=5000))
    assert voice == {"type": "voice", "md5": "abc123", "duration_ms": 5000}
    tp = tiebacore._frag_to_dict(FakeFrag(35, tp_title="T", tp_desc="D", tp_url="https://x"))
    assert tp == {"type": "tiebaplus", "title": "T", "desc": "D", "url": "https://x"}
    assert tiebacore._frag_to_dict(FakeFrag(34)) is None
    print("test_core: every documented content-fragment type (text, "
          "image, link, voice, tiebaplus, deprecated/skip) maps correctly")


def test_warc_output_shape():
    body = _build_page_response(posts=[
        {"id": 1, "floor": 1, "time": 1600000000, "author_id": 1,
         "author_name": "a", "content": [{"type": 0, "text": "hi"}]},
    ])

    def fake_http_request(url, method="GET", data=None, headers=None, **kw):
        return _fake_response(200, body)

    real = tiebacore.http_request
    tiebacore.http_request = fake_http_request
    tmp = tempfile.mkdtemp()
    warc_path = os.path.join(tmp, "test.warc.gz")
    warc = WarcWriter(warc_path, compress="gzip")
    try:
        tiebacore.archive_thread(42, tmp, warc=warc, delay=0, log=lambda *_: None)
    finally:
        tiebacore.http_request = real
        warc.close()

    import re as _re
    records = list(warcutil.read_records(warc_path))
    types = [_re.search(r"WARC-Type:\s*(\S+)", r[0]).group(1) for r in records]
    assert types == ["warcinfo", "response", "request"], types
    print("test_core: archive_thread's page fetch is written as a proper "
          "WARC response/request pair")


def main():
    test_single_page_thread()
    test_multi_page_thread_stops_at_total_page()
    test_archive_thread_stops_at_page_safety_cap_when_total_page_is_unusable()
    test_deleted_thread()
    test_comments_fetched_for_posts_with_subposts()
    test_fetch_comments_all_stops_at_page_safety_cap()
    test_comment_images_and_links_get_the_same_treatment_as_post_fragments()
    test_repeated_image_gets_a_revisit_record_not_silently_dropped()
    test_avatars_fetched_for_post_and_comment_authors_deduped_by_portrait()
    test_avatar_dedup_survives_the_api_s_volatile_cache_busting_suffix()
    test_extract_outlinks()
    test_extract_outlinks_survives_an_unparseable_url_shaped_string()
    test_frag_type_mapping()
    test_warc_output_shape()
    print("test_core: all assertions passed")


if __name__ == "__main__":
    main()
