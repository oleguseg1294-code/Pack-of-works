import os
import io
import sys
import types
import base64
import subprocess
import ctypes
import time
import gc
import json
import uuid
import shutil
import threading
import struct
from ctypes import wintypes
import cv2
import numpy as np
from flask import Flask, request, render_template_string, jsonify, Response
from PIL import Image

# =====================================================================
# ФИКС ДЛЯ PYTHON 3.11 + BASICSR
# =====================================================================
try:
    import torchvision.transforms.functional_tensor
except ImportError:
    import torchvision.transforms.functional as F
    m = types.ModuleType("torchvision.transforms.functional_tensor")
    m.rgb_to_grayscale = F.rgb_to_grayscale
    sys.modules["torchvision.transforms.functional_tensor"] = m
# =====================================================================

cv2.setNumThreads(8)
cv2.ocl.setUseOpenCL(True)

app = Flask(__name__)

# =====================================================================
# SERIOUS ENGINE TEX (v3 & v4) + DXT UNPACKER
# =====================================================================
def read_serious_tex(data: bytes):
    if len(data) < 40:
        raise ValueError("TEX слишком короткий")
    if data[:4] != b'TVER':
        raise ValueError("Неверная сигнатура TEX (ожидается TVER)")

    version = struct.unpack('<I', data[4:8])[0]
    if data[8:12] != b'TDAT':
        raise ValueError("Не найден блок TDAT")

    off = 12
    image_format = struct.unpack('<I', data[off:off+4])[0]; off += 4
    width = struct.unpack('<I', data[off:off+4])[0]; off += 4
    height = struct.unpack('<I', data[off:off+4])[0]; off += 4
    depth = struct.unpack('<I', data[off:off+4])[0]; off += 4
    mipmap_count = struct.unpack('<I', data[off:off+4])[0]; off += 4
    pixel_format = data[off:off+4]; off += 4
    pf_str = pixel_format.decode('ascii', errors='ignore').strip()

    meta = {
        'version': version,
        'image_format': image_format,
        'width': width,
        'height': height,
        'mipmap_count': mipmap_count,
        'pixel_format': pf_str,
    }

    img = None
    start_data = off + (mipmap_count * 4)
    if data[start_data:start_data+4] == b'FRMS':
        start_data += 8

    def _decode_dds(raw_data, fmt_str, is_dxt1=False):
        size = max(1, (width + 3) // 4) * max(1, (height + 3) // 4) * (8 if is_dxt1 else 16)
        raw = raw_data[:size]
        if len(raw) < size: raw += b'\x00' * (size - len(raw))
        header = bytearray(128)
        header[0:4] = b'DDS '; header[4:8] = struct.pack('<I', 124)
        header[8:12] = struct.pack('<I', 0x00081007)
        header[12:16] = struct.pack('<I', height); header[16:20] = struct.pack('<I', width)
        header[20:24] = struct.pack('<I', size); header[28:32] = struct.pack('<I', 1)
        header[76:80] = struct.pack('<I', 32); header[80:84] = struct.pack('<I', 0x4)
        header[84:88] = fmt_str.encode('ascii'); header[108:112] = struct.pack('<I', 0x1000)
        im = Image.open(io.BytesIO(bytes(header) + raw))
        if im.mode == 'RGBA':
            return cv2.cvtColor(np.array(im), cv2.COLOR_RGBA2BGRA)
        else:
            return cv2.cvtColor(np.array(im), cv2.COLOR_RGB2BGRA)

    if image_format == 4:  # DXT1
        img = _decode_dds(data[start_data:], 'DXT1', is_dxt1=True)
        meta['decoded_as'] = 'DXT1'
    elif image_format == 5:  # DXT3
        img = _decode_dds(data[start_data:], 'DXT3')
        meta['decoded_as'] = 'DXT3'
    elif image_format == 6:  # DXT5
        img = _decode_dds(data[start_data:], 'DXT5')
        meta['decoded_as'] = 'DXT5'
    elif image_format == 0:  # RGB / BGR
        size = width * height * 3
        raw = data[start_data:start_data+size]
        if len(raw) < size: raise ValueError("Недостаточно данных RGB")
        arr = np.frombuffer(raw, dtype=np.uint8).reshape((height, width, 3)).copy()
        if 'BGR' in pf_str:
            img = cv2.cvtColor(arr, cv2.COLOR_BGR2BGRA)
            meta['decoded_as'] = 'BGR'
        else:
            img = cv2.cvtColor(arr, cv2.COLOR_RGB2BGRA)
            meta['decoded_as'] = 'RGB'
    elif image_format == 1:  # RGBA / BGRA
        size = width * height * 4
        raw = data[start_data:start_data+size]
        if len(raw) < size: raise ValueError("Недостаточно данных RGBA")
        arr = np.frombuffer(raw, dtype=np.uint8).reshape((height, width, 4)).copy()
        if 'BGRA' in pf_str or 'BGR' in pf_str:
            img = arr
            meta['decoded_as'] = 'BGRA'
        else:
            img = cv2.cvtColor(arr, cv2.COLOR_RGBA2BGRA)
            meta['decoded_as'] = 'RGBA'
    elif version == 3:  # Старый формат RGBA4444
        size = width * height * 2
        raw = data[start_data:start_data+size]
        if len(raw) >= size:
            arr = np.frombuffer(raw, dtype='<u2').reshape((height, width))
            r = ((arr >> 12) & 0xF) * 17
            g = ((arr >> 8) & 0xF) * 17
            b = ((arr >> 4) & 0xF) * 17
            a = (arr & 0xF) * 17
            img = cv2.merge([b.astype(np.uint8), g.astype(np.uint8),
                             r.astype(np.uint8), a.astype(np.uint8)])
            meta['decoded_as'] = 'v3_RGBA4444'
    else:
        raise ValueError(f"Неизвестный формат TEX (флаг {image_format})")

    if img is None:
        raise ValueError("Не удалось декодировать текстуру")
    return img, meta


def write_serious_tex(img_bgra_or_bgr: np.ndarray) -> bytes:
    if img_bgra_or_bgr.ndim != 3 or img_bgra_or_bgr.shape[2] not in (3, 4):
        raise ValueError("Ожидается HxWx3 (BGR) или HxWx4 (BGRA)")
    height, width = img_bgra_or_bgr.shape[:2]
    img_bgra = cv2.cvtColor(img_bgra_or_bgr, cv2.COLOR_BGR2BGRA) \
        if img_bgra_or_bgr.shape[2] == 3 else img_bgra_or_bgr

    header = bytearray()
    header += b'TVER'
    header += struct.pack('<I', 4)       # Version
    header += b'TDAT'
    header += struct.pack('<I', 1)       # Format: RGBA
    header += struct.pack('<I', width)
    header += struct.pack('<I', height)
    header += struct.pack('<I', 8)       # Depth
    header += struct.pack('<I', 1)       # Mipmap count
    header += b'BGRA'                    # Pixel format
    header += struct.pack('<I', 0)       # Mipmap offset (padding)
    header += b'FRMS'
    header += struct.pack('<I', width * height * 4)
    return bytes(header) + img_bgra.tobytes()


# =====================================================================
# VTF / VMT (Source Engine) — через VTFCmd
# =====================================================================
def find_vtfc():
    candidates = [
        os.path.join(os.path.dirname(os.path.abspath(__file__)), 'VTFCmd.exe'),
        r'C:\Program Files\Nem\'s Tools\VTFCmd.exe',
        r'C:\Program Files (x86)\Nem\'s Tools\VTFCmd.exe',
        r'C:\Program Files\Nem\'s Tools\VTFCmd.exe',
        r'C:\Program Files (x86)\Crowbar\VTFCmd.exe',
    ]
    w = shutil.which('VTFCmd.exe')
    if w: candidates.insert(0, w)
    for c in candidates:
        if os.path.exists(c):
            return c
    return None


def convert_tga_to_vtf(tga_path, vtf_path, fmt='dxt5'):
    vtfc = find_vtfc()
    if not vtfc:
        raise RuntimeError("VTFCmd.exe не найден. Положи его рядом с app.py или в PATH.")
    cmd = [vtfc, '-file', tga_path, '-output', vtf_path,
           '-format', fmt, '-alpha', '-flag', 'ClampS,ClampT']
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0 or not os.path.exists(vtf_path):
        raise RuntimeError(f"VTFCmd error: {r.stderr or r.stdout or 'нет вывода'}")
    return vtf_path


def generate_vmt(vtf_path, vmt_path, vmt_type='LightmappedGeneric'):
    rel = vtf_path.replace('\\', '/')
    if 'materials/' in rel:
        rel = rel.split('materials/', 1)[1]
    rel = os.path.splitext(rel)[0]
    content = (
        f'"{vmt_type}"\n'
        '{\n'
        f'    "$basetexture" "{rel}"\n'
        '    "$surfaceprop" "weapon"\n'
        '}\n'
    )
    with open(vmt_path, 'w', encoding='utf-8') as f:
        f.write(content)
    return vmt_path


# =====================================================================
# AI / REAL-ESRGAN
# =====================================================================
ESRGAN_TILE_THRESHOLD = 256
available_models = sorted([f for f in os.listdir('.') if f.endswith('.pb')])

REALESRGAN_PATH = "RealESRGAN_x4plus.pth"
HAS_REALESRGAN = False
realesrgan_model = None
realesrgan_device = None
gpu_status = "CPU (EDSR/ESPCN)"

try:
    import torch
    import torch_directml
    from basicsr.archs.rrdbnet_arch import RRDBNet
    if os.path.exists(REALESRGAN_PATH):
        realesrgan_device = torch_directml.device()
        _m = RRDBNet(num_in_ch=3, num_out_ch=3, num_feat=64, num_block=23,
                     num_grow_ch=32, scale=4)
        _state = torch.load(REALESRGAN_PATH, map_location='cpu')
        if 'params_ema' in _state:
            _m.load_state_dict(_state['params_ema'], strict=True)
        else:
            _m.load_state_dict(_state, strict=True)
        _m.eval()
        _m.to(realesrgan_device)
        realesrgan_model = _m
        HAS_REALESRGAN = True
        gpu_status = f"GPU: Real-ESRGAN on {torch_directml.device_name(0)}"
        print(f"[GPU] {gpu_status}")
    else:
        print(f"[GPU] ФАЙЛ {REALESRGAN_PATH} НЕ НАЙДЕН! Скачай его!")
except Exception as e:
    print(f"[GPU] ОШИБКА: {e}")

print(f"[AI] Модели .pb: {available_models if available_models else 'НЕТ!'}")
print(f"[STATUS] {gpu_status}")
print(f"[VTF] VTFCmd: {find_vtfc() or 'НЕ НАЙДЕН (VTF не будет работать)'}")

DEFAULT_SAVE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "output_textures")


# =====================================================================
# GPU UTILS
# =====================================================================
def _free_gpu():
    gc.collect()
    try:
        import torch_directml
        if hasattr(torch_directml, 'empty_cache'):
            torch_directml.empty_cache()
    except Exception:
        pass


def _run_realesrgan_single(img_bgr):
    img_rgb = img_bgr[:, :, ::-1].astype(np.float32) / 255.0
    tensor = torch.from_numpy(img_rgb).permute(2, 0, 1).unsqueeze(0).to(realesrgan_device)
    with torch.no_grad():
        out = realesrgan_model(tensor)
    out_np = out.squeeze(0).clamp(0, 1).cpu().numpy().transpose(1, 2, 0)
    out_np = (out_np * 255).astype(np.uint8)
    del tensor, out
    return out_np[:, :, ::-1]


def _make_window(h, w):
    wy = np.hanning(h) if h > 2 else np.ones(h, dtype=np.float32)
    wx = np.hanning(w) if w > 2 else np.ones(w, dtype=np.float32)
    return (np.outer(wy, wx).astype(np.float32) * 0.9) + 0.1


def _tile_positions(total, tile, overlap):
    if total <= tile: return [0]
    step = tile - overlap
    n = 1 + int(np.ceil((total - tile) / step))
    if n == 1: return [0]
    actual_step = (total - tile) / (n - 1)
    return [int(round(i * actual_step)) for i in range(n)]


def get_adaptive_tile(w, h):
    px = w * h
    if px < 256 * 256: return 256, 24
    if px < 768 * 768: return 192, 20
    if px < 1536 * 1536: return 128, 16
    return 96, 12


def run_realesrgan_gpu(img_bgr):
    h, w = img_bgr.shape[:2]
    if max(h, w) <= ESRGAN_TILE_THRESHOLD:
        return _run_realesrgan_single(img_bgr)
    tile, overlap = get_adaptive_tile(w, h)
    print(f"[GPU] Тайлинг {w}x{h} → tile={tile}, overlap={overlap}")
    scale = 4
    out_h, out_w = h * scale, w * scale
    
    try:
        accum = np.zeros((out_h, out_w, 3), dtype=np.float32)
        weights = np.zeros((out_h, out_w), dtype=np.float32)
    except MemoryError:
        raise RuntimeError("Не хватает оперативной памяти для обработки изображения такого размера. Попробуйте масштаб x2 или уменьшите исходник.")

    y_positions = _tile_positions(h, tile, overlap)
    x_positions = _tile_positions(w, tile, overlap)
    total, done = len(y_positions) * len(x_positions), 0
    for y_start in y_positions:
        for x_start in x_positions:
            y_end, x_end = min(y_start + tile, h), min(x_start + tile, w)
            patch = img_bgr[y_start:y_end, x_start:x_end]
            if patch.shape[0] < 4 or patch.shape[1] < 4:
                done += 1; continue
            up = _run_realesrgan_single(patch)
            win = _make_window(patch.shape[0], patch.shape[1])
            win_up = cv2.resize(win, (up.shape[1], up.shape[0]), interpolation=cv2.INTER_LINEAR)
            oy, ox = y_start * scale, x_start * scale
            accum[oy:oy + up.shape[0], ox:ox + up.shape[1]] += up.astype(np.float32) * win_up[:, :, None]
            weights[oy:oy + up.shape[0], ox:ox + up.shape[1]] += win_up
            done += 1
            if done % 4 == 0:
                _free_gpu()
                
    result = np.clip(accum / np.maximum(weights, 1e-6)[:, :, None], 0, 255).astype(np.uint8)
    del accum, weights
    return result


# =====================================================================
# ФИЛЬТРЫ / HD-ФИЧИ
# =====================================================================
def enhance_details(img_bgr):
    if len(img_bgr.shape) == 3 and img_bgr.shape[2] == 4:
        img_bgr = img_bgr[:, :, :3]
    lab = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2LAB).astype(np.float32)
    L = lab[:, :, 0] / 255.0
    result = L.copy()
    for sigma, amount in [(0.6, 0.20), (2.0, 0.30), (6.0, 0.15)]:
        result = result + (L - cv2.GaussianBlur(L, (0, 0), sigma)) * amount
    lab[:, :, 0] = np.clip(result, 0, 1) * 255.0
    return cv2.cvtColor(lab.astype(np.uint8), cv2.COLOR_LAB2BGR)


def preserve_color_chroma(up_bgr, ref_bgr):
    ref = cv2.resize(ref_bgr, (up_bgr.shape[1], up_bgr.shape[0]),
                     interpolation=cv2.INTER_LANCZOS4)
    up_lab = cv2.cvtColor(up_bgr, cv2.COLOR_BGR2LAB)
    ref_lab = cv2.cvtColor(ref, cv2.COLOR_BGR2LAB)
    up_lab[:, :, 1] = ref_lab[:, :, 1]
    up_lab[:, :, 2] = ref_lab[:, :, 2]
    return cv2.cvtColor(up_lab, cv2.COLOR_LAB2BGR)


def denoise_light(img_bgr):
    if len(img_bgr.shape) == 3 and img_bgr.shape[2] == 4:
        img_bgr = img_bgr[:, :, :3]
    return cv2.bilateralFilter(img_bgr, 5, 25, 25)


def next_power_of_two(n):
    return 1 << (n - 1).bit_length()


def resize_to_pot(img, pot=True):
    if not pot: return img
    h, w = img.shape[:2]
    tw, th = next_power_of_two(w), next_power_of_two(h)
    if (tw, th) == (w, h): return img
    return cv2.resize(img, (tw, th), interpolation=cv2.INTER_LANCZOS4)


def fix_alpha_edges(color_bgr, alpha):
    if alpha is None: return color_bgr
    mask = alpha < 16
    if not mask.any() or mask.all(): return color_bgr
    kernel = np.ones((3, 3), np.uint8)
    filled = color_bgr.copy()
    for _ in range(3):
        dilated = cv2.dilate(filled, kernel)
        upd = mask & (dilated.sum(axis=2) > 0)
        filled[upd] = dilated[upd]
        if not upd.any(): break
    return filled


# =====================================================================
# CORE PROCESS
# =====================================================================
def process_image(img_cv, model_file, scale, mega_hd, clean_sharpen,
                  preserve_color=False, power_of_2=False,
                  denoise=False, edge_fix=False):
    h, w = img_cv.shape[:2]
    if len(img_cv.shape) == 2:
        img_cv = cv2.cvtColor(img_cv, cv2.COLOR_GRAY2BGRA)
    elif img_cv.shape[2] == 3:
        img_cv = cv2.cvtColor(img_cv, cv2.COLOR_BGR2BGRA)

    if mega_hd:
        target_min = 2048 if HAS_REALESRGAN else 1024
        if w < h:
            target_w = target_min
            target_h = int(h * (target_min / w))
        else:
            target_h = target_min
            target_w = int(w * (target_min / h))
    else:
        target_w, target_h = w * scale, h * scale

    color = img_cv[:, :, :3]
    alpha = img_cv[:, :, 3]

    if denoise:
        color = denoise_light(color)

    ai_used, final_color = "Lanczos", color

    if HAS_REALESRGAN:
        try:
            up4 = run_realesrgan_gpu(color)
            if preserve_color and up4.shape[:2] == (h * 4, w * 4):
                up4 = preserve_color_chroma(up4, color)
            final_color = cv2.resize(up4, (target_w, target_h),
                                     interpolation=cv2.INTER_LANCZOS4)
            ai_used = "Real-ESRGAN + Chroma" if preserve_color else "Real-ESRGAN"
        except Exception as e:
            print(f"[GPU] Ошибка Real-ESRGAN: {e}")

    if ai_used == "Lanczos" or final_color is None:
        if model_file and os.path.exists(model_file):
            try:
                sr = cv2.dnn_superres.DnnSuperResImpl_create()
                sr.readModel(model_file)
                mname = model_file.split('_')[0].lower()
                enum = {"edsr": "edsr", "espcn": "espcn",
                        "fsrcnn": "fsrcnn", "lapsrn": "lapsrn"}.get(mname, "espcn")
                sr.setModel(enum, 4)
                up = sr.upsample(color)
                final_color = cv2.resize(up, (target_w, target_h),
                                         interpolation=cv2.INTER_LANCZOS4)
                ai_used = os.path.basename(model_file)
            except Exception as e:
                print(f"AI error: {e}")
                final_color = cv2.resize(color, (target_w, target_h),
                                         interpolation=cv2.INTER_LANCZOS4)
        else:
            final_color = cv2.resize(color, (target_w, target_h),
                                     interpolation=cv2.INTER_LANCZOS4)

    if clean_sharpen:
        final_color = enhance_details(final_color)

    final_color = final_color.astype(np.uint8)
    fa = cv2.resize(alpha, (target_w, target_h), interpolation=cv2.INTER_LANCZOS4).astype(np.uint8)

    if edge_fix:
        final_color = fix_alpha_edges(final_color, fa)

    if final_color.shape[:2] != fa.shape[:2]:
        fa = cv2.resize(fa, (final_color.shape[1], final_color.shape[0]))

    if power_of_2:
        final_color = resize_to_pot(final_color, True)
        fa = resize_to_pot(fa, True)

    final_img = np.dstack((final_color, fa))
    return final_img, f"{w}x{h}", f"{final_img.shape[1]}x{final_img.shape[0]}", ai_used


# =====================================================================
# SAVE HELPERS
# =====================================================================
def save_output(final_img, out_path, save_format, vtf_fmt='dxt5'):
    save_format = save_format.lower()
    os.makedirs(os.path.dirname(out_path) or '.', exist_ok=True)

    if save_format == 'tex':
        data = write_serious_tex(final_img)
        with open(out_path, 'wb') as f: f.write(data)
        return out_path, len(data)

    if save_format == 'tga':
        rp = Image.fromarray(cv2.cvtColor(final_img, cv2.COLOR_BGRA2RGBA))
        bt = io.BytesIO(); rp.save(bt, format="TGA")
        data = bt.getvalue()
        with open(out_path, 'wb') as f: f.write(data)
        return out_path, len(data)

    if save_format == 'bmp':
        fb = final_img[:, :, :3]
        ok, bb = cv2.imencode('.bmp', fb)
        data = bb.tobytes()
        with open(out_path, 'wb') as f: f.write(data)
        return out_path, len(data)

    if save_format == 'png':
        ok, bp = cv2.imencode('.png', final_img)
        data = bp.tobytes()
        with open(out_path, 'wb') as f: f.write(data)
        return out_path, len(data)

    if save_format == 'vtf':
        tmp_tga = out_path + '.tmp.tga'
        rp = Image.fromarray(cv2.cvtColor(final_img, cv2.COLOR_BGRA2RGBA))
        rp.save(tmp_tga, format="TGA")
        try:
            convert_tga_to_vtf(tmp_tga, out_path, fmt=vtf_fmt)
        finally:
            try: os.remove(tmp_tga)
            except Exception: pass
        vmt_path = os.path.splitext(out_path)[0] + '.vmt'
        if not os.path.exists(vmt_path):
            generate_vmt(out_path, vmt_path)
        return out_path, os.path.getsize(out_path)

    raise ValueError(f"Неизвестный формат сохранения: {save_format}")


def img_to_b64(cv, max_size=1920):
    h, w = cv.shape[:2]
    if max(h, w) > max_size:
        s = max_size / max(h, w)
        cv = cv2.resize(cv, (int(w * s), int(h * s)), interpolation=cv2.INTER_AREA)
    _, b = cv2.imencode('.png', cv)
    return "data:image/png;base64," + base64.b64encode(b).decode('utf-8')


# =====================================================================
# BATCH STATE
# =====================================================================
batch_lock = threading.Lock()
batch_jobs = {}
SUPPORTED_EXTS = {'.png', '.jpg', '.jpeg', '.bmp', '.tga', '.webp', '.tex'}


def batch_worker(job_id, src_folder, params):
    job = batch_jobs[job_id]
    try:
        files = []
        for root, _, fs in os.walk(src_folder):
            for f in fs:
                if os.path.splitext(f)[1].lower() in SUPPORTED_EXTS:
                    files.append(os.path.join(root, f))
        job['total'] = len(files)
        if job['total'] == 0:
            job['done'] = True
            job['error'] = 'Не найдено подходящих файлов'
            return

        save_root = params['save_path']
        fmt = params['save_format']
        manifest_path = os.path.join(save_root, '.upscale_manifest.json')
        manifest = {}
        if os.path.exists(manifest_path):
            try:
                with open(manifest_path, 'r', encoding='utf-8') as f:
                    manifest = json.load(f)
            except Exception:
                manifest = {}

        for i, fpath in enumerate(files):
            if job.get('stopped'):
                break
            rel = os.path.relpath(fpath, src_folder)
            base, _ = os.path.splitext(rel)
            out_path = os.path.join(save_root, base + '.' + fmt)
            if fmt == 'vtf':
                out_path = os.path.join(save_root, base + '.vtf')
            job['current'] = rel
            job['progress'] = i / job['total']

            try:
                mtime = os.path.getmtime(fpath)
                key = os.path.abspath(fpath)
                if manifest.get(key) == mtime and os.path.exists(out_path):
                    with batch_lock:
                        job['processed'] += 1
                        job['results'].append({'file': rel, 'status': 'skip'})
                    continue

                with open(fpath, 'rb') as f:
                    data = f.read()

                if fpath.lower().endswith('.tex'):
                    img_cv, _ = read_serious_tex(data)
                else:
                    try:
                        im = Image.open(io.BytesIO(data)).convert("RGBA")
                        img_cv = cv2.cvtColor(np.array(im), cv2.COLOR_RGBA2BGRA)
                    except Exception:
                        img_cv = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_UNCHANGED)
                    if img_cv is None:
                        raise ValueError("Не удалось прочитать изображение")
                    if len(img_cv.shape) == 2:
                        img_cv = cv2.cvtColor(img_cv, cv2.COLOR_GRAY2BGRA)
                    elif img_cv.shape[2] == 3:
                        img_cv = cv2.cvtColor(img_cv, cv2.COLOR_BGR2BGRA)

                final_img, _, _, _ = process_image(
                    img_cv,
                    params.get('model_file'),
                    params['scale'],
                    params.get('mega_hd', False),
                    params.get('sharpen', True),
                    params.get('preserve_color', False),
                    params.get('power_of_2', False),
                    params.get('denoise', False),
                    params.get('edge_fix', False),
                )
                save_output(final_img, out_path, fmt, params.get('vtf_fmt', 'dxt5'))
                manifest[key] = mtime
                with batch_lock:
                    job['processed'] += 1
                    job['results'].append({'file': rel, 'status': 'ok'})
            except Exception as e:
                with batch_lock:
                    job['results'].append({'file': rel, 'status': 'error', 'error': str(e)})

            with open(manifest_path, 'w', encoding='utf-8') as f:
                json.dump(manifest, f)

        with open(manifest_path, 'w', encoding='utf-8') as f:
            json.dump(manifest, f)
        job['progress'] = 1.0
    except Exception as e:
        import traceback; traceback.print_exc()
        job['error'] = str(e)
    finally:
        job['done'] = True
        _free_gpu()


# =====================================================================
# FOLDER PICKER (Win32)
# =====================================================================
def select_folder_win32():
    BIF_RETURNONLYFSDIRS = 0x0001
    BIF_NEWDIALOGSTYLE = 0x0040
    class BROWSEINFO(ctypes.Structure):
        _fields_ = [
            ("hwndOwner", wintypes.HWND),
            ("pidlRoot", ctypes.c_void_p),
            ("pszDisplayName", wintypes.LPWSTR),
            ("lpszTitle", wintypes.LPCWSTR),
            ("ulFlags", wintypes.UINT),
            ("lpfn", ctypes.c_void_p),
            ("lParam", wintypes.LPARAM),
            ("iImage", ctypes.c_int),
        ]
    buf = ctypes.create_unicode_buffer(260)
    bi = BROWSEINFO()
    bi.hwndOwner, bi.pidlRoot, bi.pszDisplayName, bi.lpszTitle = None, None, buf, "Выбери папку"
    bi.ulFlags, bi.lpfn, bi.lParam = BIF_RETURNONLYFSDIRS | BIF_NEWDIALOGSTYLE, None, 0
    pidl = ctypes.windll.shell32.SHBrowseForFolderW(ctypes.byref(bi))
    if pidl:
        path_buf = ctypes.create_unicode_buffer(260)
        ctypes.windll.shell32.SHGetPathFromIDListW(pidl, path_buf)
        ctypes.windll.ole32.CoTaskMemFree(pidl)
        return path_buf.value
    return None


# =====================================================================
# HTML
# =====================================================================
HTML_PAGE = """
<!doctype html>
<html lang="ru">
<head>
    <meta charset="utf-8">
    <title>Ultimate Arcade — God HD v2</title>
    <link href="https://fonts.googleapis.com/css2?family=Rajdhani:wght@500;700&family=Inter:wght@300;400;600&display=swap" rel="stylesheet">
    <script src="https://cdnjs.cloudflare.com/ajax/libs/three.js/r128/three.min.js"></script>
    <style>
        :root { --bg:#030305; --neon-blue:#00f3ff; --neon-green:#00ff66; --neon-pink:#ff0055; --neon-yellow:#ffaa00; --panel-bg:rgba(10,12,18,0.85); }
        * { box-sizing: border-box; margin: 0; padding: 0; }
        body { font-family:'Inter',sans-serif; background:var(--bg); color:#fff; min-height:100vh; display:flex; flex-direction:column; align-items:center; padding:30px 20px; overflow-x:hidden; position:relative; background-image:radial-gradient(circle at 50% 0%, rgba(0,243,255,0.05), transparent 50%); }
        .orb { position:absolute; border-radius:50%; filter:blur(120px); z-index:-1; opacity:0.5; animation:float 10s infinite alternate; }
        .orb-1 { width:600px; height:600px; background:rgba(0,243,255,0.15); top:-10%; left:-20%; }
        .orb-2 { width:500px; height:500px; background:rgba(255,0,85,0.1); bottom:-10%; right:-10%; animation-delay:-5s; }
        @keyframes float { 0%{transform:translate(0,0) scale(1);} 100%{transform:translate(50px,50px) scale(1.1);} }
        .header { text-align:center; margin-bottom:15px; z-index:1; }
        h1 { font-family:'Rajdhani'; font-size:3.2rem; font-weight:700; letter-spacing:6px; text-transform:uppercase; background:linear-gradient(90deg,#fff,var(--neon-blue),var(--neon-pink)); -webkit-background-clip:text; -webkit-text-fill-color:transparent; text-shadow:0 0 20px rgba(0,243,255,0.3); }
        .gpu-status { text-align:center; margin-bottom:20px; padding:10px 25px; border-radius:8px; font-family:'Rajdhani'; font-weight:700; letter-spacing:1px; z-index:1; font-size:0.95rem; }
        .gpu-status.gpu { background:rgba(0,255,102,0.1); border:1px solid var(--neon-green); color:var(--neon-green); box-shadow:0 0 20px rgba(0,255,102,0.2); }
        .gpu-status.cpu { background:rgba(255,170,0,0.1); border:1px solid #ffaa00; color:#ffaa00; }
        .tabs { display:flex; gap:15px; margin-bottom:25px; z-index:1; flex-wrap:wrap; justify-content:center; }
        .tab-btn { background:#000; color:#666; border:1px solid #333; padding:12px 30px; border-radius:8px; font-family:'Rajdhani'; font-weight:700; font-size:1.1rem; cursor:pointer; transition:0.4s; text-transform:uppercase; }
        .tab-btn.active { color:var(--neon-blue); border-color:var(--neon-blue); box-shadow:0 0 25px rgba(0,243,255,0.4), inset 0 0 10px rgba(0,243,255,0.2); transform:translateY(-3px); }
        .content-section { display:none; width:100%; max-width:1000px; }
        .content-section.active { display:flex; flex-direction:column; align-items:center; animation:fadeIn 0.5s ease; }
        @keyframes fadeIn { from{opacity:0; transform:translateY(10px);} to{opacity:1; transform:translateY(0);} }
        
        .cyber-panel { background:var(--panel-bg); backdrop-filter:blur(25px); border:1px solid rgba(0,243,255,0.2); border-radius:20px; padding:30px; width:100%; z-index:1; box-shadow:0 20px 50px rgba(0,0,0,0.8), inset 0 0 30px rgba(0,243,255,0.05); position:relative; }
        .cyber-panel::before { content:''; position:absolute; top:0; left:0; width:100%; height:3px; background:linear-gradient(90deg,transparent,var(--neon-blue),transparent); }
        
        .drop-zone { border:2px dashed rgba(0,243,255,0.3); border-radius:12px; padding:30px 20px; text-align:center; cursor:pointer; transition:0.4s; background:rgba(0,243,255,0.02); position:relative; display:flex; flex-direction:column; align-items:center; justify-content:center; min-height:150px; }
        .drop-zone:hover { background:rgba(0,243,255,0.08); border-color:var(--neon-blue); box-shadow:inset 0 0 30px rgba(0,243,255,0.1); }
        .drop-zone input[type="file"] { position:absolute; inset:0; opacity:0; cursor:pointer; z-index:10; }
        .icon { font-size:3rem; color:var(--neon-blue); margin-bottom:10px; filter:drop-shadow(0 0 10px var(--neon-blue)); }
        #previewImg { max-height:100px; max-width:100%; border-radius:8px; margin-bottom:10px; display:none; object-fit:contain; box-shadow:0 0 15px rgba(0,243,255,0.3); }
        
        .path-row { display:flex; gap:8px; margin-top:20px; align-items:stretch; }
        .path-input { flex:1; padding:15px; background:rgba(0,0,0,0.5); border:1px solid #333; color:var(--neon-blue); border-radius:8px; font-family:monospace; font-size:13px; outline:none; transition:0.3s; min-width:0; }
        .path-input:focus { border-color:var(--neon-blue); box-shadow:0 0 15px rgba(0,243,255,0.2); }
        .btn-path { background:#000; color:var(--neon-blue); border:1px solid var(--neon-blue); padding:0 20px; border-radius:8px; cursor:pointer; font-weight:bold; font-family:'Rajdhani'; font-size:1rem; transition:0.3s; text-transform:uppercase; white-space:nowrap; }
        .btn-path:hover { background:var(--neon-blue); color:#000; box-shadow:0 0 20px rgba(0,243,255,0.4); }
        
        .controls { display:grid; grid-template-columns:repeat(auto-fill, minmax(170px, 1fr)); gap:10px; margin-top:25px; width:100%; }
        .cyber-select { background:rgba(0,0,0,0.8); color:var(--neon-blue); border:1px solid var(--neon-blue); padding:12px 14px; border-radius:8px; font-family:'Rajdhani'; font-weight:700; text-transform:uppercase; cursor:pointer; outline:none; font-size:0.95rem; transition:0.3s; width:100%; }
        .cyber-select:hover { box-shadow:0 0 15px rgba(0,243,255,0.3); }
        .cyber-select.pink { border-color:var(--neon-pink); color:var(--neon-pink); }
        
        .toggle-group { display:flex; align-items:center; gap:10px; background:rgba(0,0,0,0.8); border:1px solid var(--neon-blue); padding:10px 16px; border-radius:8px; cursor:pointer; transition:0.3s; }
        .toggle-group:hover { box-shadow:0 0 15px rgba(0,243,255,0.3); }
        .toggle-group input { width:20px; height:20px; cursor:pointer; accent-color:var(--neon-blue); flex-shrink:0; }
        .toggle-group label { color:var(--neon-blue); font-family:'Rajdhani'; font-weight:700; font-size:0.95rem; cursor:pointer; text-transform:uppercase; text-shadow:0 0 10px rgba(0,243,255,0.3); user-select:none; }
        .toggle-group.green { border-color:var(--neon-green); }
        .toggle-group.green label { color:var(--neon-green); text-shadow:0 0 10px rgba(0,255,102,0.3); }
        .toggle-group.green input { accent-color:var(--neon-green); }
        .toggle-group.yellow { border-color:var(--neon-yellow); }
        .toggle-group.yellow label { color:var(--neon-yellow); text-shadow:0 0 10px rgba(255,170,0,0.3); }
        .toggle-group.yellow input { accent-color:var(--neon-yellow); }
        
        .cyber-btn { background:linear-gradient(90deg,var(--neon-blue),var(--neon-pink)); color:#000; border:none; padding:18px 40px; width:100%; margin-top:25px; font-family:'Rajdhani'; font-size:1.3rem; font-weight:700; text-transform:uppercase; letter-spacing:3px; cursor:pointer; border-radius:10px; transition:0.4s; box-shadow:0 0 30px rgba(0,243,255,0.3); }
        .cyber-btn:hover { box-shadow:0 0 60px rgba(255,0,85,0.6); transform:scale(1.02); color:#fff; }
        .cyber-btn:disabled { opacity:0.5; cursor:not-allowed; transform:none; }
        .cyber-btn.danger { background:linear-gradient(90deg,var(--neon-pink),#ff3366); }
        
        /* ОБНОВЛЕННЫЙ БЛОК СРАВНЕНИЯ */
        .comparison-container { display:none; margin-top:25px; position:relative; border-radius:15px; overflow:hidden; border:1px solid rgba(0,243,255,0.4); box-shadow:0 0 40px rgba(0,243,255,0.2); width:100%; }
        .img-wrapper { position:relative; width:100%; display:flex; justify-content:center; align-items:center; background:#000; min-height:300px; padding:10px; }
        .img-container { position:relative; max-width:100%; max-height:70vh; display:inline-block; }
        .img-container img { display:block; max-width:100%; max-height:70vh; width:auto; height:auto; }
        .img-after { position:absolute; top:0; left:0; width:100%; height:100%; clip-path:inset(0 0 0 50%); object-fit:fill; }
        .slider-input { position:absolute; inset:0; opacity:0; cursor:ew-resize; z-index:10; width:100%; height:100%; margin:0; }
        .slider-line { position:absolute; top:0; left:50%; width:4px; height:100%; background:var(--neon-blue); z-index:5; transform:translateX(-50%); pointer-events:none; box-shadow:0 0 25px var(--neon-blue), 0 0 10px #fff; }
        .slider-btn { position:absolute; top:50%; left:50%; width:50px; height:50px; background:#000; border:2px solid var(--neon-blue); border-radius:50%; transform:translate(-50%,-50%); z-index:6; pointer-events:none; display:flex; align-items:center; justify-content:center; color:var(--neon-blue); box-shadow:0 0 30px var(--neon-blue); font-size:1.5rem; }
        
        .scan-overlay { display:none; position:absolute; inset:0; z-index:20; background:rgba(0,0,0,0.85); flex-direction:column; align-items:center; justify-content:center; overflow:hidden; backdrop-filter:blur(5px); }
        .scan-line { position:absolute; top:0; left:0; width:100%; height:5px; background:var(--neon-green); box-shadow:0 0 50px 20px var(--neon-green); animation:scanAnim 1.5s infinite linear; }
        @keyframes scanAnim { 0%{top:0;} 100%{top:100%;} }
        .scan-text { color:var(--neon-green); font-family:'Rajdhani'; font-size:3rem; font-weight:700; letter-spacing:10px; z-index:2; text-shadow:0 0 20px var(--neon-green); }
        .hud-stats { display:none; margin-top:20px; padding:20px; background:rgba(0,243,255,0.05); border-left:5px solid var(--neon-blue); border-radius:5px; font-family:'Rajdhani'; font-size:1rem; justify-content:space-around; flex-wrap:wrap; gap:15px; }
        .hud-stats span { color:var(--neon-blue); font-weight:700; text-shadow:0 0 10px rgba(0,243,255,0.5); }
        .save-result { display:none; margin-top:20px; padding:20px; border-radius:8px; font-family:'Rajdhani'; font-size:1.1rem; }
        .save-result.ok { background:rgba(0,255,102,0.1); border:1px solid var(--neon-green); color:var(--neon-green); box-shadow:0 0 20px rgba(0,255,102,0.2); }
        .save-result.bad { background:rgba(255,0,85,0.1); border:1px solid var(--neon-pink); color:var(--neon-pink); box-shadow:0 0 20px rgba(255,0,85,0.2); }
        .save-result h4 { font-size:1.2rem; margin-bottom:10px; text-transform:uppercase; letter-spacing:2px; }
        .save-result p { font-family:monospace; font-size:0.95rem; word-break:break-all; line-height:1.5; }
        .progress-bar { display:none; width:100%; height:30px; margin-top:20px; background:rgba(0,0,0,0.7); border:1px solid var(--neon-blue); border-radius:8px; overflow:hidden; position:relative; }
        .progress-fill { height:100%; background:linear-gradient(90deg,var(--neon-blue),var(--neon-green)); width:0%; transition:width 0.3s; box-shadow:0 0 20px var(--neon-green); }
        .progress-label { position:absolute; inset:0; display:flex; align-items:center; justify-content:center; font-family:'Rajdhani'; font-weight:700; color:#fff; text-shadow:0 0 10px #000; font-size:1rem; }
        .log-list { display:none; margin-top:15px; max-height:400px; overflow-y:auto; background:rgba(0,0,0,0.6); border:1px solid #333; border-radius:8px; padding:15px; font-family:monospace; font-size:0.85rem; }
        .log-item { padding:4px 0; border-bottom:1px solid rgba(255,255,255,0.05); }
        .log-item.ok { color:var(--neon-green); }
        .log-item.error { color:var(--neon-pink); }
        .log-item.skip { color:#888; }
        .game-container { text-align:center; }
        canvas { border:2px solid var(--neon-blue); box-shadow:0 0 30px rgba(0,243,255,0.3); border-radius:12px; background:#000; margin-top:20px; }
        #shooterCanvas { width:100%; max-width:800px; height:500px; cursor:crosshair; }
        .game-title { font-family:'Rajdhani'; font-size:2.5rem; color:var(--neon-pink); text-shadow:0 0 15px var(--neon-pink); margin-bottom:10px; text-transform:uppercase; }
        .game-score { font-family:'Rajdhani'; font-size:1.8rem; color:var(--neon-green); margin-top:15px; text-shadow:0 0 10px var(--neon-green); }
        .info-note { font-size:0.85rem; color:#888; margin-top:8px; font-family:'Inter'; }

        /* ================== СИСТЕМА ПОДСКАЗОК (ТУЛТИПОВ) ================== */
        .has-tooltip { position: relative; }
        .has-tooltip::after {
            content: attr(data-tooltip);
            position: absolute;
            bottom: 110%;
            left: 50%;
            transform: translateX(-50%);
            background: rgba(0, 0, 0, 0.95);
            color: var(--neon-blue);
            border: 1px solid var(--neon-blue);
            padding: 8px 12px;
            border-radius: 6px;
            font-size: 0.8rem;
            font-family: 'Inter', sans-serif;
            white-space: normal;
            text-align: center;
            width: max-content;
            max-width: 250px;
            z-index: 9999;
            opacity: 0;
            pointer-events: none;
            transition: opacity 0.2s ease, transform 0.2s ease;
            box-shadow: 0 0 15px rgba(0,243,255,0.4);
            font-weight: 400;
            line-height: 1.3;
        }
        .has-tooltip:hover::after {
            opacity: 1;
            transform: translateX(-50%) translateY(-5px);
        }
        /* Для элементов у самого верха (чтобы не обрезались) */
        .tooltip-bottom::after { bottom: auto; top: 110%; }
        .tooltip-bottom:hover::after { transform: translateX(-50%) translateY(5px); }
    </style>
</head>
<body>
    <div class="orb orb-1"></div><div class="orb orb-2"></div>
    <div class="header"><h1>Ultimate Arcade — God HD v2</h1></div>

    <div class="gpu-status {{ 'gpu' if has_realesrgan else 'cpu' }}">
        {{ '👑 ' + gpu_status if has_realesrgan else '⚙️ ' + gpu_status + ' (нет RealESRGAN_x4plus.pth)' }}
        &nbsp;·&nbsp; VTF: {{ '✅' if has_vtfc else '❌ VTFCmd.exe не найден' }}
    </div>

    <div class="tabs">
        <button class="tab-btn active has-tooltip tooltip-bottom" data-tooltip="Пакетная обработка одной картинки" onclick="switchTab('upscaler', event)">🔬 UPSCALER</button>
        <button class="tab-btn has-tooltip tooltip-bottom" data-tooltip="Пакетная обработка целой папки" onclick="switchTab('batch', event)">📦 BATCH</button>
        <button class="tab-btn has-tooltip tooltip-bottom" data-tooltip="Перерыв на игру" onclick="switchTab('snake', event)">🐍 SNAKE</button>
        <button class="tab-btn has-tooltip tooltip-bottom" data-tooltip="Перерыв на 3D тир" onclick="switchTab('shooter', event)">🔫 3D SHOOTER</button>
    </div>

    <!-- =============== SINGLE FILE =============== -->
    <div id="tab-upscaler" class="content-section active">
        <div class="cyber-panel">
            <form id="uploadForm" method="post" enctype="multipart/form-data">
                <div class="drop-zone has-tooltip" data-tooltip="Поддерживаются: PNG, JPG, BMP, TGA, TEX. Можно перетаскивать несколько файлов сразу." id="dropZone">
                    <img id="previewImg" src="" alt="Preview">
                    <span class="icon" id="dropIcon">☁️</span>
                    <p id="dropText" style="margin-top:10px; letter-spacing:2px; color:#aaa; font-weight:bold;">ПЕРЕТАЩИ ТЕКСТУРУ СЮДА (PNG / JPG / BMP / TGA / TEX)</p>
                    <input type="file" name="file" id="fileInput" accept=".png,.jpg,.jpeg,.bmp,.webp,.tga,.tex" multiple required>
                </div>
                <div class="path-row">
                    <input type="text" name="save_path" id="savePathInput" class="path-input has-tooltip" data-tooltip="Папка, куда будут сохранены готовые текстуры" value="{{ default_path }}" placeholder="Путь к папке сохранения...">
                    <button type="button" id="btnSelectFolder" class="btn-path has-tooltip" data-tooltip="Открыть проводник Windows для выбора папки">📁 ВЫБРАТЬ</button>
                    <button type="button" id="btnOpenFolder" class="btn-path has-tooltip" data-tooltip="Открыть эту папку в проводнике" style="color:var(--neon-pink);border-color:var(--neon-pink)">📂</button>
                </div>
                <div class="controls">
                    <select name="model_name" class="cyber-select has-tooltip" data-tooltip="Выберите модель ИИ (.pb). Если Real-ESRGAN доступен, используется он.">
                        {% if models %}{% for m in models %}<option value="{{ m }}">{{ m }}</option>{% endfor %}
                        {% else %}<option value="">НЕТ .pb МОДЕЛЕЙ</option>{% endif %}
                    </select>
                    <select name="scale" class="cyber-select has-tooltip" data-tooltip="Во сколько раз увеличить разрешение">
                        <option value="2">МАСШТАБ x2</option>
                        <option value="4" selected>МАСШТАБ x4</option>
                        <option value="8">МАСШТАБ x8</option>
                    </select>
                    <select name="save_format" id="singleFmt" class="cyber-select pink has-tooltip" data-tooltip="TGA (Xash3D), VTF (Source/HL2), TEX (Serious Sam), BMP (Crowbar)">
                        <option value="tga">TGA (Xash3D)</option>
                        <option value="vtf">VTF (Source / HL2)</option>
                        <option value="bmp">BMP (Crowbar)</option>
                        <option value="png">PNG</option>
                        <option value="tex">TEX (Serious Sam)</option>
                    </select>
                    <select name="vtf_fmt" id="vtfFmt" class="cyber-select pink has-tooltip" data-tooltip="Формат сжатия внутри VTF (DXT1 без альфы, DXT5 с альфой, BGR888 без сжатия)" style="display:none">
                        <option value="dxt5">VTF: DXT5</option>
                        <option value="dxt1">VTF: DXT1</option>
                        <option value="bgr888">VTF: BGR888 (без сжатия)</option>
                        <option value="bgra8888">VTF: BGRA8888 (без сжатия, с альфой)</option>
                    </select>
                    <div class="toggle-group yellow has-tooltip" data-tooltip="Увеличивает текстуру до 2048px по меньшей стороне (или 1024px без GPU)">
                        <input type="checkbox" name="mega_hd" id="mega_hd" value="1"><label for="mega_hd">MEGA HD</label>
                    </div>
                    <div class="toggle-group green has-tooltip" data-tooltip="Применяет фильтр резкости для повышения четкости деталей">
                        <input type="checkbox" name="sharpen" id="sharpen" value="1" checked><label for="sharpen">SHARPEN</label>
                    </div>
                    <div class="toggle-group has-tooltip" data-tooltip="Сохраняет оригинальные цвета (убирает цветовой сдвиг ИИ)">
                        <input type="checkbox" name="preserve_color" id="preserve_color" value="1" checked><label for="preserve_color">CHROMA</label>
                    </div>
                    <div class="toggle-group has-tooltip" data-tooltip="Приводит размеры к степени двойки (256, 512, 1024). Может растянуть пропорции!">
                        <input type="checkbox" name="power_of_2" id="power_of_2" value="1"><label for="power_of_2">POW2</label>
                    </div>
                    <div class="toggle-group has-tooltip" data-tooltip="Легкое подавление шума перед увеличением">
                        <input type="checkbox" name="denoise" id="denoise" value="1"><label for="denoise">DENOISE</label>
                    </div>
                    <div class="toggle-group has-tooltip" data-tooltip="Заливает прозрачные пиксели цветом соседей, убирая черные ореолы">
                        <input type="checkbox" name="edge_fix" id="edge_fix" value="1" checked><label for="edge_fix">EDGE FIX</label>
                    </div>
                </div>
                <p class="info-note">CHROMA — сохраняет оригинальные цвета (уберёт цветовой сдвиг AI). EDGE FIX — убирает чёрные ореолы вокруг прозрачных пикселей.</p>
                <button type="submit" class="cyber-btn has-tooltip" data-tooltip="Запустить процесс улучшения и сохранить файл" id="submitBtn">⚡ УЛУЧШИТЬ И СОХРАНИТЬ ⚡</button>
            </form>
            <div class="save-result" id="saveResult"></div>
            <div class="comparison-container" id="comparison">
                <div class="img-wrapper">
                    <div class="img-container" id="imgContainer">
                        <img id="imgBefore" src="" alt="Original">
                        <img id="imgAfter" class="img-after" src="" alt="Enhanced">
                        <div class="slider-line"></div>
                        <div class="slider-btn">↔</div>
                        <input type="range" min="0" max="100" value="50" class="slider-input" id="slider">
                    </div>
                    <div class="scan-overlay" id="scanOverlay">
                        <div class="scan-line"></div>
                        <div class="scan-text" id="scanText">UPSCALING...</div>
                    </div>
                </div>
            </div>
            <div class="hud-stats" id="hudStats">
                <div>ORIGIN: <span id="statOrig">0x0</span></div>
                <div>OUTPUT: <span id="statOut">0x0</span></div>
                <div>CORE: <span id="statAi">-</span></div>
                <div>⏱️ <span id="statTime">-</span></div>
                <div>💾 <span id="statSize">-</span></div>
            </div>
        </div>
    </div>

    <!-- =============== BATCH =============== -->
    <div id="tab-batch" class="content-section">
        <div class="cyber-panel">
            <h2 style="font-family:'Rajdhani'; color:var(--neon-blue); margin-bottom:20px; letter-spacing:3px;">📦 BATCH UPSCALE</h2>
            <div class="path-row">
                <input type="text" id="batchSrc" class="path-input has-tooltip" data-tooltip="Папка, откуда брать текстуры (сканирует все подпапки)" placeholder="Папка-источник (рекурсивно)...">
                <button type="button" id="btnBatchSrc" class="btn-path has-tooltip" data-tooltip="Выбрать исходную папку">📁 SRC</button>
            </div>
            <div class="path-row">
                <input type="text" id="batchDst" class="path-input has-tooltip" data-tooltip="Папка, куда сохранять результат" value="{{ default_path }}" placeholder="Папка-назначение...">
                <button type="button" id="btnBatchDst" class="btn-path has-tooltip" data-tooltip="Выбрать папку для сохранения">📁 DST</button>
            </div>
            <div class="controls">
                <select id="batchScale" class="cyber-select has-tooltip" data-tooltip="Масштаб для всех файлов в папке">
                    <option value="2">МАСШТАБ x2</option>
                    <option value="4" selected>МАСШТАБ x4</option>
                    <option value="8">МАСШТАБ x8</option>
                </select>
                <select id="batchFmt" class="cyber-select pink has-tooltip" data-tooltip="Формат итоговых файлов">
                    <option value="tga">TGA (Xash3D)</option>
                    <option value="vtf">VTF (Source / HL2)</option>
                    <option value="bmp">BMP (Crowbar)</option>
                    <option value="png">PNG</option>
                    <option value="tex">TEX (Serious Sam)</option>
                </select>
                <div class="toggle-group yellow has-tooltip" data-tooltip="Увеличение меньшей стороны до 2048px">
                    <input type="checkbox" id="batchMega"><label for="batchMega">MEGA HD</label>
                </div>
                <div class="toggle-group green has-tooltip" data-tooltip="Фильтр резкости">
                    <input type="checkbox" id="batchSharpen" checked><label for="batchSharpen">SHARPEN</label>
                </div>
                <div class="toggle-group has-tooltip" data-tooltip="Сохранение оригинальных цветов">
                    <input type="checkbox" id="batchChroma" checked><label for="batchChroma">CHROMA</label>
                </div>
                <div class="toggle-group has-tooltip" data-tooltip="Приведение к степени двойки (может исказить пропорции)">
                    <input type="checkbox" id="batchPow2"><label for="batchPow2">POW2</label>
                </div>
                <div class="toggle-group has-tooltip" data-tooltip="Подавление шума">
                    <input type="checkbox" id="batchDenoise"><label for="batchDenoise">DENOISE</label>
                </div>
                <div class="toggle-group has-tooltip" data-tooltip="Заделка швов на прозрачных краях">
                    <input type="checkbox" id="batchEdge" checked><label for="batchEdge">EDGE FIX</label>
                </div>
            </div>
            <p class="info-note">Манифест сохраняется в выходной папке — повторный запуск пропустит уже готовые файлы.</p>
            <button type="button" class="cyber-btn has-tooltip" data-tooltip="Начать обработку всех текстур в папке" id="batchStartBtn">🚀 ЗАПУСТИТЬ БАТЧ</button>
            <button type="button" class="cyber-btn danger has-tooltip" data-tooltip="Остановить обработку (завершит текущий файл и встанет)" id="batchStopBtn" style="display:none">🛑 СТОП</button>
            <div class="progress-bar" id="batchProgressBar">
                <div class="progress-fill" id="batchProgressFill"></div>
                <div class="progress-label" id="batchProgressLabel">0 / 0</div>
            </div>
            <div class="log-list" id="batchLog"></div>
        </div>
    </div>

    <!-- =============== SNAKE =============== -->
    <div id="tab-snake" class="content-section">
        <div class="game-container">
            <div class="game-title">NEON SNAKE</div>
            <div class="game-score">Score: <span id="snakeScore">0</span></div>
            <canvas id="snakeCanvas" width="400" height="400"></canvas>
            <p style="margin-top:15px; color:#666;">УПРАВЛЕНИЕ: СТРЕЛКИ ИЛИ WASD</p>
        </div>
    </div>

    <!-- =============== SHOOTER =============== -->
    <div id="tab-shooter" class="content-section">
        <div class="game-container">
            <div class="game-title">CUBE SHOOTER 3D</div>
            <div class="game-score">Score: <span id="shooterScore">0</span></div>
            <canvas id="shooterCanvas"></canvas>
            <p style="margin-top:15px; color:#666;">КЛИКАЙ ЛКМ ПО КУБАМ</p>
        </div>
    </div>

    <script>
        function switchTab(tabId, ev) {
            document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
            document.querySelectorAll('.content-section').forEach(s => s.classList.remove('active'));
            if (ev && ev.target) ev.target.classList.add('active');
            document.getElementById('tab-' + tabId).classList.add('active');
            if (tabId === 'snake') startSnake();
            if (tabId === 'shooter') startShooter();
        }

        // ================= SINGLE =================
        const form = document.getElementById('uploadForm');
        const comparison = document.getElementById('comparison');
        const scanOverlay = document.getElementById('scanOverlay');
        const scanText = document.getElementById('scanText');
        const slider = document.getElementById('slider');
        const imgAfter = document.getElementById('imgAfter');
        const hudStats = document.getElementById('hudStats');
        const submitBtn = document.getElementById('submitBtn');
        const saveResult = document.getElementById('saveResult');
        const fileInput = document.getElementById('fileInput');
        const previewImg = document.getElementById('previewImg');
        const dropIcon = document.getElementById('dropIcon');
        const dropText = document.getElementById('dropText');
        const savePathInput = document.getElementById('savePathInput');
        const singleFmt = document.getElementById('singleFmt');
        const vtfFmt = document.getElementById('vtfFmt');

        singleFmt.addEventListener('change', () => {
            vtfFmt.style.display = singleFmt.value === 'vtf' ? '' : 'none';
        });

        document.getElementById('btnSelectFolder').addEventListener('click', function() {
            const btn = this; btn.innerText = "⏳"; btn.disabled = true;
            fetch('/select_folder').then(r => r.json()).then(data => {
                if (data.path) savePathInput.value = data.path;
            }).finally(() => { btn.innerText = "📁 ВЫБРАТЬ"; btn.disabled = false; });
        });
        document.getElementById('btnOpenFolder').addEventListener('click', () => {
            fetch('/open_folder', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({path: savePathInput.value.trim()})});
        });
        fileInput.addEventListener('change', function() {
            if (this.files && this.files.length > 0) {
                if (this.files.length === 1) {
                    const file = this.files[0];
                    const reader = new FileReader();
                    reader.onload = function(e) {
                        previewImg.src = e.target.result;
                        previewImg.style.display = 'block';
                        dropIcon.style.display = 'none';
                        dropText.innerHTML = `<strong style="color:#00f3ff; font-size:1.1rem;">${file.name}</strong>`;
                    };
                    reader.readAsDataURL(file);
                } else {
                    previewImg.style.display = 'none';
                    dropIcon.style.display = 'block';
                    dropIcon.innerText = '📦';
                    dropText.innerHTML = `<strong style="color:#00f3ff; font-size:1.1rem;">Выбрано файлов: ${this.files.length}</strong>`;
                }
            }
        });
        slider.addEventListener('input', (e) => {
            imgAfter.style.clipPath = `inset(0 0 0 ${e.target.value}%)`;
            document.querySelector('.slider-line').style.left = `${e.target.value}%`;
            document.querySelector('.slider-btn').style.left = `${e.target.value}%`;
        });

        function fmtBytes(b) {
            if (!b) return '-';
            if (b < 1024) return b + ' B';
            if (b < 1024*1024) return (b/1024).toFixed(1) + ' KB';
            return (b/1024/1024).toFixed(2) + ' MB';
        }

        form.addEventListener('submit', async (e) => {
            e.preventDefault();
            const files = fileInput.files;
            if (files.length === 0) return;
            submitBtn.disabled = true;
            comparison.style.display = 'none';
            scanOverlay.style.display = 'flex';
            hudStats.style.display = 'none';
            saveResult.style.display = 'none';
            let okCount = 0, failCount = 0, failed = [], lastData = null;
            for (let i = 0; i < files.length; i++) {
                const fd = new FormData(form);
                fd.set('file', files[i]);
                scanText.innerText = `UPSCALING ${i+1}/${files.length}`;
                try {
                    const r = await fetch('/', { method: 'POST', body: fd });
                    const d = await r.json();
                    if (d.error) { failed.push(files[i].name + ': ' + d.error); failCount++; }
                    else { okCount++; lastData = d; }
                } catch (err) { failed.push(files[i].name + ' (сеть)'); failCount++; }
            }
            scanOverlay.style.display = 'none';
            submitBtn.disabled = false;
            saveResult.className = 'save-result ok';
            saveResult.innerHTML = `<h4>✅ ОБРАБОТАНО ${okCount} ИЗ ${files.length}</h4>`;
            if (failCount) saveResult.innerHTML += `<p style="color:var(--neon-pink)">Ошибок: ${failCount}<br>${failed.join('<br>')}</p>`;
            if (lastData && lastData.saved_file) saveResult.innerHTML += `<p>💾 ${lastData.saved_file}</p>`;
            saveResult.style.display = 'block';
            if (lastData) {
                comparison.style.display = 'block';
                document.getElementById('imgBefore').src = lastData.before;
                imgAfter.src = lastData.after;
                document.getElementById('statOrig').innerText = lastData.orig_size;
                document.getElementById('statOut').innerText = lastData.new_size;
                document.getElementById('statAi').innerText = lastData.ai_used;
                document.getElementById('statTime').innerText = (lastData.elapsed_ms/1000).toFixed(2)+'s';
                document.getElementById('statSize').innerText = fmtBytes(lastData.saved_bytes);
                hudStats.style.display = 'flex';
                slider.value = 50;
                imgAfter.style.clipPath = `inset(0 0 0 50%)`;
                document.querySelector('.slider-line').style.left = `50%`;
                document.querySelector('.slider-btn').style.left = `50%`;
            }
        });

        // ================= BATCH =================
        const batchSrc = document.getElementById('batchSrc');
        const batchDst = document.getElementById('batchDst');
        const batchStartBtn = document.getElementById('batchStartBtn');
        const batchStopBtn = document.getElementById('batchStopBtn');
        const batchProgressBar = document.getElementById('batchProgressBar');
        const batchProgressFill = document.getElementById('batchProgressFill');
        const batchProgressLabel = document.getElementById('batchProgressLabel');
        const batchLog = document.getElementById('batchLog');
        let currentJobId = null;
        let pollTimer = null;

        document.getElementById('btnBatchSrc').addEventListener('click', function() {
            const btn = this; btn.innerText = "⏳"; btn.disabled = true;
            fetch('/select_folder').then(r => r.json()).then(d => {
                if (d.path) batchSrc.value = d.path;
            }).finally(() => { btn.innerText = "📁 SRC"; btn.disabled = false; });
        });
        document.getElementById('btnBatchDst').addEventListener('click', function() {
            const btn = this; btn.innerText = "⏳"; btn.disabled = true;
            fetch('/select_folder').then(r => r.json()).then(d => {
                if (d.path) batchDst.value = d.path;
            }).finally(() => { btn.innerText = "📁 DST"; btn.disabled = false; });
        });

        function addLog(html, cls) {
            const el = document.createElement('div');
            el.className = 'log-item ' + (cls || '');
            el.innerHTML = html;
            batchLog.appendChild(el);
            batchLog.scrollTop = batchLog.scrollHeight;
        }

        batchStartBtn.addEventListener('click', async () => {
            if (!batchSrc.value.trim()) { alert("Выбери папку-источник!"); return; }
            if (!batchDst.value.trim()) { alert("Выбери папку-назначение!"); return; }
            batchLog.innerHTML = '';
            batchLog.style.display = 'block';
            batchProgressBar.style.display = 'block';
            batchProgressFill.style.width = '0%';
            batchProgressLabel.innerText = 'Запуск...';
            batchStartBtn.disabled = true;
            batchStopBtn.style.display = 'block';
            const payload = {
                folder: batchSrc.value.trim(),
                save_path: batchDst.value.trim(),
                scale: parseInt(document.getElementById('batchScale').value),
                save_format: document.getElementById('batchFmt').value,
                mega_hd: document.getElementById('batchMega').checked,
                sharpen: document.getElementById('batchSharpen').checked,
                preserve_color: document.getElementById('batchChroma').checked,
                power_of_2: document.getElementById('batchPow2').checked,
                denoise: document.getElementById('batchDenoise').checked,
                edge_fix: document.getElementById('batchEdge').checked,
                vtf_fmt: 'dxt5',
            };
            const r = await fetch('/start_batch', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify(payload) });
            const d = await r.json();
            if (d.error) { alert(d.error); batchStartBtn.disabled = false; batchStopBtn.style.display = 'none'; return; }
            currentJobId = d.job_id;
            pollTimer = setInterval(pollBatch, 500);
        });

        batchStopBtn.addEventListener('click', async () => {
            if (!currentJobId) return;
            await fetch('/stop_batch/' + currentJobId, { method: 'POST' });
            batchStopBtn.disabled = true;
            batchStopBtn.innerText = '⏳ Останавливаю...';
        });

        async function pollBatch() {
            if (!currentJobId) return;
            const r = await fetch('/batch_status/' + currentJobId);
            const d = await r.json();
            if (d.error) { clearInterval(pollTimer); return; }
            const pct = Math.round(d.progress * 100);
            batchProgressFill.style.width = pct + '%';
            batchProgressLabel.innerText = `${d.processed} / ${d.total} (${pct}%) — ${d.current || ''}`;
            if (d.new_results) {
                for (const res of d.new_results) {
                    if (res.status === 'ok') addLog('✅ ' + res.file, 'ok');
                    else if (res.status === 'skip') addLog('⏭️ ' + res.file, 'skip');
                    else addLog('❌ ' + res.file + ': ' + (res.error || 'error'), 'error');
                }
            }
            if (d.done) {
                clearInterval(pollTimer);
                batchStartBtn.disabled = false;
                batchStopBtn.style.display = 'none';
                batchStopBtn.disabled = false;
                batchStopBtn.innerText = '🛑 СТОП';
                addLog('<strong>ГОТОВО. Обработано: ' + d.processed + ' / ' + d.total + '</strong>', 'ok');
            }
        }

        // ================= GAMES =================
        let snakeInterval = null;
        function startSnake() {
            if (snakeInterval) clearInterval(snakeInterval);
            const canvas = document.getElementById('snakeCanvas');
            const ctx = canvas.getContext('2d');
            const box = 20;
            let snake = [{x:10*box, y:10*box}];
            let direction = "RIGHT";
            let food = {x:Math.floor(Math.random()*20)*box, y:Math.floor(Math.random()*20)*box};
            let score = 0;
            document.getElementById('snakeScore').innerText = score;
            document.onkeydown = function(e) {
                if(e.keyCode==37&&direction!="RIGHT") direction="LEFT";
                if(e.keyCode==38&&direction!="DOWN") direction="UP";
                if(e.keyCode==39&&direction!="LEFT") direction="RIGHT";
                if(e.keyCode==40&&direction!="UP") direction="DOWN";
                if(e.keyCode==87&&direction!="DOWN") direction="UP";
                if(e.keyCode==65&&direction!="RIGHT") direction="LEFT";
                if(e.keyCode==83&&direction!="UP") direction="DOWN";
                if(e.keyCode==68&&direction!="LEFT") direction="RIGHT";
            };
            function draw() {
                ctx.fillStyle="#050505"; ctx.fillRect(0,0,canvas.width,canvas.height);
                for(let i=0;i<snake.length;i++) { ctx.fillStyle=(i==0)?"#00ff66":"#00f3ff"; ctx.fillRect(snake[i].x,snake[i].y,box,box); }
                ctx.fillStyle="#ff0055"; ctx.fillRect(food.x,food.y,box,box);
                let sx=snake[0].x, sy=snake[0].y;
                if(direction=="LEFT") sx-=box; if(direction=="UP") sy-=box;
                if(direction=="RIGHT") sx+=box; if(direction=="DOWN") sy+=box;
                if(sx==food.x&&sy==food.y) { score++; document.getElementById('snakeScore').innerText=score; food={x:Math.floor(Math.random()*20)*box,y:Math.floor(Math.random()*20)*box}; }
                else { snake.pop(); }
                let nh={x:sx,y:sy};
                if(sx<0||sx>=canvas.width||sy<0||sy>=canvas.height||snake.some(s=>s.x==nh.x&&s.y==nh.y)) { clearInterval(snakeInterval); alert("GAME OVER! Счет: "+score); return; }
                snake.unshift(nh);
            }
            snakeInterval = setInterval(draw, 100);
        }

        let shooterAnimation = null;
        function startShooter() {
            if (shooterAnimation) cancelAnimationFrame(shooterAnimation);
            const canvas = document.getElementById('shooterCanvas');
            const scene = new THREE.Scene(); scene.background = new THREE.Color(0x050505);
            const camera = new THREE.PerspectiveCamera(75, canvas.clientWidth/canvas.clientHeight, 0.1, 1000);
            const renderer = new THREE.WebGLRenderer({canvas, antialias:true});
            renderer.setSize(canvas.clientWidth, canvas.clientHeight);
            const light = new THREE.DirectionalLight(0xffffff, 1); light.position.set(0,10,10); scene.add(light);
            scene.add(new THREE.AmbientLight(0x404040));
            scene.add(new THREE.GridHelper(100, 50, 0x00f3ff, 0x222222));
            let targets = [], score = 0;
            document.getElementById('shooterScore').innerText = score;
            function spawn() {
                const cube = new THREE.Mesh(new THREE.BoxGeometry(1,1,1), new THREE.MeshPhongMaterial({color:0xff0055}));
                cube.position.set((Math.random()-0.5)*20, Math.random()*5+1, (Math.random()-0.5)*20-10);
                scene.add(cube); targets.push(cube);
            }
            for(let i=0;i<10;i++) spawn();
            camera.position.set(0,2,5); camera.lookAt(0,2,-10);
            const raycaster = new THREE.Raycaster(); const mouse = new THREE.Vector2();
            canvas.addEventListener('click', (e) => {
                const rect = canvas.getBoundingClientRect();
                mouse.x = ((e.clientX-rect.left)/canvas.clientWidth)*2-1;
                mouse.y = -((e.clientY-rect.top)/canvas.clientHeight)*2+1;
                raycaster.setFromCamera(mouse, camera);
                const hits = raycaster.intersectObjects(targets);
                if(hits.length) { scene.remove(hits[0].object); targets = targets.filter(t => t !== hits[0].object); score++; document.getElementById('shooterScore').innerText=score; spawn(); }
            });
            function animate() {
                shooterAnimation = requestAnimationFrame(animate);
                targets.forEach((t,i) => {
                    t.rotation.x+=0.02; t.rotation.y+=0.02; t.position.z+=0.05;
                    if(t.position.z>5) { scene.remove(t); targets.splice(i,1); spawn(); }
                });
                renderer.render(scene, camera);
            }
            animate();
        }
    </script>
</body>
</html>
"""


# =====================================================================
# ROUTES
# =====================================================================
@app.route('/select_folder')
def select_folder():
    try:
        return jsonify({"path": select_folder_win32()})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/open_folder', methods=['POST'])
def open_folder():
    p = request.json.get('path', '').strip()
    try:
        if os.path.isdir(p):
            try:
                os.startfile(p)
            except AttributeError:
                subprocess.Popen(['xdg-open', p])
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/', methods=['GET', 'POST'])
def index():
    if request.method == 'POST':
        file = request.files.get('file')
        save_path = request.form.get('save_path', DEFAULT_SAVE_PATH).strip()
        save_format = request.form.get('save_format', 'tga')
        vtf_fmt = request.form.get('vtf_fmt', 'dxt5')
        if not file:
            return jsonify({"error": "Файл не передан"}), 400

        t_start = time.time()
        try:
            name = os.path.splitext(file.filename)[0]
            img_bytes = file.read()

            if file.filename.lower().endswith('.tex'):
                img_cv, _ = read_serious_tex(img_bytes)
            else:
                try:
                    im = Image.open(io.BytesIO(img_bytes)).convert("RGBA")
                    img_cv = cv2.cvtColor(np.array(im), cv2.COLOR_RGBA2BGRA)
                except Exception:
                    img_cv = cv2.imdecode(np.frombuffer(img_bytes, np.uint8), cv2.IMREAD_UNCHANGED)
                if img_cv is None:
                    return jsonify({"error": "Неверный формат изображения"}), 400
                if len(img_cv.shape) == 2:
                    img_cv = cv2.cvtColor(img_cv, cv2.COLOR_GRAY2BGRA)
                elif img_cv.shape[2] == 3:
                    img_cv = cv2.cvtColor(img_cv, cv2.COLOR_BGR2BGRA)

            scale = int(request.form.get('scale', 4))
            final_img, orig_sz, new_sz, ai_name = process_image(
                img_cv,
                request.form.get('model_name'),
                scale,
                request.form.get('mega_hd') == '1',
                request.form.get('sharpen') == '1',
                request.form.get('preserve_color') == '1',
                request.form.get('power_of_2') == '1',
                request.form.get('denoise') == '1',
                request.form.get('edge_fix') == '1',
            )

            saved_file, saved_bytes, save_error = None, 0, None
            try:
                os.makedirs(save_path, exist_ok=True)
                ext = save_format if save_format != 'vtf' else 'vtf'
                out_path = os.path.join(save_path, f"{name}.{ext}")
                saved_file, saved_bytes = save_output(final_img, out_path, save_format, vtf_fmt)
            except Exception as e:
                save_error = str(e)

            _, bp = cv2.imencode('.png', final_img)
            return jsonify({
                "before": img_to_b64(img_cv),
                "after": img_to_b64(final_img),
                "orig_size": orig_sz,
                "new_size": new_sz,
                "ai_used": ai_name,
                "saved_file": saved_file,
                "saved_bytes": saved_bytes,
                "save_error": save_error,
                "elapsed_ms": int((time.time() - t_start) * 1000),
            })
        except Exception as e:
            import traceback; traceback.print_exc()
            return jsonify({"error": str(e)}), 500
        finally:
            _free_gpu()

    return render_template_string(
        HTML_PAGE,
        default_path=DEFAULT_SAVE_PATH,
        models=available_models,
        has_realesrgan=HAS_REALESRGAN,
        has_vtfc=bool(find_vtfc()),
        gpu_status=gpu_status,
    )


@app.route('/start_batch', methods=['POST'])
def start_batch():
    try:
        data = request.json or {}
        folder = data.get('folder', '').strip()
        save_path = data.get('save_path', '').strip()
        if not os.path.isdir(folder): return jsonify({"error": "Папка-источник не найдена"}), 400
        if not save_path: return jsonify({"error": "Укажи папку-назначение"}), 400
        job_id = str(uuid.uuid4())[:8]
        with batch_lock:
            batch_jobs[job_id] = {
                'total': 0, 'processed': 0, 'progress': 0.0,
                'current': '', 'results': [], 'done': False,
                'stopped': False, 'error': None,
            }
        t = threading.Thread(target=batch_worker, args=(job_id, folder, data), daemon=True)
        t.start()
        return jsonify({"job_id": job_id})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/batch_status/<job_id>')
def batch_status(job_id):
    job = batch_jobs.get(job_id)
    if not job: return jsonify({"error": "job not found"}), 404
    with batch_lock:
        new_results = job['results'][job.get('_seen', 0):]
        job['_seen'] = len(job['results'])
    return jsonify({
        'progress': job['progress'],
        'current': job['current'],
        'total': job['total'],
        'processed': job['processed'],
        'done': job['done'],
        'stopped': job['stopped'],
        'error': job['error'],
        'new_results': new_results,
    })


@app.route('/stop_batch/<job_id>', methods=['POST'])
def stop_batch(job_id):
    job = batch_jobs.get(job_id)
    if job: job['stopped'] = True
    return jsonify({"ok": True})


if __name__ == '__main__':
    print("========================================")
    print(" 🚀 ULTIMATE ARCADE — GOD HD v2")
    print("========================================")
    print(f" [STATUS] {gpu_status}")
    print(f" [VTF] {find_vtfc() or 'VTFCmd.exe НЕ НАЙДЕН — VTF формат не работает'}")
    print(f" [TEX] Serious Engine v3 & v4 reader/writer ready")
    print(f" [BATCH] Манифест: .upscale_manifest.json в выходной папке")
    app.run(host='127.0.0.1', port=8080, debug=True, threaded=True)