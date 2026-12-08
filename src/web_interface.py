import os
import time
import sqlite3
from flask import Flask, render_template_string, request
import custom_config
from utils import format_date, format_status_plain, format_type
from custom_logging import set_logger
from db_interactor import get_anime_data


log = set_logger("WEB_INTERFACE")

app = Flask(__name__)

HTML = '''
<!DOCTYPE html>
<html>
<head>
    <title>Anipush - User Anime Overview</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.2/dist/css/bootstrap.min.css" rel="stylesheet">
    <style>
        body { background: #f7f7f7;  zoom: 0.8;}
        .anime-list {
            display: grid;
            grid-template-columns: repeat(4, 1fr);
            gap: 16px;
        }
        @media (max-width: 1200px) {
            .anime-list { grid-template-columns: repeat(3, 1fr); }
        }
        @media (max-width: 900px) {
            .anime-list { grid-template-columns: repeat(2, 1fr); }
        }
        @media (max-width: 600px) {
            .anime-list { grid-template-columns: 1fr; }
        }
        .anime-card {
            min-width: 0;
            max-width: 100%;
            margin: 0;
            box-shadow: 0 2px 8px #0001;
            border-radius: 10px;
            overflow: hidden;
            background: #fff;
            display: flex;
            flex-direction: column;
            height: 100%;
        }
        .anime-cover { width: 100%; height: 340px; object-fit: cover; }
        .anime-title {
            font-weight: bold;
            font-size: 1.1em;
            margin: 8px 0 4px 0;
            display: -webkit-box;
            -webkit-line-clamp: 2;
            -webkit-box-orient: vertical;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: normal;
            cursor: pointer;
        }
        .anime-meta { color: #666; font-size: 0.95em; }
        .not-watched { color: #c00; font-weight: bold; }
        .stats-bar { display: flex; flex-wrap: wrap; gap: 8px 20px; color: #555; font-size: 0.95em; }
        .news-row { display: flex; gap: 12px; overflow-x: auto; padding-bottom: 8px; }
        .news-card { flex: 0 0 180px; background: #fff; border-radius: 8px; box-shadow: 0 1px 4px #0002; overflow: hidden; text-decoration: none; color: inherit; }
        .news-card img { width: 100%; height: 220px; object-fit: cover; }
        .news-title { font-weight: bold; font-size: 0.95em; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; margin-bottom: 4px; }
        .news-meta { color: #666; font-size: 0.85em; }
        .watched { color: #090; font-weight: bold; }
    </style>
    <script>
    function updateVisibleCountAndStats() {
        var cards = Array.from(document.querySelectorAll('.anime-card'));
        var visibleCount = 0;
        var excludeMusic = document.getElementById('exclude_music').checked;
        var excludeNotYet = document.getElementById('exclude_notyet').checked;
        for (var i = 0; i < cards.length; i++) {
            var meta = cards[i].querySelector('.anime-meta');
            if (!meta) continue;
            const totalCorrelated = parseInt(cards[i].getAttribute('data-total-correlated'));
            const totalNotWatched = parseInt(cards[i].getAttribute('data-not-watched'));
            const totalWatched = totalCorrelated - totalNotWatched;
            const musicCorrelated = parseInt(cards[i].getAttribute('data-music-correlated'));
            const musicNotWatched = parseInt(cards[i].getAttribute('data-music-not-watched'));
            const musicWatched = musicCorrelated - musicNotWatched;
            const notyetCorrelated = parseInt(cards[i].getAttribute('data-notyet-correlated'));
            const notyetNotWatched = parseInt(cards[i].getAttribute('data-notyet-not-watched'));
            const notyetWatched = notyetCorrelated - notyetNotWatched;
            let filteredTotal = totalCorrelated;
            let filteredWatched = totalWatched;
            if (excludeMusic) {
                filteredTotal -= musicCorrelated;
                filteredWatched -= musicWatched;
            }
            if (excludeNotYet) {
                filteredTotal -= notyetCorrelated;
                filteredWatched -= notyetWatched;
            }
            let percent = filteredTotal > 0 ? (100 * filteredWatched / filteredTotal) : 0;
            cards[i].setAttribute('data-current-percent', percent);
            cards[i].setAttribute('data-current-completed', filteredWatched === filteredTotal && filteredTotal > 0 ? '1' : '0');
            meta.textContent = `Completion: ${filteredWatched}/${filteredTotal} (${Math.round(percent)}%)`;
        }
        cards.sort(function(a, b) {
            let pa = parseFloat(a.getAttribute('data-current-percent'));
            let pb = parseFloat(b.getAttribute('data-current-percent'));
            if (pb !== pa) return pb - pa;
            let na = parseInt(a.getAttribute('data-not-watched'));
            let nb = parseInt(b.getAttribute('data-not-watched'));
            if (na !== nb) return na - nb;
            let ta = a.querySelector('.anime-title').textContent.toLowerCase();
            let tb = b.querySelector('.anime-title').textContent.toLowerCase();
            return ta.localeCompare(tb);
        });
        var list = document.querySelector('.anime-list');
        for (var i = 0; i < cards.length; i++) {
            list.appendChild(cards[i]);
        }
        var showCompleted = document.getElementById('show_completed').checked;
        for (var i = 0; i < cards.length; i++) {
            var isCompleted = cards[i].getAttribute('data-current-completed') === '1';
            var show = (!isCompleted || showCompleted);
            var input = document.getElementById('search_title');
            var filter = input ? input.value.toLowerCase() : '';
            var titleElem = cards[i].querySelector('.anime-title');
            var matches = true;
            if (titleElem && filter.length > 0) {
                matches = titleElem.textContent.toLowerCase().indexOf(filter) !== -1;
            }
            cards[i].style.display = show && matches ? '' : 'none';
            if (cards[i].style.display !== 'none') visibleCount++;
        }
        var countElement = document.getElementById('results-count');
        if (countElement) {
            countElement.textContent = visibleCount;
        }
    }

    function toggleCompleted() {
        updateVisibleCountAndStats();
    }

    function filterByTitleAndType() {
        updateVisibleCountAndStats();
    }

    window.addEventListener('DOMContentLoaded', function() {
        var showCompletedToggle = document.getElementById('show_completed');
        var searchInput = document.getElementById('search_title');
        var excludeMusicToggle = document.getElementById('exclude_music');
        var excludeNotYetToggle = document.getElementById('exclude_notyet');
        if (showCompletedToggle) {
            showCompletedToggle.addEventListener('change', toggleCompleted);
        }
        if (searchInput) {
            searchInput.addEventListener('input', filterByTitleAndType);
        }
        if (excludeMusicToggle) {
            excludeMusicToggle.addEventListener('change', updateVisibleCountAndStats);
        }
        if (excludeNotYetToggle) {
            excludeNotYetToggle.addEventListener('change', updateVisibleCountAndStats);
        }
        updateVisibleCountAndStats();
    });
    </script>
</head>
<body>
<div class="container mt-4">
    <h1 class="mb-3">Anipush - User Anime Overview</h1>
    {% if stats %}
    <div class="stats-bar mb-4">
        <span><b>{{ stats.anime_count }}</b> anime in DB</span>
        <span><b>{{ stats.ungrouped }}</b> without a group</span>
        <span>Last AniList update: <b>{{ stats.last_update }}</b></span>
        {% if stats.last_activity %}<span>Last user activity: <b>{{ stats.last_activity }}</b></span>{% endif %}
        <span><b>{{ stats.related_notified }}</b> related notifications tracked</span>
    </div>
    {% endif %}
    <form method="get" class="mb-4">
        <div class="input-group">
            <input type="text" class="form-control" name="user" placeholder="Insert Anilist ID or Username" value="{{ user }}">
            <button class="btn btn-primary" type="submit">Show</button>
        </div>
    </form>
    <div class="form-check form-switch mb-3">
        <input class="form-check-input" type="checkbox" id="show_completed">
        <label class="form-check-label" for="show_completed">Show completed anime (100%)</label>
    </div>
    <div class="form-check form-switch mb-3">
        <input class="form-check-input" type="checkbox" id="exclude_music" checked>
        <label class="form-check-label" for="exclude_music">Exclude music</label>
    </div>
    <div class="form-check form-switch mb-3">
        <input class="form-check-input" type="checkbox" id="exclude_notyet" checked>
        <label class="form-check-label" for="exclude_notyet">Exclude not yet released</label>
    </div>
    <div class="mb-3">
        <input type="text" class="form-control" id="search_title" placeholder="Search by title...">
    </div>
    {% if news %}
        <h4>New in your series <small class="text-muted">({{ news|length }})</small></h4>
        <p class="text-muted mb-2">Airing or announced anime related to something in your list, that you don't have yet.</p>
        <div class="news-row mb-4">
        {% for anime, watched_title, notified in news %}
            <a class="news-card" href="{{ url_for('anime_detail', anime_id=anime.id, user=user) }}">
                <img src="{{ anime.cover }}" alt="cover">
                <div class="p-2">
                    <div class="news-title" title="{{ anime.title }}">{{ anime.title }}</div>
                    <div>{{ format_status(anime.status)|safe }} <span class="badge bg-light text-dark">{{ anime.type }}</span></div>
                    <div class="news-meta">From <i>{{ watched_title }}</i></div>
                    {% if anime.status == 'RELEASING' %}<div class="news-meta">Ep. {{ anime.latest_aired_episode or '?' }}/{{ anime.episodes or '?' }}</div>{% endif %}
                    <div class="news-meta">{{ 'Notified' if notified else 'Not notified' }}</div>
                </div>
            </a>
        {% endfor %}
        </div>
    {% endif %}
    {% if anime_list is not none %}
        <h4>Anime watched by user: <b>{{ user }}</b></h4>
        <div class="mb-2"><b>Results found:</b> <span id="results-count"></span></div>
        <div class="anime-list">
        {% for anime, not_watched, total_correlated, percent_not_watched, start_date_fmt, updated_date_fmt, music_correlated, music_not_watched, notyet_correlated, notyet_not_watched in anime_list %}
            <div class="anime-card flex-fill" data-completed="{{ 1 if percent_not_watched == 0 else 0 }}" data-type="{{ anime.type }}" data-status="{{ anime.status }}"
                data-total-correlated="{{ total_correlated }}" data-not-watched="{{ not_watched }}"
                data-music-correlated="{{ music_correlated }}" data-music-not-watched="{{ music_not_watched }}"
                data-notyet-correlated="{{ notyet_correlated }}" data-notyet-not-watched="{{ notyet_not_watched }}">
                <a href="{{ url_for('anime_detail', anime_id=anime.id, user=user) }}" style="text-decoration:none;color:inherit;">
                    <img src="{{ anime.cover }}" class="anime-cover" alt="cover">
                    <div class="p-3 pb-4">
                        <div class="anime-title" title="{{ anime.title }}">{{ anime.title }}</div>
                        <div class="anime-meta">Completion: {{ total_correlated - not_watched }}/{{ total_correlated }} ({{ (100 - percent_not_watched)|int }}%)</div>
                    </div>
                </a>
            </div>
        {% endfor %}
        </div>
    {% endif %}
</div>
</body>
</html>
'''

DETAIL_HTML = '''
<!DOCTYPE html>
<html>
<head>
    <title>Anipush - Anime Details</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.2/dist/css/bootstrap.min.css" rel="stylesheet">
    <style>
        body { background: #f7f7f7; zoom: 0.8;}
        .anime-card { min-width: 200px; max-width: 320px; margin: 10px auto; box-shadow: 0 2px 8px #0001; border-radius: 10px; overflow: hidden; background: #fff; }
        .anime-cover { width: 100%; height: 340px; object-fit: cover; }
        .anime-title {
            font-weight: bold;
            font-size: 1.1em;
            margin: 8px 0 4px 0;
            display: -webkit-box;
            -webkit-line-clamp: 2;
            -webkit-box-orient: vertical;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: normal;
            cursor: pointer;
        }
        .anime-meta { color: #666; font-size: 0.95em; }
        .not-watched { color: #c00; font-weight: bold; }
        .watched { color: #090; font-weight: bold; }
        .correlated-list { display: flex; flex-wrap: wrap; gap: 10px; }
        .correlated-card {
            min-width: 180px;
            max-width: 200px;
            width: 200px;
            height: 340px;
            background: #f8f9fa;
            border-radius: 8px;
            box-shadow: 0 1px 4px #0001;
            padding: 8px;
            transition: box-shadow 0.2s;
            cursor: pointer;
            display: flex;
            flex-direction: column;
            align-items: stretch;
        }
        .correlated-card:hover { box-shadow: 0 4px 16px #0002; background: #e9ecef; }
        .correlated-card .anime-title { font-size: 1em; }
        a.correlated-link { text-decoration: none; color: inherit; }
        .correlated-card .anime-cover {
            height: 180px;
            width: 100%;
            object-fit: cover;
            border-radius: 6px;
        }
        .correlated-card .correlated-content {
            flex: 1 1 auto;
            display: flex;
            flex-direction: column;
            justify-content: space-between;
        }
    </style>
    <script>
    function filterCorrelatedMusic() {
        var excludeMusic = document.getElementById('exclude_music_detail').checked;
        var excludeNotYet = document.getElementById('exclude_notyet_detail').checked;
        var cards = document.querySelectorAll('.correlated-card');
        var watchedCount = 0;
        var totalCount = 0;
        for (var i = 0; i < cards.length; i++) {
            var isMusic = cards[i].getAttribute('data-type') === 'MUSIC';
            var isNotYet = cards[i].getAttribute('data-status') === 'NOT_YET_RELEASED';
            var show = (!excludeMusic || !isMusic) && (!excludeNotYet || !isNotYet);
            cards[i].style.display = show ? '' : 'none';
            if (show) {
                totalCount++;
                if (cards[i].getAttribute('data-watched') === '1') watchedCount++;
            }
        }
        document.getElementById('watched_count').textContent = watchedCount;
        document.getElementById('total_correlated').textContent = totalCount;
    }
    window.addEventListener('DOMContentLoaded', function() {
        var excludeMusicToggle = document.getElementById('exclude_music_detail');
        var excludeNotYetToggle = document.getElementById('exclude_notyet_detail');
        if (excludeMusicToggle) {
            excludeMusicToggle.addEventListener('change', filterCorrelatedMusic);
        }
        if (excludeNotYetToggle) {
            excludeNotYetToggle.addEventListener('change', filterCorrelatedMusic);
        }
        filterCorrelatedMusic();
    });
    </script>
</head>
<body>
<div class="container mt-4">
    <a href="{{ url_for('index', user=user) }}" class="btn btn-secondary mb-3">&larr; Back to list</a>
    <div class="row">
        <div class="col-md-4">
            <img src="{{ anime.cover }}" class="img-fluid rounded" alt="cover">
        </div>
        <div class="col-md-8">
            <h2>{{ anime.title }}</h2>
            <div>Status: <b>{{ format_status(anime.status)|safe }}</b></div>
            <div>Type: <b>{{ format_type(anime.type) }}</b></div>
            <div>Episodes: <b>{{ anime.episodes if anime.episodes else '?' }}</b></div>
            <div>Latest aired episode: <b>{{ anime.latest_aired_episode if anime.latest_aired_episode else '?' }}</b></div>
            <div>Start date: <b>{{ start_date_fmt if start_date_fmt[:4] != '3098' else '?' }}</b></div>
            <div>Updated at: <b>{{ updated_date_fmt }}</b></div>
        </div>
    </div>
    <hr>
    <div class="form-check form-switch mb-3">
        <input class="form-check-input" type="checkbox" id="exclude_music_detail" checked>
        <label class="form-check-label" for="exclude_music_detail">Exclude music</label>
    </div>
    <div class="form-check form-switch mb-3">
        <input class="form-check-input" type="checkbox" id="exclude_notyet_detail">
        <label class="form-check-label" for="exclude_notyet_detail">Exclude not yet released</label>
    </div>
    <h4>Correlated Anime</h4>
    <div class="mb-2"><b>Completion:</b> <span class="watched" id="watched_count">{{ watched_count }}</span>/<span class="not-watched" id="total_correlated">{{ total_correlated }}</span></div>
    <div class="correlated-list mb-5">
    {% for related, watched, rel_start_date_fmt, rel_updated_date_fmt in correlated %}
        <a href="{{ url_for('anime_detail', anime_id=related.id, user=user) }}" class="correlated-link">
        <div class="correlated-card" data-type="{{ related.type }}" data-status="{{ related.status }}" data-watched="{{ 1 if watched else 0 }}">
            <img src="{{ related.cover }}" class="anime-cover mb-2">
            <div class="correlated-content">
                <div>
                    <div class="anime-title" title="{{ related.title }}">{{ related.title }}</div>
                    <div class="anime-meta">Status: {{ format_status(related.status)|safe }}<br>Episodes: {{ related.episodes if related.episodes else '?' }}</div>
                </div>
                <div>
                {% if watched %}
                    <div class="watched">Watched</div>
                {% else %}
                    <div class="not-watched">Not watched</div>
                {% endif %}
                </div>
            </div>
        </div>
        </a>
    {% endfor %}
    </div>
</div>
</body>
</html>
'''


def get_user_anime_ids(anilist_id: int) -> list[tuple[int, str]]:
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute("""
SELECT anime_id, a.related_to FROM user_anime ua join anime a on ua.anime_id=a.id WHERE ua.anilist_user_id=?
    """,
                   (anilist_id,)
                   )
    res = cursor.fetchall()
    conn.close()
    return res


def get_anilist_id_from_username(username: str) -> int | None:
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute(
        "SELECT anilist_id FROM users WHERE anilist_username=?", (username,))
    res = cursor.fetchone()
    conn.close()
    if res:
        return res[0]
    return None


def get_related_anime(anime_id: int, related_to: str | None = None) -> list[tuple[int, int]]:
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cursor = conn.cursor()
    related_to_values = []
    if related_to is None:
        cursor.execute("SELECT related_to FROM anime WHERE id=?", (anime_id,))
        res = cursor.fetchone()
        if not res or res[0] is None or res[0] == '':
            conn.close()
            return [(anime_id, 0)]
        related_to_values = res[0].split('|')
    else:
        related_to_values = related_to.split('|')
    related_string = ''
    for v in related_to_values:
        related_string += f"or '|'||related_to||'|' like '%|{v}|%' "
    related_string = related_string[3:]
    query = f"SELECT id, start_date FROM anime WHERE {related_string}"
    cursor.execute(query)
    all_anime = cursor.fetchall()
    if not all_anime or len(all_anime) == 0:
        conn.close()
        return [(anime_id, 0)]
    conn.close()
    return [(aid[0], aid[1]) for aid in all_anime]


def format_status(status: str):
    status = (status or '').upper()
    if status == 'FINISHED':
        return '<span class="badge bg-success">Finished</span>'
    elif status == 'RELEASING':
        return '<span class="badge bg-primary">Releasing</span>'
    elif status == 'NOT_YET_RELEASED':
        return '<span class="badge bg-secondary">Not yet released</span>'
    elif status == 'CANCELLED':
        return '<span class="badge bg-danger">Cancelled</span>'
    elif status == 'HIATUS':
        return '<span class="badge bg-warning text-dark">Hiatus (on hold)</span>'
    return f'<span class="badge bg-light text-dark">{status.title()}</span>'


app.jinja_env.globals.update(format_status_plain=format_status_plain)
app.jinja_env.globals.update(format_status=format_status)
app.jinja_env.globals.update(format_type=format_type)


def get_default_user() -> str:
    """User shown when no ?user= is given: DEFAULT_WEB_USER from the env,
    otherwise the first registered AniList username."""
    env_user = os.getenv("DEFAULT_WEB_USER", "").strip()
    if env_user:
        return env_user
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute(
        "SELECT anilist_username FROM users WHERE COALESCE(anilist_username, '') != '' ORDER BY id LIMIT 1")
    res = cursor.fetchone()
    conn.close()
    return res[0] if res else ''


def get_stats(anilist_id) -> dict:
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cur = conn.cursor()
    stats = {
        "anime_count": cur.execute("SELECT COUNT(*) FROM anime").fetchone()[0],
        "ungrouped": cur.execute("SELECT COUNT(*) FROM anime WHERE related_to = ''").fetchone()[0],
        "last_update": format_date(cur.execute("SELECT MAX(updated_at) FROM anime").fetchone()[0] or 0),
        "last_activity": None,
        "related_notified": 0,
    }
    if anilist_id:
        row = cur.execute("SELECT last_activity_checked FROM users WHERE anilist_id = ?", (anilist_id,)).fetchone()
        if row:
            stats["last_activity"] = format_date(row[0] or 0)
    try:
        stats["related_notified"] = cur.execute("SELECT COUNT(*) FROM related_notifications").fetchone()[0]
    except sqlite3.OperationalError:
        pass
    conn.close()
    return stats


def get_related_news(anilist_id) -> list:
    """Airing or announced anime in the user's groups that are not in their list."""
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cur = conn.cursor()
    watched = cur.execute(
        "SELECT a.id, a.title, a.related_to FROM user_anime ua JOIN anime a ON ua.anime_id = a.id WHERE ua.anilist_user_id = ?",
        (anilist_id,)).fetchall()
    watched_ids = set(w[0] for w in watched)
    group_to_title: dict[str, str] = {}
    for _, title, related_to in watched:
        for g in (related_to or '').split('|'):
            if g:
                group_to_title.setdefault(g, title)
    rows = cur.execute(
        """SELECT id, related_to FROM anime
           WHERE status IN ('RELEASING', 'NOT_YET_RELEASED') AND COALESCE(type, '') != 'MUSIC' AND related_to != ''""").fetchall()
    notified = set()
    try:
        notified = set(r[0] for r in cur.execute(
            """SELECT rn.anime_id FROM related_notifications rn JOIN users u ON u.telegram_id = rn.telegram_id
               WHERE u.anilist_id = ?""", (anilist_id,)).fetchall())
    except sqlite3.OperationalError:
        pass
    conn.close()
    news = []
    for anime_id, related_to in rows:
        if anime_id in watched_ids:
            continue
        common = set(v for v in related_to.split('|') if v) & group_to_title.keys()
        if not common:
            continue
        anime = get_anime_data(anime_id)
        if anime:
            news.append((anime, group_to_title[sorted(common)[0]], anime_id in notified))
    # airing first, then by start date
    news.sort(key=lambda n: (n[0].status != 'RELEASING', n[0].start_date or 0))
    return news


@app.route('/', methods=['GET'])
def index():
    start = time.time()
    user = request.args.get('user', '').strip() or get_default_user()
    log.debug(f"User: {user}")
    anime_list = None
    if user:
        anilist_id: str | int | None = None
        try:
            anilist_id = int(user)
        except ValueError:
            anilist_id = get_anilist_id_from_username(user)
        log.debug(f"Anilist id: {anilist_id}")
        if anilist_id:
            watched = get_user_anime_ids(anilist_id)
            anime_to_check: dict[int, str | None] = {}
            watched_ids: dict[int, bool] = {}
            for v in watched:
                anime_to_check[v[0]] = v[1]
                watched_ids[v[0]] = True
            anime_list = []
            for anime_id, _ in anime_to_check.items():
                if anime_to_check[anime_id] is None or '|' in (anime_to_check[anime_id] or ''):
                    continue
                group = get_related_anime(anime_id, anime_to_check[anime_id])
                main_id = int(anime_to_check[anime_id] or '0')
                for aid, _ in group:
                    if aid in anime_to_check:
                        anime_to_check[aid] = None
                main_anime = get_anime_data(main_id)
                if not main_anime:
                    continue
                start_date_fmt = format_date(main_anime.start_date)
                updated_date_fmt = format_date(main_anime.updated_date)
                total_correlated = len(group)
                not_watched = 0
                for rid, _ in group:
                    not_watched += 0 if rid in watched_ids else 1
                percent_not_watched = (
                    not_watched / total_correlated * 100) if total_correlated > 0 else 0
                music_correlated = 0
                music_not_watched = 0
                notyet_correlated = 0
                notyet_not_watched = 0
                for rid, _ in group:
                    anime_obj = get_anime_data(rid)
                    if anime_obj is not None and anime_obj.type == 'MUSIC':
                        music_correlated += 1
                        if rid not in watched_ids:
                            music_not_watched += 1
                    if anime_obj is not None and anime_obj.status == 'NOT_YET_RELEASED':
                        notyet_correlated += 1
                        if rid not in watched_ids:
                            notyet_not_watched += 1
                anime_list.append((main_anime, not_watched, total_correlated, percent_not_watched, start_date_fmt,
                                  updated_date_fmt, music_correlated, music_not_watched, notyet_correlated, notyet_not_watched))
            anime_list.sort(
                key=lambda x: (-x[3], -x[1], x[0].title.lower()), reverse=True)
    resolved_id = None
    if user:
        try:
            resolved_id = int(user)
        except ValueError:
            resolved_id = get_anilist_id_from_username(user)
    stats = get_stats(resolved_id)
    news = get_related_news(resolved_id) if resolved_id else []
    log.info(f"Time taken: {time.time() - start}")
    return render_template_string(HTML, user=user, anime_list=anime_list, stats=stats, news=news)


@app.route('/anime/<int:anime_id>')
def anime_detail(anime_id):
    user = request.args.get('user', '').strip()
    anilist_id = None
    if user:
        try:
            anilist_id = int(user)
        except ValueError:
            anilist_id = get_anilist_id_from_username(user)
    anime = get_anime_data(anime_id)
    start_date_fmt = format_date(anime.start_date) if anime else "-"
    updated_date_fmt = format_date(anime.updated_date) if anime else "-"
    related_ids = set([aid for aid, _ in get_related_anime(anime_id)])
    related_ids.add(anime_id)  # include itself
    watched_ids = set(aid for aid, _ in get_user_anime_ids(
        anilist_id)) if anilist_id else set()
    correlated = []
    watched_count = 0
    for rid in related_ids:
        related = get_anime_data(rid)
        if related:
            rel_start_date_fmt = format_date(related.start_date)
            rel_updated_date_fmt = format_date(related.updated_date)
            is_watched = related.id in watched_ids
            if is_watched:
                watched_count += 1
            correlated.append(
                (related, is_watched, rel_start_date_fmt, rel_updated_date_fmt))
    correlated.sort(key=lambda x: (x[0].start_date if x[0].start_date else 0))
    total_correlated = len(related_ids)
    return render_template_string(DETAIL_HTML, anime=anime, correlated=correlated, user=user, start_date_fmt=start_date_fmt, updated_date_fmt=updated_date_fmt, watched_count=watched_count, total_correlated=total_correlated)


if __name__ == '__main__':
    app.run(debug=True)
