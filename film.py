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
from pathlib import Path

import streamlit as st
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

# Yeni ayarlar
MOVIE_FOLDER_NAME = "Filmlər"
SERIES_FOLDER_NAME = "Seriallar"
FOLDER_MIME = "application/vnd.google-apps.folder"
MAX_FILES = 15
BACKGROUND_FILE = Path(__file__).parent / "background.jpg"


def authenticate_google_drive():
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
        return build("drive", "v3", credentials=creds)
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


def count_files(drive_service, folder_id: str) -> int:
    total, page_token = 0, None
    while True:
        result = drive_service.files().list(
            q=f"'{folder_id}' in parents and trashed = false",
            fields="nextPageToken, files(id)",
            pageSize=1000,
            pageToken=page_token,
        ).execute()
        total += len(result.get("files", []))
        page_token = result.get("nextPageToken")
        if not page_token:
            return total


def get_existing_posters():
    """Diskdə artıq olan posterlərin MD5 izlərini və IMDb ID-lərini toplayır."""
    drive_service = authenticate_google_drive()
    if not drive_service:
        raise RuntimeError("Drive xidməti başlamadı.")

    folder_ids = [
        FOLDER_ID,  # əvvəllər birbaşa əsas qovluğa yüklənənlər
        get_or_create_folder(drive_service, MOVIE_FOLDER_NAME),
        get_or_create_folder(drive_service, SERIES_FOLDER_NAME),
    ]
    hashes, imdb_ids = set(), set()
    for folder_id in folder_ids:
        page_token = None
        while True:
            result = drive_service.files().list(
                q=f"'{folder_id}' in parents and trashed = false",
                fields="nextPageToken, files(md5Checksum, appProperties)",
                pageSize=1000,
                pageToken=page_token,
            ).execute()
            for f in result.get("files", []):
                if "md5Checksum" in f:
                    hashes.add(f["md5Checksum"])
                imdb_id = (f.get("appProperties") or {}).get("imdb_id")
                if imdb_id:
                    imdb_ids.add(imdb_id)
            page_token = result.get("nextPageToken")
            if not page_token:
                break
    return hashes, imdb_ids


def upload_poster_to_drive(file_bytes: bytes, file_name: str, mime_type: str, media_type: str, imdb_id: str = None) -> bool:
    drive_service = authenticate_google_drive()
    if not drive_service:
        st.error("Drive xidməti başlamadı.")
        return False

    try:
        folder_name = SERIES_FOLDER_NAME if media_type == "serial" else MOVIE_FOLDER_NAME
        folder_id = get_or_create_folder(drive_service, folder_name)
        file_metadata = {"name": file_name, "parents": [folder_id]}
        if imdb_id:
            file_metadata["appProperties"] = {"imdb_id": imdb_id}
        media = MediaIoBaseUpload(
            io.BytesIO(file_bytes), mimetype=mime_type, resumable=True
        )
        drive_service.files().create(
            body=file_metadata, media_body=media, fields="id"
        ).execute()
        return True
    except Exception as e:
        st.error(f"Yükləmə xətası verdi ({file_name}): {e}")
        return False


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


def http_get(url: str) -> bytes:
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=20) as response:
                return response.read()
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == 2:
                raise
            time.sleep(2)


def download_imdb_poster(imdb_id: str, media_type: str, tmdb_key: str):
    """IMDb ID-yə görə posteri TMDB-dən yükləyir. Poster yoxdursa None qaytarır."""
    query = urllib.parse.urlencode({"api_key": tmdb_key, "external_source": "imdb_id"})
    found = json.loads(http_get(f"https://api.themoviedb.org/3/find/{imdb_id}?{query}"))
    keys = ["tv_results", "movie_results"] if media_type == "serial" else ["movie_results", "tv_results"]
    for key in keys:
        for entry in found.get(key, []):
            if entry.get("poster_path"):
                return http_get(f"https://image.tmdb.org/t/p/w500{entry['poster_path']}")
    return None


def show_counters(placeholder):
    movies, series = "—", "—"
    drive_service = authenticate_google_drive()
    if drive_service:
        try:
            movies = count_files(drive_service, get_or_create_folder(drive_service, MOVIE_FOLDER_NAME))
            series = count_files(drive_service, get_or_create_folder(drive_service, SERIES_FOLDER_NAME))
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
    # Yeni açar fayl yükləyicini tam boşaldır
    st.session_state["uploader_key"] = st.session_state.get("uploader_key", 0) + 1


# Səhifənin nizamlanması
st.set_page_config(page_title="Yeni izlədiyim film", layout="wide")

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
    .block-container label, .block-container label p {
        color: #ffffff !important;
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
    .st-key-next_btn, .st-key-next_btn .stButton {
        width: 100% !important;
        display: flex;
        flex-direction: column;
        align-items: flex-end !important;
    }
    .st-key-next_btn button {
        width: auto;
        min-width: 160px;
    }
    .st-key-analyze_btn button {
        width: 100%;
    }
    .st-key-analyze_btn button, .st-key-next_btn button {
        color: #ffffff;
        border: none;
        font-weight: 700;
    }
    .st-key-analyze_btn button {
        background-color: #911e42;
    }
    .st-key-next_btn button {
        background-color: #28a745;
    }
    .st-key-analyze_btn button:hover, .st-key-next_btn button:hover {
        filter: brightness(1.15);
        color: #ffffff;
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

# Yuxarıda sayğaclar
counters_placeholder = st.empty()
show_counters(counters_placeholder)

# API Açarının daxil edilməsi
try:
    api_key = st.secrets["GEMINI_API_KEY"]
except Exception:
    api_key = st.text_input("Gemini API açarını daxil edin:", type="password")

uploaded_files = st.file_uploader(
    f"Poster şəkilləri seçin (.jpg, .jpeg, .png), maksimum {MAX_FILES}",
    type=["jpg", "jpeg", "png"],
    accept_multiple_files=True,
    key=f"uploader_{st.session_state.get('uploader_key', 0)}",
)

csv_file = st.file_uploader(
    "IMDb CSV faylı seçin (.csv)",
    type=["csv"],
    key=f"csv_{st.session_state.get('uploader_key', 0)}",
)

if len(uploaded_files) > MAX_FILES:
    st.warning(f"Maksimum {MAX_FILES} şəkil qəbul edilir. Yalnız ilk {MAX_FILES} şəkil istifadə olunacaq.")
    uploaded_files = uploaded_files[:MAX_FILES]

# Düymələr yükləmə sahələrinin altında sabit qalır
col1, col2 = st.columns([1, 1])
with col1:
    analyze_btn = st.button("ANALİZ ET", key="analyze_btn")
with col2:
    st.button("NÖVBƏTİ", key="next_btn", on_click=reset_page)

# Düymələrdən aşağıda: əvvəlcə nəticələr, sonra önbaxış
output_area = st.container()

if uploaded_files:
    show_preview_grid(uploaded_files)


def process_uploads():
    csv_items = []
    if csv_file is not None:
        try:
            csv_items = read_imdb_csv(csv_file.getvalue())
        except Exception as e:
            st.error(f"CSV oxunmadı: {e}")

    tmdb_key = st.secrets.get("TMDB_API_KEY")
    if csv_items and not tmdb_key:
        st.error("CSV üçün `TMDB_API_KEY` `st.secrets` daxilində tapılmadı.")
        csv_items = []

    images = uploaded_files
    if images and not api_key:
        st.error("Zəhmət olmasa API açarını daxil edin!")
        images = []

    if not images and not csv_items:
        return

    try:
        existing_hashes, existing_imdb_ids = get_existing_posters()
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
                if file_hash in existing_hashes:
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

                    # Faylın Diskə yüklənməsi funksiyasının çağırılması
                    if upload_poster_to_drive(file_bytes, new_filename, mime_type, media_type):
                        existing_hashes.add(file_hash)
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
                elif imdb_id in existing_imdb_ids:
                    duplicates.append(title)
                else:
                    poster = download_imdb_poster(imdb_id, media_type, tmdb_key)
                    if poster is None:
                        no_poster.append(title)
                    else:
                        file_hash = hashlib.md5(poster).hexdigest()
                        if file_hash in existing_hashes:
                            duplicates.append(title)
                        elif upload_poster_to_drive(
                            poster, make_filename(title, "image/jpeg"), "image/jpeg", media_type, imdb_id
                        ):
                            existing_hashes.add(file_hash)
                            existing_imdb_ids.add(imdb_id)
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
        show_counters(counters_placeholder)
        show_toast("Yükləmə tamamlandı")


if analyze_btn:
    with output_area:
        if not uploaded_files and csv_file is None:
            st.error("Zəhmət olmasa əvvəlcə poster şəkli və ya CSV faylı seçin!")
        else:
            process_uploads()

st.caption("This product uses the TMDB API but is not endorsed or certified by TMDB.")
