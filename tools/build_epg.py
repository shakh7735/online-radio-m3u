"""Свой гид программы передач: только каналы нашего плейлиста, из нескольких источников.

Основной источник (epg.one) берётся по tvg-id плейлиста. Каналу, у которого в нём программы
нет или она кончилась, программа подставляется из запасного источника по явной таблице
epg/sources.json — не угадыванием по названию: одно имя носят разные каналы (H2 в гидах — это
и армянский H2, и History 2). Из источников берётся тот, у которого программа на сейчас есть и
длиннее вперёд.

Если основной источник перестал обновлять канал, которого нет в таблице, сборка ищет в запасных
источниках канал с той же сеткой: те же передачи в то же время (±5 минут) за последние трое суток.
Находка пишется в лог с пометкой «авто» — её стоит перенести в таблицу, пока сетки перекрываются.

Прошлое, которого нет в свежих источниках (запасные дают сутки назад, основной мог замолчать),
берётся из прошлого собранного гида — так архив не теряет неделю записи.

На выходе — XMLTV с id каналов, равными tvg-id плейлиста: приложения и вьювер берут его как
обычный гид. Окно — неделя назад (вся глубина записи) и всё, что есть вперёд.

  python3 tools/build_epg.py [папка-для-скачанного] [выходной.xml.gz]

Без зависимостей: стандартная библиотека Python 3.9+.
"""
import datetime as dt
import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLAYLIST = os.path.join(ROOT, "playlist", "def_tv.m3u")
CONFIG = json.load(open(os.path.join(ROOT, "epg", "sources.json"), encoding="utf-8"))
CACHE = sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, ".epg-cache")
OUT = sys.argv[2] if len(sys.argv) > 2 else os.path.join(ROOT, ".epg-cache", "epg.xml.gz")

NOW = dt.datetime.now(dt.timezone.utc)
BACK = NOW - dt.timedelta(hours=168)
# Основной источник годен, если программы на канал хватает хотя бы на столько вперёд
ENOUGH_AHEAD = dt.timedelta(hours=12)
MAX_DESC = 400


def playlist_channels():
    """tvg-id → название и логотип из плейлиста (каналы без tvg-id гида не получат)."""
    out = {}
    for line in open(PLAYLIST, encoding="utf-8-sig"):
        if not line.startswith("#EXTINF"):
            continue
        tvg = re.search(r'tvg-id="([^"]+)"', line)
        if not tvg:
            continue
        logo = re.search(r'tvg-logo="([^"]*)"', line)
        out.setdefault(tvg.group(1), {"name": line.rsplit(",", 1)[1].strip(), "logo": logo.group(1) if logo else ""})
    return out


def download(name, url):
    """Через curl, если он есть: сам ходит по редиректам и берёт системные сертификаты."""
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, f"{name}.xml.gz")
    agent = "Mozilla/5.0 (ElabTV EPG builder)"
    if shutil.which("curl"):
        subprocess.run(["curl", "-sSfL", "--retry", "3", "-m", "900", "-A", agent, "-o", path + ".part", url], check=True)
    else:
        req = urllib.request.Request(url, headers={"User-Agent": agent})
        with urllib.request.urlopen(req, timeout=900) as resp, open(path + ".part", "wb") as out:
            while chunk := resp.read(1 << 20):
                out.write(chunk)
    os.replace(path + ".part", path)
    return path


def parse_time(value):
    value = (value or "").strip()
    d = dt.datetime.strptime(value[:14].ljust(14, "0"), "%Y%m%d%H%M%S")
    zone = value[14:].strip() or "+0000"
    sign = 1 if zone[0] == "+" else -1
    return (d - sign * dt.timedelta(hours=int(zone[1:3]), minutes=int(zone[3:5]))).replace(tzinfo=dt.timezone.utc)


def read_guide(path, wanted=None):
    """Программа и иконки каналов (wanted=None — всех): {id: {"icon": …, "programmes": [(start, stop, title, desc)]}}."""
    data = {cid: {"icon": "", "programmes": []} for cid in wanted or ()}
    with gzip.open(path, "rb") as raw:
        for _, el in ET.iterparse(raw, events=("end",)):
            if el.tag == "programme":
                cid = el.get("channel")
                if wanted is None:
                    data.setdefault(cid, {"icon": "", "programmes": []})
                if cid in data:
                    try:
                        start, stop = parse_time(el.get("start")), parse_time(el.get("stop"))
                    except (ValueError, IndexError):
                        start = stop = None
                    if start and stop > start and stop >= BACK:
                        title = (el.findtext("title") or "").strip()
                        desc = (el.findtext("desc") or "").strip()[:MAX_DESC]
                        data[cid]["programmes"].append((start, stop, title, desc))
                el.clear()
            elif el.tag == "channel":
                cid = el.get("id")
                icon = el.find("icon")
                if wanted is None:
                    data.setdefault(cid, {"icon": "", "programmes": []})
                if cid in data and icon is not None and not data[cid]["icon"]:
                    data[cid]["icon"] = icon.get("src") or ""
                el.clear()
    for entry in data.values():
        entry["programmes"].sort()
    return data


def coverage(programmes):
    """(есть ли передача на сейчас, до какого момента программа)."""
    if not programmes:
        return False, BACK
    on_air = any(s <= NOW < e for s, e, _, _ in programmes)
    return on_air, max(e for _, e, _, _ in programmes)


def title_key(title):
    """Название без пометок источника: «х/ф Зов волка» и «Зов волка.» — одна передача."""
    t = re.sub(r"^(х/ф|т/с|м/ф|м/с|д/ф|д/с)\s+", "", title.strip().lower().replace("ё", "е"))
    t = re.sub(r"\s*(┊.*|\.\s*сезон.*)$", "", t)
    return re.sub(r"[^\w]+", " ", t).strip()


def borrow_descs(programmes, donors):
    """Описания по названию у каналов-доноров: та же фильмотека, другая сетка."""
    descs = {}
    for donor in donors:
        for _, _, title, desc in donor["programmes"]:
            if desc:
                descs.setdefault(title_key(title), desc)
    return [(s, e, t, d or descs.get(title_key(t), "")) for s, e, t, d in programmes]


def slot(start):
    return int(start.timestamp()) // 300


class Matcher:
    """Поиск в запасных гидах канала с той же сеткой, что у канала основного гида."""
    RECENT = dt.timedelta(hours=72)

    def __init__(self, guides):
        self.guides = guides
        self.index = {}
        for src, guide in guides.items():
            for cid, entry in guide.items():
                for start, _, title, _ in entry["programmes"]:
                    key = title_key(title)
                    if key:
                        self.index.setdefault((slot(start), key), set()).add((src, cid))

    def agreement(self, programmes, other):
        """(совпало, сравнимо): передачи programmes, которые есть в other в то же время под тем же названием."""
        if not programmes or not other:
            return 0, 0
        keys = {(slot(s), title_key(t)) for s, _, t, _ in other}
        lo, hi = other[0][0], other[-1][0]
        sel = [(s, title_key(t)) for s, _, t, _ in programmes if lo <= s <= hi and s >= NOW - self.RECENT]
        hits = sum(1 for s, k in sel if any((slot(s) + d, k) in keys for d in (-1, 0, 1)))
        return hits, len(sel)

    def find(self, programmes):
        """Лучший (источник, id) с совпадением не меньше 80% и хотя бы двумя передачами, или None."""
        votes = {}
        for s, _, t, _ in programmes:
            if s < NOW - self.RECENT:
                continue
            found = set()
            for d in (-1, 0, 1):
                found |= self.index.get((slot(s) + d, title_key(t)), set())
            for cand in found:
                votes[cand] = votes.get(cand, 0) + 1
        best = None
        for cand, _ in sorted(votes.items(), key=lambda kv: -kv[1])[:5]:
            src, cid = cand
            alt = self.guides[src][cid]["programmes"]
            hits, total = self.agreement(programmes, alt)
            if hits >= 2 and hits >= 0.8 * total:
                rank = (coverage(alt), hits / total, hits)
                if best is None or rank > best[0]:
                    best = (rank, cand)
        return best and best[1]


def splice(newer, older):
    """Программа newer, а до её начала — передачи older (последняя обрезается по стыку)."""
    if not older:
        return newer
    if not newer:
        return older
    cut = newer[0][0]
    head = [(s, min(e, cut), t, d) for s, e, t, d in older if s < cut]
    return head + newer


def fmt(t):
    return t.strftime("%Y%m%d%H%M%S +0000")


def main():
    channels = playlist_channels()
    fallback = CONFIG["fallback"]
    desc_from = CONFIG.get("descriptions", {})
    wanted = {CONFIG["primary"]: set(channels)}
    for donors in desc_from.values():
        wanted[CONFIG["primary"]].update(donors)

    guides = {}
    for src, url in CONFIG["sources"].items():
        print(f"{src}: качаю…", flush=True)
        # запасные читаются целиком: в них ищется канал с той же сеткой
        guides[src] = read_guide(download(src, url), wanted.get(src))
    previous = {}
    if CONFIG.get("previous"):
        try:
            previous = read_guide(download("previous", CONFIG["previous"]), set(channels))
        except (subprocess.CalledProcessError, OSError, ET.ParseError, EOFError) as err:
            print(f"прошлый гид не взят: {err}")
    matcher = Matcher({src: g for src, g in guides.items() if src != CONFIG["primary"]})
    empty = {"icon": "", "programmes": []}

    chosen = {}
    report = []
    for tvg in channels:
        primary = guides[CONFIG["primary"]].get(tvg, empty)
        best, label = primary, CONFIG["primary"]
        on_air, until = coverage(primary["programmes"])
        if not (on_air and until >= NOW + ENOUGH_AHEAD):
            def take(src, sid, mark=""):
                nonlocal best, label
                alt = guides[src].get(sid, empty)
                if coverage(alt["programmes"]) > coverage(best["programmes"]):
                    best, label = dict(alt), f"{src}:{sid}{mark}"
                    if not best["icon"]:
                        best["icon"] = primary["icon"]

            if tvg in fallback:
                take(*fallback[tvg])
            on, till = coverage(best["programmes"])
            if not (on and till >= NOW + ENOUGH_AHEAD):
                # таблица проверена по эфиру, автопоиск — только когда её не хватило
                auto = matcher.find(primary["programmes"])
                if auto:
                    take(*auto, " авто")
            if best is not primary:
                # прошлое основного гида — только если его сетка та же, что у замены
                hits, total = matcher.agreement(primary["programmes"], best["programmes"])
                if hits >= 2 and hits >= 0.8 * total:
                    best["programmes"] = splice(best["programmes"], primary["programmes"])
        best = {**best, "programmes": splice(best["programmes"], previous.get(tvg, empty)["programmes"])}
        if tvg in desc_from:
            donors = [guides[CONFIG["primary"]][d] for d in desc_from[tvg]]
            best = {**best, "programmes": borrow_descs(best["programmes"], donors)}
        if best["programmes"]:
            chosen[tvg] = best
        report.append((channels[tvg]["name"], label, *coverage(best["programmes"])))

    tv = ET.Element("tv", {"generator-info-name": "ElabTV EPG (epg.one + запасные источники)"})
    for tvg, entry in chosen.items():
        ch = ET.SubElement(tv, "channel", {"id": tvg})
        ET.SubElement(ch, "display-name", {"lang": "ru"}).text = channels[tvg]["name"]
        icon = entry["icon"] or channels[tvg]["logo"]
        if icon:
            ET.SubElement(ch, "icon", {"src": icon})
    for tvg, entry in chosen.items():
        for start, stop, title, desc in entry["programmes"]:
            p = ET.SubElement(tv, "programme", {"start": fmt(start), "stop": fmt(stop), "channel": tvg})
            ET.SubElement(p, "title", {"lang": "ru"}).text = title or "Без названия"
            if desc:
                ET.SubElement(p, "desc", {"lang": "ru"}).text = desc

    os.makedirs(os.path.dirname(OUT) or ".", exist_ok=True)
    body = ET.tostring(tv, encoding="utf-8", xml_declaration=True)
    with open(OUT, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as out:
        out.write(body)

    with_now = sum(1 for r in report if r[2])
    print(f"каналов в плейлисте с tvg-id: {len(channels)}, в гиде: {len(chosen)}, с передачей сейчас: {with_now}")
    print(f"размер: {os.path.getsize(OUT) / 1e6:.1f} МБ → {OUT}")
    for name, label, on_air, until in report:
        if label != CONFIG["primary"] or not on_air:
            print(f"  {name:28} {label:28} {'сейчас есть' if on_air else 'нет сейчас':12} до {until:%d.%m %H:%M}")


if __name__ == "__main__":
    main()
