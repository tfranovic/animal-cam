"""Match clips to the posts that are really on Instagram."""

import datetime as dt

from dateutil.parser import isoparse

import store as st
from publisher import stamp

SAME_TIME = dt.timedelta(minutes=15)


def match(clips, posts):
    """Return {clip key: post}. Clips are dicts with key, camera, created_at, status,
    media_id and posted_at. Each post is used at most once.

    Tries the post id, then our caption line, then (for older posts of ours recorded
    without an id) the time of posting.
    """
    found, free = {}, {post["id"]: post for post in posts}
    for clip in clips:
        if clip["media_id"] in free:
            found[clip["key"]] = free.pop(clip["media_id"])

    def left():
        return [c for c in clips if c["key"] not in found]

    by_stamp = {}
    for clip in sorted(left(), key=lambda c: c["status"] != st.POSTED):
        by_stamp.setdefault(stamp(clip["camera"], clip["created_at"]), []).append(clip)
    for post in list(free.values()):
        for line in (post.get("caption") or "").splitlines():
            if waiting := by_stamp.get(line.strip()):
                found[waiting.pop(0)["key"]] = free.pop(post["id"])
                break

    pairs = sorted(
        ((abs(isoparse(post["timestamp"]) - isoparse(clip["posted_at"])), clip["key"], post["id"])
         for clip in left() if clip["status"] == st.POSTED and clip["posted_at"]
         and not clip["media_id"]
         for post in free.values() if not post.get("caption")),
        key=lambda pair: pair[0])
    for gap, key, post_id in pairs:
        if gap <= SAME_TIME and key not in found and post_id in free:
            found[key] = free.pop(post_id)
    return found
