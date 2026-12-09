import os
import time
import sqlite3
from flask import Flask, render_template, request, jsonify, url_for
import custom_config
from utils import format_date, format_status_plain, format_type
from custom_logging import set_logger
from db_interactor import NOT_WATCHED_STATUSES, COMPLETED_STATUSES, create_ignored_groups_table, get_ignored_groups, set_group_ignored, get_ignored_anime, set_anime_ignored


log = set_logger("WEB_INTERFACE")

app = Flask(__name__)

# Order used to pick the anime that represents a series: a TV series is a
# better "face" for the group than a special, a PV or a music video, even if
# those came out earlier.
TYPE_PRIORITY = {
    'TV': 0,
    'TV_SHORT': 1,
    'MOVIE': 2,
    'OVA': 3,
    'ONA': 4,
    'SPECIAL': 5,
    'MUSIC': 9,
}
FAR_FUTURE = 4102444800  # 2100-01-01, AniList uses far-future dates for unknown ones

ANIME_COLUMNS = "id, title, type, status, cover, episodes, latest_aired_episode, start_date, updated_at, related_to"


def _row_to_anime(row) -> dict:
    keys = ["id", "title", "type", "status", "cover", "episodes",
            "latest_aired_episode", "start_date", "updated_at", "related_to"]
    a = dict(zip(keys, row))
    a["groups"] = set(v for v in (a["related_to"] or '').split('|') if v)
    return a


def fmt_date(ts) -> str:
    try:
        ts = int(ts or 0)
    except (TypeError, ValueError):
        return '?'
    if ts <= 0 or ts >= FAR_FUTURE:
        return '?'
    return format_date(ts)


def status_class(status: str) -> str:
    return {
        'FINISHED': 'finished',
        'RELEASING': 'airing',
        'NOT_YET_RELEASED': 'upcoming',
        'CANCELLED': 'cancelled',
        'HIATUS': 'hiatus',
    }.get((status or '').upper(), 'other')


def short_type(type_str: str) -> str:
    t = (type_str or '').upper()
    return {'TV_SHORT': 'TV Short', 'MUSIC': 'Music', 'SPECIAL': 'Special'}.get(t, t.replace('_', ' ').title() if len(t) > 3 else t)


app.jinja_env.globals.update(
    format_status_plain=format_status_plain,
    format_type=format_type,
    fmt_date=fmt_date,
    status_class=status_class,
    short_type=short_type,
)


SERIES_TYPES = ('TV', 'TV_SHORT')
MIN_SERIES_ONA_EPISODES = 4


def is_series_format(a: dict) -> bool:
    """TV series, or an ONA with real episodes (Scissor Seven is ONA only),
    not a 1-episode PV/special uploaded online."""
    t = (a["type"] or '').upper()
    return t in SERIES_TYPES or (t == 'ONA' and (a["episodes"] or 0) >= MIN_SERIES_ONA_EPISODES)


def representative(members: list[dict]) -> dict:
    """The anime used as title and cover of a series: the earliest series
    format entry, then movies, OVAs, short ONAs, specials and music."""
    def key(a):
        start = a["start_date"] or FAR_FUTURE
        if start <= 0:
            start = FAR_FUTURE
        unreleased = 1 if (a["status"] or '') == 'NOT_YET_RELEASED' else 0
        fmt = 0 if is_series_format(a) else 1 + TYPE_PRIORITY.get((a["type"] or '').upper(), 6)
        return (fmt, unreleased, start, a["id"])
    return min(members, key=key)


def get_default_user() -> str:
    """User shown when no ?user= is given: DEFAULT_WEB_USER from the env,
    otherwise the first registered AniList username."""
    env_user = os.getenv("DEFAULT_WEB_USER", "").strip()
    if env_user:
        return env_user
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    res = conn.execute(
        "SELECT anilist_username FROM users WHERE COALESCE(anilist_username, '') != '' ORDER BY id LIMIT 1").fetchone()
    conn.close()
    return res[0] if res else ''


def resolve_user(user: str) -> int | None:
    if not user:
        return None
    try:
        return int(user)
    except ValueError:
        pass
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    res = conn.execute(
        "SELECT anilist_id FROM users WHERE anilist_username = ? COLLATE NOCASE", (user,)).fetchone()
    conn.close()
    return res[0] if res else None


def current_user() -> tuple[str, int | None, bool]:
    """(username, anilist_id, is_default)"""
    requested = request.args.get('user', '').strip()
    default = get_default_user()
    user = requested or default
    return user, resolve_user(user), (not requested or requested == default)


def user_url(endpoint: str, user: str, is_default: bool, **kwargs) -> str:
    if not is_default:
        kwargs['user'] = user
    return url_for(endpoint, **kwargs)


def load_list(conn, anilist_id: int) -> dict[int, str | None]:
    """anime_id -> AniList list status (None if not known yet)."""
    return {r[0]: r[1] for r in conn.execute(
        "SELECT anime_id, list_status FROM user_anime WHERE anilist_user_id = ?", (anilist_id,)).fetchall()}


def load_watched(conn, anilist_id: int) -> set[int]:
    """Anime that count as watched for the completion: only completed ones
    (watching, paused and planning still have something left to see)."""
    return set(aid for aid, st in load_list(conn, anilist_id).items() if st in COMPLETED_STATUSES)


def load_started(conn, anilist_id: int) -> set[int]:
    """Anime you completed or are watching: they make a series "yours"."""
    return set(aid for aid, st in load_list(conn, anilist_id).items() if st not in NOT_WATCHED_STATUSES)


def load_groups_members(conn, group_ids: set[str]) -> dict[str, list[dict]]:
    members: dict[str, list[dict]] = {g: [] for g in group_ids}
    for row in conn.execute(f"SELECT {ANIME_COLUMNS} FROM anime WHERE related_to != ''"):
        a = _row_to_anime(row)
        for g in a["groups"] & group_ids:
            members[g].append(a)
    return members


def build_overview(anilist_id: int):
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    list_status = load_list(conn, anilist_id)
    in_list = set(aid for aid, st in list_status.items() if st not in ('DROPPED', 'NOT_IN_LIST'))
    watched = load_watched(conn, anilist_id)
    started = load_started(conn, anilist_id)
    watched_rows = [_row_to_anime(r) for r in conn.execute(
        f"SELECT {ANIME_COLUMNS} FROM anime WHERE id IN ({','.join('?' * len(in_list))})", tuple(in_list)).fetchall()] if in_list else []
    group_ids: set[str] = set()
    ungrouped: list[dict] = []
    for a in watched_rows:
        if a["groups"]:
            group_ids |= a["groups"]
        else:
            ungrouped.append(a)
    by_group = load_groups_members(conn, group_ids)

    # An anime can belong to several groups (e.g. Fire Force is linked to
    # Soul Eater on AniList): merge groups that share an anime into one series.
    parent = {g: g for g in group_ids}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for lst in by_group.values():
        for a in lst:
            gs = sorted(a["groups"] & group_ids)
            for other in gs[1:]:
                parent[find(other)] = find(gs[0])
    components: dict[str, set[str]] = {}
    for g in group_ids:
        components.setdefault(find(g), set()).add(g)
    members: dict[str, list[dict]] = {}
    for comp in components.values():
        seen: dict[int, dict] = {}
        for g in comp:
            for a in by_group[g]:
                seen[a["id"]] = a
        members["|".join(sorted(comp))] = list(seen.values())
    for a in ungrouped:
        members[f"a{a['id']}"] = [a]
    ignored = get_ignored_groups(anilist_id)
    skipped = get_ignored_anime(anilist_id)

    groups = []
    news = []
    seen_news: set[int] = set()
    for gid, items in members.items():
        if not items:
            continue
        watched_items = [a for a in items if a["id"] in watched]
        started_items = [a for a in items if a["id"] in started]
        # show the series under the name of what you actually watched
        rep = representative(started_items) if started_items else representative(items)
        first_watched = rep
        # entries marked "not interested" don't count towards completion
        items = [a for a in items if a["id"] not in skipped]
        watched_items = [a for a in watched_items if a["id"] not in skipped]
        g = {
            "id": gid,
            "rep": rep,
            "ignored": bool(set(gid.split('|')) & ignored),
            "total": len(items),
            "watched": len(watched_items),
            "music_total": sum(1 for a in items if a["type"] == 'MUSIC'),
            "music_watched": sum(1 for a in watched_items if a["type"] == 'MUSIC'),
            "notyet_total": sum(1 for a in items if a["status"] == 'NOT_YET_RELEASED'),
            "notyet_watched": sum(1 for a in watched_items if a["status"] == 'NOT_YET_RELEASED'),
            "airing": any(a["status"] == 'RELEASING' and a["id"] not in watched for a in items),
            "watching": any(list_status.get(a["id"]) == 'CURRENT' for a in items),
            "skipped": len(members[gid]) - len(items),
            "search": " | ".join(sorted(set((a["title"] or '').lower() for a in members[gid]))),
        }
        groups.append(g)
        # News: everything airing or announced in a series you started, also
        # entries you are watching or planning; not skipped entries or muted series
        if g["ignored"] or not [a for a in started_items if a["id"] not in skipped]:
            continue
        for a in items:
            if a["id"] in seen_news or a["type"] == 'MUSIC' or list_status.get(a["id"], 'x') in COMPLETED_STATUSES:
                continue
            if a["status"] in ('RELEASING', 'NOT_YET_RELEASED'):
                seen_news.add(a["id"])
                news.append({"anime": a, "group": gid, "from": first_watched["title"],
                             "list_status": list_status.get(a["id"]) if a["id"] in in_list else None})

    notified: set[int] = set()
    try:
        notified = set(r[0] for r in conn.execute(
            """SELECT rn.anime_id FROM related_notifications rn JOIN users u ON u.telegram_id = rn.telegram_id
               WHERE u.anilist_id = ?""", (anilist_id,)).fetchall())
    except sqlite3.OperationalError:
        pass
    for n in news:
        n["notified"] = n["anime"]["id"] in notified
    news.sort(key=lambda n: (n["anime"]["status"] != 'RELEASING',
                             n["anime"]["start_date"] or FAR_FUTURE))
    conn.close()
    return groups, news


@app.after_request
def no_cache_pages(response):
    # Always show fresh data, also when navigating back and forth
    if response.mimetype == 'text/html' or request.path.startswith('/api/'):
        response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/', methods=['GET'])
def index():
    start = time.time()
    user, anilist_id, is_default = current_user()
    groups, news = build_overview(anilist_id) if anilist_id else ([], [])
    log.info(f"Time taken: {time.time() - start}")
    return render_template('index.html', user=user, anilist_id=anilist_id, is_default=is_default,
                           groups=groups, news=news,
                           link=lambda ep, **kw: user_url(ep, user, is_default, **kw))


@app.route('/anime/<int:anime_id>')
def anime_detail(anime_id):
    user, anilist_id, is_default = current_user()
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    row = conn.execute(f"SELECT {ANIME_COLUMNS} FROM anime WHERE id = ?", (anime_id,)).fetchone()
    if not row:
        conn.close()
        return render_template('not_found.html', user=user,
                               link=lambda ep, **kw: user_url(ep, user, is_default, **kw)), 404
    anime = _row_to_anime(row)
    group_ids = set(anime["groups"])
    if group_ids:
        members = load_groups_members(conn, group_ids)
        items = {a["id"]: a for lst in members.values() for a in lst}
    else:
        items = {anime["id"]: anime}
    watched = load_watched(conn, anilist_id) if anilist_id else set()
    list_status = load_list(conn, anilist_id) if anilist_id else {}
    conn.close()
    correlated = sorted(items.values(), key=lambda a: (
        a["start_date"] if a["start_date"] and a["start_date"] > 0 else FAR_FUTURE))
    watched_here = [a for a in items.values() if a["id"] in watched]
    rep = representative(watched_here) if watched_here else representative(list(items.values()))
    group_id = "|".join(sorted(group_ids)) if group_ids else f"a{anime['id']}"
    ignored = bool(set(group_id.split('|')) & get_ignored_groups(anilist_id)) if anilist_id else False
    skipped = get_ignored_anime(anilist_id) if anilist_id else set()
    return render_template('detail.html', user=user, anilist_id=anilist_id, anime=anime, rep=rep,
                           correlated=correlated, watched=watched, list_status=list_status, skipped=skipped, group_id=group_id, ignored=ignored,
                           link=lambda ep, **kw: user_url(ep, user, is_default, **kw))


@app.route('/api/sync', methods=['POST'])
def api_sync():
    """Read the user's latest AniList activity right away, instead of
    waiting for the bot's next run (every minute)."""
    data = request.get_json(silent=True) or {}
    anilist_id = resolve_user(str(data.get('user', '')).strip())
    if not anilist_id:
        return jsonify({"ok": False, "error": "unknown user"}), 400
    from daemon_connectors import sync_user_activity, fetch_missing_user_anime, sync_user_list_status
    try:
        added, removed = sync_user_activity(anilist_id)
        sync_user_list_status(anilist_id)
        fetched = fetch_missing_user_anime(anilist_id)
    except Exception as e:
        log.error(f"[!] Sync failed for {anilist_id}: {e}")
        return jsonify({"ok": False, "error": "AniList not reachable, try again"}), 502
    return jsonify({"ok": True, "added": added, "removed": removed, "fetched": fetched})


@app.route('/api/ignore', methods=['POST'])
def api_ignore():
    """Mark a whole series (group) or a single entry (anime) as not interesting."""
    data = request.get_json(silent=True) or {}
    anilist_id = resolve_user(str(data.get('user', '')).strip())
    ignored = bool(data.get('ignored', True))
    if not anilist_id:
        return jsonify({"ok": False, "error": "unknown user"}), 400
    if data.get('anime') is not None:
        try:
            anime_id = int(data['anime'])
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "bad anime id"}), 400
        set_anime_ignored(anilist_id, anime_id, ignored)
        return jsonify({"ok": True, "anime": anime_id, "ignored": ignored})
    group_id = str(data.get('group', '')).strip()
    if not group_id:
        return jsonify({"ok": False, "error": "missing group"}), 400
    for g in group_id.split('|'):
        if g:
            set_group_ignored(anilist_id, g, ignored)
    return jsonify({"ok": True, "group": group_id, "ignored": ignored})


create_ignored_groups_table()

if __name__ == '__main__':
    # WEB_HOST in .env: e.g. the server's Tailscale IP, so the page is only
    # reachable from your own devices. Defaults to localhost.
    app.run(host=os.getenv("WEB_HOST", "127.0.0.1"), port=int(os.getenv("WEB_PORT", "5000")), debug=False)
