import base64
import csv
import hashlib
import html
import io
import json
import mimetypes
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

import streamlit as st
import streamlit.components.v1 as components
from google import genai
from google.genai import types
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload
from google.oauth2.credentials import Credentials
from PIL import Image, ImageOps
from pydantic import BaseModel


class PosterInfo(BaseModel):
    title: str
    media_type: str


# Google Drive tənzimləmələri (Streamlit Secrets üzərindən)
FOLDER_ID = st.secrets.get("GDRIVE_FOLDER_ID", "1bvGVt8HUmIRgANssOP2doW1pYf52GuZX")
SCOPES = ["https://www.googleapis.com/auth/drive.file"]

# Ümumi ayarlar
MOVIE_FOLDER_NAME = "Filmlər"
SERIES_FOLDER_NAME = "Seriallar"
FOLDER_MIME = "application/vnd.google-apps.folder"
WATCHLIST_NAME = "watchlist.json"
MAX_FILES = 15
BACKGROUND_FILE = Path(__file__).parent / "background.jpg"
TMDB_IMG = "https://image.tmdb.org/t/p/"

PAGE_HOME = "Ana səhifə"
PAGE_WATCH = "İstək siyahısı"
PAGE_MANUAL = "Şəkillə poster əlavə et"
PAGE_CSV = "IMDb CSV ilə əlavə et"
PAGE_SEARCH = "Ad ilə axtar"
PAGES = [PAGE_HOME, PAGE_WATCH, PAGE_MANUAL, PAGE_CSV, PAGE_SEARCH]

MARVEL_COMPANIES = "420|7505|19551|13252"  # Marvel Studios, Entertainment, Television, Animation

SECTIONS = [
    ("top", "⭐ İzləmədiyiniz yüksək reytinqlilər"),
    ("new", "🆕 Yeni çıxanlar"),
    ("gems", "💎 Gizli incilər"),
    ("adult", "🔞 18+ yaş məhdudiyyəti"),
    ("soon", "📅 Yaxında çıxacaqlar"),
]


# ---------------------------------------------------------------- Google Drive
def authenticate_google_drive():
    if st.session_state.get("drive_service"):
        return st.session_state["drive_service"]
    try:
        # Streamlit Cloud-da st.secrets["google_oauth"] içində client_id, client_secret və refresh_token saxlayın
        oauth_cfg = st.secrets.get("google_oauth")
        if not oauth_cfg:
            st.error("Google Drive üçün `google_oauth` ayarları `st.secrets` daxilində tapılmadı.")
            return None

        creds = Credentials(
            token=None,
            refresh_token=oauth_cfg["refresh_token"],
            token_uri="https://oauth2.googleapis.com/token",
            client_id=oauth_cfg["client_id"],
            client_secret=oauth_cfg["client_secret"],
            scopes=SCOPES,
        )
        service = build("drive", "v3", credentials=creds)
        st.session_state["drive_service"] = service
        return service
    except Exception as e:
        st.error(f"Xəta: {e}")
        return None


def get_or_create_folder(drive_service, name: str) -> str:
    """Əsas qovluğun içində alt qovluğu tapır, yoxdursa yaradır."""
    cache = st.session_state.setdefault("folder_ids", {})
    if name in cache:
        return cache[name]

    query = (
        f"name = '{name}' and '{FOLDER_ID}' in parents "
        f"and mimeType = '{FOLDER_MIME}' and trashed = false"
    )
    found = drive_service.files().list(q=query, fields="files(id)").execute()
    if found.get("files"):
        folder_id = found["files"][0]["id"]
    else:
        metadata = {"name": name, "mimeType": FOLDER_MIME, "parents": [FOLDER_ID]}
        folder_id = drive_service.files().create(body=metadata, fields="id").execute()["id"]

    cache[name] = folder_id
    return folder_id


def list_files(drive_service, folder_id: str):
    files, page_token = [], None
    while True:
        result = drive_service.files().list(
            q=f"'{folder_id}' in parents and trashed = false",
            fields="nextPageToken, files(id, name, mimeType, md5Checksum, appProperties)",
            pageSize=1000,
            pageToken=page_token,
        ).execute()
        files.extend(result.get("files", []))
        page_token = result.get("nextPageToken")
        if not page_token:
            return files


def normalize(text: str) -> str:
    return "".join(c for c in text.lower() if c.isalnum())


def get_library(force: bool = False) -> dict:
    """Diskdəki posterlərin siyahısı (sayğaclar, təkrar yoxlaması, izlənənlər)."""
    if force:
        st.session_state.pop("library", None)
    if st.session_state.get("library"):
        return st.session_state["library"]

    drive_service = authenticate_google_drive()
    if not drive_service:
        raise RuntimeError("Drive xidməti başlamadı.")

    lib = {
        "hashes": set(),
        "imdb_ids": set(),
        "tmdb_keys": set(),
        "names": set(),
        "counts": {"film": 0, "serial": 0},
        "files": [],
    }
    folders = [
        (FOLDER_ID, None),  # əvvəllər birbaşa əsas qovluğa yüklənənlər
        (get_or_create_folder(drive_service, MOVIE_FOLDER_NAME), "film"),
        (get_or_create_folder(drive_service, SERIES_FOLDER_NAME), "serial"),
    ]
    for folder_id, kind in folders:
        for f in list_files(drive_service, folder_id):
            if kind:
                lib["counts"][kind] += 1
            if f.get("md5Checksum"):
                lib["hashes"].add(f["md5Checksum"])
            props = f.get("appProperties") or {}
            if props.get("imdb_id"):
                lib["imdb_ids"].add(props["imdb_id"])
            if props.get("tmdb_key"):
                lib["tmdb_keys"].add(props["tmdb_key"])
            is_image = (f.get("mimeType") or "").startswith("image/")
            if kind and is_image:
                stem = f["name"].rsplit(".", 1)[0]
                if not props.get("tmdb_key"):
                    lib["names"].add(normalize(stem))
                lib["files"].append(
                    {"id": f["id"], "name": stem, "kind": kind, "tmdb_key": props.get("tmdb_key")}
                )

    st.session_state["library"] = lib
    return lib


def upload_poster_to_drive(file_bytes: bytes, file_name: str, mime_type: str, media_type: str, props: dict = None) -> bool:
    drive_service = authenticate_google_drive()
    if not drive_service:
        st.error("Drive xidməti başlamadı.")
        return False

    try:
        folder_name = SERIES_FOLDER_NAME if media_type == "serial" else MOVIE_FOLDER_NAME
        folder_id = get_or_create_folder(drive_service, folder_name)
        file_metadata = {"name": file_name, "parents": [folder_id]}
        if props:
            file_metadata["appProperties"] = props
        media = MediaIoBaseUpload(
            io.BytesIO(file_bytes), mimetype=mime_type, resumable=True
        )
        drive_service.files().create(
            body=file_metadata, media_body=media, fields="id"
        ).execute()
        if props and props.get("tmdb_key"):
            remove_from_watchlist(props["tmdb_key"])  # yüklənən istək siyahısından silinir
        return True
    except Exception as e:
        st.error(f"Yükləmə xətası verdi ({file_name}): {e}")
        return False


# ------------------------------------------------------------------ İstək siyahısı
def load_watchlist():
    if "watchlist" in st.session_state:
        return
    st.session_state["watchlist"] = []
    drive_service = authenticate_google_drive()
    if not drive_service:
        return
    try:
        query = f"name = '{WATCHLIST_NAME}' and '{FOLDER_ID}' in parents and trashed = false"
        found = drive_service.files().list(q=query, fields="files(id)").execute().get("files", [])
        if found:
            st.session_state["watchlist_file_id"] = found[0]["id"]
            content = drive_service.files().get_media(fileId=found[0]["id"]).execute()
            st.session_state["watchlist"] = json.loads(content.decode("utf-8"))
    except Exception as e:
        st.warning(f"İstək siyahısı oxunmadı: {e}")


def save_watchlist():
    drive_service = authenticate_google_drive()
    if not drive_service:
        return
    try:
        data = json.dumps(st.session_state["watchlist"], ensure_ascii=False).encode("utf-8")
        media = MediaIoBaseUpload(io.BytesIO(data), mimetype="application/json")
        file_id = st.session_state.get("watchlist_file_id")
        if file_id:
            drive_service.files().update(fileId=file_id, media_body=media).execute()
        else:
            created = drive_service.files().create(
                body={"name": WATCHLIST_NAME, "parents": [FOLDER_ID]}, media_body=media, fields="id"
            ).execute()
            st.session_state["watchlist_file_id"] = created["id"]
    except Exception as e:
        st.toast(f"İstək siyahısı yadda saxlanmadı: {e}")


def toggle_watchlist(item: dict):
    wl = st.session_state["watchlist"]
    if any(w["key"] == item["key"] for w in wl):
        st.session_state["watchlist"] = [w for w in wl if w["key"] != item["key"]]
    else:
        wl.append({k: item.get(k) for k in ("key", "kind", "title", "year", "poster_path")})
    save_watchlist()


def remove_from_watchlist(key: str):
    wl = st.session_state.get("watchlist")
    if wl and any(w["key"] == key for w in wl):
        st.session_state["watchlist"] = [w for w in wl if w["key"] != key]
        save_watchlist()


# --------------------------------------------------------------------- TMDB
def http_get(url: str) -> bytes:
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=20) as response:
                return response.read()
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == 2:
                raise
            time.sleep(2)


def tmdb_get(path: str, params: dict = None) -> dict:
    query = {"api_key": st.secrets.get("TMDB_API_KEY"), "language": "en-US"}
    query.update(params or {})
    return json.loads(http_get(f"https://api.themoviedb.org/3{path}?{urllib.parse.urlencode(query)}"))


def find_by_imdb(imdb_id: str, media_type: str):
    """IMDb ID-yə görə TMDB qeydini tapır: (qeyd, 'movie' | 'tv')."""
    found = tmdb_get(f"/find/{imdb_id}", {"external_source": "imdb_id"})
    order = ["tv_results", "movie_results"] if media_type == "serial" else ["movie_results", "tv_results"]
    for key in order:
        if found.get(key):
            return found[key][0], ("tv" if key == "tv_results" else "movie")
    return None, None


def lookup_tmdb(title: str, media_type: str) -> dict:
    """Gemini-nin tapdığı adla TMDB-də axtarıb ID-ləri qaytarır."""
    kind = "tv" if media_type == "serial" else "movie"
    results = tmdb_get(f"/search/{kind}", {"query": title}).get("results") or []
    if not results:
        return {}
    props = {"tmdb_key": f"{kind}:{results[0]['id']}"}
    imdb_id = tmdb_get(f"/{kind}/{results[0]['id']}/external_ids").get("imdb_id")
    if imdb_id:
        props["imdb_id"] = imdb_id
    return props


def build_item(r: dict, kind: str):
    if not r.get("poster_path"):
        return None
    date_str = r.get("release_date") or r.get("first_air_date") or ""
    return {
        "key": f"{kind}:{r['id']}",
        "kind": kind,
        "title": r.get("title") or r.get("name") or "?",
        "year": date_str[:4],
        "date": date_str,
        "rating": round(r.get("vote_average") or 0, 1),
        "popularity": r.get("popularity") or 0,
        "poster_path": r["poster_path"],
    }


def fetch_adult(kind: str):
    """18+ filmlər (ABŞ: R / NC-17) və seriallar (TV-MA)."""
    if kind == "movie":
        items = []
        for page in range(1, 4):
            data = tmdb_get("/discover/movie", {
                "include_adult": "false", "sort_by": "popularity.desc", "certification_country": "US",
                "certification.gte": "R", "vote_count.gte": "200", "page": page,
            })
            items += [build_item(r, "movie") for r in data.get("results", [])]
        return [i for i in items if i]

    candidates = []
    for page in range(1, 4):
        data = tmdb_get("/discover/tv", {
            "include_adult": "false", "sort_by": "popularity.desc", "vote_count.gte": "300", "page": page,
        })
        candidates += [i for i in (build_item(r, "tv") for r in data.get("results", [])) if i]

    def is_mature(item):
        try:
            ratings = tmdb_get(f"/tv/{item['key'].split(':')[1]}/content_ratings").get("results", [])
        except Exception:
            return False
        return any(r.get("iso_3166_1") == "US" and r.get("rating") == "TV-MA" for r in ratings)

    with ThreadPoolExecutor(max_workers=8) as pool:
        flags = list(pool.map(is_mature, candidates))
    return [i for i, mature in zip(candidates, flags) if mature]


@st.cache_data(ttl=3600, show_spinner=False)
def fetch_section(kind: str, section: str, today_iso: str):
    if section == "adult":
        return fetch_adult(kind)

    today = date.fromisoformat(today_iso)
    date_key = "primary_release_date" if kind == "movie" else "first_air_date"
    if section == "top":
        path, pages, params = f"/{kind}/top_rated", 3, {}
    else:
        path, pages = f"/discover/{kind}", 2
        params = {"include_adult": "false", "sort_by": "popularity.desc"}
        if section == "new":
            params[f"{date_key}.gte"] = (today - timedelta(days=90)).isoformat()
            params[f"{date_key}.lte"] = today.isoformat()
        elif section == "gems":
            params.update({
                "sort_by": "vote_average.desc",
                "vote_average.gte": "7.5",
                "vote_count.gte": "300",
                "vote_count.lte": "3000" if kind == "movie" else "1500",
            })
        elif section == "soon":
            params[f"{date_key}.gte"] = (today + timedelta(days=1)).isoformat()
            params[f"{date_key}.lte"] = (today + timedelta(days=180)).isoformat()

    items = []
    for page in range(1, pages + 1):
        data = tmdb_get(path, dict(params, page=page))
        items += [build_item(r, kind) for r in data.get("results", [])]
    return [i for i in items if i]


@st.cache_data(ttl=3600, show_spinner=False)
def fetch_marvel(today_iso: str):
    """Marvel filmləri, serialları, animasiyaları və TV şouları (populyarlığa görə)."""
    items, seen = [], set()
    for kind in ("movie", "tv"):
        for page in range(1, 4):
            data = tmdb_get(f"/discover/{kind}", {
                "with_companies": MARVEL_COMPANIES, "sort_by": "popularity.desc",
                "include_adult": "false", "page": page,
            })
            for r in data.get("results", []):
                item = build_item(r, kind)
                if item and item["key"] not in seen:
                    seen.add(item["key"])
                    items.append(item)
    items.sort(key=lambda i: i["popularity"], reverse=True)
    return items


def age_label(cert: str) -> str:
    c = (cert or "").upper()
    if not c:
        return "Məlumat yoxdur"
    if c in ("G", "TV-G", "TV-Y", "TV-Y7", "TV-Y7-FV"):
        return f"Hamı üçün ({cert})"
    if c in ("PG", "TV-PG"):
        return f"Ailə, valideyn nəzarəti ilə ({cert})"
    if c == "PG-13":
        return f"13+ ({cert})"
    if c == "TV-14":
        return f"14+ ({cert})"
    if c in ("R", "NC-17", "TV-MA"):
        return f"18+ ({cert})"
    return cert


@st.cache_data(ttl=86400, show_spinner=False)
def fetch_details(kind: str, tmdb_id: str) -> dict:
    extra = "release_dates" if kind == "movie" else "content_ratings"
    d = tmdb_get(f"/{kind}/{tmdb_id}", {"append_to_response": extra})

    cert = ""
    if kind == "movie":
        for c in (d.get("release_dates") or {}).get("results", []):
            if c.get("iso_3166_1") == "US":
                for r in c.get("release_dates", []):
                    if r.get("certification"):
                        cert = r["certification"]
                        break
    else:
        for c in (d.get("content_ratings") or {}).get("results", []):
            if c.get("iso_3166_1") == "US":
                cert = c.get("rating") or ""

    if kind == "movie":
        minutes = d.get("runtime") or 0
        runtime = f"{minutes // 60} saat {minutes % 60} dəq" if minutes else "Məlumat yoxdur"
    else:
        ep = (d.get("episode_run_time") or [0])[0]
        parts = []
        if d.get("number_of_seasons"):
            parts.append(f"{d['number_of_seasons']} sezon")
        if ep:
            parts.append(f"epizod ~{ep} dəq")
        runtime = ", ".join(parts) or "Məlumat yoxdur"

    countries = [c.get("name") for c in d.get("production_countries") or [] if c.get("name")]
    if not countries:
        countries = d.get("origin_country") or []

    return {
        "year": (d.get("release_date") or d.get("first_air_date") or "")[:4] or "Məlumat yoxdur",
        "companies": ", ".join(c["name"] for c in d.get("production_companies") or []) or "Məlumat yoxdur",
        "countries": ", ".join(countries) or "Məlumat yoxdur",
        "runtime": runtime,
        "age": age_label(cert),
        "overview": d.get("overview") or "Qısa məlumat yoxdur.",
    }


@st.dialog("Ətraflı məlumat")
def show_details(item: dict):
    try:
        d = fetch_details(item["kind"], item["key"].split(":")[1])
    except Exception as e:
        st.error(f"Məlumat alınmadı: {e}")
        return

    c1, c2 = st.columns([2, 3])
    with c1:
        st.markdown(
            f'<img src="{TMDB_IMG}w342{item["poster_path"]}" style="width:100%;border-radius:8px">',
            unsafe_allow_html=True,
        )
    with c2:
        st.markdown(f"**{html.escape(item['title'])}**")
        st.markdown(
            f"**İstehsal ili:** {html.escape(d['year'])}  \n"
            f"**Şirkət:** {html.escape(d['companies'])}  \n"
            f"**Ölkə:** {html.escape(d['countries'])}  \n"
            f"**Müddət:** {html.escape(d['runtime'])}  \n"
            f"**Yaş həddi:** {html.escape(d['age'])}"
        )
    st.markdown(f"**Qısa məlumat:** {html.escape(d['overview'])}")

    in_list = any(w["key"] == item["key"] for w in st.session_state.get("watchlist", []))
    if st.button("İstək siyahısından çıxar" if in_list else "＋ İstək siyahısına əlavə et", key="dlg_wl"):
        toggle_watchlist(item)
        st.rerun()


# --------------------------------------------------------------- Köməkçi funksiyalar
def make_filename(title: str, mime_type: str) -> str:
    clean_name = "".join(
        c for c in title if c.isalnum() or c in (" ", "-", "_")
    ).strip()
    extension = mimetypes.guess_extension(mime_type) or ".jpg"
    if extension == ".jpe":
        extension = ".jpg"
    return f"{clean_name or 'untitled'}{extension}"


def read_imdb_csv(file_bytes: bytes):
    """IMDb-dən ixrac edilmiş CSV faylını oxuyur."""
    try:
        text = file_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = file_bytes.decode("latin-1")

    reader = csv.DictReader(io.StringIO(text))
    if not {"Const", "Title", "Title Type"} <= set(reader.fieldnames or []):
        raise ValueError("Bu IMDb CSV faylı deyil: `Const`, `Title`, `Title Type` sütunları tapılmadı.")

    items, seen = [], set()
    for row in reader:
        imdb_id = (row.get("Const") or "").strip()
        if not imdb_id.startswith("tt") or imdb_id in seen:
            continue
        seen.add(imdb_id)
        kind = "".join(c for c in (row.get("Title Type") or "").lower() if c.isalnum())
        if kind in ("tvseries", "tvminiseries"):
            media_type = "serial"
        elif kind in ("tvepisode", "videogame", "podcastseries", "podcastepisode"):
            media_type = None  # film və serial deyil, ötürülür
        else:
            media_type = "film"
        items.append({"imdb_id": imdb_id, "title": (row.get("Title") or imdb_id).strip(), "media_type": media_type})
    return items


def upload_tmdb_item(item: dict, lib: dict) -> str:
    """TMDB posterini Diskə yükləyir. Nəticə: 'ok', 'dup' və ya 'error'."""
    if item["key"] in lib["tmdb_keys"]:
        return "dup"
    poster = http_get(f"{TMDB_IMG}w500{item['poster_path']}")
    file_hash = hashlib.md5(poster).hexdigest()
    if file_hash in lib["hashes"]:
        return "dup"

    props = {"tmdb_key": item["key"]}
    try:
        imdb_id = tmdb_get(f"/{item['kind']}/{item['key'].split(':')[1]}/external_ids").get("imdb_id")
        if imdb_id:
            props["imdb_id"] = imdb_id
    except Exception:
        pass

    media_type = "serial" if item["kind"] == "tv" else "film"
    if upload_poster_to_drive(poster, make_filename(item["title"], "image/jpeg"), "image/jpeg", media_type, props):
        lib["hashes"].add(file_hash)
        lib["tmdb_keys"].add(item["key"])
        return "ok"
    return "error"


def show_counters(placeholder):
    movies, series = "—", "—"
    try:
        lib = get_library()
        movies, series = lib["counts"]["film"], lib["counts"]["serial"]
    except Exception as e:
        st.warning(f"Sayğacları oxumaq mümkün olmadı: {e}")

    placeholder.markdown(
        '<div class="counters">'
        '<div class="counter"><div class="counter-title movies">FİLMLƏR</div>'
        f'<div class="counter-number">{movies}</div></div>'
        '<div class="counter"><div class="counter-title series">SERİALLAR</div>'
        f'<div class="counter-number">{series}</div></div>'
        "</div>",
        unsafe_allow_html=True,
    )


@st.cache_data
def to_base64(path: str) -> str:
    return base64.b64encode(Path(path).read_bytes()).decode()


def show_preview_grid(files):
    cells = []
    for f in files:
        try:
            img = ImageOps.exif_transpose(Image.open(io.BytesIO(f.getvalue()))).convert("RGB")
            img.thumbnail((400, 600))
            buffer = io.BytesIO()
            img.save(buffer, format="JPEG", quality=80)
            data = base64.b64encode(buffer.getvalue()).decode()
            name = html.escape(f.name, quote=True)
            cells.append(f'<img src="data:image/jpeg;base64,{data}" title="{name}" alt="{name}">')
        except Exception:
            st.warning(f"Şəkil açılmadı: {f.name}")
    st.markdown(f'<div class="poster-grid">{"".join(cells)}</div>', unsafe_allow_html=True)


def show_toast(message: str):
    # Hər dəfə animasiyanın yenidən işləməsi üçün unikal ad
    anim = f"toast{time.time_ns()}"
    st.markdown(
        f"<style>@keyframes {anim} {{"
        "0% {transform: translateX(130%); visibility: visible;}"
        "10% {transform: translateX(0);}"
        "90% {transform: translateX(0);}"
        "100% {transform: translateX(130%); visibility: hidden;}"
        "}</style>"
        f'<div class="toast-box" style="animation: {anim} 3.8s ease forwards;">✅ {message}</div>',
        unsafe_allow_html=True,
    )


def reset_page():
    # Yeni açar fayl yükləyiciləri tam boşaldır
    st.session_state["uploader_key"] = st.session_state.get("uploader_key", 0) + 1


def poster_card_html(item: dict, extra: str, size: str = "w342") -> str:
    title = html.escape(item["title"])
    year = f" ({item['year']})" if item.get("year") else ""
    return (
        '<div class="pcard">'
        f'<img src="{TMDB_IMG}{size}{item["poster_path"]}" loading="lazy" alt="{title}">'
        f'<div class="ptitle">{title}{year}</div><div class="pmeta">{extra}</div></div>'
    )


def card_meta(item: dict, section: str) -> str:
    if section == "marvel":
        label = "Film" if item["kind"] == "movie" else "Serial"
        return f"{label} · ⭐ {item['rating']}" if item.get("rating") else label
    if section == "soon" and item.get("date"):
        y, m, d = (item["date"].split("-") + ["", ""])[:3]
        return f"📅 {d}.{m}.{y}"
    return f"⭐ {item['rating']}" if item.get("rating") else "&nbsp;"


# ------------------------------------------------------------------ Səhifələr
def process_items(images, csv_items, api_key, tmdb_key):
    if not images and not csv_items:
        return

    try:
        lib = get_library(force=True)
    except Exception as e:
        st.error(f"Təkrar posterləri yoxlamaq mümkün olmadı, yükləmə dayandırıldı: {e}")
        return

    results, duplicates, no_poster, skipped = [], [], [], []
    total = len(images) + len(csv_items)
    done = 0

    with st.spinner("Gemini intellektli təhlil edilir..." if images else "CSV faylı işlənir..."):
        progress = st.progress(0.0)

        # 1) Əl ilə seçilmiş poster şəkilləri
        for uploaded_file in images:
            done += 1
            try:
                file_bytes = uploaded_file.getvalue()

                # Təkrar poster: nə analiz edilir, nə də yüklənir
                file_hash = hashlib.md5(file_bytes).hexdigest()
                if file_hash in lib["hashes"]:
                    duplicates.append(uploaded_file.name)
                else:
                    client = genai.Client(api_key=api_key)
                    mime_type = mimetypes.guess_type(uploaded_file.name)[0]
                    if not mime_type:
                        mime_type = "image/jpeg"

                    prompt = """
                    Bu film və ya serial posteridir. Şəkili analiz et və aşağıdakı JSON formatında cavab ver:
                    {"title": "əsərin tam və dəqiq adı", "media_type": "film" və ya "serial"}
                    Başqa heç nə əlavə etmə.
                    """

                    response = client.models.generate_content(
                        model="gemini-3.5-flash-lite",
                        contents=[
                            types.Part.from_bytes(
                                data=file_bytes, mime_type=mime_type
                            ),
                            prompt,
                        ],
                        config=types.GenerateContentConfig(
                            response_mime_type="application/json",
                            response_schema=PosterInfo,
                            temperature=0.1,
                        ),
                    )

                    raw_text = response.text.strip()
                    data = json.loads(raw_text)

                    title = str(data.get("title", "Naməlum")).strip()
                    media_type = str(data.get("media_type", "film")).strip().lower()
                    new_filename = make_filename(title, mime_type)

                    # Filmin IMDb/TMDB ID-sini tapırıq ki, kəşf siyahısında izlənmiş kimi süzülsün
                    props = {}
                    if tmdb_key:
                        try:
                            props = lookup_tmdb(title, media_type)
                        except Exception:
                            props = {}

                    if props.get("tmdb_key") in lib["tmdb_keys"]:
                        duplicates.append(f"{uploaded_file.name} ({title})")
                    elif upload_poster_to_drive(file_bytes, new_filename, mime_type, media_type, props or None):
                        lib["hashes"].add(file_hash)
                        if props.get("tmdb_key"):
                            lib["tmdb_keys"].add(props["tmdb_key"])
                        results.append({"Müəyyən olunan Ad": title, "Kateqoriya": media_type.upper()})

            except Exception as e:
                st.error(f"Xəta baş verdi ({uploaded_file.name}): {e}")

            progress.progress(done / total)

        # 2) IMDb CSV faylındakı film və seriallar
        for item in csv_items:
            done += 1
            title, media_type, imdb_id = item["title"], item["media_type"], item["imdb_id"]
            try:
                if media_type is None:
                    skipped.append(title)
                elif imdb_id in lib["imdb_ids"]:
                    duplicates.append(title)
                else:
                    entry, kind = find_by_imdb(imdb_id, media_type)
                    if not entry or not entry.get("poster_path"):
                        no_poster.append(title)
                    else:
                        tmdb_id = f"{kind}:{entry['id']}"
                        if tmdb_id in lib["tmdb_keys"]:
                            duplicates.append(title)
                        else:
                            poster = http_get(f"{TMDB_IMG}w500{entry['poster_path']}")
                            file_hash = hashlib.md5(poster).hexdigest()
                            if file_hash in lib["hashes"]:
                                duplicates.append(title)
                            elif upload_poster_to_drive(
                                poster, make_filename(title, "image/jpeg"), "image/jpeg", media_type,
                                {"tmdb_key": tmdb_id, "imdb_id": imdb_id},
                            ):
                                lib["hashes"].add(file_hash)
                                lib["tmdb_keys"].add(tmdb_id)
                                lib["imdb_ids"].add(imdb_id)
                                results.append({"Müəyyən olunan Ad": title, "Kateqoriya": media_type.upper()})
            except urllib.error.HTTPError as e:
                if e.code == 401:
                    st.error("TMDB açarı yanlışdır. `TMDB_API_KEY` dəyərini yoxlayın.")
                    break
                st.error(f"Xəta baş verdi ({title}): HTTP {e.code}")
            except Exception as e:
                st.error(f"Xəta baş verdi ({title}): {e}")

            progress.progress(done / total)

    if duplicates:
        st.warning(f"Artıq mövcud olduğu üçün yüklənmədi ({len(duplicates)}): " + ", ".join(duplicates))
    if no_poster:
        st.warning(f"Posteri tapılmadı ({len(no_poster)}): " + ", ".join(no_poster))
    if skipped:
        st.info(f"Film və ya serial olmadığı üçün ötürüldü ({len(skipped)}): " + ", ".join(skipped))

    if results:
        st.success(f"Analiz tamamlandı! {len(results)}/{total} poster yükləndi.")
        st.table(results)
        st.session_state.pop("library", None)
        show_counters(counters_placeholder)
        show_toast("Yükləmə tamamlandı")


def render_cards(items, prefix: str, section: str):
    for item in items:
        uid = f"{prefix}_{item['key'].replace(':', '_')}"
        with st.container(key=f"card_{uid}"):
            st.markdown(poster_card_html(item, card_meta(item, section)), unsafe_allow_html=True)
            st.button("＋", key=f"wl_{uid}", on_click=toggle_watchlist, args=(item,))
            if st.button("i", key=f"det_{uid}"):  # posterin üstünü örtən görünməz düymə
                show_details(item)


def page_home():
    if not st.secrets.get("TMDB_API_KEY"):
        st.info("Kəşf siyahıları üçün `TMDB_API_KEY` `st.secrets` daxilində olmalıdır.")
        return

    try:
        lib = get_library()
        watched_keys, watched_names = lib["tmdb_keys"], lib["names"]
    except Exception as e:
        st.warning(f"Diskdəki posterlər oxunmadı, izlənənlər süzülmür: {e}")
        watched_keys, watched_names = set(), set()

    wl_keys = {w["key"] for w in st.session_state.get("watchlist", [])}
    today_iso = date.today().isoformat()

    def pick(items, limit=10):
        # İzlənənlər və istək siyahısına əlavə olunanlar çıxarılır, yerinə növbətilər gəlir
        return [
            i for i in items
            if i["key"] not in watched_keys and i["key"] not in wl_keys
            and normalize(i["title"]) not in watched_names
        ][:limit]

    # Ən başda: Marvel
    st.markdown('<div class="kind-head marvel">MARVEL</div>', unsafe_allow_html=True)
    with st.container(key="sec_marvel_all"):
        st.markdown('<div class="sec-title sec-marvel">Filmlər, seriallar, animasiyalar və TV şouları</div>', unsafe_allow_html=True)
        try:
            items = pick(fetch_marvel(today_iso))
            if items:
                render_cards(items, "marvel", "marvel")
            else:
                st.caption("Göstərmək üçün yeni nəticə yoxdur.")
        except Exception as e:
            st.warning(f"Marvel siyahısı yüklənmədi: {e}")

    for kind, text, css in (("movie", "FİLMLƏR", "movies"), ("tv", "SERİALLAR", "series")):
        st.markdown(f'<div class="kind-head {css}">{text}</div>', unsafe_allow_html=True)
        for section, label in SECTIONS:
            with st.container(key=f"sec_{section}_{kind}"):
                st.markdown(f'<div class="sec-title sec-{section}">{label}</div>', unsafe_allow_html=True)
                try:
                    items = fetch_section(kind, section, today_iso)
                except urllib.error.HTTPError as e:
                    st.warning("TMDB açarı yanlışdır." if e.code == 401 else f"TMDB xətası: HTTP {e.code}")
                    continue
                except Exception as e:
                    st.warning(f"Siyahı yüklənmədi: {e}")
                    continue

                items = pick(items)
                if not items:
                    st.caption("Göstərmək üçün yeni nəticə yoxdur.")
                    continue
                render_cards(items, f"{kind}_{section}", section)


def page_watchlist():
    wl = st.session_state.get("watchlist", [])
    if not wl:
        st.info("İstək siyahısı boşdur. Ana səhifədə posterin üstündəki ＋ işarəsinə basın.")
        return

    for w in list(wl):
        c1, c2, c3, c4 = st.columns([2, 5, 3, 3])
        with c1:
            st.markdown(
                f'<img src="{TMDB_IMG}w154{w["poster_path"]}" style="width:100%;border-radius:6px">',
                unsafe_allow_html=True,
            )
        with c2:
            year = f" ({w['year']})" if w.get("year") else ""
            kind_label = "Film" if w["kind"] == "movie" else "Serial"
            st.markdown(f"**{html.escape(w['title'])}**{year}  \n{kind_label}")
        with c3:
            watched_clicked = st.button("İzlədim", key=f"watched_{w['key']}", help="Posteri Diskə yüklə")
        with c4:
            remove_clicked = st.button("Çıxar", key=f"remove_{w['key']}")
        if remove_clicked:
            remove_from_watchlist(w["key"])
            st.rerun()
        if watched_clicked:
            try:
                status = upload_tmdb_item(w, get_library())
            except Exception as e:
                st.error(f"Xəta: {e}")
                status = "error"
            if status == "dup":
                remove_from_watchlist(w["key"])
            if status in ("ok", "dup"):
                st.session_state.pop("library", None)
                st.rerun()


def page_manual():
    try:
        api_key = st.secrets["GEMINI_API_KEY"]
    except Exception:
        api_key = st.text_input("Gemini API açarını daxil edin:", type="password")

    n = st.session_state.get("uploader_key", 0)
    uploaded_files = st.file_uploader(
        f"Poster şəkilləri seçin (.jpg, .jpeg, .png), maksimum {MAX_FILES}",
        type=["jpg", "jpeg", "png"],
        accept_multiple_files=True,
        key=f"uploader_{n}",
    )
    if len(uploaded_files) > MAX_FILES:
        st.warning(f"Maksimum {MAX_FILES} şəkil qəbul edilir. Yalnız ilk {MAX_FILES} şəkil istifadə olunacaq.")
        uploaded_files = uploaded_files[:MAX_FILES]

    # Düymələr yükləmə sahəsinin altında sabit qalır
    col1, col2 = st.columns([1, 1])
    with col1:
        analyze_btn = st.button("ANALİZ ET", key="analyze_manual")
    with col2:
        st.button("NÖVBƏTİ", key="next_manual", on_click=reset_page)

    # Düymələrdən aşağıda: əvvəlcə nəticələr, sonra önbaxış
    output_area = st.container()
    if uploaded_files:
        show_preview_grid(uploaded_files)

    if analyze_btn:
        with output_area:
            if not uploaded_files:
                st.error("Zəhmət olmasa əvvəlcə poster şəkli seçin!")
            elif not api_key:
                st.error("Zəhmət olmasa API açarını daxil edin!")
            else:
                process_items(uploaded_files, [], api_key, st.secrets.get("TMDB_API_KEY"))


def page_csv():
    n = st.session_state.get("uploader_key", 0)
    csv_file = st.file_uploader("IMDb CSV faylı seçin (.csv)", type=["csv"], key=f"csv_{n}")

    col1, col2 = st.columns([1, 1])
    with col1:
        analyze_btn = st.button("ANALİZ ET", key="analyze_csv")
    with col2:
        st.button("NÖVBƏTİ", key="next_csv", on_click=reset_page)

    if analyze_btn:
        tmdb_key = st.secrets.get("TMDB_API_KEY")
        if csv_file is None:
            st.error("Zəhmət olmasa əvvəlcə CSV faylı seçin!")
        elif not tmdb_key:
            st.error("CSV üçün `TMDB_API_KEY` `st.secrets` daxilində tapılmadı.")
        else:
            try:
                csv_items = read_imdb_csv(csv_file.getvalue())
            except Exception as e:
                st.error(f"CSV oxunmadı: {e}")
                return
            process_items([], csv_items, None, tmdb_key)


def page_search():
    if not st.secrets.get("TMDB_API_KEY"):
        st.error("Axtarış üçün `TMDB_API_KEY` `st.secrets` daxilində olmalıdır.")
        return

    with st.form("search_form"):
        query = st.text_input("Film və ya serialın adı")
        submitted = st.form_submit_button("AXTAR")

    if submitted and query.strip():
        try:
            data = tmdb_get("/search/multi", {"query": query.strip(), "include_adult": "false"})
        except Exception as e:
            st.error(f"Axtarış alınmadı: {e}")
            return
        results = []
        for r in data.get("results", []):
            if r.get("media_type") not in ("movie", "tv") or not r.get("poster_path"):
                continue
            date_str = r.get("release_date") or r.get("first_air_date") or ""
            results.append({
                "key": f"{r['media_type']}:{r['id']}",
                "kind": r["media_type"],
                "title": r.get("title") or r.get("name") or "?",
                "year": date_str[:4],
                "poster_path": r["poster_path"],
            })
        st.session_state["search_results"] = results[:20]
        for k in [k for k in st.session_state if k.startswith("sel_")]:
            del st.session_state[k]
        if not results:
            st.info("Heç nə tapılmadı.")

    results = st.session_state.get("search_results", [])
    if not results:
        return

    try:
        lib = get_library()
    except Exception as e:
        st.error(f"Diskə qoşulmaq mümkün olmadı: {e}")
        return

    selected = [r for r in results if st.session_state.get(f"sel_{r['key']}")]
    upload_btn = st.button(f"YÜKLƏ ({len(selected)})", key="upload_search", disabled=not selected)

    if upload_btn:
        ok, duplicates, failed = 0, [], []
        with st.spinner("Yüklənir..."):
            for r in selected:
                try:
                    status = upload_tmdb_item(r, lib)
                except Exception as e:
                    st.error(f"Xəta baş verdi ({r['title']}): {e}")
                    status = "error"
                if status == "ok":
                    ok += 1
                elif status == "dup":
                    duplicates.append(r["title"])
                else:
                    failed.append(r["title"])
        for r in selected:
            st.session_state[f"sel_{r['key']}"] = False
        st.session_state.pop("library", None)
        show_counters(counters_placeholder)
        lib = get_library()
        if duplicates:
            st.warning("Artıq mövcud olduğu üçün yüklənmədi: " + ", ".join(duplicates))
        if ok:
            st.success(f"{ok} poster yükləndi.")
            show_toast("Yükləmə tamamlandı")

    for start in range(0, len(results), 5):
        cols = st.columns(5)
        for col, item in zip(cols, results[start:start + 5]):
            exists = item["key"] in lib["tmdb_keys"]
            label = "Film" if item["kind"] == "movie" else "Serial"
            with col:
                st.markdown(
                    poster_card_html(item, "✓ əlavə edilib" if exists else label, "w342"),
                    unsafe_allow_html=True,
                )
                st.checkbox("Seç", key=f"sel_{item['key']}", disabled=exists)


# ------------------------------------------------------------------- Səhifə
st.set_page_config(page_title="Yeni izlədiyim film", layout="wide", initial_sidebar_state="collapsed")

st.markdown(
    """
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Montserrat+Alternates:wght@600;900&display=swap');
    .stApp {
        background-color: #000000;
        color: #ffffff;
        isolation: isolate;
    }
    header[data-testid="stHeader"] {
        background: transparent;
    }
    .block-container {
        background: rgba(0, 0, 0, 0.65);
        border-radius: 18px;
        padding: 3.5rem 1.5rem 2rem;
        max-width: 1000px;
    }
    .block-container label, .block-container label p, .block-container h1, .block-container h2,
    .block-container h5, .block-container p {
        color: #ffffff !important;
    }

    /* Sol yuxarıda 3 xətli menyu düyməsi */
    [data-testid="stExpandSidebarButton"] svg, [data-testid="stExpandSidebarButton"] span,
    [data-testid="collapsedControl"] svg, [data-testid="collapsedControl"] span {
        display: none !important;
    }
    [data-testid="stExpandSidebarButton"]::after, [data-testid="collapsedControl"] button::after {
        content: "☰";
        font-size: 1.9rem;
        line-height: 1;
        color: #ffffff;
    }
    [data-testid="stSidebar"] {
        background: rgba(15, 15, 15, 0.97);
    }
    [data-testid="stSidebar"] * {
        color: #ffffff;
    }

    /* Düymələr mobil versiyada da eyni sətirdə qalır */
    div[data-testid="stHorizontalBlock"] {
        flex-wrap: nowrap !important;
        gap: 0.5rem !important;
    }
    div[data-testid="stHorizontalBlock"] > div[data-testid="stColumn"],
    div[data-testid="stHorizontalBlock"] > div[data-testid="column"] {
        min-width: 0 !important;
        flex: 1 1 0 !important;
        width: auto !important;
    }

    .counters {
        display: flex;
        justify-content: space-between;
        gap: 12px;
        width: 100%;
    }
    .counter {
        text-align: center;
        font-family: 'Montserrat Alternates', sans-serif;
    }
    .counter-title {
        font-size: clamp(1.2rem, 4vw, 2.2rem);
        font-weight: 900;
        letter-spacing: 2px;
        -webkit-background-clip: text;
        background-clip: text;
        color: transparent;
    }
    .counter-title.movies {
        background-image: linear-gradient(90deg, #ffd200, #ff6a00, #ff2d75);
    }
    .counter-title.series {
        background-image: linear-gradient(90deg, #00f5d4, #00bbf9, #b15bff);
    }
    .counter-number {
        font-size: clamp(1.8rem, 6vw, 3rem);
        font-weight: 900;
        color: #ffffff;
    }
    .poster-grid {
        display: grid;
        grid-template-columns: repeat(5, minmax(0, 1fr));
        gap: 8px;
        margin: 8px 0 16px;
    }
    .poster-grid img {
        width: 100%;
        aspect-ratio: 2 / 3;
        object-fit: cover;
        border-radius: 8px;
        border: 1px solid rgba(255, 255, 255, 0.35);
    }

    /* Poster kartları */
    .pcard img {
        width: 100%;
        aspect-ratio: 2 / 3;
        object-fit: cover;
        border-radius: 8px;
        display: block;
    }
    .ptitle {
        font-size: 0.78rem;
        font-weight: 700;
        line-height: 1.15;
        margin-top: 4px;
        overflow: hidden;
        display: -webkit-box;
        -webkit-line-clamp: 2;
        -webkit-box-orient: vertical;
    }
    .pmeta {
        font-size: 0.72rem;
        color: #ffd54a;
    }
    [class*="st-key-card_"] {
        position: relative;
    }
    /* ＋ düyməsi posterin sol yuxarı küncünə sabitlənir */
    [class*="st-key-wl_"] {
        position: absolute !important;
        top: 6px;
        left: 6px;
        width: auto !important;
        height: auto !important;
        margin: 0 !important;
        z-index: 6;
    }
    /* Posterin üstünü örtən görünməz düymə: klikləyəndə məlumat pəncərəsi açılır */
    [class*="st-key-det_"] {
        position: absolute !important;
        top: 0;
        left: 0;
        width: 100% !important;
        aspect-ratio: 2 / 3;
        margin: 0 !important;
        z-index: 5;
    }
    [class*="st-key-det_"] .stButton, [class*="st-key-det_"] button {
        width: 100%;
        height: 100%;
        opacity: 0;
        cursor: pointer;
    }
    [class*="st-key-card_"] .stButton {
        width: auto;
    }

    /* FİLMLƏR / SERİALLAR başlıqları */
    .kind-head {
        text-align: center;
        font-family: 'Montserrat Alternates', sans-serif;
        font-weight: 900;
        font-size: clamp(1.4rem, 5vw, 2.4rem);
        letter-spacing: 4px;
        padding: 8px 12px;
        border-radius: 14px;
        margin: 18px 0 12px;
        background: rgba(0, 0, 0, 0.45);
    }
    .kind-head.movies {
        color: #ff4ecd;
        border: 2px solid #ff2fd0;
        text-shadow: 0 0 6px #ff2fd0, 0 0 16px #ff2fd0;
        box-shadow: 0 0 12px #ff2fd0, inset 0 0 12px rgba(255, 47, 208, 0.35);
    }
    .kind-head.series {
        color: #5cf0ff;
        border: 2px solid #00e5ff;
        text-shadow: 0 0 6px #00e5ff, 0 0 16px #00e5ff;
        box-shadow: 0 0 12px #00e5ff, inset 0 0 12px rgba(0, 229, 255, 0.35);
    }

    /* Hər bölmə öz rəngli çərçivəsində */
    [class*="st-key-sec_"] {
        border: 2px solid;
        border-radius: 14px;
        padding: 10px 10px 6px;
        margin-bottom: 14px;
        background: rgba(0, 0, 0, 0.35);
    }
    .sec-title {
        font-family: 'Montserrat Alternates', sans-serif;
        font-weight: 900;
        font-size: 1.05rem;
        margin-bottom: 4px;
    }
    .sec-top, [class*="st-key-sec_top_"] { color: #ffc400; border-color: #ffc400; }
    .sec-new, [class*="st-key-sec_new_"] { color: #29b6f6; border-color: #29b6f6; }
    .sec-gems, [class*="st-key-sec_gems_"] { color: #b57bff; border-color: #b57bff; }
    .sec-soon, [class*="st-key-sec_soon_"] { color: #ff8a3d; border-color: #ff8a3d; }
    .sec-adult, [class*="st-key-sec_adult_"] { color: #3ddc97; border-color: #3ddc97; }
    .sec-marvel, [class*="st-key-sec_marvel_"] { color: #ff3030; border-color: #ff3030; }
    .kind-head.marvel {
        color: #ff5252;
        border: 2px solid #ff1f1f;
        text-shadow: 0 0 6px #ff1f1f, 0 0 16px #ff1f1f;
        box-shadow: 0 0 12px #ff1f1f, inset 0 0 12px rgba(255, 31, 31, 0.35);
    }

    /* Poster kartları şəbəkə kimi: kompüterdə 5, telefonda 2 sütun */
    [class*="st-key-sec_"] {
        display: grid !important;
        grid-template-columns: repeat(5, minmax(0, 1fr));
        gap: 10px;
    }
    [class*="st-key-sec_"] > :first-child {
        grid-column: 1 / -1;
    }
    @media (max-width: 640px) {
        [class*="st-key-sec_"] {
            grid-template-columns: repeat(2, minmax(0, 1fr));
            gap: 12px;
        }
        .ptitle { font-size: 0.95rem; }
        .pmeta { font-size: 0.85rem; }
    }

    /* Menyu şrifti */
    .menu-title {
        font-family: 'Montserrat Alternates', sans-serif;
        font-weight: 900;
        font-size: 1.6rem;
        letter-spacing: 3px;
        color: #5cf0ff;
        text-shadow: 0 0 8px #00e5ff;
        margin-bottom: 8px;
    }
    [data-testid="stSidebar"] [data-testid="stRadio"] label > div:first-child {
        display: none;
    }
    [data-testid="stSidebar"] [data-testid="stRadio"] label {
        padding: 10px 4px;
        cursor: pointer;
    }
    [data-testid="stSidebar"] [data-testid="stRadio"] label p {
        font-family: 'Montserrat Alternates', sans-serif !important;
        font-weight: 900 !important;
        font-size: 1.3rem !important;
        letter-spacing: 1px;
        color: #ffd54a !important;
        text-shadow: 0 0 8px rgba(255, 213, 74, 0.45);
    }
    [data-testid="stSidebar"] [data-testid="stRadio"] label:has(input:checked) p {
        color: #ff4ecd !important;
        text-shadow: 0 0 10px #ff2fd0;
    }
    [class*="st-key-card_"] .stButton button {
        min-height: 0;
        padding: 0 9px;
        line-height: 1.5;
        font-size: 1.15rem;
        font-weight: 900;
        background: rgba(0, 0, 0, 0.7);
        color: #f5c518;
        border: 1px solid #f5c518;
    }

    /* ANALİZ ET vişnə, NÖVBƏTİ yaşıl */
    [class*="st-key-analyze_"] button, [class*="st-key-next_"] button {
        width: 100%;
        color: #ffffff;
        border: none;
        font-weight: 700;
    }
    [class*="st-key-analyze_"] button {
        background-color: #911e42;
    }
    [class*="st-key-next_"] {
        width: 100% !important;
        display: flex;
        flex-direction: column;
        align-items: flex-end !important;
    }
    [class*="st-key-next_"] button {
        width: auto;
        min-width: 100px;
        background-color: #28a745;
    }
    [class*="st-key-analyze_"] button:hover, [class*="st-key-next_"] button:hover {
        filter: brightness(1.15);
        color: #ffffff;
    }
    /* Yuxarı qayıt oxu */
    [data-testid="stMain"] {
        scroll-behavior: smooth;
    }
    .to-top {
        position: fixed;
        right: 16px;
        bottom: 20px;
        z-index: 999;
        width: 48px;
        height: 48px;
        border-radius: 50%;
        background: #911e42;
        color: #ffffff !important;
        font-size: 1.5rem;
        font-weight: 900;
        display: flex;
        align-items: center;
        justify-content: center;
        text-decoration: none !important;
        box-shadow: 0 4px 14px rgba(0, 0, 0, 0.55);
        border: 2px solid rgba(255, 255, 255, 0.6);
    }
    @supports (animation-timeline: scroll()) {
        [data-testid="stMain"] {
            scroll-timeline: --pagescroll block;
        }
        .to-top {
            opacity: 0;
            pointer-events: none;
            animation: showtop linear both;
            animation-timeline: --pagescroll;
            animation-range: 150px 300px;
        }
        @keyframes showtop {
            from { opacity: 0; pointer-events: none; }
            to { opacity: 1; pointer-events: auto; }
        }
    }
    .toast-box {
        position: fixed;
        top: 70px;
        right: 16px;
        z-index: 999999;
        background: #1f8b4c;
        color: #ffffff;
        padding: 14px 22px;
        border-radius: 10px;
        font-weight: 700;
        box-shadow: 0 6px 20px rgba(0, 0, 0, 0.45);
    }
    </style>
    """,
    unsafe_allow_html=True,
)

# Arxa fon şəkli: parlaqlıq 20% azaldılıb, ekran ölçüsünə avtomatik uyğunlaşır
if BACKGROUND_FILE.exists():
    st.markdown(
        "<style>.stApp::before {"
        'content: ""; position: fixed; inset: 0; z-index: -1;'
        f'background-image: url("data:image/jpeg;base64,{to_base64(str(BACKGROUND_FILE))}");'
        "background-size: cover; background-position: center; background-repeat: no-repeat;"
        "filter: brightness(0.8);"
        "}</style>",
        unsafe_allow_html=True,
    )
else:
    st.warning("`background.jpg` faylı tapılmadı. Onu bu kodla eyni qovluğa əlavə edin.")

# Sol menyu (3 xətt düyməsi ilə açılır)
st.sidebar.markdown('<div class="menu-title">MENYU</div>', unsafe_allow_html=True)
page = st.sidebar.radio("Bölmə seçin", PAGES, key="page", label_visibility="collapsed")

# Menyudan bölmə seçiləndə menyu avtomatik bağlanır
prev_page = st.session_state.get("_prev_page")
st.session_state["_prev_page"] = page
if prev_page is not None and prev_page != page:
    components.html(
        f"<script>/* {time.time_ns()} */"
        "setTimeout(function(){try{const d=window.parent.document;"
        "const sel=['[data-testid=\"stSidebarCollapseButton\"] button','[data-testid=\"stSidebarCollapseButton\"]',"
        "'[data-testid=\"stSidebarHeader\"] button'];"
        "for(const s of sel){const b=d.querySelector(s);if(b){b.click();break;}}}catch(e){}},200);</script>",
        height=0,
    )

load_watchlist()

st.markdown('<div id="page-top"></div><a class="to-top" href="#page-top" target="_self" title="Yuxarı">▲</a>', unsafe_allow_html=True)

# Yuxarıda sayğaclar
counters_placeholder = st.empty()
show_counters(counters_placeholder)

if page == PAGE_HOME:
    page_home()
elif page == PAGE_MANUAL:
    page_manual()
elif page == PAGE_CSV:
    page_csv()
elif page == PAGE_WATCH:
    page_watchlist()
else:
    page_search()

st.caption("This product uses the TMDB API but is not endorsed or certified by TMDB.")
