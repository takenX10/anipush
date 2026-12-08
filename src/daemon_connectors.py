import sqlite3

from custom_logging import set_logger
from anilist_api_interactor import get_user_list_statuses, get_anilist_id_from_username, get_anime_data_from_id, get_new_updates, get_new_user_activity, get_watched_anime
from custom_dataclasses import AnimeData, AnimeRelation
from db_interactor import add_anime_bulk, add_relations_bulk, add_user_anime_bulk, check_anime_in_db, delete_user_anime_bulk, find_next_unrelated_anime, get_anime_data, get_anime_relations, get_last_updated_at, get_last_user_activity, get_user_id_list, get_users_missing_ani_id, update_anime_related_to, update_last_user_activity, update_user_anilist_id, send_telegram_notification, get_related_anime_candidates, mark_related_notified, pick_group_id, GROUPING_SKIP_RELATIONS, is_non_bridging, set_user_list_statuses, get_anilist_username, user_has_unknown_list_status
from utils import send_healthcheck
import custom_config
log = set_logger("DAEMON_CONNECTORS")


ANIME_TO_SEARCH: list[int] = []


def sync_user_activity(user_id: int):
    """Read the user's new AniList activity and update their list."""
    log.info(f"\t[.] Starting check for user {user_id}")
    last_activity = get_last_user_activity(user_id)
    log.info(f"\t[o] Previous last activity found {last_activity}")
    activities, deleted_activities, max_activity_date = get_new_user_activity(
        user_id, last_activity)
    log.info(f"\t[o] Found {len(activities)} new user activities")
    delete_user_anime_bulk(deleted_activities, user_id)
    add_user_anime_bulk(activities, user_id)
    update_last_user_activity(user_id, max_activity_date)
    if activities or deleted_activities or user_has_unknown_list_status(user_id):
        sync_user_list_status(user_id)
    log.info(f"\t[.] Done new activity check for user {user_id}")
    return len(activities), len(deleted_activities)


def sync_user_list_status(user_id: int) -> bool:
    """Read the status (planning, watching, completed...) of the whole list."""
    username = get_anilist_username(user_id)
    if not username:
        return False
    statuses = get_user_list_statuses(username)
    if statuses is None:
        return False
    set_user_list_statuses(user_id, statuses)
    return True


def fetch_missing_user_anime(user_id: int) -> int:
    """Download from AniList the anime in the user's list that are not in the DB yet."""
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    missing = [r[0] for r in conn.execute(
        """SELECT ua.anime_id FROM user_anime ua LEFT JOIN anime a ON a.id = ua.anime_id
           WHERE ua.anilist_user_id = ? AND a.id IS NULL""", (user_id,)).fetchall()]
    conn.close()
    if not missing:
        return 0
    datas = get_anime_data_from_id(missing)
    if not datas:
        return 0
    anime_list: list[AnimeData] = []
    relations: list[AnimeRelation] = []
    for v in datas:
        anime_list.append(v[0])
        relations += v[1]
    add_anime_bulk(anime_list)
    add_relations_bulk(relations)
    # the user already has these in their list: grouping them later must not
    # send a "new anime found" notification
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    conn.executemany("UPDATE anime SET old_status = status WHERE id = ?", [(a.id,) for a in anime_list])
    conn.commit()
    conn.close()
    return len(anime_list)


def check_new_user_activity():
    log.info("[.] Checking new user activity")
    for user_id in get_user_id_list():
        sync_user_activity(user_id)
        fetch_missing_user_anime(user_id)
    log.info("[+] Done checking new user activity")


def get_anime(anime_id: int, update_anime=True) -> tuple[AnimeData, list[AnimeRelation]] | None:
    global ANIME_TO_SEARCH
    anime: AnimeData | None = get_anime_data(anime_id)
    relations: list[AnimeRelation] | None = get_anime_relations(anime_id)
    if anime is None or relations is None:
        if anime_id not in ANIME_TO_SEARCH:
            ANIME_TO_SEARCH.append(anime_id)
        if not update_anime:
            return None
        datas = get_anime_data_from_id([anime_id])
        if datas is None or len(datas) != 1:
            log.error(f"[!] Unable to find anime data! {anime_id}")
            return None
        if not add_anime_bulk([datas[0][0]]):
            log.error(f"[!] Error identifying anime {anime_id}")
            return None
        if not add_relations_bulk(datas[0][1]):
            log.error(f"[!] Error identifying anime relations {anime_id}")
        return datas[0]

    return (anime, relations)


# We need to pass the parents parameter because of a misconfiguration on the
# Anilist api. Sometimes two items are parent of each other (idk??), so we need
# to check this in order to exit the deadlock
def update_database_relations(anime_id: int, parents: list[int] = []) -> bool:
    log.debug(f"[.] Updating database relations for anime {anime_id}")
    res = get_anime(anime_id, False)
    if res is None:
        log.error(f"[!] Could not update anime database, can't find anime {str(anime_id)}!")
        return False
    for rel in res[1]:
        if rel.relation_type == "PARENT":
            if rel.related_anilist_id in parents:
                log.error(
                    f"[!] Anilist api has an error, two anime ({anime_id} and {rel.related_anilist_id}) are parent of each other"
                )
                return False
            success = update_database_relations(rel.related_anilist_id, parents + [rel.related_anilist_id])
            log.debug(
                f"[!] Done updating database relations for anime {anime_id}, has parents"
            )
            return success

    anime_to_check: list[int] = [anime_id]
    anime_checked: dict[int, bool] = {}
    main_story_anime: list[AnimeData] = []
    spinoff_anime: list[AnimeData] = []
    has_parents = False

    while len(anime_to_check) > 0:
        current_id = anime_to_check.pop()
        if current_id in anime_checked and anime_checked[current_id] is True:
            continue
        res = get_anime(current_id, True)
        if res is None:
            log.error(f"[!] Could not update anime database, can't find anime {str(current_id)}!")
            return False
        has_parents = False
        # music videos join a series but never link two series together
        expand = current_id == anime_id or not is_non_bridging(res[0].type, res[0].episodes)
        for rel in res[1]:
            if rel.relation_type in GROUPING_SKIP_RELATIONS:
                continue
            if rel.relation_type == "PARENT":
                has_parents = True
                continue
            if not expand:
                continue
            if rel.related_anilist_id in anime_checked and anime_checked[rel.related_anilist_id]:
                continue
            anime_to_check.append(rel.related_anilist_id)

        if has_parents:
            if current_id not in spinoff_anime:
                spinoff_anime.append(res[0])
        else:
            if current_id not in main_story_anime:
                main_story_anime.append(res[0])
        anime_checked[res[0].id] = True
    anime_data_list = main_story_anime+spinoff_anime
    spinoff_ids = set(a.id for a in spinoff_anime)
    min_id = pick_group_id([(a.id, a.type, a.start_date, a.id in spinoff_ids) for a in anime_data_list])

    for a in anime_data_list:
        update_anime_related_to(a.id, min_id)
    log.debug(f"[+] Done updating database relations for anime {anime_id}")
    return True


def update_anime_database():
    global ANIME_TO_SEARCH
    get_new_updates(get_last_updated_at(), True)
    offset = 0
    previous_id = -1
    while True:
        related_id = find_next_unrelated_anime(offset)
        if related_id is None:
            if len(ANIME_TO_SEARCH) == 0:
                return
            datas = get_anime_data_from_id(ANIME_TO_SEARCH)
            if datas is None:
                log.error(f"[!] Unable to find anime data! {id}")
                return None
            anime_list: list[AnimeData] = []
            relations: list[AnimeRelation] = []
            for v in datas:
                anime_list.append(v[0])
                relations += v[1]
            if not add_anime_bulk(anime_list):
                log.error(f"[!] Error identifying anime {id}")
                return None
            if not add_relations_bulk(relations):
                log.error(f"[!] Error identifying anime relations {id}")
            ANIME_TO_SEARCH = []
            continue
        # This could happen because there is an error in the anilist api
        # And some relations are missing. So even though the update relations
        # returns a success, the unrelated anime remains the same
        if previous_id == related_id:
            offset += 1
            continue
        previous_id = related_id
        success = update_database_relations(related_id)
        if not success:
            offset += 1


def process_users_with_missing_anilist_id():
    users = get_users_missing_ani_id()
    for telegram_id, anilist_username in users:
        anilist_id = get_anilist_id_from_username(anilist_username)
        if not anilist_id:
            log.error(
                f"[!] Could not find anilist_id for username {anilist_username}")
            continue

        anime_ids = get_watched_anime(anilist_username)
        if not anime_ids:
            log.warning(
                f"[!] No watched anime found for user {anilist_username}")
            continue
        anime_to_get: list[int] = []
        for anime_id in anime_ids:
            if not check_anime_in_db(anime_id):
                anime_to_get.append(anime_id)
        if len(anime_to_get) > 0:
            anime_data = get_anime_data_from_id(anime_to_get)
            if anime_data and len(anime_data) > 0:
                anime_list: list[AnimeData] = []
                relations_list: list[AnimeRelation] = []
                for v in anime_data:
                    anime_list.append(v[0])
                    relations_list += v[1]
                add_anime_bulk(anime_list)
                add_relations_bulk(relations_list)
        update_user_anilist_id(telegram_id, anilist_id)
        add_user_anime_bulk(anime_ids, anilist_id)
        log.info(
            f"[+] Processed user {anilist_username} (anilist_id={anilist_id})")


def notify_users_anime_updates():
    log.info("[.] Checking for new anime episodes to notify users (optimized)")
    conn = sqlite3.connect(custom_config.DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute("""
        SELECT ua.notified_episode, u.telegram_id, a.id, ua.anilist_user_id,
            COALESCE(a.latest_aired_episode, a.episodes, 0) as max_ep
        FROM user_anime ua
        JOIN users u ON ua.anilist_user_id = u.anilist_id
        JOIN anime a ON ua.anime_id = a.id
        WHERE u.telegram_id != -1
          AND (ua.notified_episode IS NULL
               OR COALESCE(a.latest_aired_episode, a.episodes, 0) > ua.notified_episode)
    """)
    rows = cursor.fetchall()
    if rows and len(rows) > 0:
        for notified_episode, telegram_id, anime_id, anilist_user_id, max_ep in rows:
            # NULL = added to the list before the anime was in the DB: only
            # record the current episode, nothing new has aired for the user
            if notified_episode is not None and notified_episode > -1:
                anime = get_anime_data(anime_id)
                if not anime or anime is None:
                    log.warning(
                        f"[!] Could not find anime with id {anime_id} for notification")
                send_telegram_notification(
                    telegram_id, anime, "episode_update")
            cursor.execute(
                "UPDATE user_anime SET notified_episode=? WHERE anilist_user_id=? AND anime_id=?",
                (max_ep, anilist_user_id, anime_id)
            )
            conn.commit()
    conn.close()
    log.info(
        f"[+] Done notifying users about new anime episodes, notified {len(rows)} updates")


def notify_users_related_anime():
    """Notify users about new or changed anime that belong to a group they
    already watched something from, even if the anime is not in their list."""
    log.info("[.] Checking related anime to notify users")
    candidates = get_related_anime_candidates()
    for telegram_id, anime_id, status, watched_title in candidates:
        anime = get_anime_data(anime_id)
        if anime is None:
            log.warning(f"[!] Could not find anime with id {anime_id} for related notification")
            continue
        send_telegram_notification(telegram_id, anime, "related", watched_title)
        mark_related_notified([(telegram_id, anime_id, status)])
    log.info(f"[+] Done notifying related anime, notified {len(candidates)} updates")


def main_daemon_job():
    update_anime_database()
    check_new_user_activity()
    process_users_with_missing_anilist_id()
    notify_users_anime_updates()
    notify_users_related_anime()
    send_healthcheck()