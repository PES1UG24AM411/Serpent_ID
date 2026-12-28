import json, shutil, uuid, hashlib
from datetime import datetime
from pathlib import Path

import streamlit as st
import pandas as pd
import numpy as np
from PIL import ImageOps
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

import torch
import timm
from timm.data import resolve_model_data_config, create_transform

from serpent_utils import (
    IMAGE_EXTS,
    atomic_save_with_backup,
    atomic_write_csv,
    find_species_folder,
    list_species_images,
    load_rgb_image,
    norm_name,
    resolve_safe_subpath,
    sanitize_csv_cell,
)
from hospital_referral import (
    DEFAULT_RADIUS_KM,
    DEMONSTRATION_DATA_LABEL,
    DiscoveryError,
    HospitalReferralRepository,
    MAX_RADIUS_KM,
    AuthorisationError,
    ValidationError,
    discover_nearby_hospitals,
    geocode_indian_location,
    init_db,
    parse_browser_geolocation,
    parse_manual_coordinates,
    recommend_from_repository,
)

APP_DIR = Path(__file__).parent
DATA_DIR = APP_DIR / "data"
IMAGE_ROOT = APP_DIR / "Snake_Images"
PENDING_DIR = APP_DIR / "pending_uploads"
MODEL_DIR = APP_DIR / "models"
WORKBOOK = DATA_DIR / "Indian_Snake_Identification_Dataset_56_Species.xlsx"
PENDING_CSV = DATA_DIR / "pending_species_submissions.csv"
SHEET = "Snake Reference"
PENDING_COLUMNS = [
    "submission_id",
    "submitted_at",
    "common_name",
    "scientific_name",
    "category",
    "colour_description",
    "identification_clues",
    "distribution",
    "submitted_by",
    "notes",
    "image_path",
    "review_status",
]

st.set_page_config(
    page_title="SerpentID | Indian Snake Explorer",
    page_icon="🐍",
    layout="wide",
    initial_sidebar_state="expanded",
)

# Clean, modern, high-contrast professional theme with visible text and clear inputs
st.markdown("""
<style>
@import url('https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&family=Playfair+Display:wght@600;700&display=swap');

:root {
    --bg-main: #f8fafc;
    --surface: #ffffff;
    --ink: #1e293b;
    --muted: #64748b;
    --primary: #0f766e;
    --primary-hover: #115e59;
    --accent: #c2410c;
    --border: #cbd5e1;
}

.stApp {
    background-color: var(--bg-main);
    color: var(--ink);
}

html, body, [class*="css"] {
    font-family: 'Plus Jakarta Sans', sans-serif;
    color: var(--ink);
}

.block-container {
    max-width: 1400px;
    padding: 2rem 2.5rem 3rem;
}

/* Hero Section */
.hero {
    background: linear-gradient(135deg, #0f766e, #134e4a);
    border-radius: 20px;
    padding: 36px 40px;
    margin-bottom: 2rem;
    color: white;
    box-shadow: 0 10px 25px -5px rgba(15, 118, 110, 0.2);
}
.hero .eyebrow {
    color: #99f6e4;
    text-transform: uppercase;
    letter-spacing: 2px;
    font-weight: 700;
    font-size: 0.75rem;
    margin-bottom: 8px;
}
.hero h1 {
    font-family: 'Playfair Display', serif;
    color: white;
    font-size: 2.5rem;
    margin: 0 0 10px 0;
}
.hero p {
    color: #ccfbf1;
    font-size: 1.05rem;
    margin: 0;
    max-width: 700px;
}

/* Spacious, clean sidebar */
[data-testid="stSidebar"] {
    background-color: #ffffff;
    border-right: 1px solid var(--border);
    padding: 2rem 1rem;
}
[data-testid="stSidebar"] [data-testid="stRadio"] label {
    padding: 10px 14px;
    border-radius: 10px;
    font-weight: 600;
    color: var(--ink) !important;
    margin-bottom: 4px;
}
[data-testid="stSidebar"] [data-testid="stRadio"] label:hover {
    background-color: #f1f5f9;
}

/* Panels and Cards */
.panel {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 16px;
    padding: 24px;
    box-shadow: 0 4px 12px rgba(0, 0, 0, 0.03);
}

/* Buttons */
div.stButton>button, div.stFormSubmitButton>button {
    border-radius: 10px;
    border: none;
    background-color: var(--primary);
    color: white;
    font-weight: 700;
    padding: 0.6rem 1.2rem;
    min-height: 2.75rem;
    transition: all 0.2s ease;
    box-shadow: 0 4px 12px rgba(15, 118, 110, 0.2);
}
div.stButton>button:hover, div.stFormSubmitButton>button:hover {
    background-color: var(--primary-hover);
    transform: translateY(-1px);
    box-shadow: 0 6px 16px rgba(15, 118, 110, 0.3);
}

/* High contrast inputs & labels */
[data-testid="stTextArea"] textarea, [data-testid="stTextInput"] input {
    background-color: #ffffff !important;
    color: var(--ink) !important;
    border: 1px solid var(--border) !important;
    border-radius: 10px !important;
    padding: 0.75rem !important;
}
[data-testid="stTextArea"] textarea:focus, [data-testid="stTextInput"] input:focus {
    border-color: var(--primary) !important;
    box-shadow: 0 0 0 3px rgba(15, 118, 110, 0.15) !important;
}
label, .stMultiSelect span, .stSelectbox label {
    color: var(--ink) !important;
    font-weight: 600 !important;
}

/* Tabs */
.stTabs [data-baseweb="tab-list"] {
    gap: 12px;
    border-bottom: 2px solid var(--border);
    margin-bottom: 1.5rem;
}
.stTabs [data-baseweb="tab"] {
    background-color: #f1f5f9;
    border-radius: 8px 8px 0 0;
    padding: 12px 20px;
    color: var(--muted);
    font-weight: 700;
}
.stTabs [aria-selected="true"] {
    background-color: var(--primary) !important;
    color: white !important;
}

/* File Uploader */
[data-testid="stFileUploader"] section {
    background: #ffffff;
    border: 2px dashed var(--border);
    border-radius: 14px;
    padding: 20px;
}

/* Expanders & Alerts */
[data-testid="stExpander"] {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 12px;
    margin-bottom: 10px;
}
[data-testid="stAlert"] {
    border-radius: 12px;
    border: 1px solid var(--border);
}

footer {visibility: hidden;}
</style>
""", unsafe_allow_html=True)


@st.cache_resource
def load_deep_learning_model():
    weights_path = MODEL_DIR / "mobilenetv4_snake.pth"
    labels_path = MODEL_DIR / "class_labels.json"
    config_path = MODEL_DIR / "model_config.json"

    if weights_path.exists() and labels_path.exists():
        try:
            labels = json.loads(labels_path.read_text(encoding="utf-8"))
            if not isinstance(labels, list) or not labels or not all(isinstance(x, str) and x.strip() for x in labels):
                raise ValueError("class_labels.json must be a non-empty list of species names.")
            config = json.loads(config_path.read_text(encoding="utf-8")) if config_path.exists() else {}
            if not isinstance(config, dict):
                config = {}
            model_name = config.get("architecture", "mobilenetv4_conv_medium.e500_r256_in1k")

            model = timm.create_model(model_name, pretrained=False, num_classes=len(labels))
            state_dict = torch.load(weights_path, map_location="cpu", weights_only=True)
            model.load_state_dict(state_dict)
            model.eval()

            data_config = resolve_model_data_config(model)
            transform = create_transform(**data_config, is_training=False)
            return model, labels, transform
        except Exception as e:
            st.warning(f"Could not load trained model ({e}). Falling back to visual descriptor matching.")
    return None, None, None


dl_model, class_labels, dl_transform = load_deep_learning_model()


@st.cache_data(show_spinner=False)
def _load_workbook_cached(workbook_path: str, mtime_ns: int):
    df = pd.read_excel(workbook_path, sheet_name=SHEET).fillna("")
    for c in df.columns:
        df[c] = df[c].astype(str).replace("nan", "")
    return df


def load_data():
    if not WORKBOOK.exists():
        st.error(f"Dataset workbook not found: {WORKBOOK}")
        st.stop()
    df = pd.read_excel(WORKBOOK, sheet_name=SHEET).fillna("")
    for c in df.columns:
        df[c] = df[c].astype(str).replace("nan", "")
    return df


def get_species_images(scientific_name, limit=None):
    try:
        folder = find_species_folder(IMAGE_ROOT, scientific_name, create=False)
    except ValueError:
        return []
    return list_species_images(folder, limit=limit)


def combined_text(row):
    fields = [
        "Common name",
        "Scientific name",
        "Colour description",
        "Visual / verbal identification clues",
        "Broad distribution in India",
        "Venom / medical category",
    ]
    return " ".join(str(row.get(f, "")) for f in fields)


def text_matches(query, df, top_n=3, min_score=1e-6):
    if df.empty or not str(query).strip():
        return []
    corpus = [combined_text(r) for _, r in df.iterrows()]
    vectorizer = TfidfVectorizer(ngram_range=(1, 2), stop_words="english")
    try:
        matrix = vectorizer.fit_transform(corpus + [query])
    except ValueError:
        return []
    sims = cosine_similarity(matrix[-1], matrix[:-1]).ravel()
    idx = np.argsort(sims)[::-1][:top_n]
    return [(df.iloc[i], float(sims[i])) for i in idx if sims[i] >= min_score]


def image_descriptor(img):
    img = ImageOps.exif_transpose(img).convert("RGB").resize((160, 160))
    arr = np.asarray(img)
    feats = []
    for ch in range(3):
        hist, _ = np.histogram(arr[:, :, ch], bins=16, range=(0, 256), density=True)
        feats.extend(hist.tolist())
    for y in range(4):
        for x in range(4):
            patch = arr[y * 40 : (y + 1) * 40, x * 40 : (x + 1) * 40]
            feats.extend((patch.mean(axis=(0, 1)) / 255).tolist())
    gray = np.asarray(ImageOps.grayscale(img), dtype=np.float32)
    gx = np.zeros_like(gray)
    gy = np.zeros_like(gray)
    gx[:, 1:-1] = gray[:, 2:] - gray[:, :-2]
    gy[1:-1, :] = gray[2:, :] - gray[:-2, :]
    mag = np.sqrt(gx * gx + gy * gy)
    ang = (np.arctan2(gy, gx) + np.pi) * (9 / (2 * np.pi))
    bins = np.clip(ang.astype(int), 0, 8)
    edge_hist = np.array([mag[bins == i].sum() for i in range(9)], dtype=float)
    edge_hist = edge_hist / (edge_hist.sum() + 1e-9)
    feats.extend(edge_hist.tolist())
    v = np.asarray(feats, dtype=np.float32)
    return v / (np.linalg.norm(v) + 1e-9)


def fallback_image_matches(uploaded_image, df, top_n=3):
    q = image_descriptor(uploaded_image)
    records = []
    for _, row in df.iterrows():
        imgs = get_species_images(row["Scientific name"])
        for path in imgs:
            try:
                im = load_rgb_image(path)
                v = image_descriptor(im)
                score = float(np.dot(q, v))
                records.append((row, score, path))
            except Exception:
                continue
    records.sort(key=lambda x: x[1], reverse=True)
    best = {}
    for row, score, path in records:
        key = row["Scientific name"]
        if key not in best:
            best[key] = (row, score, path)
    return sorted(best.values(), key=lambda x: x[1], reverse=True)[:top_n]


def image_matches(uploaded_image, df, top_n=3):
    if dl_model is None or not class_labels or dl_transform is None:
        return fallback_image_matches(uploaded_image, df, top_n=top_n)

    clean_img = ImageOps.exif_transpose(uploaded_image).convert("RGB")
    tensor_img = dl_transform(clean_img).unsqueeze(0)

    with torch.inference_mode():
        logits = dl_model(tensor_img)
        probabilities = torch.softmax(logits, dim=1)[0]

    top_probs, top_indices = torch.topk(probabilities, k=min(top_n, len(class_labels)))

    results = []
    for prob, idx in zip(top_probs, top_indices):
        species_name = class_labels[int(idx)]
        score = float(prob)

        matched = df[df["Scientific name"].apply(norm_name) == norm_name(species_name)]
        if not matched.empty:
            row = matched.iloc[0]
            imgs = get_species_images(row["Scientific name"])
            path = imgs[0] if imgs else None
            results.append((row, score, path))

    return results


def ensure_pending_file():
    if not PENDING_CSV.exists():
        atomic_write_csv(PENDING_CSV, PENDING_COLUMNS, [])


def save_pending(common, scientific, category, colour, clues, distribution, submitted_by, notes, image):
    ensure_pending_file()
    sid = datetime.now().strftime("%Y%m%d%H%M%S") + "_" + uuid.uuid4().hex[:6]
    img_path = ""
    if image is not None:
        ext = Path(image.name).suffix.lower() or ".jpg"
        if ext not in IMAGE_EXTS:
            raise ValueError(f"Unsupported image format: {ext}. Allowed: {', '.join(sorted(IMAGE_EXTS))}")
        safe = norm_name(scientific or common or "unknown") or "unknown"
        dest_dir = PENDING_DIR / sid
        dest_dir.mkdir(parents=True, exist_ok=True)
        img_path = (dest_dir / (safe + ext)).relative_to(APP_DIR).as_posix()
        (APP_DIR / img_path).write_bytes(image.getvalue())
    row = {
        "submission_id": sid,
        "submitted_at": datetime.now().isoformat(timespec="seconds"),
        "common_name": sanitize_csv_cell(common),
        "scientific_name": sanitize_csv_cell(scientific),
        "category": sanitize_csv_cell(category),
        "colour_description": sanitize_csv_cell(colour),
        "identification_clues": sanitize_csv_cell(clues),
        "distribution": sanitize_csv_cell(distribution),
        "submitted_by": sanitize_csv_cell(submitted_by),
        "notes": sanitize_csv_cell(notes),
        "image_path": img_path,
        "review_status": "Pending expert verification",
    }
    existing = pd.read_csv(PENDING_CSV, dtype=str).fillna("").to_dict("records")
    existing.append(row)
    atomic_write_csv(PENDING_CSV, PENDING_COLUMNS, existing, sanitize=False)
    return sid


def approve_pending(submission_id):
    pending = pd.read_csv(PENDING_CSV, dtype=str).fillna("")
    match = pending[pending["submission_id"] == str(submission_id)]
    if match.empty:
        return False, "Submission not found."
    rec = match.iloc[0]

    scientific_name = str(rec["scientific_name"]).strip()
    if not scientific_name or not norm_name(scientific_name):
        return False, "A valid scientific name is required before approving a submission."

    df = load_data()
    target_norm = norm_name(scientific_name)
    if (df["Scientific name"].apply(norm_name) == target_norm).any():
        return False, "This scientific name already exists in the verified reference dataset."

    src_image = None
    raw_img_path = str(rec.get("image_path", "")).strip()
    if raw_img_path:
        src_image = resolve_safe_subpath(APP_DIR, raw_img_path, required_subdir=PENDING_DIR)
        if src_image is None:
            return False, "Submission image path is outside the allowed pending uploads directory."
        if src_image.is_file() and src_image.suffix.lower() not in IMAGE_EXTS:
            return False, f"Submission image format is not supported: {src_image.suffix}"

    new_row = {
        "Common name": rec["common_name"],
        "Scientific name": scientific_name,
        "Venom / medical category": rec["category"],
        "Colour description": rec["colour_description"],
        "Visual / verbal identification clues": rec["identification_clues"],
        "Antivenom / treatment coverage note": "Not established. Confirm with qualified clinicians and authoritative regional guidance.",
        "Dataset group": "Pending addition - expert reviewed",
        "Broad distribution in India": rec["distribution"],
        "Caution / taxonomy notes": "Added after manual review. Verify taxonomy, locality and image provenance.",
    }
    import openpyxl

    book = openpyxl.load_workbook(WORKBOOK)
    sheet = book[SHEET]
    headers = [cell.value for cell in sheet[1]]
    sheet.append([new_row.get(c, "") for c in headers])

    try:
        backup_path = atomic_save_with_backup(
            WORKBOOK,
            lambda tmp_path: book.save(tmp_path),
            backup_dir=DATA_DIR / "backups",
        )
    except Exception as exc:
        return False, f"Failed to update workbook (original preserved): {exc}"

    copied_dest = None
    if src_image is not None and src_image.is_file():
        try:
            dest_dir = find_species_folder(IMAGE_ROOT, scientific_name, create=True)
            copied_dest = dest_dir / src_image.name
            shutil.copy2(src_image, copied_dest)
        except Exception as exc:
            return False, f"Workbook updated (backup at {backup_path.name}), but failed to copy image: {exc}"

    pending.loc[pending["submission_id"] == str(submission_id), "review_status"] = (
        "Approved and added to reference dataset"
    )
    try:
        atomic_write_csv(PENDING_CSV, list(pending.columns), pending.to_dict("records"), sanitize=False)
    except Exception as exc:
        if copied_dest is not None and copied_dest.exists():
            copied_dest.unlink(missing_ok=True)
        return False, f"Workbook updated (backup at {backup_path.name}), but failed to update pending CSV: {exc}"
    return True, "Approved. The species record and available image have been added to the reference dataset."


if not WORKBOOK.exists():
    st.error(f"Dataset workbook not found: {WORKBOOK}")
    st.stop()
df = _load_workbook_cached(str(WORKBOOK), WORKBOOK.stat().st_mtime_ns)

with st.sidebar:
    st.markdown(
        "<div style='font-size:.75rem;letter-spacing:2px;font-weight:800;color:#0f766e;'>FIELD RESEARCH TOOL</div>"
        "<div style='font-family:Playfair Display,serif;font-size:1.75rem;font-weight:700;margin-top:4px;color:#1e293b;'>SERPENTID</div>"
        "<div style='font-size:0.85rem;color:#64748b;margin-top:4px;margin-bottom:1.5rem;'>Indian snake reference platform</div>",
        unsafe_allow_html=True,
    )
    page_labels = {
        "Identify a Snake": "⌕   Identify a Snake",
        "Nearby Hospitals": "⌖   Nearby Hospitals",
        "Species Library": "▦   Species Library",
        "Submit a New / Unknown Snake": "＋   Submit a Candidate",
        "Review Submissions": "✓   Review Submissions",
    }
    admin_actor = st.session_state.get("hospital_admin_actor")
    if isinstance(admin_actor, dict) and str(admin_actor.get("role", "")).lower() in {"admin", "administrator"}:
        page_labels["Admin Management"] = "⚙   Admin Management"
    selected_label = st.radio("WORKSPACE", list(page_labels.values()), label_visibility="collapsed")
    page = next(k for k, v in page_labels.items() if v == selected_label)

    st.markdown("---")
    if dl_model is not None:
        st.success("MobileNetV4 AI Model: Active")
    else:
        st.warning("MobileNetV4 Model: Not found (using fallback)")

st.markdown("""
<div class="hero">
  <div class="eyebrow">INDIAN SNAKE IDENTIFICATION & REFERENCE PLATFORM</div>
  <h1>SerpentID</h1>
  <p>Explore possible species matches through observed features or a reference photograph.</p>
</div>
""", unsafe_allow_html=True)

if page == "Identify a Snake":
    st.markdown('<div style="font-size:0.75rem;color:#0f766e;font-weight:800;letter-spacing:1.5px;margin-bottom:4px;">IDENTIFICATION WORKSPACE</div>', unsafe_allow_html=True)
    st.markdown('<h2 style="font-family:Playfair Display,serif;margin-top:0;margin-bottom:1rem;">Find a possible species match</h2>', unsafe_allow_html=True)
    st.info("Safety first: do not approach, touch, capture or provoke a snake to take a photograph. Move away and seek medical care after a bite. This tool is educational and cannot confirm a species or guide treatment.")

    tab1, tab2 = st.tabs(["⌕  Describe visible features", "▧  Upload a snake photograph"])

    with tab1:
        left, right = st.columns([1.15, 0.85], gap="large")
        with left:
            desc = st.text_area(
                "Describe what you observed",
                placeholder="Example: A long, brown snake with dark bands, a broad head and a pale underside...",
                height=145,
            )
            extra = st.text_input("Where was it seen? (optional)", placeholder="e.g. garden, field, near water")
            if st.button("Find matching species", key="text_search", use_container_width=True):
                if len(desc.strip()) < 8:
                    st.warning("Please enter a little more detail about the snake.")
                else:
                    query = desc + " " + extra
                    matches = text_matches(query, df, top_n=3)
                    st.session_state["text_results"] = [(r.to_dict(), s) for r, s in matches]
                    st.session_state["text_searched"] = True
        with right:
            st.markdown(
                '<div class="panel"><b>Helpful details to describe</b>'
                '<p style="color:#64748b;font-size:0.87rem;margin-top:8px;line-height:1.6;">Body colour • bands or spots • body shape • head shape • approximate length • scale or pattern • location seen</p>'
                '<div style="margin-top:12px;"><span style="background:#ccfbf1;color:#115e59;padding:4px 10px;border-radius:20px;font-size:0.75rem;font-weight:700;">No need to get closer</span></div></div>',
                unsafe_allow_html=True,
            )

        if st.session_state.get("text_results"):
            st.markdown("### Top matching species")
            for rank, (rec, score) in enumerate(st.session_state["text_results"][:3], 1):
                imgs = get_species_images(rec["Scientific name"], limit=2)
                c1, c2 = st.columns([1, 2], gap="medium")
                with c1:
                    if imgs:
                        for p in imgs:
                            st.image(str(p), caption=p.name, width="stretch")
                    else:
                        st.markdown('<div class="panel" style="text-align:center;color:#64748b;">No local photograph available.</div>', unsafe_allow_html=True)
                with c2:
                    st.markdown(f"**{rank}. {rec['Common name']}**  \n*{rec['Scientific name']}* (`{score:.2f} similarity`)")
                    st.write(f"**Category:** {rec['Venom / medical category']}")
                    st.write(f"**Colour clues:** {rec['Colour description']}")
                    st.write(f"**Identification clues:** {rec['Visual / verbal identification clues']}")
                    st.write(f"**Distribution:** {rec['Broad distribution in India']}")
                    st.caption(str(rec["Antivenom / treatment coverage note"]))
                st.divider()
        elif st.session_state.get("text_searched"):
            st.info("No matching species found for that description. Try adding colour, pattern, body shape, or location details.")

    with tab2:
        uploaded = st.file_uploader(
            "Upload a clear snake photograph",
            type=["jpg", "jpeg", "png", "webp"],
            key="snake_image",
        )
        if uploaded:
            current_hash = hashlib.sha256(uploaded.getvalue()).hexdigest()
            if st.session_state.get("image_query_hash") != current_hash:
                st.session_state.pop("image_results", None)
                st.session_state["image_query_hash"] = current_hash
            pil = load_rgb_image(uploaded)
            st.image(pil, caption="Uploaded photograph", width=320)
            if st.button("Identify snake species", use_container_width=True):
                with st.spinner("Analyzing photograph..."):
                    matches = image_matches(pil, df, top_n=3)
                st.session_state["image_results"] = [(r.to_dict(), s, str(p) if p else "") for r, s, p in matches]
                st.session_state["image_query_hash"] = current_hash
        else:
            st.session_state.pop("image_results", None)
            st.session_state.pop("image_query_hash", None)

        if st.session_state.get("image_results"):
            results = st.session_state["image_results"][:3]
            if not results:
                st.warning("No matching species could be retrieved.")
            else:
                top_score = results[0][1]
                threshold = 0.25 if dl_model is not None else 0.45
                if top_score < threshold:
                    st.warning("Low confidence match. Submit this photograph for expert verification rather than relying on automated classification.")
                else:
                    st.success("Top 3 predicted species matches are shown below.")

                for rank, (rec, score, path) in enumerate(results, 1):
                    all_species_imgs = get_species_images(rec["Scientific name"])
                    if path and Path(path).exists():
                        best_path = Path(path)
                        species_imgs = [best_path] + [p for p in all_species_imgs if p != best_path]
                    else:
                        species_imgs = all_species_imgs

                    # Restrict to maximum 2 reference images per species prediction
                    species_imgs = species_imgs[:2]

                    c1, c2 = st.columns([1, 2], gap="medium")
                    with c1:
                        if species_imgs:
                            for p in species_imgs:
                                st.image(str(p), caption=p.name, width="stretch")
                        else:
                            st.markdown('<div class="panel" style="text-align:center;color:#64748b;">No local reference photograph available.</div>', unsafe_allow_html=True)
                    with c2:
                        confidence_label = f"{score:.1%} confidence" if dl_model is not None else f"{score:.2f} similarity"
                        st.markdown(f"**{rank}. {rec['Common name']}** — *{rec['Scientific name']}* (`{confidence_label}`)")
                        st.write(f"**Category:** {rec['Venom / medical category']}")
                        st.write(f"**Identification clues:** {rec['Visual / verbal identification clues']}")
                        st.write(f"**Distribution:** {rec['Broad distribution in India']}")
                        st.caption(str(rec["Antivenom / treatment coverage note"]))
                    st.divider()

                if dl_model is not None:
                    st.caption("Predictions generated by the fine-tuned MobileNetV4 neural network.")
                else:
                    st.caption("Trained model weights not detected; using offline colour and edge descriptors.")

elif page == "Nearby Hospitals":
    st.markdown('<div style="font-size:0.75rem;color:#0f766e;font-weight:800;letter-spacing:1.5px;margin-bottom:4px;">HOSPITAL REFERRAL SYSTEM</div>', unsafe_allow_html=True)
    st.markdown('<h2 style="font-family:Playfair Display,serif;margin-top:0;margin-bottom:1rem;">Find nearby hospitals</h2>', unsafe_allow_html=True)
    st.error("Medical emergency: For a snakebite, call 108 / 112 immediately and go to the nearest emergency hospital. Do not delay care to confirm a species or check app listings. OpenStreetMap data is unverified; confirm emergency services, ICU, and ASV stock directly with the hospital.")

    def _render_hospital_card(detail, distance_km=None):
        hosp = detail["hospital"]
        contacts = detail.get("contacts") or []
        services = detail.get("emergency_services") or []
        facility = detail.get("facility")
        asv_records = detail.get("asv_stock") or []

        header = hosp["name"]
        if distance_km is not None:
            header = f"{header} — {distance_km:.2f} km away"
        with st.expander(header):
            addr = ", ".join(
                p for p in (hosp.get("address_line"), hosp.get("city"), hosp.get("district"), hosp.get("state"), hosp.get("pincode")) if p
            )
            st.write(f"**Hospital ID:** `{hosp['hospital_id']}`")
            st.write(f"**Location:** {addr or 'Unavailable'}")
            st.write(
                f"**Source:** `{hosp.get('source_id') or 'Unavailable'}`"
                + (f" (`{hosp['external_id']}`)" if hosp.get("external_id") else "")
            )
            st.write(f"**Verification status:** `{hosp.get('effective_status', hosp.get('verification_status', 'unavailable'))}`")
            st.write(f"**Last updated:** `{hosp.get('last_updated_at', 'Unavailable')}`")

            if contacts:
                st.write("**Contacts (unverified unless marked verified):**")
                for c in contacts:
                    st.write(f"- {c['contact_type'].replace('_', ' ').title()}: `{c['value']}` (`{c['effective_status']}`)")
            else:
                st.write("**Contacts:** Unavailable (not listed in source)")

            if services:
                st.write("**Emergency services:**")
                for s in services:
                    avail = "Yes" if s["is_available"] == 1 else ("No" if s["is_available"] == 0 else "Unknown")
                    st.write(f"- {s['service_name']}: {avail} (`{s['effective_status']}`)")
            else:
                st.write("**Emergency services:** Unavailable (not verified)")

            if facility:
                icu_txt = (
                    f"{facility['icu_beds_available']}/{facility['icu_beds_total']} available"
                    if facility.get("icu_beds_available") is not None and facility.get("icu_beds_total") is not None
                    else ("Yes" if facility.get("has_icu") == 1 else ("No" if facility.get("has_icu") == 0 else "Unavailable"))
                )
                st.write(f"**ICU / Critical care:** {icu_txt} (`{facility['effective_status']}`)")
            else:
                st.write("**ICU / Critical care:** Unavailable (not verified)")

            if asv_records:
                st.write("**ASV stock records:**")
                for rec in asv_records:
                    if rec.get("is_demonstration_data") or rec.get("data_label") == DEMONSTRATION_DATA_LABEL:
                        st.warning(f"{DEMONSTRATION_DATA_LABEL}: Synthetic ASV record below is NOT real stock.")
                    qty = rec["quantity_vials"] if rec.get("quantity_vials") is not None else "Unavailable"
                    st.write(
                        f"- {rec['asv_type'].title()}: {qty} vials | Status: `{rec['availability_status']}` | "
                        f"Verification: `{rec['effective_status']}`"
                        + (f" | Label: `{rec['data_label']}`" if rec.get("data_label") else "")
                    )
            else:
                st.write("**ASV stock:** Unavailable (not verified)")

            if hosp.get("notes"):
                st.caption(hosp["notes"])

    st.markdown("### 1. Choose your location")
    st.caption("SerpentID never assumes your location without permission. Choose browser GPS or enter your location manually.")

    loc_mode = st.radio(
        "Location method",
        ["Browser GPS (requires permission)", "Manual: PIN code", "Manual: City / district", "Manual: Coordinates"],
        horizontal=True,
    )

    active_location = st.session_state.get("active_hospital_location")

    def _clear_hospital_results():
        st.session_state.pop("nearby_hospital_results", None)
        st.session_state.pop("hospital_recommendation_results", None)

    if loc_mode == "Browser GPS (requires permission)":
        col_req, col_clr = st.columns([2, 1])
        with col_req:
            if st.button("Request browser GPS permission", use_container_width=True):
                st.session_state["gps_requested"] = True
        with col_clr:
            if st.button("Clear GPS state", use_container_width=True):
                st.session_state.pop("gps_requested", None)
                if active_location and active_location.source == "gps":
                    st.session_state.pop("active_hospital_location", None)
                    active_location = None
                _clear_hospital_results()

        if st.session_state.get("gps_requested"):
            try:
                from streamlit_js_eval import get_geolocation
            except ImportError:
                st.warning(
                    "Browser GPS component (`streamlit-js-eval`) is not installed. "
                    "Install it via `pip install -r requirements.txt` or use a manual fallback above."
                )
            else:
                raw_geo = get_geolocation(component_key="serpentid_gps")
                parsed_geo = parse_browser_geolocation(raw_geo)
                if parsed_geo.status == "granted" and parsed_geo.location is not None:
                    active_location = parsed_geo.location
                    st.session_state["active_hospital_location"] = active_location
                    _clear_hospital_results()
                    acc = f" (±{active_location.accuracy_meters:.0f} m)" if active_location.accuracy_meters is not None else ""
                    st.success(f"GPS location ready: `{active_location.latitude:.5f}, {active_location.longitude:.5f}`{acc}")
                elif parsed_geo.status == "pending":
                    st.info(parsed_geo.message)
                elif parsed_geo.status in {"denied", "invalid"}:
                    st.error(parsed_geo.message)
                else:
                    st.warning(parsed_geo.message)
        else:
            st.info("Click **Request browser GPS permission** to prompt your browser, or switch to a manual option.")

    elif loc_mode == "Manual: PIN code":
        pin_input = st.text_input("Enter 6-digit Indian PIN code", placeholder="e.g., 560002")
        if st.button("Resolve PIN code", use_container_width=True):
            try:
                active_location = geocode_indian_location(pin_input, mode="pincode")
                st.session_state["active_hospital_location"] = active_location
                _clear_hospital_results()
                st.success(f"Location resolved: {active_location.display_name}")
            except (ValidationError, DiscoveryError) as exc:
                st.error(str(exc))

    elif loc_mode == "Manual: City / district":
        city_input = st.text_input("Enter city, town, or district in India", placeholder="e.g., Mangaluru, Karnataka")
        if st.button("Resolve city / district", use_container_width=True):
            try:
                active_location = geocode_indian_location(city_input, mode="city")
                st.session_state["active_hospital_location"] = active_location
                _clear_hospital_results()
                st.success(f"Location resolved: {active_location.display_name}")
            except (ValidationError, DiscoveryError) as exc:
                st.error(str(exc))

    elif loc_mode == "Manual: Coordinates":
        c_lat, c_lon = st.columns(2)
        with c_lat:
            lat_input = st.text_input("Latitude (6.0 to 37.6)", placeholder="e.g., 12.9716")
        with c_lon:
            lon_input = st.text_input("Longitude (68.0 to 97.5)", placeholder="e.g., 77.5946")
        if st.button("Use manual coordinates", use_container_width=True):
            try:
                active_location = parse_manual_coordinates(lat_input, lon_input)
                st.session_state["active_hospital_location"] = active_location
                _clear_hospital_results()
                st.success(f"Manual coordinates set: `{active_location.latitude:.5f}, {active_location.longitude:.5f}`")
            except ValidationError as exc:
                st.error(str(exc))

    st.markdown("### 2. Discover nearby hospitals (OpenStreetMap)")
    radius_km = st.slider("Search radius (km)", min_value=1, max_value=int(MAX_RADIUS_KM), value=int(DEFAULT_RADIUS_KM))

    location_signature = ""
    if active_location is not None:
        location_signature = (
            f"{active_location.latitude:.6f},{active_location.longitude:.6f}|"
            f"{float(radius_km):.1f}"
        )
    if st.session_state.get("hospital_search_signature") != location_signature:
        _clear_hospital_results()
        st.session_state["hospital_search_signature"] = location_signature

    if active_location is not None:
        st.caption(
            f"Active location ({active_location.source}): "
            f"`{active_location.latitude:.5f}, {active_location.longitude:.5f}`"
            + (f" — {active_location.display_name}" if active_location.display_name else "")
        )
        if st.button("Find / refresh nearby hospitals", use_container_width=True):
            with st.spinner("Searching OpenStreetMap, calculating routes, and ranking hospitals..."):
                conn = init_db()
                try:
                    repo = HospitalReferralRepository(conn)
                    discovery = discover_nearby_hospitals(
                        repo, active_location, radius_km=float(radius_km)
                    )
                    recommendation = recommend_from_repository(
                        repo,
                        active_location,
                        radius_km=float(radius_km),
                        fetch_routes=True,
                        include_geometry=False,
                        max_results=25,
                    )
                except (ValidationError, DiscoveryError) as exc:
                    st.error(f"Could not complete hospital discovery or routing: {exc}")
                else:
                    st.session_state["nearby_hospital_results"] = discovery
                    st.session_state["hospital_recommendation_results"] = recommendation
                finally:
                    conn.close()
    else:
        st.info("Select or grant a location above before searching for nearby hospitals.")

    discovery_res = st.session_state.get("nearby_hospital_results")
    recommendation_res = st.session_state.get("hospital_recommendation_results")
    if discovery_res is not None:
        st.success(
            f"Found {len(discovery_res.hospitals)} nearby hospital(s). "
            f"Database sync: {discovery_res.created_count} added, "
            f"{discovery_res.updated_count} updated, "
            f"{discovery_res.unchanged_count} unchanged."
        )
        for warning in discovery_res.warnings:
            st.warning(warning)
        if not discovery_res.hospitals:
            st.info("No hospitals were returned by OpenStreetMap within this radius. Try increasing the radius.")

    if recommendation_res is not None:
        st.markdown("### 3. Ranked hospital referral recommendations")
        if recommendation_res.confirmation_status == "confirmed_suitable":
            st.success(recommendation_res.summary)
        elif recommendation_res.confirmation_status == "fallback_unconfirmed":
            st.warning(recommendation_res.summary)
        else:
            st.info(recommendation_res.summary)

        st.error(recommendation_res.emergency_notice)

        map_rows = []
        if active_location is not None:
            map_rows.append({
                "lat": active_location.latitude,
                "lon": active_location.longitude,
                "label": "Your location",
            })

        for rec in recommendation_res.recommendations:
            hospital = rec.hospital
            lat = hospital.get("latitude")
            lon = hospital.get("longitude")
            if lat is not None and lon is not None:
                map_rows.append({"lat": lat, "lon": lon, "label": rec.hospital_name})

            suitability = "Confirmed suitable" if rec.is_confirmed_suitable else "Unconfirmed / use caution"
            header = f"{rec.rank}. {rec.hospital_name} — {suitability}"
            with st.expander(header):
                st.caption(f"Overall referral score: **{rec.score.total:.1f} / 100**")

                route = rec.route
                if route is not None and route.status == "ok":
                    distance_label = (
                        f"{route.driving_distance_km:.2f} km"
                        if route.driving_distance_km is not None
                        else "Unavailable"
                    )
                    col_distance, col_eta = st.columns(2)
                    col_distance.metric("Driving distance", distance_label)
                    col_eta.metric("Estimated ETA", route.eta_label)
                    st.caption(route.eta_disclaimer)
                elif route is not None and route.status == "unreachable":
                    st.warning("OSRM found no reachable road route. No ETA or driving distance is available.")
                elif route is not None:
                    st.warning(
                        f"Driving route unavailable ({route.status}). "
                        "No ETA or driving distance has been invented."
                    )

                if rec.straight_line_distance_km is not None:
                    st.write(f"**Straight-line distance:** {rec.straight_line_distance_km:.2f} km")

                st.write(f"**Emergency services:** {rec.emergency_status.replace('_', ' ').title()}")
                st.write(f"**ICU / critical care:** {rec.icu_status.replace('_', ' ').title()}")
                st.write(f"**ASV stock:** {rec.asv_status_category.replace('_', ' ').title()}")

                if rec.reasons:
                    st.write("**Why this hospital ranks here:**")
                    for reason in rec.reasons:
                        st.write(f"- {reason}")

                if rec.warnings:
                    st.write("**Warnings:**")
                    for warning in rec.warnings:
                        st.warning(warning)

                if rec.data_gaps:
                    st.write("**Data gaps:**")
                    for gap in rec.data_gaps:
                        st.caption(f"- {gap}")

                if rec.has_demonstration_asv:
                    st.error(f"{DEMONSTRATION_DATA_LABEL}: Demonstration ASV stock is not real stock.")

        if map_rows:
            st.markdown("#### Location map")
            st.map(pd.DataFrame(map_rows), latitude="lat", longitude="lon", zoom=11)

    if discovery_res is not None:
        st.markdown("### 4. Nearby hospital details")
        if not discovery_res.hospitals:
            st.info("No hospital details are available for this location and radius.")
        for detail in discovery_res.hospitals:
            _render_hospital_card(detail, distance_km=detail.get("distance_km"))

    with st.expander("Browse saved hospitals in local SQLite database"):
        conn = init_db()
        try:
            repo = HospitalReferralRepository(conn)
            bc1, bc2, bc3 = st.columns([2, 1, 1])
            with bc1:
                browse_query = st.text_input(
                    "Filter saved hospitals (name / city / district)",
                    key="browse_hospital_query",
                )
            with bc2:
                browse_state = st.text_input(
                    "State / UT (optional)",
                    key="browse_hospital_state",
                )
            browse_page_size = 25
            try:
                total_saved = repo.count_hospitals(
                    state=browse_state.strip() or None,
                    query=browse_query.strip() or None,
                    active_only=True,
                )
            except ValidationError as exc:
                st.error(str(exc))
                total_saved = 0
                saved_hospitals = []
            else:
                total_pages = max(1, (total_saved + browse_page_size - 1) // browse_page_size)
                with bc3:
                    browse_page = int(
                        st.number_input(
                            "Page",
                            min_value=1,
                            max_value=total_pages,
                            value=1,
                            step=1,
                            key="browse_hospital_page",
                        )
                    )
                offset = (browse_page - 1) * browse_page_size
                saved_hospitals = repo.list_hospitals(
                    state=browse_state.strip() or None,
                    query=browse_query.strip() or None,
                    active_only=True,
                    limit=browse_page_size,
                    offset=offset,
                )

            if not saved_hospitals:
                st.info("No saved hospitals match the current filter.")
            else:
                st.caption(
                    f"Showing {len(saved_hospitals)} of {total_saved} saved hospital(s) "
                    f"(page {browse_page}/{total_pages})."
                )
                details_map = repo.get_hospital_details_batch(
                    [h["hospital_id"] for h in saved_hospitals],
                    hospitals_by_id={h["hospital_id"]: h for h in saved_hospitals},
                )
                for hosp in saved_hospitals:
                    detail = details_map.get(hosp["hospital_id"])
                    if detail is not None:
                        _render_hospital_card(detail)
        finally:
            conn.close()

elif page == "Species Library":
    st.markdown('<h3 style="font-family:Playfair Display,serif;">Indian snake species library</h3>', unsafe_allow_html=True)
    q = st.text_input("Search by common name, scientific name or feature")
    category = st.selectbox(
        "Filter by category",
        ["All"] + sorted([x for x in df["Venom / medical category"].unique() if x]),
    )
    view = df.copy()
    if category != "All":
        view = view[view["Venom / medical category"] == category]
    if q.strip():
        mask = view.apply(lambda row: q.lower() in combined_text(row).lower(), axis=1)
        view = view[mask]
    species_with_images = sum(bool(get_species_images(s)) for s in df["Scientific name"])
    st.caption(f"Showing {len(view)} of {len(df)} reference entries. Local photo coverage: {species_with_images}/{len(df)} species.")

    if species_with_images < len(df):
        st.info("The reference workbook contains more species than the supplied photo collection.")

    for _, rec in view.iterrows():
        with st.expander(f"{rec['Common name']} — {rec['Scientific name']}"):
            imgs = get_species_images(rec["Scientific name"])
            a, b = st.columns([1, 2], gap="medium")
            with a:
                if imgs:
                    st.image([str(p) for p in imgs], caption=[p.name for p in imgs], width="stretch")
                    st.caption(f"{len(imgs)} local image(s) available.")
                else:
                    st.caption("No local image included yet.")
            with b:
                st.write(f"**Category:** {rec['Venom / medical category']}")
                st.write(f"**Colour:** {rec['Colour description']}")
                st.write(f"**Identification clues:** {rec['Visual / verbal identification clues']}")
                st.write(f"**Distribution:** {rec['Broad distribution in India']}")
                st.write(f"**Antivenom note:** {rec['Antivenom / treatment coverage note']}")
                st.caption(rec["Caution / taxonomy notes"])

elif page == "Submit a New / Unknown Snake":
    st.markdown('<h3 style="font-family:Playfair Display,serif;">Submit a possible new or missing species</h3>', unsafe_allow_html=True)
    st.warning("A photograph that does not match the current dataset does not prove that a new species exists. Submit the details for expert verification.")

    with st.form("new_species_form"):
        st.markdown("#### 1. Basic information")
        basic_left, basic_right = st.columns(2)
        with basic_left:
            common = st.text_input("Proposed common name", placeholder="e.g., Indian spectacled cobra")
            local_name = st.text_input("Local / regional name (optional)")
        with basic_right:
            scientific = st.text_input("Scientific name (if known)", placeholder="e.g., Naja naja")
            category = st.selectbox("Possible venom category", ["Unknown / needs review", "Venomous", "Non-venomous", "Rear-fanged / mildly venomous"])

        st.markdown("#### 2. Physical appearance")
        appearance_left, appearance_right = st.columns(2)
        with appearance_left:
            colour = st.text_area("Body colour and pattern", height=100)
            body_shape = st.selectbox("Body shape (optional)", ["Not sure", "Slender", "Medium build", "Thick / stout"])
            approximate_length = st.text_input("Approximate length (optional)")
        with appearance_right:
            head_shape = st.selectbox("Head shape (optional)", ["Not sure", "Rounded", "Triangular / broad", "Narrow"])
            scale_appearance = st.selectbox("Scale appearance (optional)", ["Not sure", "Smooth-looking", "Rough / keeled-looking"])
            clues = st.text_area("Other visible characteristics", height=100)

        st.markdown("#### 3. Habitat and observation location")
        location_left, location_right = st.columns(2)
        with location_left:
            distribution = st.text_input("Location where observed")
            habitat = st.selectbox("Habitat (optional)", ["Not known", "Forest", "Grassland / scrubland", "Agricultural field", "Residential area", "Near a water body", "Wetland", "Other"])
        with location_right:
            observation_date = st.text_input("Date observed (optional)")
            observed_environment = st.text_input("Where was it seen? (optional)")

        st.markdown("#### 4. Photograph")
        photo = st.file_uploader("Choose a snake photograph", type=["jpg", "jpeg", "png", "webp"], key="new_species_photo")
        if photo is not None:
            st.image(photo, caption="Selected photograph", width=320)

        st.markdown("#### 5. Submission details")
        submitted_by = st.text_input("Your name (optional)")
        notes = st.text_area("Additional notes / reference source (optional)", height=100)

        submit = st.form_submit_button("Submit for expert verification", use_container_width=True)

    if submit:
        if not any([common.strip(), scientific.strip(), photo is not None]):
            st.error("Please provide a common name, scientific name, or photograph.")
        else:
            extra_appearance = f"Body shape: {body_shape}. Approximate length: {approximate_length or 'Not provided'}. Head shape: {head_shape}. Scale appearance: {scale_appearance}. Other features: {clues}"
            extra_location = f"{distribution}. Habitat: {habitat}. Environment: {observed_environment or 'Not provided'}. Date observed: {observation_date or 'Not provided'}. Local name: {local_name or 'Not provided'}."
            try:
                sid = save_pending(common, scientific, category, colour, extra_appearance, extra_location, submitted_by, notes, photo)
                st.success(f"Submission saved for review. Reference ID: {sid}")
            except ValueError as exc:
                st.error(str(exc))

elif page == "Admin Management":
    admin_actor = st.session_state.get("hospital_admin_actor")
    if not isinstance(admin_actor, dict) or str(admin_actor.get("role", "")).lower() not in {"admin", "administrator"}:
        st.error("Administrator role required.")
    else:
        st.markdown('<h3 style="font-family:Playfair Display,serif;">Hospital Referral Admin Management</h3>', unsafe_allow_html=True)
        st.caption("Session gate only; integrate with the deployment identity provider for production authorization.")
        conn = init_db()
        try:
            repo = HospitalReferralRepository(conn)

            admin_page_size = 50
            fc1, fc2, fc3 = st.columns([2, 1, 1])
            with fc1:
                admin_query = st.text_input(
                    "Search hospitals (name / city / district)",
                    key="admin_hospital_query",
                )
            with fc2:
                admin_state = st.text_input(
                    "State / UT filter (optional)",
                    key="admin_hospital_state",
                )
            try:
                admin_total = repo.count_hospitals(
                    state=admin_state.strip() or None,
                    query=admin_query.strip() or None,
                    active_only=False,
                )
            except ValidationError as exc:
                st.error(str(exc))
                admin_total = 0
                admin_hospitals = []
                admin_page = 1
                admin_total_pages = 1
            else:
                admin_total_pages = max(1, (admin_total + admin_page_size - 1) // admin_page_size)
                with fc3:
                    admin_page = int(
                        st.number_input(
                            "Page",
                            min_value=1,
                            max_value=admin_total_pages,
                            value=1,
                            step=1,
                            key="admin_hospital_page",
                        )
                    )
                admin_offset = (admin_page - 1) * admin_page_size
                admin_hospitals = repo.list_hospitals(
                    state=admin_state.strip() or None,
                    query=admin_query.strip() or None,
                    active_only=False,
                    limit=admin_page_size,
                    offset=admin_offset,
                )

            st.caption(
                f"Showing {len(admin_hospitals)} of {admin_total} hospital(s) "
                f"(page {admin_page}/{admin_total_pages}, up to {admin_page_size} per page)."
            )
            hosp_options = {h["hospital_id"]: h["name"] for h in admin_hospitals}

            tabs = st.tabs(["Hospitals", "Emergency & ICU", "ASV Stock", "Update History"])

            with tabs[0]:
                options = hosp_options
                mode = st.radio("Hospital action", ["Add", "Edit"], horizontal=True)
                if mode == "Edit":
                    selected = st.selectbox("Hospital", [""] + list(options), format_func=lambda hid: options.get(hid, "Select"))
                else:
                    selected = ""

                previous = repo.get_hospital(selected) if selected else None
                with st.form("hospital_admin_form"):
                    name = st.text_input("Hospital name", value=previous["name"] if previous else "")
                    state = st.text_input("Indian state / UT", value=previous["state"] if previous else "")
                    district = st.text_input("District", value=previous["district"] if previous else "")
                    city = st.text_input("City", value=previous["city"] if previous else "")
                    pincode = st.text_input("PIN code", value=previous["pincode"] if previous else "")
                    lat = st.text_input("Latitude", value="" if not previous or previous["latitude"] is None else str(previous["latitude"]))
                    lon = st.text_input("Longitude", value="" if not previous or previous["longitude"] is None else str(previous["longitude"]))
                    status = st.selectbox("Verification status", ["verified", "simulated", "unavailable", "outdated"], index=["verified", "simulated", "unavailable", "outdated"].index(previous["verification_status"] if previous else "unavailable") )
                    notes = st.text_area("Notes", value=previous["notes"] if previous else "")
                    submit = st.form_submit_button("Save hospital")

                if submit:
                    try:
                        values = {
                            "name": name, "district": district, "city": city, "pincode": pincode,
                            "verification_status": status, "notes": notes,
                        }
                        lat_value = float(lat) if lat.strip() else None
                        lon_value = float(lon) if lon.strip() else None
                        values.update(latitude=lat_value, longitude=lon_value)
                        if selected:
                            repo.update_hospital(selected, admin_actor=admin_actor, **values)
                        else:
                            repo.create_hospital(name, state, district=district, city=city, pincode=pincode,
                                                 latitude=lat_value, longitude=lon_value,
                                                 verification_status=status, notes=notes,
                                                 admin_actor=admin_actor)
                        st.success("Hospital record saved.")
                        st.rerun()
                    except (ValidationError, AuthorisationError, ValueError) as exc:
                        st.error(str(exc))

            with tabs[1]:
                hid = st.selectbox("Hospital for emergency / ICU data", [""] + list(hosp_options), format_func=lambda x: hosp_options.get(x, "Select"), key="admin_service_hospital")
                if hid:
                    with st.form("emergency_facility_form"):
                        service_name = st.text_input("Emergency service name", value="Emergency Department")
                        service_code = st.text_input("Service code", value="emergency_department")
                        is_available = st.checkbox("Service available")
                        is_24x7 = st.checkbox("Available 24x7")
                        has_icu = st.checkbox("ICU available")
                        icu_total = st.number_input("ICU beds total", min_value=0, value=0)
                        icu_available = st.number_input("ICU beds available", min_value=0, value=0)
                        status = st.selectbox("Facility verification status", ["verified", "simulated", "unavailable", "outdated"])
                        save = st.form_submit_button("Save emergency & ICU data")
                    if save:
                        try:
                            repo.upsert_emergency_service(hid, service_code, service_name,
                                                          is_available=is_available, is_24x7=is_24x7,
                                                          verification_status=status,
                                                          admin_actor=admin_actor)
                            repo.upsert_facility(hid, has_icu=has_icu,
                                                 icu_beds_total=int(icu_total),
                                                 icu_beds_available=int(icu_available),
                                                 verification_status=status,
                                                 admin_actor=admin_actor)
                            st.success("Emergency and ICU information saved.")
                            st.rerun()
                        except (ValidationError, AuthorisationError) as exc:
                            st.error(str(exc))

            with tabs[2]:
                hid = st.selectbox("Hospital for ASV stock", [""] + list(hosp_options), format_func=lambda x: hosp_options.get(x, "Select"), key="admin_asv_hospital")
                if hid:
                    existing = repo.list_asv_stock(hospital_id=hid)
                    stock_options = {str(r["stock_id"]): f"#{r['stock_id']} {r['asv_type']} — {r['effective_status']}" for r in existing}
                    stock_id_text = st.selectbox("Existing stock (optional)", [""] + list(stock_options), format_func=lambda x: stock_options.get(x, "Add new stock"))
                    previous = repo.get_asv_stock(int(stock_id_text)) if stock_id_text else None
                    with st.form("asv_admin_form"):
                        asv_type = st.selectbox("ASV type", ["polyvalent", "monovalent", "unspecified"], index=["polyvalent", "monovalent", "unspecified"].index(previous["asv_type"] if previous else "polyvalent") )
                        manufacturer = st.text_input("Manufacturer", value=previous["manufacturer"] if previous else "")
                        batch = st.text_input("Batch number", value=previous["batch_number"] if previous else "")
                        quantity = st.number_input("Quantity (vials)", min_value=0, value=int(previous["quantity_vials"] or 0) if previous else 0)
                        threshold = st.number_input("Low-stock threshold", min_value=0, value=int(previous["min_threshold_vials"] or 0) if previous else 0)
                        synthetic = st.checkbox("Synthetic / demonstration data", value=bool(previous and previous["is_synthetic"]))
                        status = st.selectbox("Verification status", ["verified", "simulated", "unavailable", "outdated"], index=["verified", "simulated", "unavailable", "outdated"].index(previous["verification_status"] if previous else "unavailable"))
                        if synthetic:
                            st.warning("DEMONSTRATION DATA: synthetic ASV stock is never real stock.")
                        save = st.form_submit_button("Save ASV stock")
                    if save:
                        try:
                            fields = dict(asv_type=asv_type, manufacturer=manufacturer, batch_number=batch,
                                          quantity_vials=int(quantity), min_threshold_vials=int(threshold),
                                          is_synthetic=synthetic, verification_status=status)
                            if previous:
                                repo.update_asv_stock(int(stock_id_text), admin_actor=admin_actor, **fields)
                            else:
                                repo.add_asv_stock(hid, asv_type, manufacturer=manufacturer, batch_number=batch,
                                                   quantity_vials=int(quantity), min_threshold_vials=int(threshold),
                                                   is_synthetic=synthetic, verification_status=status,
                                                   admin_actor=admin_actor)
                            st.success("ASV stock record saved.")
                            st.rerun()
                        except (ValidationError, AuthorisationError) as exc:
                            st.error(str(exc))

            with tabs[3]:
                hid = st.selectbox("Hospital history", [""] + list(hosp_options), format_func=lambda x: hosp_options.get(x, "All hospitals"), key="admin_history_hospital")
                history = repo.list_update_history(hospital_id=hid or None, limit=200)
                if history:
                    st.dataframe(history, use_container_width=True)
                else:
                    st.info("No update history recorded.")
        finally:
            conn.close()

elif page == "Review Submissions":
    st.markdown('<h3 style="font-family:Playfair Display,serif;">Review candidate submissions</h3>', unsafe_allow_html=True)
    st.caption("Use this page only after a qualified reviewer has confirmed the identity.")
    ensure_pending_file()
    pending = pd.read_csv(PENDING_CSV, dtype=str).fillna("")
    if pending.empty:
        st.info("No candidate submissions yet.")
    else:
        for _, rec in pending.iterrows():
            with st.expander(f"{rec['common_name'] or 'Unnamed candidate'} | {rec['submission_id']} | {rec['review_status']}"):
                st.write(f"Scientific name: {rec['scientific_name'] or 'Not supplied'}")
                st.write(f"Category: {rec['category']}")
                st.write(f"Observed features: {rec['colour_description']} {rec['identification_clues']}")
                st.write(f"Location: {rec['distribution']}")
                st.write(f"Notes: {rec['notes']}")
                if rec["image_path"]:
                    safe_img = resolve_safe_subpath(APP_DIR, rec["image_path"], required_subdir=PENDING_DIR)
                    if safe_img is None:
                        st.warning("Image path rejected: outside pending uploads directory.")
                    elif safe_img.is_file() and safe_img.suffix.lower() in IMAGE_EXTS:
                        st.image(load_rgb_image(safe_img), width=300)
                if rec["review_status"] == "Pending expert verification":
                    if st.button("Approve and add to verified reference dataset", key=f"approve_{rec['submission_id']}"):
                        ok, msg = approve_pending(rec["submission_id"])
                        if ok:
                            st.success(msg)
                            st.rerun()
                        else:
                            st.error(msg)
                    if st.button("Mark as rejected", key=f"reject_{rec['submission_id']}"):
                        pending.loc[pending["submission_id"] == rec["submission_id"], "review_status"] = "Rejected"
                        atomic_write_csv(PENDING_CSV, list(pending.columns), pending.to_dict("records"), sanitize=False)
                        st.rerun()
                else:
                    st.caption(rec["review_status"])

st.markdown("---")
st.markdown('<p style="color:#64748b;font-size:0.85rem;">SerpentID is an educational prototype. It cannot confirm snake identity or replace emergency medical care.</p>', unsafe_allow_html=True)