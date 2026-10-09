"""core/storage.py — item pictures stored on Cloudflare R2.

Flow when a picture is saved
    1. the plain ORIGINAL is resized and uploaded to R2 first (it is never lost)           lknstock/items/<code>-<id>.jpg
    2. optional, after the upload ("enhance_image"):
         Method 1  Cloudinary generative AI: cut out the product + paint a nicer background  (used only as a processor,
                   the temporary copy is deleted from Cloudinary again)
         Method 2  normal background removal (ClearBackdrop / Hugging Face Space / Cloudinary), then the product is placed
                   on a clean studio background by this server                                 <- used if method 1 fails
       the result is stored next to the original on R2                                         lknstock/items/<code>-<id>_bg.jpg
    3. if both methods fail the item keeps its original picture and a warning is returned.

Environment
    R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET, R2_PUBLIC_URL     (required)
    CLOUDINARY_URL            method 1 (and last-resort removal) - optional
    CLOUDINARY_BG_PROMPT      look of the AI background - optional
    CLEARBACKDROP_API_KEY     method 2 - optional
    HF_SPACE_URL, HF_API_TOKEN  method 2 (your own rembg Hugging Face Space) - optional
    BG_AI=0                   switch method 1 off
"""
import io
import os
import re
import time
import uuid
import urllib.error
import urllib.request

from PIL import Image, ImageDraw, ImageFilter, ImageOps

# ── R2 ───────────────────────────────────────────────────────────────────────
def _env(name):
    return os.environ.get(name, "").strip().strip("\"'").strip()


R2_ACCOUNT_ID, R2_BUCKET = _env("R2_ACCOUNT_ID"), _env("R2_BUCKET")
R2_PUBLIC_URL = _env("R2_PUBLIC_URL").rstrip("/")
R2_OK = all([R2_ACCOUNT_ID, _env("R2_ACCESS_KEY_ID"), _env("R2_SECRET_ACCESS_KEY"), R2_BUCKET, R2_PUBLIC_URL])
if not R2_OK:
    print("[storage] WARNING: R2_* variables are missing - image uploads are disabled until they are set.", flush=True)

_s3 = None


def _client():
    global _s3
    if _s3 is None:
        import boto3
        from botocore.config import Config
        _s3 = boto3.client(
            "s3", endpoint_url=f"https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com",
            aws_access_key_id=_env("R2_ACCESS_KEY_ID"), aws_secret_access_key=_env("R2_SECRET_ACCESS_KEY"),
            region_name="auto", config=Config(signature_version="s3v4", retries={"max_attempts": 3}))
    return _s3


def _need_r2():
    if not R2_OK:
        raise ValueError("Image storage is not configured: set the R2_* environment variables on Render.")


def _put(key: str, data: bytes):
    _client().put_object(Bucket=R2_BUCKET, Key=key, Body=data, ContentType="image/jpeg",
                         CacheControl="public, max-age=31536000, immutable")


def _url(key: str, bust: bool = False) -> str:
    return f"{R2_PUBLIC_URL}/{key}" + (f"?v={int(time.time())}" if bust else "")


PREFIX = "lknstock/items"        # folder inside the bucket: lknstock/items/<code>-<id>.jpg


def _is_r2_key(pid: str) -> bool:
    return bool(pid) and (pid.startswith(PREFIX + "/") or pid.startswith("items/"))


def _safe(item_code: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", item_code or "").strip("_") or "item"


def _base_key(pid: str) -> str:
    return pid.replace("_bg.jpg", ".jpg") if pid.endswith("_bg.jpg") else pid


def _bg_key(pid: str) -> str:
    return _base_key(pid)[:-4] + "_bg.jpg"


# ── pictures ─────────────────────────────────────────────────────────────────
SIZE = 900


def _open(data: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(data))
    img.load()
    return ImageOps.exif_transpose(img)


def _jpeg(img: Image.Image, limit: int = SIZE) -> bytes:
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        flat = Image.new("RGB", img.size, "white")
        flat.paste(img, mask=img.split()[-1])
        img = flat
    img = img.convert("RGB")
    img.thumbnail((limit, limit), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, "JPEG", quality=85, optimize=True)
    return out.getvalue()


def upload_item_image(file_or_path, item_code: str):
    """Resize + upload the plain ORIGINAL to R2 first. Returns (public_url, key)."""
    _need_r2()
    raw = file_or_path.read() if hasattr(file_or_path, "read") else open(file_or_path, "rb").read()
    try:
        data = _jpeg(_open(raw))
    except Exception:
        raise ValueError("The file is not a picture that can be read.")
    key = f"{PREFIX}/{_safe(item_code)}-{uuid.uuid4().hex[:8]}.jpg"
    _put(key, data)
    return _url(key), key


def thumb(url: str, size=80) -> str:
    """R2 has no on-the-fly resizing; pictures are already small (max 900 px), so the URL is returned unchanged.
    Old Cloudinary pictures still get their resize transform."""
    if url and "/upload/" in url and "cloudinary" in url:
        return url.replace("/upload/", f"/upload/c_fill,w_{size},h_{size},q_auto,f_auto/", 1)
    return url or ""


def delete_image(public_id: str, with_original: bool = True):
    """Delete a picture from R2. A '<name>_bg.jpg' picture also deletes its original (unless with_original=False)."""
    if not public_id:
        return
    if not _is_r2_key(public_id):                      # an old Cloudinary picture
        _delete_cloudinary(public_id)
        return
    if not R2_OK:
        return
    keys = [public_id] + ([_base_key(public_id)] if with_original and public_id.endswith("_bg.jpg") else [])
    for k in keys:
        try:
            _client().delete_object(Bucket=R2_BUCKET, Key=k)
        except Exception:
            pass


# ── background: method 1 = Cloudinary generative AI ─────────────────────────
BG_PROMPT = re.sub(r"[,/\\%]", " ", os.environ.get(
    "CLOUDINARY_BG_PROMPT", "clean light grey studio background with a soft natural shadow")).strip()
BG_AI_ON = os.environ.get("BG_AI", "1").strip().lower() not in ("0", "false", "no", "off")
AI_WAIT, REMOVE_WAIT = 45, 30

_cl = None


def _cloudinary():
    """Load the Cloudinary SDK once; returns the module or None when it is not configured."""
    global _cl
    if _cl is not None:
        return _cl or None
    raw = _env("CLOUDINARY_URL")
    if raw.upper().startswith("CLOUDINARY_URL="):
        raw = raw.split("=", 1)[1].strip().strip("\"'").strip()
    if raw and "://" not in raw and "@" in raw:
        raw = "cloudinary://" + raw
    if not re.match(r"^cloudinary://[^:/\s]+:[^@\s]+@[^\s/]+$", raw):
        _cl = False
        return None
    os.environ["CLOUDINARY_URL"] = raw
    try:
        import cloudinary
        import cloudinary.uploader
        import cloudinary.utils
        cloudinary.config(secure=True)
        _cl = cloudinary
    except Exception:
        _cl = False
    return _cl or None


def _delete_cloudinary(pid: str):
    cl = _cloudinary()
    if cl:
        try:
            cl.uploader.destroy(pid, invalidate=True)
        except Exception:
            pass


def _derived(cl, pid: str, transformation: list, wait: int, fmt: str) -> bytes:
    """Wait for Cloudinary to make a transformed copy (it answers HTTP 423 while it is still working)."""
    url, _ = cl.utils.cloudinary_url(pid, transformation=transformation, secure=True, format=fmt,
                                     resource_type="image", type="upload")
    deadline, last = time.time() + wait, ""
    while True:
        try:
            with urllib.request.urlopen(url, timeout=25) as r:
                data = r.read()
                if data:
                    return data
                last = "empty answer"
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code} {e.headers.get('x-cld-error', '')}".strip()
            if e.code not in (423, 420, 429, 502, 503, 504):
                raise RuntimeError(last)
        except Exception as e:
            last = f"{type(e).__name__}: {e}"
        if time.time() > deadline:
            raise RuntimeError(f"timed out ({last})")
        time.sleep(3)


def _via_cloudinary(original_jpeg: bytes, transformation: list, wait: int, fmt: str) -> bytes:
    cl = _cloudinary()
    if not cl:
        raise RuntimeError("CLOUDINARY_URL is not set")
    tmp = f"tmp/lkn-{uuid.uuid4().hex[:12]}"
    cl.uploader.upload(original_jpeg, public_id=tmp, overwrite=True, resource_type="image")
    try:
        return _derived(cl, tmp, transformation, wait, fmt)
    finally:
        _delete_cloudinary(tmp)                         # the temporary copy never stays on Cloudinary


# ── background: method 2 = normal removal, then the product is placed on a clean background ──
def _multipart(field: str, data: bytes):
    b = uuid.uuid4().hex
    body = (f"--{b}\r\nContent-Disposition: form-data; name=\"{field}\"; filename=\"photo.jpg\"\r\n"
            f"Content-Type: image/jpeg\r\n\r\n").encode() + data + f"\r\n--{b}--\r\n".encode()
    return body, f"multipart/form-data; boundary={b}"


def _post_png(url: str, headers: dict, jpeg: bytes) -> Image.Image:
    body, ctype = _multipart("image", jpeg)
    req = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": ctype, **headers})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            img = Image.open(io.BytesIO(r.read()))
            img.load()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}")
    if "A" not in img.getbands():
        raise RuntimeError("answer has no transparent background")
    return img.convert("RGBA")


def _cutout(original_jpeg: bytes):
    """Return (RGBA cut-out, engine name). Tries every configured remover until one works."""
    errors = []
    if _env("CLEARBACKDROP_API_KEY"):
        try:
            return _post_png("https://clearbackdrop.com/api/v1/remove-background",
                             {"X-API-Key": _env("CLEARBACKDROP_API_KEY")}, original_jpeg), "ClearBackdrop"
        except Exception as e:
            errors.append(f"ClearBackdrop: {e}")
    if _env("HF_SPACE_URL"):
        try:
            return _post_png(_env("HF_SPACE_URL").rstrip("/") + "/remove",
                             {"X-API-Token": _env("HF_API_TOKEN")}, original_jpeg), "Hugging Face"
        except Exception as e:
            errors.append(f"Hugging Face: {e}")
    if _cloudinary():
        try:
            png = _via_cloudinary(original_jpeg, [{"effect": "background_removal"}], REMOVE_WAIT, "png")
            return Image.open(io.BytesIO(png)).convert("RGBA"), "Cloudinary"
        except Exception as e:
            errors.append(f"Cloudinary: {str(e)[:80]}")
    raise RuntimeError("; ".join(errors) or "no background remover is configured")


def _compose(cut: Image.Image) -> bytes:
    """Put the cut-out product on a soft light studio background with a gentle shadow (900x900)."""
    box = cut.getchannel("A").point(lambda v: 255 if v > 20 else 0).getbbox()
    if not box:
        raise RuntimeError("nothing was found in the picture")
    cut = cut.crop(box)
    cut.thumbnail((int(SIZE * 0.82), int(SIZE * 0.78)), Image.LANCZOS)
    grad = Image.linear_gradient("L").resize((SIZE, SIZE))
    canvas = Image.composite(Image.new("RGB", (SIZE, SIZE), (232, 235, 240)),
                             Image.new("RGB", (SIZE, SIZE), (255, 255, 255)), grad)
    x, y = (SIZE - cut.width) // 2, int((SIZE - cut.height) * 0.45)
    sh = Image.new("L", (SIZE, SIZE), 0)
    w, h = int(cut.width * 0.8), max(10, int(cut.height * 0.06))
    ImageDraw.Draw(sh).ellipse([(SIZE - w) // 2, y + cut.height - h // 2, (SIZE + w) // 2, y + cut.height + h], fill=85)
    sh = sh.filter(ImageFilter.GaussianBlur(14))
    canvas.paste(Image.new("RGB", (SIZE, SIZE), (90, 95, 105)), mask=sh)
    canvas.paste(cut, (x, y), cut)
    out = io.BytesIO()
    canvas.save(out, "JPEG", quality=88, optimize=True)
    return out.getvalue()


# ── the two methods, with fallback ───────────────────────────────────────────
def _original_bytes(pid: str, url: str) -> tuple:
    """Return (r2_key_of_original, jpeg_bytes). A picture that is still on Cloudinary is first copied to R2."""
    if _is_r2_key(pid):
        key = _base_key(pid)
        data = _client().get_object(Bucket=R2_BUCKET, Key=key)["Body"].read()
        return key, data
    with urllib.request.urlopen(url, timeout=30) as r:         # legacy picture: copy it to R2 as the new original
        data = _jpeg(_open(r.read()))
    key = f"{PREFIX}/{_safe(pid.split('/')[-1])}-{uuid.uuid4().hex[:8]}.jpg"
    _put(key, data)
    return key, data


def enhance_image(pid: str, url: str = ""):
    """Give an already-uploaded picture a better background (always starts from the plain original).
    Returns (url, key, mode, warning); mode is "ai" | "removed" | "plain"."""
    _need_r2()
    base, original = _original_bytes(pid, url)
    bg, problems = _bg_key(base), []

    if BG_AI_ON and _cloudinary():                                  # method 1: generative AI background
        try:
            data = _via_cloudinary(original, [
                {"width": 900, "height": 900, "crop": "limit"},
                {"effect": f"gen_background_replace:prompt_{BG_PROMPT}"}], AI_WAIT, "jpg")
            _put(bg, _jpeg(_open(data)))
            return _url(bg, True), bg, "ai", ""
        except Exception as e:
            problems.append(f"AI background: {str(e)[:100]}")
            print(f"[storage] method 1 failed for {base}: {e}", flush=True)
    elif BG_AI_ON:
        problems.append("AI background: CLOUDINARY_URL is not set")

    try:                                                            # method 2: remove, then place on a clean background
        cut, engine = _cutout(original)
        _put(bg, _compose(cut))
        return _url(bg, True), bg, "removed", (
            f"AI background was not available - the picture was cut out with {engine} on a clean background instead. "
            if problems else "")
    except Exception as e:
        problems.append(f"background removal: {str(e)[:100]}")
        print(f"[storage] method 2 failed for {base}: {e}", flush=True)

    return _url(base), base, "plain", ("Saved with the original picture; the background could not be changed ("
                                       + "; ".join(problems) + "). Edit the item and tick the background option to retry.")
