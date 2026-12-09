import sqlite3
import time
import custom_config
from custom_dataclasses import AnimeData, AnimeRelation
from custom_logging import set_logger

from utils import send_telegram_notification

log = set_logger("DATABASE_INTERACTOR")

NO_OLD_DATA_FOUND_STATUS = "NO_OLD_DATA_FOUND"


def add_column(table_name, column_name, column_type):
    log.info(f"\t\t[.] Adding column {column_name} on table {table_name}")
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cur = conn.cursor()
    cur.execute(f"PRAGMA table_info({table_name});")
    columns = [row[1] for row in cur.fetchall()]

    if column_name not in columns:
        cur.execute(
            f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type};")
        conn.commit()
        log.info(
            f"\t\t[+] Column {column_name} on table {table_name} added successfully")
    else:
        log.info(
            f"\t\t[-] Column {column_name} on table {table_name} was already present")

    conn.close()


def run_migrations():
    """Run all database migrations in order"""
    log.info("\t[.] Running migrations commands")
    add_column("anime", "updated_at", "INTEGER DEFAULT 0")
    add_column("anime_relations", "date_update_found", "INTEGER DEFAULT 0")
    add_column("users", "telegram_id", "INTEGER DEFAULT -1")
    add_column("anime", "start_date", "INTEGER DEFAULT 0")
    add_column("anime", "old_status", "TEXT")
    add_column("users", "anilist_username", "TEXT")
    add_column("user_anime", "list_status", "TEXT")
    create_related_notifications_table()
    create_ignored_groups_table()
    regroup_if_needed()
    reseed_related_if_needed()
    log.info("\t[-] Done running migrations")


RELATED_NOTIFY_STATUSES = ("NOT_YET_RELEASED", "RELEASING", "FINISHED")
RELATED_SKIP_TYPES = ("MUSIC",)


def create_related_notifications_table():
    """Creates the table that tracks which related anime were already
    notified. The first time it is created, every anime that would be
    notified right now is marked as already notified, so that users do not
    receive notifications for things released in the past."""
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cur = conn.cursor()
    cur.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='related_notifications'")
    exists = cur.fetchone() is not None
    cur.execute("""
        CREATE TABLE IF NOT EXISTS related_notifications (
            telegram_id INTEGER,
            anime_id INTEGER,
            status TEXT,
            notified_at INTEGER DEFAULT (strftime('%s','now')),
            PRIMARY KEY (telegram_id, anime_id, status)
        );
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        );
    """)
    conn.commit()
    conn.close()
    if exists:
        return
    log.info("\t\t[.] Seeding related_notifications with the current state (no backfill)")
    baseline = int(time.time())
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cur = conn.cursor()
    cur.execute(
        "INSERT OR REPLACE INTO settings (key, value) VALUES ('related_baseline', ?)", (str(baseline),))
    conn.commit()
    conn.close()
    seed = _compute_related_candidates(ignore_baseline=True)
    mark_related_notified([(t, a, st) for t, a, st, _ in seed])
    log.info(f"\t\t[+] Seeded {len(seed)} related anime as already notified")


def create_ignored_groups_table():
    """Series (groups) a user marked as "not interested anymore"."""
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ignored_anime (
            anilist_id INTEGER,
            anime_id INTEGER,
            created_at INTEGER DEFAULT (strftime('%s','now')),
            PRIMARY KEY (anilist_id, anime_id)
        );
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ignored_groups (
            anilist_id INTEGER,
            group_id TEXT,
            created_at INTEGER DEFAULT (strftime('%s','now')),
            PRIMARY KEY (anilist_id, group_id)
        );
    """)
    conn.commit()
    conn.close()


def get_ignored_groups(anilist_id: int) -> set[str]:
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    try:
        rows = conn.execute(
            "SELECT group_id FROM ignored_groups WHERE anilist_id = ?", (anilist_id,)).fetchall()
    except sqlite3.OperationalError:
        rows = []
    conn.close()
    return set(r[0] for r in rows)


def set_group_ignored(anilist_id: int, group_id: str, ignored: bool):
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    if ignored:
        conn.execute(
            "INSERT OR IGNORE INTO ignored_groups (anilist_id, group_id) VALUES (?, ?)", (anilist_id, group_id))
    else:
        conn.execute(
            "DELETE FROM ignored_groups WHERE anilist_id = ? AND group_id = ?", (anilist_id, group_id))
    conn.commit()
    conn.close()


def get_ignored_anime(anilist_id: int) -> set[int]:
    """Single entries of a series the user is not interested in (e.g. specials)."""
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    try:
        rows = conn.execute(
            "SELECT anime_id FROM ignored_anime WHERE anilist_id = ?", (anilist_id,)).fetchall()
    except sqlite3.OperationalError:
        rows = []
    conn.close()
    return set(r[0] for r in rows)


def set_anime_ignored(anilist_id: int, anime_id: int, ignored: bool):
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    if ignored:
        conn.execute(
            "INSERT OR IGNORE INTO ignored_anime (anilist_id, anime_id) VALUES (?, ?)", (anilist_id, anime_id))
    else:
        conn.execute(
            "DELETE FROM ignored_anime WHERE anilist_id = ? AND anime_id = ?", (anilist_id, anime_id))
    conn.commit()
    conn.close()


# Relations that do NOT make two anime part of the same series. "OTHER" is
# used by AniList for music videos, collaborations and studio promos, and it
# was chaining unrelated shows together (e.g. Chainsaw Man and The Apothecary
# Diaries).
GROUPING_SKIP_RELATIONS = ("CHARACTER", "OTHER")
GROUPING_VERSION = 3
# Entries that can join a series but never link two series together: music
# videos and one-episode ONAs (promos/PVs: the Annecy festival promo chained
# One Piece to Dragon Ball).
NON_BRIDGING_TYPES = ('MUSIC',)


def is_non_bridging(anime_type: str | None, episodes: int | None) -> bool:
    t = (anime_type or '').upper()
    return t in NON_BRIDGING_TYPES or (t == 'ONA' and (episodes or 0) <= 1)
FAR_FUTURE_TS = 4102444800


def pick_group_id(members: list[tuple[int, str, int, bool]]) -> int:
    """members: (id, type, start_date, has_parent). The group is named after
    the earliest main-story, non-music entry."""
    def key(m):
        anime_id, anime_type, start, has_parent = m
        start = start if start and 0 < start < FAR_FUTURE_TS else FAR_FUTURE_TS
        return ((anime_type or '') == 'MUSIC', has_parent, start, anime_id)
    return min(members, key=key)[0]


def compute_all_groups(conn) -> dict[int, int]:
    """Group every anime in the DB using only the stored relations (no API).
    Music videos join the series of one neighbour but never bridge two series."""
    cur = conn.cursor()
    info = {r[0]: (r[1], r[2], r[3]) for r in cur.execute("SELECT id, type, start_date, episodes FROM anime")}
    has_parent: set[int] = set()
    edges: list[tuple[int, int]] = []
    music_links: dict[int, list[int]] = {}
    for a, b, rel in cur.execute("SELECT primary_anilist_id, related_anilist_id, relation_type FROM anime_relations"):
        if rel == "PARENT":
            has_parent.add(a)
        if rel in GROUPING_SKIP_RELATIONS or a not in info or b not in info or a == b:
            continue
        a_music = is_non_bridging(info[a][0], info[a][2])
        b_music = is_non_bridging(info[b][0], info[b][2])
        if a_music and b_music:
            continue
        if a_music:
            music_links.setdefault(a, []).append(b)
        elif b_music:
            music_links.setdefault(b, []).append(a)
        else:
            edges.append((a, b))

    parent = {i: i for i in info}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for a, b in edges:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb
    for m, neighbours in music_links.items():
        parent[find(m)] = find(min(neighbours))

    components: dict[int, list[int]] = {}
    for i in info:
        components.setdefault(find(i), []).append(i)
    result: dict[int, int] = {}
    for ids in components.values():
        gid = pick_group_id([(i, info[i][0], info[i][1], i in has_parent) for i in ids])
        for i in ids:
            result[i] = gid
    return result


def regroup_if_needed():
    """One-off migration: rebuild every group with the current rules, then mark
    whatever would be notified now as already notified (no backfill)."""
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cur = conn.cursor()
    row = cur.execute("SELECT value FROM settings WHERE key='grouping_version'").fetchone()
    if row and int(row[0]) >= GROUPING_VERSION:
        conn.close()
        return
    if cur.execute("SELECT COUNT(*) FROM anime").fetchone()[0] == 0:
        cur.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('grouping_version', ?)", (str(GROUPING_VERSION),))
        conn.commit()
        conn.close()
        return
    log.info("\t\t[.] Rebuilding anime groups")
    groups = compute_all_groups(conn)
    cur.executemany("UPDATE anime SET related_to = ? WHERE id = ?",
                    [(str(g), i) for i, g in groups.items()])
    cur.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('grouping_version', ?)", (str(GROUPING_VERSION),))
    cur.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('related_baseline', ?)", (str(int(time.time())),))
    conn.commit()
    conn.close()
    seed = _compute_related_candidates(ignore_baseline=True)
    mark_related_notified([(t, a, st) for t, a, st, _ in seed])
    log.info(f"\t\t[+] Rebuilt {len(set(groups.values()))} groups, marked {len(seed)} related anime as already notified")


def _split_groups(related_to: str | None) -> set[str]:
    return set(v for v in (related_to or '').split('|') if v)


def _compute_related_candidates(ignore_baseline: bool = False) -> list[tuple[int, int, str, str]]:
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cur = conn.cursor()
    baseline = 0
    if not ignore_baseline:
        cur.execute("SELECT value FROM settings WHERE key='related_baseline'")
        row = cur.fetchone()
        baseline = int(row[0]) if row else int(time.time())

    cur.execute("SELECT telegram_id, anilist_id FROM users WHERE telegram_id != -1 AND anilist_id != -1")
    users = cur.fetchall()

    status_ph = ','.join('?' * len(RELATED_NOTIFY_STATUSES))
    type_ph = ','.join('?' * len(RELATED_SKIP_TYPES))
    cur.execute(
        f"""SELECT id, status, related_to, updated_at FROM anime
            WHERE status IN ({status_ph}) AND COALESCE(type,'') NOT IN ({type_ph})
              AND related_to != '' AND updated_at > ?""",
        (*RELATED_NOTIFY_STATUSES, *RELATED_SKIP_TYPES, baseline)
    )
    anime_rows = cur.fetchall()

    cur.execute("SELECT telegram_id, anime_id, status FROM related_notifications")
    already = set(cur.fetchall())
    notified_anime = set((t, a) for t, a, _ in already)

    result: list[tuple[int, int, str, str]] = []
    for telegram_id, anilist_id in users:
        cur.execute(
            """SELECT a.id, a.title, a.related_to, ua.list_status FROM user_anime ua
                JOIN anime a ON ua.anime_id = a.id
                WHERE ua.anilist_user_id = ?""", (anilist_id,))
        rows = cur.fetchall()
        # anime you already finished don't need news; the ones you are
        # watching or planning still do (e.g. a season airing while you follow it)
        completed_ids = set(w[0] for w in rows if w[3] in COMPLETED_STATUSES)
        # only series you actually watched something of, not just planned
        watched = [(i, t, r) for i, t, r, st in rows if st not in NOT_WATCHED_STATUSES]
        group_to_title: dict[str, str] = {}
        for _, title, related_to in watched:
            for g in _split_groups(related_to):
                group_to_title.setdefault(g, title)
        ignored = get_ignored_groups(anilist_id)
        ignored_anime = get_ignored_anime(anilist_id)
        for anime_id, status, related_to, _ in anime_rows:
            if anime_id in ignored_anime or _split_groups(related_to) & ignored:
                continue
            if anime_id in completed_ids:
                continue
            common = _split_groups(related_to) & group_to_title.keys()
            if not common:
                continue
            if (telegram_id, anime_id, status) in already:
                continue
            # Finished anime are only interesting if we were already following them
            if status == "FINISHED" and (telegram_id, anime_id) not in notified_anime and not ignore_baseline:
                continue
            result.append((telegram_id, anime_id, status, group_to_title[sorted(common)[0]]))
    conn.close()
    return result


def get_related_anime_candidates() -> list[tuple[int, int, str, str]]:
    """Returns (telegram_id, anime_id, status, watched_title) for every
    related anime the user has not been notified about in its current status."""
    return _compute_related_candidates()


def mark_related_notified(rows: list[tuple[int, int, str]]):
    if not rows:
        return
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    conn.executemany(
        "INSERT OR IGNORE INTO related_notifications (telegram_id, anime_id, status) VALUES (?, ?, ?)", rows)
    conn.commit()
    conn.close()


def init_db():
    log.info("[.] Initializing database")
    log.info("\t[.] Checking and adding tables")
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            telegram_handle TEXT,
            anilist_id INTEGER,
            last_activity_checked INTEGER DEFAULT 0
        );
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS anime (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT,
            type TEXT,
            status TEXT,
            cover TEXT,
            episodes INTEGER,
            latest_aired_episode INTEGER,
            related_to TEXT DEFAULT ''
        );
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS user_anime (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            anilist_user_id INTEGER,
            anime_id INTEGER,
            notified_episode INTEGER DEFAULT 0,
            UNIQUE(anilist_user_id, anime_id)
        );
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS anime_relations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            primary_anilist_id INTEGER,
            related_anilist_id INTEGER,
            relation_type TEXT,
            UNIQUE(primary_anilist_id, related_anilist_id)
        );
    """)
    conn.commit()
    conn.close()
    log.info("\t[-] Done checking and adding tables")
    run_migrations()
    log.info("[-] Done initializing database")


def add_anime_bulk(anime_list: list[AnimeData]) -> bool:
    log.info(f"[.] Adding bulk anime list to db (length: {len(anime_list)})")
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cursor = conn.cursor()
    try:
        for anime in anime_list:
            old_status = NO_OLD_DATA_FOUND_STATUS
            related_to = ''
            cursor.execute(
                """SELECT status, updated_at, related_to FROM anime WHERE id = ?""",
                (anime.id,),
            )
            res = cursor.fetchall()
            if len(res) > 0:
                if res[0][1] > anime.updated_date:
                    log.debug(
                        f"[?] Did not update anime {anime.id}: update date {anime.updated_date} < current date {res[0][0]}")
                    continue
                related_to = res[0][2]
                old_status = res[0][0]

            cursor.execute(
                """
                INSERT OR REPLACE INTO anime (
                    id, title, type, status, cover, episodes, latest_aired_episode, updated_at, start_date, old_status, related_to
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    anime.id,
                    anime.title,
                    anime.type,
                    anime.status,
                    anime.cover,
                    anime.episodes,
                    anime.latest_aired_episode,
                    anime.updated_date,
                    anime.start_date,
                    old_status,
                    related_to
                )
            )
        conn.commit()
        log.info("[+] Bulk insert successful")
    except Exception as e:
        log.error(f"[!] Error during bulk insert: {e}")
        return False
    finally:
        conn.close()
    return True


def add_relations_bulk(relations_list: list[AnimeRelation]) -> bool:
    log.info(
        f"[.] Adding bulk relations list to db (length: {len(relations_list)})")
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cursor = conn.cursor()
    try:
        for relation in relations_list:
            cursor.execute(
                """SELECT date_update_found, relation_type FROM anime_relations WHERE primary_anilist_id=? AND related_anilist_id = ?""",
                (relation.primary_anilist_id, relation.related_anilist_id),
            )
            res = cursor.fetchall()
            if len(res) > 0 and len(res[0]) == 2:
                if res[0][0] >= relation.date_update_found:
                    log.debug(
                        f"[?] Did not update relation {relation.primary_anilist_id}->{relation.related_anilist_id}: update_date {relation.date_update_found} > {res[0][0]})")
                    continue
                if res[0][1] == relation.relation_type:
                    continue
            cursor.execute(
                """
                INSERT OR REPLACE INTO anime_relations (
                    primary_anilist_id, related_anilist_id, relation_type, date_update_found
                ) VALUES (?, ?, ?, ?)
                """,
                (
                    relation.primary_anilist_id,
                    relation.related_anilist_id,
                    relation.relation_type,
                    relation.date_update_found
                )
            )
            cursor.execute(
                """
                UPDATE anime SET related_to = '' WHERE id = ?
                """,
                (relation.primary_anilist_id,)
            )
        conn.commit()
        log.info("[+] Bulk insert successful")
    except Exception as e:
        log.error(f"[!] Error during bulk insert: {e}")
        return False
    finally:
        conn.close()
    return True


def add_user_anime_bulk(anime_ids: list[int], user_id: int) -> bool:
    log.info(
        f"[.] Adding bulk user_anime (user_id: {user_id}, len anime_ids: {len(anime_ids)})")
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cursor = conn.cursor()
    try:
        # notified_episode starts at the episodes already aired: adding an
        # anime to the list (e.g. marking it completed) must not trigger an
        # "episode out" notification. If the anime is not in the DB yet it
        # stays NULL and the baseline is set silently once it shows up.
        cursor.executemany(
            """
            INSERT OR IGNORE INTO user_anime (
                anilist_user_id, anime_id, notified_episode
            ) VALUES (
                ?, ?,
                (SELECT COALESCE(latest_aired_episode, episodes, 0) FROM anime WHERE id = ?)
            )
            """,
            [
                (
                    user_id,
                    anime_id,
                    anime_id
                )
                for anime_id in anime_ids
            ]
        )
        conn.commit()
        log.info("[+] Bulk insert into user_anime successful")
        return True
    except Exception as e:
        log.error(f"[!] Error during bulk insert into user_anime: {e}")
        return False
    finally:
        conn.close()
    return True


def delete_user_anime_bulk(anime_ids: list[int], user_id: int) -> bool:
    log.info(
        f"[.] Deleting bulk user_anime (user_id: {user_id}, len anime_ids: {len(anime_ids)})")
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cursor = conn.cursor()
    cursor.executemany(
        """
        DELETE FROM user_anime WHERE anilist_user_id=? AND anime_id=?
        """,
        [
            (user_id, anime_id)
            for anime_id in anime_ids
        ]
    )
    conn.commit()
    log.info("[+] Bulk delete from user_anime successful")
    return True


def get_last_user_activity(user_id: int) -> int:
    log.info(f"[.] Getting last user activity (userid: {user_id})")
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute(
        """SELECT last_activity_checked FROM users WHERE anilist_id = ?""",
        (user_id,),
    )
    res = cursor.fetchall()
    conn.close()
    if len(res) != 1 or len(res[0]) != 1:
        log.info("[+] Activity date not found, returning 0")
        return 0
    log.info(f"[+] Found activity date: {res[0][0]}")
    return res[0][0]


def check_anime_in_db(anime_id: int) -> bool:
    log.info(f"[.] Checking if anime is already in db {anime_id}")
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute(
        """SELECT id FROM anime WHERE id = ?""",
        (anime_id,),
    )
    res = cursor.fetchall()
    conn.close()
    if len(res) != 1 or len(res[0]) != 1:
        log.info("[-] Anime not in db")
        return False
    log.info("[+] Anime is in db")
    return True


# list statuses of series you haven't started
NOT_WATCHED_STATUSES = ('PLANNING', 'DROPPED', 'NOT_IN_LIST')
# list statuses that count as "completed" (None = not synced yet)
COMPLETED_STATUSES = ('COMPLETED', 'REPEATING', None)
RELATED_RULES_VERSION = 2


def reseed_related_if_needed():
    """When the rules for related notifications change, mark whatever they
    would notify right now as already notified, so nothing old is sent."""
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    row = conn.execute("SELECT value FROM settings WHERE key='related_rules_version'").fetchone()
    conn.close()
    if row and int(row[0]) >= RELATED_RULES_VERSION:
        return
    seed = _compute_related_candidates(ignore_baseline=True)
    mark_related_notified([(t, a, st) for t, a, st, _ in seed])
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('related_rules_version', ?)", (str(RELATED_RULES_VERSION),))
    conn.commit()
    conn.close()
    log.info(f"\t\t[+] Related rules v{RELATED_RULES_VERSION}: marked {len(seed)} related anime as already notified")


def set_user_list_statuses(user_id: int, statuses: dict[int, str]) -> int:
    """Store the AniList list status of each anime. Anime missing from
    user_anime (and not dropped) are added with the usual episode baseline.
    Rows are never deleted here: dropped entries are handled by activities."""
    missing = [aid for aid, st in statuses.items() if st != 'DROPPED']
    add_user_anime_bulk(missing, user_id)
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    conn.executemany(
        "UPDATE user_anime SET list_status = ? WHERE anilist_user_id = ? AND anime_id = ?",
        [(st, user_id, aid) for aid, st in statuses.items()])
    # rows that are no longer in the AniList list at all
    if statuses:
        placeholders = ','.join('?' * len(statuses))
        conn.execute(
            f"UPDATE user_anime SET list_status = 'NOT_IN_LIST' WHERE anilist_user_id = ? AND anime_id NOT IN ({placeholders})",
            (user_id, *statuses.keys()))
    conn.commit()
    conn.close()
    return len(statuses)


def get_anilist_username(user_id: int) -> str | None:
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    row = conn.execute("SELECT anilist_username FROM users WHERE anilist_id = ?", (user_id,)).fetchone()
    conn.close()
    return row[0] if row and row[0] else None


def user_has_unknown_list_status(user_id: int) -> bool:
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    row = conn.execute(
        "SELECT 1 FROM user_anime WHERE anilist_user_id = ? AND list_status IS NULL LIMIT 1", (user_id,)).fetchone()
    conn.close()
    return row is not None


def get_user_id_list() -> list[int]:
    log.info("[.] Getting user id list")
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute(
        """SELECT anilist_id FROM users""",
    )
    res = cursor.fetchall()
    conn.close()
    return [r[0] for r in res] or []


def update_last_user_activity(user_id: int, last_activity: int):
    log.info(
        f"[.] Updating last user activity for user_id {user_id} and new activity {last_activity}")
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute(
        """UPDATE users SET last_activity_checked=? WHERE anilist_id=?""",
        (last_activity, user_id, ),
    )
    conn.commit()
    conn.close()
    return


def get_last_updated_at() -> int:
    log.info("[.] Getting user id list")
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute(
        """SELECT updated_at FROM anime ORDER BY updated_at DESC LIMIT 1 """,
    )
    res = cursor.fetchall()
    conn.close()
    if len(res) != 1 or len(res[0]) != 1:
        return 0
    return res[0][0]


def get_anime_data(anime_id: int) -> AnimeData | None:
    log.debug(f"[.] Getting anime data for anime {anime_id}")
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute(
        """SELECT title,type,status,cover,episodes,latest_aired_episode,start_date,updated_at FROM anime WHERE id=?""",
        (anime_id,)
    )
    res = cursor.fetchall()
    conn.close()
    anime: AnimeData | None = None
    if len(res) == 1 and len(res[0]) == 8:
        anime = AnimeData(
            id=anime_id,
            title=res[0][0],
            type=res[0][1],
            status=res[0][2],
            cover=res[0][3],
            episodes=res[0][4],
            latest_aired_episode=res[0][5],
            start_date=res[0][6],
            updated_date=res[0][7]
        )
    log.debug(f"[i] Done getting data for anime {anime_id}")
    return anime


def get_anime_relations(anime_id: int) -> list[AnimeRelation] | None:
    log.debug(f"\t\t\t[.] Getting anime relations for anime {anime_id}")
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute(
        """SELECT related_anilist_id, relation_type, date_update_found FROM anime_relations WHERE primary_anilist_id=?""",
        (anime_id,)
    )
    res = cursor.fetchall()
    conn.close()
    relation_list: list[AnimeRelation] = []
    for v in res:
        if len(v) != 3:
            log.error(
                "\t\t\t[!] Data returned from the get_relation query is broken!")
            return None
        relation_list.append(AnimeRelation(
            primary_anilist_id=anime_id,
            related_anilist_id=v[0],
            relation_type=v[1],
            date_update_found=v[2]
        ))
    log.debug(f"[i] Done getting relations for anime {anime_id}")
    return relation_list


def update_anime_related_to(anime_id: int, relation_id: int):
    log.debug(f"[.] Getting anime relations for anime {anime_id}")
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute(
        """SELECT status, old_status, related_to FROM anime WHERE id = ?""",
        (anime_id,),
    )
    res = cursor.fetchall()
    if not res or len(res) == 0:
        log.error(
            f"[!] Can't update anime relation because anime does not exists {anime_id} {relation_id}")
        return
    if len(res[0]) != 3:
        log.error(
            f"[!] Something went wrong while extracting anime information during relation {anime_id}->{relation_id} insertion")
        return
    related_string = ''
    if len(res[0]) == 3 and len(res[0][2]) > 0:
        related_string = res[0][2] + '|'
    if str(relation_id) not in related_string.split('|'):
        cursor.execute(
            """UPDATE anime SET related_to = ? WHERE id=?""",
            (related_string+str(relation_id), anime_id)
        )
    if res[0][1] == NO_OLD_DATA_FOUND_STATUS or res[0][1] is None:
        user_ids = get_user_ids_for_anime(anime_id)
        if user_ids:
            anime = get_anime_data(anime_id)
            if not anime:
                log.warning(
                    f"[!] Could not find anime with id {anime_id} for notification")
            for u in user_ids:
                send_telegram_notification(u, anime, "new")  # type: ignore
    elif res[0][0] != res[0][1]:
        user_ids = get_user_ids_for_anime(anime_id)
        if user_ids:
            anime = get_anime_data(anime_id)
            if not anime:
                log.warning(
                    f"[!] Could not find anime with id {anime_id} for notification")
            for u in user_ids:
                send_telegram_notification(
                    u, anime, "status_change")  # type: ignore

    conn.commit()
    conn.close()
    log.debug(f"[i] Done getting relations for anime {anime_id}")
    return


def find_next_unrelated_anime(offset: int) -> int | None:
    log.debug("[.] Getting unrelated anime")
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute(
        """SELECT id FROM anime WHERE related_to='' limit 1 offset ?""",
        (offset,)
    )
    res = cursor.fetchall()
    conn.close()
    if len(res) != 1:
        log.debug("[i] No unrelated anime found")
        return None
    if len(res[0]) != 1:
        log.error(
            "[!] Could not find unrelated anime, error in the database result")
        return None
    log.debug(f"[i] Done getting unrelated anime (id: {res[0][0]})")
    return res[0][0]


def get_telegram_id_list() -> list[int]:
    log.info("[.] Getting telegram id list")
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute(
        """SELECT telegram_id FROM users WHERE telegram_id != -1""",
    )
    res = cursor.fetchall()
    conn.close()
    return [r[0] for r in res] or []


def update_anilist_username(telegram_id: int, anilist_username: str):
    log.info(
        f"[.] Upsert user: telegram_id={telegram_id}, anilist_username={anilist_username}")
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT anilist_id FROM users WHERE telegram_id=?
        """,
        (telegram_id,)
    )
    res = cursor.fetchall()
    if not res:
        raise Exception(
            "Something went wrong, user missing but it should not be missing")
    if len(res) == 1:
        cursor.execute(
            """
            DELETE FROM user_anime WHERE anilist_user_id=?
            """,
            (res[0][0],)
        )
    cursor.execute(
        """
        UPDATE users SET anilist_username=?,anilist_id=-1 WHERE telegram_id=?
        """,
        (anilist_username, telegram_id)
    )
    conn.commit()
    conn.close()
    log.info("[+] update anilist username done")


def get_user_info_by_telegram_id(telegram_id: int):
    log.info(f"[.] Getting user info for telegram_id={telegram_id}")
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT anilist_username, anilist_id, last_activity_checked
        FROM users WHERE telegram_id = ?
        """,
        (telegram_id,)
    )
    res = cursor.fetchone()
    conn.close()
    if res:
        return {
            "anilist_username": res[0],
            "anilist_id": res[1],
            "last_activity_checked": res[2]
        }
    return None


def check_and_update_telegram_user(telegram_id: int, telegram_handle: str | None) -> bool:
    log.info(
        f"[.] Checking/updating user: telegram_id={telegram_id}, telegram_handle={telegram_handle}")
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT id FROM users WHERE telegram_id = ? AND telegram_handle=?",
                   (telegram_id, telegram_handle))
    res = cursor.fetchone()
    if res and len(res) == 1:
        return True
    cursor.execute(
        "SELECT id, telegram_handle FROM users WHERE telegram_id = ?", (telegram_id,))
    user_by_id = cursor.fetchone()
    cursor.execute(
        "SELECT id, telegram_id FROM users WHERE telegram_handle = ?", (telegram_handle,))
    user_by_handle = cursor.fetchone()
    if user_by_id and user_by_handle:
        cursor.execute(
            "UPDATE users SET telegram_id=-1 WHERE telegram_id=?", (telegram_id,))
        cursor.execute("UPDATE users SET telegram_id=? WHERE telegram_handle=?",
                       (telegram_id, telegram_handle))
        conn.commit()
        conn.close()
        return True
    elif user_by_id:
        cursor.execute("UPDATE users SET telegram_handle=? WHERE telegram_id=?",
                       (telegram_handle, telegram_id))
        conn.commit()
        conn.close()
        return True
    elif user_by_handle:
        cursor.execute("UPDATE users SET telegram_id=? WHERE telegram_handle=?",
                       (telegram_id, telegram_handle))
    conn.commit()
    conn.close()
    return True


def get_users_missing_ani_id():
    log.info("[.] Getting users with missing anilist_id")
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT telegram_id, anilist_username FROM users WHERE anilist_id = -1 AND anilist_username IS NOT NULL AND anilist_username != ''
        """
    )
    res = cursor.fetchall()
    conn.close()
    return res


def update_user_anilist_id(telegram_id: int, anilist_id: int):
    log.info(
        f"[.] Updating anilist_id for telegram_id={telegram_id} to {anilist_id}")
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute(
        """
        UPDATE users SET anilist_id=? WHERE telegram_id=?
        """,
        (anilist_id, telegram_id)
    )
    conn.commit()
    conn.close()


def get_user_ids_for_anime(anime_id: int) -> list[int] | None:
    log.info(f"[.] Getting user ids for anime_id={anime_id}")
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT telegram_id FROM user_anime join users on user_anime.anilist_user_id = users.anilist_id WHERE user_anime.anime_id = ?
        """,
        (anime_id,)
    )
    res = cursor.fetchall()
    conn.close()
    if res is None:
        return None
    return [r[0] for r in res]


def add_user(telegram_id: int, telegram_handle: str):
    log.info(
        f"[.] Adding user: telegram_id={telegram_id}, telegram_handle={telegram_handle}")
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO users (telegram_id, telegram_handle, anilist_username, anilist_id)
        VALUES (?, ?, ?, ?)
        """,
        (telegram_id, telegram_handle, "", -1)
    )
    conn.commit()
    conn.close()
