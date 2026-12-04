import base64
import html
import io
import json
import mimetypes
import time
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


def upload_poster_to_drive(file_bytes: bytes, file_name: str, mime_type: str, media_type: str) -> bool:
    drive_service = authenticate_google_drive()
    if not drive_service:
        st.error("Drive xidməti başlamadı.")
        return False

    try:
        folder_name = SERIES_FOLDER_NAME if media_type == "serial" else MOVIE_FOLDER_NAME
        folder_id = get_or_create_folder(drive_service, folder_name)
        file_metadata = {"name": file_name, "parents": [folder_id]}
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
    .st-key-analyze_btn button, .st-key-next_btn button {
        width: 100%;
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

if len(uploaded_files) > MAX_FILES:
    st.warning(f"Maksimum {MAX_FILES} şəkil qəbul edilir. Yalnız ilk {MAX_FILES} şəkil istifadə olunacaq.")
    uploaded_files = uploaded_files[:MAX_FILES]

if uploaded_files:
    show_preview_grid(uploaded_files)

col1, col2 = st.columns([1, 1])
with col1:
    analyze_btn = st.button("ANALİZ ET", key="analyze_btn")
with col2:
    st.button("NÖVBƏTİ", key="next_btn", on_click=reset_page)

if analyze_btn:
    if not api_key:
        st.error("Zəhmət olmasa API açarını daxil edin!")
    elif not uploaded_files:
        st.error("Zəhmət olmasa əvvəlcə poster şəkli seçin!")
    else:
        uploaded_count = 0
        results = []
        with st.spinner("Gemini intellektli təhlil edilir..."):
            progress = st.progress(0.0)
            for index, uploaded_file in enumerate(uploaded_files, start=1):
                try:
                    file_bytes = uploaded_file.getvalue()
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

                    clean_name = "".join(
                        c for c in title if c.isalnum() or c in (" ", "-", "_")
                    ).strip()
                    extension = mimetypes.guess_extension(mime_type) or ".jpg"
                    if extension == ".jpe":
                        extension = ".jpg"
                    new_filename = f"{clean_name or 'untitled'}{extension}"

                    # Faylın Diskə yüklənməsi funksiyasının çağırılması
                    if upload_poster_to_drive(file_bytes, new_filename, mime_type, media_type):
                        uploaded_count += 1
                        results.append({"Müəyyən olunan Ad": title, "Kateqoriya": media_type.upper()})

                except Exception as e:
                    st.error(f"Xəta baş verdi ({uploaded_file.name}): {e}")

                progress.progress(index / len(uploaded_files))

        if results:
            st.success(f"Analiz tamamlandı! {uploaded_count}/{len(uploaded_files)} poster yükləndi.")
            st.table(results)
            show_counters(counters_placeholder)
            show_toast("Yükləmə tamamlandı")
