import base64
import io
import re
from typing import List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont, ImageOps

from .rto_validator import validate_and_normalize_plate

# Lazy singleton for OCR engine to avoid startup overhead on unrelated requests
_RAPID_OCR_INSTANCE = None


# Positional OCR disambiguation tables for Indian HSRP plates (SS DD [XX] NNNN)
DIGIT_FROM_LETTER = {
    'O': '0', 'Q': '0', 'D': '0',
    'I': '1', 'L': '1',
    'Z': '2',
    'A': '4',
    'S': '5',
    'G': '6',
    'T': '7',
    'B': '8',
}

LETTER_FROM_DIGIT = {
    '0': 'O',
    '1': 'I',
    '2': 'Z',
    '4': 'A',
    '5': 'S',
    '6': 'G',
    '8': 'B',
}

NOISE_TOKENS = {'IND', 'INDIA', 'BHARAT', 'HSRP'}


def _get_ocr_backend():
    """
    Returns an initialized callable (backend_name, runner) or (None, error_msg).
    Prioritizes RapidOCR (lightweight offline ONNX), with EasyOCR / PyTesseract fallbacks.
    """
    global _RAPID_OCR_INSTANCE

    if _RAPID_OCR_INSTANCE is not None:
        return 'rapidocr', _RAPID_OCR_INSTANCE

    try:
        from rapidocr_onnxruntime import RapidOCR
        _RAPID_OCR_INSTANCE = RapidOCR()
        return 'rapidocr', _RAPID_OCR_INSTANCE
    except ImportError:
        pass

    try:
        import easyocr
        reader = easyocr.Reader(['en'], gpu=False, verbose=False)
        return 'easyocr', reader
    except ImportError:
        pass

    try:
        import pytesseract
        return 'pytesseract', pytesseract
    except ImportError:
        pass

    return None, (
        "ANPR OCR dependencies are not installed yet. "
        "Run 'pip install -r requirements.txt' in F:\\TQM\\Parking_Management_System_tqm."
    )


def decode_image_input(uploaded_file=None, image_base64: str = '') -> Tuple[Image.Image, bytes, str]:
    """
    Decodes either a Django UploadedFile or a base64 data URL into a PIL RGB Image and raw JPEG bytes.
    """
    raw_bytes = b''
    if uploaded_file is not None:
        raw_bytes = uploaded_file.read()
    elif image_base64:
        payload = image_base64.strip()
        if ',' in payload and payload.startswith('data:'):
            payload = payload.split(',', 1)[1]
        raw_bytes = base64.b64decode(payload)
    else:
        raise ValueError("No camera frame or image file was provided.")

    img = Image.open(io.BytesIO(raw_bytes))
    img = ImageOps.exif_transpose(img).convert('RGB')

    # Re-encode normalized JPEG snapshot for consistent storage & display
    buf = io.BytesIO()
    img.save(buf, format='JPEG', quality=90)
    return img, buf.getvalue(), 'jpg'


def _preprocess_variants(pil_img: Image.Image) -> List:
    """
    Generates preprocessed image variants (full resized, CLAHE contrast enhanced,
    and contour-cropped plate region) to maximize OCR accuracy across lighting conditions.
    """
    variants = []

    try:
        import cv2
        import numpy as np

        rgb = np.array(pil_img)
        h, w = rgb.shape[:2]

        # Normalize resolution: upscale tiny webcam crops, downscale huge phone photos
        if w < 640:
            scale = 640.0 / max(1, w)
            rgb = cv2.resize(rgb, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_CUBIC)
        elif w > 1400:
            scale = 1400.0 / w
            rgb = cv2.resize(rgb, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)

        variants.append(rgb)

        # Variant 2: Grayscale + CLAHE contrast + bilateral denoise
        gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
        clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8))
        enhanced = clahe.apply(gray)
        denoised = cv2.bilateralFilter(enhanced, 9, 75, 75)
        variants.append(cv2.cvtColor(denoised, cv2.COLOR_GRAY2RGB))

        # Variant 3: Contour-based rectangular license plate ROI detection
        edges = cv2.Canny(denoised, 50, 180)
        contours, _ = cv2.findContours(edges, cv2.RETR_TREE, cv2.CHAIN_APPROX_SIMPLE)
        contours = sorted(contours, key=cv2.contourArea, reverse=True)[:15]
        img_area = rgb.shape[0] * rgb.shape[1]

        for cnt in contours:
            peri = cv2.arcLength(cnt, True)
            approx = cv2.approxPolyDP(cnt, 0.03 * peri, True)
            if len(approx) == 4:
                x, y, cw, ch = cv2.boundingRect(approx)
                aspect = cw / float(max(1, ch))
                area_ratio = (cw * ch) / float(max(1, img_area))
                if 1.8 <= aspect <= 6.8 and 0.015 <= area_ratio <= 0.65:
                    pad_x = max(4, int(cw * 0.04))
                    pad_y = max(4, int(ch * 0.08))
                    y1 = max(0, y - pad_y)
                    y2 = min(rgb.shape[0], y + ch + pad_y)
                    x1 = max(0, x - pad_x)
                    x2 = min(rgb.shape[1], x + cw + pad_x)
                    crop = rgb[y1:y2, x1:x2]
                    if crop.size > 0:
                        variants.insert(0, crop)
                    break

    except ImportError:
        # Pure Pillow fallback when OpenCV is not installed
        import numpy as np
        w, h = pil_img.size
        resized = pil_img
        if w < 640:
            resized = pil_img.resize((640, int(h * (640.0 / max(1, w)))))
        variants.append(np.array(resized))
        variants.append(np.array(ImageOps.autocontrast(resized.convert('L')).convert('RGB')))

    return variants


def _run_ocr_tokens(backend_name: str, engine, img_array) -> List[Tuple[str, float]]:
    """Executes the active OCR engine on a single numpy RGB array."""
    tokens = []
    if backend_name == 'rapidocr':
        result, _ = engine(img_array)
        if result:
            for item in result:
                # RapidOCR returns [box, text, confidence]
                if len(item) >= 3:
                    text = str(item[1]).strip()
                    conf = float(item[2])
                    if text:
                        tokens.append((text, conf))
    elif backend_name == 'easyocr':
        for _, text, conf in engine.readtext(img_array):
            if text:
                tokens.append((str(text).strip(), float(conf)))
    elif backend_name == 'pytesseract':
        text = engine.image_to_string(Image.fromarray(img_array), config='--psm 6')
        for line in text.splitlines():
            line = line.strip()
            if line:
                tokens.append((line, 0.75))
    return tokens


def repair_indian_plate_ocr(raw_text: str) -> str:
    """
    Applies Poka-Yoke positional OCR character repair for Indian license plates
    (SS DD [XX] NNNN) to fix lookalike misreads such as O/0, I/1, B/8, S/5.
    """
    # Strip noise tokens like IND, INDIA before collapsing
    parts = [p for p in re.split(r'[^A-Za-z0-9]+', raw_text.upper()) if p and p not in NOISE_TOKENS]
    clean = ''.join(parts)

    if len(clean) < 7 or len(clean) > 11:
        return clean

    chars = list(clean)

    # Positions 0..1: State Code must be alphabetic
    for idx in (0, 1):
        if chars[idx] in LETTER_FROM_DIGIT:
            chars[idx] = LETTER_FROM_DIGIT[chars[idx]]

    # Positions 2..3: RTO District Code must be numeric
    for idx in (2, 3):
        if chars[idx] in DIGIT_FROM_LETTER:
            chars[idx] = DIGIT_FROM_LETTER[chars[idx]]

    # Last 4 characters (or 3 if short legacy plate): Serial Number must be numeric
    # Find boundary where trailing numeric block starts (usually last 4 chars)
    num_tail = 4 if len(chars) >= 8 else 3
    tail_start = len(chars) - num_tail
    for idx in range(tail_start, len(chars)):
        if chars[idx] in DIGIT_FROM_LETTER:
            chars[idx] = DIGIT_FROM_LETTER[chars[idx]]

    # Middle series section (between pos 4 and tail_start): alphabetic
    for idx in range(4, tail_start):
        if chars[idx] in LETTER_FROM_DIGIT:
            chars[idx] = LETTER_FROM_DIGIT[chars[idx]]

    return ''.join(chars)


def _score_and_select_plate(all_tokens: List[Tuple[str, float]]) -> dict:
    """
    Evaluates individual and merged adjacent OCR tokens to find the highest-confidence
    Indian license plate candidate, returning validation metadata.
    """
    cleaned_tokens = []
    for txt, conf in all_tokens:
        stripped = re.sub(r'[^A-Za-z0-9 ]', ' ', txt.upper()).strip()
        words = [w for w in stripped.split() if w and w not in NOISE_TOKENS]
        if words:
            cleaned_tokens.append((''.join(words), conf))

    candidates = list(cleaned_tokens)
    # Merge adjacent tokens to handle 2-line Indian plates (e.g. 'UK04' + 'AK5521')
    for i in range(len(cleaned_tokens) - 1):
        merged = cleaned_tokens[i][0] + cleaned_tokens[i + 1][0]
        avg_conf = (cleaned_tokens[i][1] + cleaned_tokens[i + 1][1]) / 2.0
        candidates.append((merged, avg_conf))
        if i + 2 < len(cleaned_tokens):
            merged3 = merged + cleaned_tokens[i + 2][0]
            avg_conf3 = (cleaned_tokens[i][1] + cleaned_tokens[i + 1][1] + cleaned_tokens[i + 2][1]) / 3.0
            candidates.append((merged3, avg_conf3))

    # Also test full concatenated OCR string
    if len(cleaned_tokens) > 1:
        full_str = ''.join(t[0] for t in cleaned_tokens)
        avg_all = sum(t[1] for t in cleaned_tokens) / len(cleaned_tokens)
        candidates.append((full_str, avg_all))

    best_valid = None
    best_rto_error = None
    best_syntax_candidate = None

    plate_regex = re.compile(r'^[A-Z]{2}\d{1,2}[A-Z]{0,3}\d{1,4}$')

    for raw_cand, conf in candidates:
        repaired = repair_indian_plate_ocr(raw_cand)
        for test_str in (raw_cand, repaired):
            if not plate_regex.match(test_str):
                continue
            is_valid, msg_or_norm, details = validate_and_normalize_plate(test_str)
            entry = {
                'raw_candidate': raw_cand,
                'repaired_candidate': test_str,
                'confidence': round(conf * 100, 2),
                'is_valid_rto': is_valid,
                'normalized_plate': msg_or_norm if is_valid else '',
                'rto_message': msg_or_norm,
                'details': details,
            }
            if is_valid:
                if best_valid is None or entry['confidence'] > best_valid['confidence']:
                    best_valid = entry
            else:
                if best_rto_error is None or entry['confidence'] > best_rto_error['confidence']:
                    best_rto_error = entry

        if best_syntax_candidate is None and len(raw_cand) >= 6:
            best_syntax_candidate = (raw_cand, round(conf * 100, 2))

    if best_valid:
        return best_valid
    if best_rto_error:
        return best_rto_error

    raw_fallback = best_syntax_candidate[0] if best_syntax_candidate else ''
    conf_fallback = best_syntax_candidate[1] if best_syntax_candidate else 0.0
    return {
        'raw_candidate': raw_fallback,
        'repaired_candidate': raw_fallback,
        'confidence': conf_fallback,
        'is_valid_rto': False,
        'normalized_plate': '',
        'rto_message': (
            "No readable Indian license plate detected in camera frame. "
            "Ensure plate is well-lit and centered in frame."
        ),
        'details': {},
    }


def scan_plate_from_image(pil_img: Image.Image) -> dict:
    """
    Runs the full ANPR preprocessing + OCR + Poka-Yoke RTO validation pipeline
    on a decoded PIL Image.
    """
    backend_name, engine_or_err = _get_ocr_backend()
    if backend_name is None:
        return {
            'ocr_available': False,
            'raw_ocr_text': '',
            'confidence': 0.0,
            'is_valid_rto': False,
            'normalized_plate': '',
            'rto_message': engine_or_err,
            'details': {},
        }

    variants = _preprocess_variants(pil_img)
    all_tokens: List[Tuple[str, float]] = []

    for variant in variants:
        tokens = _run_ocr_tokens(backend_name, engine_or_err, variant)
        all_tokens.extend(tokens)
        # Early exit if we already found a high-confidence RTO-valid plate
        prelim = _score_and_select_plate(tokens)
        if prelim.get('is_valid_rto') and prelim.get('confidence', 0) >= 85.0:
            break

    selection = _score_and_select_plate(all_tokens)
    raw_summary = ' | '.join(dict.fromkeys(t[0] for t in all_tokens))[:120]

    return {
        'ocr_available': True,
        'backend': backend_name,
        'raw_ocr_text': raw_summary,
        'candidate_plate': selection.get('repaired_candidate', ''),
        'confidence': selection.get('confidence', 0.0),
        'is_valid_rto': selection.get('is_valid_rto', False),
        'normalized_plate': selection.get('normalized_plate', ''),
        'rto_message': selection.get('rto_message', ''),
        'details': selection.get('details', {}),
    }


def generate_demo_plate_image(plate_text: str, is_ev: bool = False) -> bytes:
    """
    Generates a realistic synthetic HSRP-style Indian license plate camera frame (JPEG bytes)
    for testing and live gate simulation without needing a physical car.
    """
    width, height = 760, 420
    # Dark asphalt / bumper background
    bg = Image.new('RGB', (width, height), (30, 36, 46))
    draw = ImageDraw.Draw(bg)

    # Subtle bumper frame
    draw.rounded_rectangle([90, 120, 670, 300], radius=18, fill=(18, 22, 28), outline=(70, 80, 95), width=4)

    # Official Indian HSRP plate background (Green for EV, White for ICE)
    plate_bg = (22, 130, 68) if is_ev else (245, 247, 250)
    text_color = (255, 255, 255) if is_ev else (17, 24, 39)
    draw.rounded_rectangle([115, 145, 645, 275], radius=12, fill=plate_bg, outline=(15, 23, 42), width=5)

    # Blue 'IND' left band
    draw.rounded_rectangle([120, 150, 175, 270], radius=8, fill=(29, 78, 216))

    # Load crisp large font (Windows Arial / DejaVu / Pillow default fallback)
    font_large = None
    font_small = None
    for font_path in (
        'C:/Windows/Fonts/arialbd.ttf',
        'C:/Windows/Fonts/calibrib.ttf',
        '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
    ):
        try:
            font_large = ImageFont.truetype(font_path, 58)
            font_small = ImageFont.truetype(font_path, 18)
            break
        except Exception:
            continue

    if font_large is None:
        font_large = ImageFont.load_default()
        font_small = ImageFont.load_default()

    draw.text((130, 215), "IND", fill=(255, 255, 255), font=font_small)

    # Format nicely with spaces so OCR segments cleanly (e.g. 'UK 04 AK 5521')
    display_text = plate_text.replace('-', ' ').upper().strip()
    bbox = draw.textbbox((0, 0), display_text, font=font_large)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    tx = 185 + max(0, (445 - tw) // 2)
    ty = 145 + max(0, (130 - th) // 2) - 6
    draw.text((tx, ty), display_text, fill=text_color, font=font_large)

    buf = io.BytesIO()
    bg.save(buf, format='JPEG', quality=95)
    return buf.getvalue()
