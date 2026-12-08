#!/usr/bin/env python3
import argparse
import getpass
import inspect
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed

START_DIR = os.getcwd()
APP_DIR = os.path.expanduser(os.environ.get("VKMUSICFETCHER_HOME", "~/.local/share/vkmusicfetcher"))
os.makedirs(APP_DIR, exist_ok=True)
os.chdir(APP_DIR)

import vkpymusic
from vkpymusic import Service, TokenReceiver

CONFIG_PATH = os.path.join(APP_DIR, "config_vk.ini")
LEGACY_CONFIG_PATH = os.path.join(os.path.dirname(vkpymusic.__file__), "config_vk.ini")
DEFAULT_ROOT = os.path.expanduser("~/Music/vkmusicfetcher")
MIN_SIZE = 100_000
CHUNK = 100
FALLBACK_LIMIT = 1000
STATUS_MARK = {"ok": "+", "skip": "=", "nolink": "!", "fail": "x"}

PLAYLIST_RE = re.compile(r"playlist/(-?\d+)_(\d+)(?:_([0-9a-f]+))?")
TRACK_RE = re.compile(r"audio(-?\d+)_(\d+)(?:_([0-9a-f]+))?")


def fail(message):
    sys.exit(f"vkmusicfetcher: {message}")


def protect(path):
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)


def adopt_legacy_token():
    if os.path.isfile(CONFIG_PATH) or not os.path.isfile(LEGACY_CONFIG_PATH):
        return
    shutil.copyfile(LEGACY_CONFIG_PATH, CONFIG_PATH)
    protect(CONFIG_PATH)


def load_service():
    adopt_legacy_token()
    if not os.path.isfile(CONFIG_PATH):
        fail("нет токена, сначала выполни: vkmusicfetcher login")
    service = Service.parse_config(CONFIG_PATH)
    if service is None:
        fail("токен повреждён, выполни заново: vkmusicfetcher login")
    return service


def resolve_out(path):
    return os.path.abspath(os.path.join(START_DIR, os.path.expanduser(path)))


def safe_name(name):
    return re.sub(r'[\\/:*?"<>|]', "_", name).strip().strip(".")


def pick_folder(args, default_name, ask=False):
    if args.out:
        return resolve_out(args.out)
    name = args.name
    if name is None and ask and sys.stdin.isatty():
        name = input(f"название плейлиста (Enter = {default_name}): ")
    return os.path.join(DEFAULT_ROOT, safe_name(name or "") or default_name)


def match_role(name):
    n = name.lower()
    if "access" in n or "key" in n:
        return "key"
    if "offset" in n:
        return "offset"
    if "count" in n:
        return "count"
    if "owner" in n or n in ("user_id", "userid"):
        return "owner"
    if "playlist" in n or n in ("id", "album_id"):
        return "playlist"
    return None


def invoke(func, **values):
    kwargs = {}
    for name, param in inspect.signature(func).parameters.items():
        role = match_role(name)
        if role in values:
            kwargs[name] = values[role]
        elif param.default is inspect.Parameter.empty:
            fail(f"неизвестный параметр {name} у {func.__name__}")
    return func(**kwargs)


def count_of(service, user_id):
    try:
        total = invoke(service.get_count_by_user_id, owner=user_id)
    except Exception:
        return 0
    return total if isinstance(total, int) else 0


def fetch_all(service, user_id, limit):
    total = limit or count_of(service, user_id) or FALLBACK_LIMIT
    func = service.get_songs_by_userid
    if "offset" not in inspect.signature(func).parameters:
        return invoke(func, owner=user_id, count=total) or []
    songs = []
    while len(songs) < total:
        step = min(CHUNK, total - len(songs))
        chunk = invoke(func, owner=user_id, count=step, offset=len(songs)) or []
        if not chunk:
            break
        songs.extend(chunk)
    return songs


def fetch_playlist(service, link):
    found = PLAYLIST_RE.search(link)
    if not found:
        fail("не разобрал ссылку на плейлист")
    owner, playlist, key = int(found[1]), int(found[2]), found[3] or ""
    songs = invoke(
        service.get_songs_by_playlist_id,
        owner=owner,
        playlist=playlist,
        key=key,
        count=FALLBACK_LIMIT,
        offset=0,
    )
    return playlist, songs or []


def fetch_track(service, link):
    found = TRACK_RE.search(link)
    if not found:
        fail("не разобрал ссылку на трек")
    ref = f"{found[1]}_{found[2]}" + (f"_{found[3]}" if found[3] else "")
    for argument in ([ref], ref):
        try:
            songs = service.get_songs_by_id(argument)
        except Exception:
            continue
        if songs:
            return songs
    fail("не удалось получить трек по ссылке")


def download(song, folder):
    song.to_safe()
    label = str(song)
    path = os.path.join(folder, f"{label}.mp3")
    partial = path + ".part"
    if os.path.exists(path) and os.path.getsize(path) > MIN_SIZE:
        return "skip", label
    if not song.url:
        return "nolink", label
    command = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-i", song.url,
        "-vn", "-c:a", "libmp3lame", "-q:a", "2",
        "-f", "mp3", partial,
    ]
    for _ in range(2):
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=180)
        except subprocess.TimeoutExpired:
            continue
        if result.returncode == 0:
            os.replace(partial, path)
            return "ok", label
    if os.path.exists(partial):
        os.remove(partial)
    return "fail", label


def download_all(songs, folder, jobs):
    if not songs:
        fail("треков не найдено")
    os.makedirs(folder, exist_ok=True)
    total = len(songs)
    print(f"треков: {total} -> {folder}", flush=True)
    counts = {"ok": 0, "skip": 0, "nolink": 0, "fail": 0}
    problems = []
    pool = ThreadPoolExecutor(max_workers=jobs)
    futures = [pool.submit(download, song, folder) for song in songs]
    interrupted = False
    try:
        for done, future in enumerate(as_completed(futures), start=1):
            status, label = future.result()
            counts[status] += 1
            if status in ("fail", "nolink"):
                problems.append(label)
            print(f"[{done}/{total}] {STATUS_MARK[status]} {label}", flush=True)
    except KeyboardInterrupt:
        interrupted = True
        pool.shutdown(wait=False, cancel_futures=True)
    else:
        pool.shutdown()
    errors = counts["fail"] + counts["nolink"]
    handled = sum(counts.values())
    print(
        f"{'прервано' if interrupted else 'готово'}: обработано {handled}/{total}, "
        f"скачано {counts['ok']}, уже было {counts['skip']}, ошибок {errors}",
        flush=True,
    )
    if problems:
        print("не скачались:", flush=True)
        for label in problems:
            print(f"  {label}", flush=True)
        print("запусти команду ещё раз, чтобы повторить только их", flush=True)


def command_login(args):
    login = input("login: ")
    password = getpass.getpass("app password: ")
    receiver = TokenReceiver(login, password)
    if not receiver.auth():
        fail("не удалось получить токен")
    receiver.get_token()
    receiver.save_to_config(CONFIG_PATH)
    protect(CONFIG_PATH)
    print(f"токен сохранён: {CONFIG_PATH}")


def command_all(args):
    songs = fetch_all(load_service(), args.user_id, args.limit)
    download_all(songs, pick_folder(args, "all"), args.jobs)


def command_playlist(args):
    playlist, songs = fetch_playlist(load_service(), args.link)
    folder = pick_folder(args, f"playlist-{playlist}", ask=True)
    download_all(songs, folder, args.jobs)


def command_track(args):
    songs = fetch_track(load_service(), args.link)
    download_all(songs, pick_folder(args, "tracks"), args.jobs)


def build_parser():
    parser = argparse.ArgumentParser(prog="vkmusicfetcher")
    parser.add_argument("-v", "--verbose", action="store_true")
    commands = parser.add_subparsers(dest="command", required=True)

    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--name", help="название папки внутри ~/Music/vkmusicfetcher")
    shared.add_argument("--out", help="полный путь к папке для файлов")
    shared.add_argument("--jobs", type=int, default=3, help="параллельных загрузок")

    login = commands.add_parser("login", help="получить и сохранить токен")
    login.set_defaults(handler=command_login, needs_ffmpeg=False)

    everything = commands.add_parser("all", parents=[shared], help="вся твоя музыка")
    everything.add_argument("user_id", type=int, help="числовой id страницы")
    everything.add_argument("--limit", type=int, default=0, help="максимум треков")
    everything.set_defaults(handler=command_all, needs_ffmpeg=True)

    playlist = commands.add_parser("playlist", parents=[shared], help="плейлист по ссылке")
    playlist.add_argument("link")
    playlist.set_defaults(handler=command_playlist, needs_ffmpeg=True)

    track = commands.add_parser("track", parents=[shared], help="один трек по ссылке")
    track.add_argument("link")
    track.set_defaults(handler=command_track, needs_ffmpeg=True)

    return parser


def main():
    args = build_parser().parse_args()
    if not args.verbose:
        logging.disable(logging.INFO)
    if args.needs_ffmpeg and not shutil.which("ffmpeg"):
        fail("ffmpeg не найден в PATH")
    args.handler(args)


if __name__ == "__main__":
    main()
