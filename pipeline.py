# encoding=utf8
"""ArchiveTeam warrior pipeline for Baidu Tieba (百度贴吧) threads.

Item names (as handed out by the tracker):

    thread:<tid>    one thread's full post history: title, forum, author,
                    every post across every page (regardless of length),
                    every post's "楼中楼" sub-replies, images, and
                    thread-level video, all via the real, anonymous,
                    page-numbered official app API -- see tiebacore.py's
                    module docstring for why the web frontend's own
                    infinite-scroll redesign is irrelevant to this project.

Thread ids are a flat, global, sequential integer space shared across every
forum on the site (confirmed live -- see tiebacore.py), not something to
discover per-forum; `tieba-items` (the seeder) sweeps it directly, the same
pattern as this warrior's bowlroll.net/deviantart.com siblings, just at a
much larger scale.

###########################################################################
Deployment
###########################################################################
`tiebacore.py`, `warcutil.py`, and the vendored `tbproto/` package live at
the repo root alongside this file -- required by `grab-base-df`'s own
Dockerfile/`Warrior.install_project()` git-clone path, which both expect
`pipeline.py` at the repository root.

    run-pipeline --concurrent 2 pipeline.py YOURNICKHERE
"""
from __future__ import annotations

import collections
import collections.abc
import hashlib
import json
import os
import re
import shutil
import socket
import sys
import time

for _name in ("MutableMapping", "Mapping", "MutableSequence", "Sequence",
             "Callable", "Iterable", "Container"):
    if not hasattr(collections, _name):
        setattr(collections, _name, getattr(collections.abc, _name))

import seesaw
from seesaw.config import realize, NumberConfigValue
from seesaw.item import ItemInterpolation, ItemValue
from seesaw.pipeline import Pipeline
from seesaw.project import Project
from seesaw.task import SimpleTask, LimitConcurrent
from seesaw.tracker import GetItemFromTracker, PrepareStatsForTracker, \
    UploadWithTracker, SendDoneToTracker


def _version_tuple(text):
    return tuple(int(p) for p in re.findall(r"\d+", text)[:3])


if _version_tuple(seesaw.__version__) < (0, 8, 5):
    raise Exception("This pipeline needs seesaw version 0.8.5 or higher "
                    "(found %s)." % seesaw.__version__)

try:
    HERE = os.path.dirname(os.path.abspath(__file__))
except NameError:
    HERE = os.getcwd()
sys.path.insert(0, HERE)   # tiebacore.py/warcutil.py/tbproto/ live right here
import tiebacore                                           # noqa: E402
from warcutil import WarcWriter, SOFTWARE, fetch_zstd_dict_meta, \
    submit_backfeed                                        # noqa: E402

###########################################################################
VERSION = "20261202.01"
USER_AGENT = tiebacore.UA
OPERATOR = "Archive Team"
TRACKER_ID = "tieba"
TRACKER_HOST = "legacy-api.arpa.li"
MULTI_ITEM_SIZE = 10   # a single long thread can be hundreds of pages of
                      # posts plus their sub-replies and images; a smaller
                      # batch than a plain-HTML-only project keeps one
                      # WARC's run time sane

# tieba.baidu.com's own web frontend is unreachable from this project's own
# network with a hard WAF/CAPTCHA wall ("百度安全验证", HTTP 403) regardless
# of path or UA -- confirmed live. This pipeline never touches that domain
# at all: tiebac.baidu.com (the real, anonymous, app-client API) is the
# only host it talks to, and has shown no equivalent block in testing.
# DELAY below is this project's own, entirely self-imposed politeness
# choice -- no robots.txt applies to an app API in the first place.
DELAY = float(os.environ.get("TB_DELAY", "1.0"))

# Entirely optional, off by default: ArchiveTeam's real, live, automated path
# for feeding a grab's discovered outlinks into the separate URLs project
# (tracker `urls`) -- confirmed from the official *-grab projects' own lua
# sources (see warcutil.submit_backfeed's docstring for the citations), not
# speculative. The key is a project-and-queue-specific credential only
# ArchiveTeam issues when a project is actually registered; this project has
# none (see README/SUBMISSION.md), so this stays unset, and submission falls
# back to the sidecar-only collection it has always done. NEVER set this to
# another project's real key -- that would submit this project's discovered
# outlinks into a live production queue under someone else's project
# identity, without authorization.
URLS_BACKFEED_KEY = os.environ.get("TB_URLS_BACKFEED_KEY") or None

try:
    import zstandard                                       # noqa: F401
    ZSTD_DICT, ZSTD_DICT_ID = fetch_zstd_dict_meta(TRACKER_ID)
except Exception:
    ZSTD_DICT, ZSTD_DICT_ID = None, None
WARC_EXT = "zst" if ZSTD_DICT else "gz"


###########################################################################
class CheckIP(SimpleTask):
    """Standard ArchiveTeam proxy/firewall detector."""

    def __init__(self):
        SimpleTask.__init__(self, "CheckIP")
        self._counter = 0

    def process(self, item):
        if self._counter <= 0:
            item.log_output("Checking IP address.")
            ip_set = set()
            for host in ("twitter.com", "facebook.com", "youtube.com",
                         "microsoft.com", "icanhas.cheezburger.com",
                         "archiveteam.org"):
                ip_set.add(socket.gethostbyname(host))
            if len(ip_set) != 6:
                item.log_output("Got IP addresses: {0}".format(ip_set))
                item.log_output(
                    "Are you behind a firewall/proxy? That is a big no-no!")
                raise Exception(
                    "Are you behind a firewall/proxy? That is a big no-no!")
            self._counter = 10
        else:
            self._counter -= 1


class ResolveItem(SimpleTask):
    """Split `item_name` (NUL-separated `thread:<tid>` entries) into
    sub-items."""

    def __init__(self):
        SimpleTask.__init__(self, "ResolveItem")

    def process(self, item):
        names = [n for n in item["item_name"].split("\0") if n.strip()]
        if not names:
            raise Exception("empty item_name")
        subitems = []
        for name in names:
            m = re.match(r"^thread:(\d+)$", name)
            if not m:
                raise Exception("Unknown item type in %r (expected "
                                "thread:<tid>)" % name)
            subitems.append({"name": name, "type": "thread", "id": m.group(1)})
        item["subitems"] = subitems
        item["item_count"] = len(subitems)
        item["item_value"] = subitems[0]["id"]
        item.log_output("resolved %d item(s); first: %s"
                 % (len(subitems), subitems[0]["name"]))


class PrepareDirectories(SimpleTask):
    def __init__(self, warc_prefix):
        SimpleTask.__init__(self, "PrepareDirectories")
        self.warc_prefix = warc_prefix

    def process(self, item):
        item_name = item["item_name"]
        item_name_hash = hashlib.sha1(item_name.encode("utf8")).hexdigest()
        dirname = "/".join((item["data_dir"], item_name_hash))

        if os.path.isdir(dirname):
            shutil.rmtree(dirname)
        os.makedirs(dirname)

        item["item_dir"] = dirname
        item["item_name_hash"] = item_name_hash
        item["warc_file_base"] = "%s-%s-%s" % (
            self.warc_prefix, item_name_hash, time.strftime("%Y%m%d-%H%M%S"))
        item["warc_ext"] = WARC_EXT
        item["dict_project"] = TRACKER_ID
        item["dict_id"] = ZSTD_DICT_ID or "nodict"
        open(("%(item_dir)s/%(warc_file_base)s.warc." + WARC_EXT) % item,
             "w").close()
        open("%(item_dir)s/%(warc_file_base)s_data.txt" % item, "w").close()


def _result_summary(d):
    rec = d["record"]
    total_comments = sum(len(p.get("comments") or []) for p in rec.get("posts") or [])
    return {"name": d["name"], "id": rec["id"], "title": rec.get("title"),
           "forum": (rec.get("forum") or {}).get("name"),
           "reply_num": rec.get("reply_num"),
           "posts_count": len(rec.get("posts") or []),
           "comments_count": total_comments,
           "pages_fetched": rec.get("pages_fetched"),
           "images_count": len(rec.get("image_paths") or []),
           "has_video": bool(rec.get("video_path")),
           "outlinks": rec.get("outlinks") or []}


class ArchiveItem(SimpleTask):
    """The download stage: run tiebacore against every sub-item, write the
    per-item WARC. Failures are raised so seesaw retries the item and the
    tracker eventually requeues it."""

    def __init__(self):
        SimpleTask.__init__(self, "ArchiveItem")

    def process(self, item):
        warc_path = ("%(item_dir)s/%(warc_file_base)s.warc." + WARC_EXT) % item
        warc = WarcWriter(warc_path,
                          compress="zstd" if ZSTD_DICT else "gzip",
                          zstd_dict=ZSTD_DICT,
                          extra_fields={
                              "operator": OPERATOR,
                              "http-header-user-agent": USER_AGENT,
                              "x-wget-at-project-version": VERSION,
                              "x-wget-at-project-name": TRACKER_ID,
                              "x-wget-at-project-item-name":
                                  item["item_name"].replace("\0", " ")[:200],
                              "x-wget-at-project-item-count": str(item["item_count"]),
                              "archiver": SOFTWARE,
                          })
        started = time.time()
        done, bad = [], []
        seen_images = {}
        try:
            for sub in item["subitems"]:
                try:
                    rec = tiebacore.archive_thread(
                        sub["id"], item["item_dir"], warc=warc, delay=DELAY,
                        log=item.log_output, seen_images=seen_images)
                except Exception as exc:
                    bad.append((sub["name"], "%s: %s" % (type(exc).__name__, exc)))
                    item.log_output("  sub-item failed %s: %s" % (sub["name"], exc))
                    time.sleep(DELAY)
                    continue
                if rec["status"] == "not_found":
                    bad.append((sub["name"], "not found / deleted"))
                    item.log_output("  %s: not found" % sub["name"])
                    time.sleep(DELAY)
                    continue
                if rec["status"] != "archived":
                    bad.append((sub["name"], rec["status"]))
                    item.log_output("  %s: %s" % (sub["name"], rec["status"]))
                    time.sleep(DELAY)
                    continue
                done.append({"name": sub["name"], "type": sub["type"], "record": rec})
                time.sleep(DELAY)
        finally:
            warc.close()

        if not done:
            raise Exception("all %d sub-item(s) failed; first error: %s"
                            % (len(item["subitems"]),
                               bad[0][1] if bad else "unknown"))

        with open("%(item_dir)s/%(warc_file_base)s_bad-items.txt" % item, "w",
                  encoding="utf-8") as fh:
            for name, _why in bad:
                fh.write("%s\n" % name)
        item["bad_items"] = [b[0] for b in bad]
        item["bad_item_reasons"] = dict(bad)

        if URLS_BACKFEED_KEY:
            all_outlinks = []
            seen_outlinks = set()
            for d in done:
                for url in (d["record"].get("outlinks") or []):
                    if url not in seen_outlinks:
                        seen_outlinks.add(url)
                        all_outlinks.append(url)
            if all_outlinks:
                submit_backfeed(all_outlinks, URLS_BACKFEED_KEY,
                               log=item.log_output)

        with open("%(item_dir)s/%(warc_file_base)s_data.txt" % item, "w",
                  encoding="utf-8") as fh:
            fh.write(json.dumps({
                "item": item["item_name"][:200],
                "item_count": item["item_count"],
                "archived": len(done),
                "failed": len(bad),
                "bad_items": [b[0] for b in bad],
                "bad_item_reasons": dict(bad),
                "pipeline_version": VERSION,
                "archiver": SOFTWARE,
                "seconds": round(time.time() - started, 2),
                "results": [_result_summary(d) for d in done],
            }, default=str) + "\n")

        item.log_output("item complete: %d/%d archived, %d failed, %.1fs"
                 % (len(done), item["item_count"], len(bad),
                    time.time() - started))


class SetBadUrls(SimpleTask):
    def __init__(self):
        SimpleTask.__init__(self, "SetBadUrls")

    def process(self, item):
        item["item_name_original"] = item["item_name"]
        items = item["item_name"].split("\0")
        items_lower = [n.lower() for n in items]
        path = "%(item_dir)s/%(warc_file_base)s_bad-items.txt" % item
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                for aborted in fh:
                    aborted = aborted.strip().lower()
                    if not aborted:
                        continue
                    try:
                        index = items_lower.index(aborted)
                    except ValueError:
                        item.log_output("bad-items lists unknown id %r" % aborted)
                        continue
                    item.log_output("Item %s is aborted." % aborted)
                    items.pop(index)
                    items_lower.pop(index)
        item["item_name"] = "\0".join(items)


class MaybeSendDoneToTracker(SendDoneToTracker):
    def enqueue(self, item):
        if len(item["item_name"]) == 0:
            return self.complete_item(item)
        return super(MaybeSendDoneToTracker, self).enqueue(item)


class MoveFiles(SimpleTask):
    def __init__(self):
        SimpleTask.__init__(self, "MoveFiles")

    def process(self, item):
        if os.path.exists("%(item_dir)s/%(warc_file_base)s.warc" % item):
            raise Exception("WARC was not compressed -- check warcutil output")
        if not os.path.getsize(
                ("%(item_dir)s/%(warc_file_base)s.warc." + WARC_EXT) % item):
            raise Exception("WARC is empty -- nothing was captured")

        os.rename(("%(item_dir)s/%(warc_file_base)s.warc." + WARC_EXT) % item,
                  ("%(data_dir)s/%(warc_file_base)s.%(dict_project)s."
                   "%(dict_id)s.warc." + WARC_EXT) % item)
        os.rename("%(item_dir)s/%(warc_file_base)s_data.txt" % item,
                  "%(data_dir)s/%(warc_file_base)s_data.txt" % item)
        bad = "%(item_dir)s/%(warc_file_base)s_bad-items.txt" % item
        if os.path.exists(bad) and os.path.getsize(bad):
            os.rename(bad, "%(data_dir)s/%(warc_file_base)s_bad-items.txt" % item)
        shutil.rmtree("%(item_dir)s" % item)


def get_hash(filename):
    with open(filename, "rb") as in_file:
        return hashlib.sha1(in_file.read()).hexdigest()


CWD = HERE
PIPELINE_SHA1 = get_hash(os.path.join(CWD, "pipeline.py"))
TIEBACORE_SHA1 = get_hash(os.path.join(CWD, "tiebacore.py"))
WARCUTIL_SHA1 = get_hash(os.path.join(CWD, "warcutil.py"))


def stats_id_function(item):
    return {
        "pipeline_hash": PIPELINE_SHA1,
        "tiebacore_hash": TIEBACORE_SHA1,
        "warcutil_hash": WARCUTIL_SHA1,
        "python_version": sys.version,
    }


###########################################################################
project = Project(
    title="Tieba",
    project_html="""
    <img class="project-logo" alt="logo"
         src="https://tieba.baidu.com/favicon.ico" height="50px"/>
    <h2>Baidu Tieba (百度贴吧)
        <span class="links">
            <a href="https://tieba.baidu.com/">Website</a> &middot;
            <a href="https://tracker.archiveteam.org/tieba/">Leaderboard</a>
        </span>
    </h2>
    <p>Thread posts, every "楼中楼" sub-reply, and embedded images, via the
    site's real page-numbered app API.</p>
    """,
)

pipeline = Pipeline(
    CheckIP(),
    GetItemFromTracker("https://%s/%s/multi=%d/"
                       % (TRACKER_HOST, TRACKER_ID, MULTI_ITEM_SIZE),
                       downloader, VERSION),
    ResolveItem(),
    PrepareDirectories(warc_prefix="tieba"),
    ArchiveItem(),
    SetBadUrls(),
    PrepareStatsForTracker(
        defaults={"downloader": downloader, "version": VERSION},
        file_groups={
            "data": [
                ItemInterpolation(
                    "%(item_dir)s/%(warc_file_base)s.warc." + WARC_EXT)
            ]
        },
        id_function=stats_id_function,
    ),
    MoveFiles(),
    LimitConcurrent(
        NumberConfigValue(min=1, max=4, default="1",
                          name="shared:rsync_threads", title="Rsync threads",
                          description="The maximum number of concurrent uploads."),
        UploadWithTracker(
            "https://%s/%s" % (TRACKER_HOST, TRACKER_ID),
            downloader=downloader,
            version=VERSION,
            files=[
                ItemInterpolation(
                    "%(data_dir)s/%(warc_file_base)s.%(dict_project)s."
                    "%(dict_id)s.warc." + WARC_EXT),
                ItemInterpolation("%(data_dir)s/%(warc_file_base)s_data.txt")
            ],
            rsync_target_source_path=ItemInterpolation("%(data_dir)s/"),
            rsync_extra_args=[
                "--recursive",
                "--partial",
                "--partial-dir", ".rsync-tmp",
                "--min-size", "1",
                "--no-compress",
                "--compress-level", "0"
            ]
        ),
    ),
    MaybeSendDoneToTracker(
        tracker_url="https://%s/%s" % (TRACKER_HOST, TRACKER_ID),
        stats=ItemValue("stats")
    )
)
