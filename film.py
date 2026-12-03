import io
import json
import mimetypes
import os
import streamlit as st
from google import genai
from google.genai import types
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from PIL import Image
from pydantic import BaseModel
class PosterInfo(BaseModel):
    title: str
    media_type: str
# Google Drive tənzimləmələri
SERVICE_ACCOUNT_FILE = "client_secret_893908135703-s6o2sutajvv99d2lkki9ku91sr1gdsqc.apps.googleusercontent.com.json"  # JSON faylınızın adı
FOLDER_ID = "1bvGVt8HUmIRgANssOP2doW1pYf52GuZX"  # Bura Google Disk qovluq ID-nizi yazın

SCOPES = ['https://www.googleapis.com/auth/drive.file']

def authenticate_google_drive():
    try:   
        creds = None
        if os.path.exists('token.json'):
            creds = Credentials.from_authorized_user_file('token.json', SCOPES)
        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
            else:
                flow = InstalledAppFlow.from_client_secrets_file(SERVICE_ACCOUNT_FILE, SCOPES)
                creds = flow.run_local_server(port=0)
            with open('token.json', 'w') as token:
                token.write(creds.to_json())
        return build('drive', 'v3', credentials=creds)
    except Exception as e:
        st.error(f"Xəta: {e}")

def upload_poster_to_drive(file_path, file_name):
    drive_service = authenticate_google_drive()
    if not drive_service:
        st.error("Drive xidməti başlamadı.")
        return

    try:
        file_metadata = {"name": file_name, "parents": [FOLDER_ID]}
        media = MediaIoBaseUpload(
        io.BytesIO(uploaded_file.getvalue()), mimetype="image/jpeg"
)
        file = (
            drive_service.files()
            .create(body=file_metadata, media_body=media, fields="id")
            .execute()
        )
        st.info(f"Fayl Google Diskə uğurla yükləndi!")
    except Exception as e:
        st.error(f"Yükləmə xətası verdi: {e}")

# Səhifənin nizamlanması
st.set_page_config(page_title="Yeni izlədiyim film", layout="wide")

st.markdown(
    """
    <style>
    .stApp {
        background-color: #555b4d;
        color: #ffffff;
    }
    .main > div {
        display: flex;
        flex-direction: column;
        align-items: center;
    }
    </style>
    """,
    unsafe_allow_html=True,
)

st.title("🎬 Film Poster Analizatoru")
st.write("Filminiz haqqında məlumat almaq üçün poster şəklini yükləyin.")

# API Açarının daxil edilməsi
try:
  api_key = st.secrets["GEMINI_API_KEY"]
except Exception:
  api_key = st.text_input("Gemini API açarını daxil edin:", type="password")
uploaded_file = st.file_uploader(
    "Poster şəkli seçin (.jpg, .jpeg, .png)", type=["jpg", "jpeg", "png"]
)

if uploaded_file is not None:
    image = Image.open(uploaded_file)
    st.image(image, caption="Yüklənən Poster", use_container_width=True)

col1, col2 = st.columns([1, 1])
with col1:
    analyze_btn = st.button("Analiz et və Kateqoriyalaşdır")
with col2:
    if st.button("Növbəti Analiz"):
        st.rerun()

if analyze_btn:
    if not api_key:
        st.error("Zəhmət olmasa API açarını daxil edin!")
    else:
        with st.spinner("Gemini intellektli təhlil edilir..."):
            try:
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
                            data=uploaded_file.getvalue(), mime_type=mime_type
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
                media_type = str(
                    data.get("media_type", "film")
                ).strip().lower()

                st.success("Analiz tamamlandı!")

                info_col1, info_col2 = st.columns(2)
                info_col1.metric("Müəyyən olunan Ad", title)
                info_col2.metric("Kateqoriya", media_type.upper())

                clean_name = "".join(
                    c for c in title if c.isalnum() or c in (" ", "-", "_")
                ).strip()
                extension = mimetypes.guess_extension(mime_type) or ".jpg"
                new_filename = f"{clean_name or 'untitled'}{extension}"

                # Faylın Diskə yüklənməsi funksiyasının çağırılması
                upload_poster_to_drive(uploaded_file.name, new_filename)

            except Exception as e:
                st.error(f"Xəta baş verdi: {e}")