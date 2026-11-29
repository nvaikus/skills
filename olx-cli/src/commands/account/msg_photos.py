"""msg photos: download the photos the other side sent in one conversation."""
from ...api import account, query
from ...core.errors import UsageError

FIELDS = ["n", "path", "bytes"]
EPILOG = """examples:
  olx msg photos 675828318 -o /tmp/miguel     # photos the seller sent about that listing
  olx msg photos --conversation abc123        # by the inbox's conversation column -> ./olx-chat-abc123/

Only the other side's photos, oldest first, named <listing id | conversation>-NN.jpg. A file already there is
kept, not fetched again (-j: skipped=true): rerun after new photos arrive to get just those.
Links are signed for ~1 h after the page loads: they are fetched in the same run, never saved for later.
"""


def add_args(p):
    p.add_argument("ref", nargs="?", metavar="ID|URL", help="conversation about this listing")
    p.add_argument("--conversation", metavar="CID", help="conversation id from the inbox")
    p.add_argument("-o", "--out", metavar="DIR", help="target dir (default ./olx-chat-<id>)")
    query.add_site_arg(p)


def run(ctx, args):
    if bool(args.ref) == bool(args.conversation):
        raise UsageError("give a listing ID|URL or --conversation CID (one of them)")
    s = query.site({"site": args.site}, ctx.cfg)
    out, rows = account.msg_photos(ctx.cfg, s, args.ref, args.conversation, args.out)
    if not rows:
        ctx.note("no photos from the other side in this conversation")
    kept = sum(r["skipped"] for r in rows)
    if kept:
        ctx.note(f"{kept} already in {out}, kept")
    ctx.write(rows, FIELDS)
