# tbproto — vendored protobuf schemas

The `.proto` definitions (and their `protoc`-generated `_pb2.py` output) in
this directory are copied, unmodified except for import-path fixups to
match this flatter directory layout, from
[Starry-OvO/aiotieba](https://github.com/Starry-OvO/aiotieba)
(now at `github.com/lumina37/aiotieba`), the actively-maintained, de-facto
reference implementation of Baidu Tieba's client protocol -- released into
the public domain (Unlicense), confirmed from its own `LICENSE` file.

This is reused rather than reimplemented because these are mechanical,
protoc-generated wire-format descriptors, not meaningful logic worth
re-deriving from scratch, and getting a field number or type wrong here
would silently corrupt every capture rather than fail loudly -- unlike
`warcutil.py`'s hand-rolled WARC/1.0 writer (shared with this project's
siblings), which is simple enough, and small enough, to own outright
rather than depend on a third-party library for (see its own module
docstring for why: ArchiveTeam's own wiki rates `warcio` "No" for writing
WARCs).

`tiebacore.py` only vendors the request/response logic it actually needs
(`PbPageReqIdl`/`PbPageResIdl` for `get_posts`, i.e. fetching a thread's
posts) and that message's own transitive dependencies -- it does not
depend on `aiotieba` itself at runtime, by design: `tiebacore.py`'s own
`http_request()` sends the raw multipart/form-data POST and reads the raw
response bytes directly (see its module docstring), the same
WARC-provenance-capturing pattern this project's bowlroll.net/tstorage.info/
deviantart.com siblings all use, which would be awkward to retrofit onto a
library that manages its own `aiohttp` session internally.
