"""Шаблони: вбудовані (templates/ у коді, лише читання), фони з папки фото (PHOTOS_DIR, лише читання)
та власні (DATA_DIR/templates, додані через бота)."""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import secrets
import shutil
import threading
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps, ImageStat

from .render import RenderError, get_font, parse_color, SIZES

BUILTIN_DIR = Path(__file__).resolve().parent.parent / "templates"
ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
STYLE_KEYS = {
    "font", "color", "accent_color", "uppercase", "max_size", "min_size", "line_spacing", "condense",
    "align", "stroke_width", "stroke_color", "glow_color", "glow_radius", "glow_strength",
    "shadow_color", "shadow_offset", "shadow_blur", "opacity", "gap",
}
MAX_BG_SIDE = 2560

# Фони з папки фото. Файли з датою в назві (1611.jpg, 16-11.jpg, 2026-11-16.jpg) — це «фото дня», їх пропускаємо.
PHOTO_EXT = (".jpg", ".jpeg", ".png", ".webp")
DATED_RE = re.compile(r"\d{4}|\d{2}[-._]\d{2}|\d{4}-\d{2}-\d{2}")
PHOTO_ORDER = 1.5            # одразу після типового шаблону — «Інший варіант» показує їх першими
# стиль тексту, якщо поруч немає <назва>.json: темний текст для світлого фото, світлий — для темного
STYLE_ON_LIGHT = {
    "title": {"font": "PTSansNarrow-Bold", "color": ["#2f5f95", "#1b3560"], "glow_color": "#ffffff",
              "glow_radius": 0.25, "glow_strength": 2.0, "max_size": 0.111, "gap": 0.35},
    "body": {"font": "PTSerif-Bold", "color": "#1f3a63", "accent_color": "#a3124f", "glow_color": "#ffffff",
             "glow_radius": 0.3, "glow_strength": 2.0, "condense": 0.9, "max_size": 0.072, "line_spacing": 1.1},
    "footer": {"font": "PTSansNarrow-Bold", "color": "#1f3a63", "glow_color": "#ffffff", "glow_radius": 0.3},
}
STYLE_ON_DARK = {
    "title": {"font": "PTSansNarrow-Bold", "color": "#ffffff", "glow_color": "#10183a",
              "glow_radius": 0.3, "glow_strength": 1.4, "max_size": 0.111, "gap": 0.35},
    "body": {"font": "PTSerif-Bold", "color": "#ffffff", "accent_color": "#ffd77a", "glow_color": "#10183a",
             "glow_radius": 0.3, "glow_strength": 1.4, "condense": 0.9, "max_size": 0.072, "line_spacing": 1.1},
    "footer": {"font": "PTSansNarrow-Bold", "color": "#ffffff", "glow_color": "#10183a", "glow_radius": 0.3},
}
log = logging.getLogger("textcard.store")


@dataclass
class Template:
    id: str
    dir: Path
    config: dict
    custom: bool
    photo: bool = False          # фон із папки фото

    @property
    def background(self) -> Path:
        return self.dir / self.config.get("background", "background.jpg")

    @property
    def mtime(self) -> float:
        cfg = self.background.with_suffix(".json") if self.photo else self.dir / "template.json"
        return max(self.background.stat().st_mtime, cfg.stat().st_mtime if cfg.is_file() else 0)

    def public(self) -> dict:
        return {"id": self.id, "name": self.config.get("name", self.id), "custom": self.custom,
                "default_size": self.config.get("default_size", "landscape")}


def validate_style(st: dict, where: str) -> dict:
    if not isinstance(st, dict):
        raise RenderError(f"{where}: очікується об'єкт")
    bad = set(st) - STYLE_KEYS
    if bad:
        raise RenderError(f"{where}: невідомі поля {', '.join(sorted(bad))}")
    out = {}
    for k, v in st.items():
        if v is None:
            out[k] = None
            continue
        if k == "font":
            get_font(str(v), 12)
        elif k in ("color",):
            if isinstance(v, list) and len(v) == 2 and all(isinstance(c, str) for c in v):
                for c in v:
                    parse_color(c)
            else:
                parse_color(v)
        elif k.endswith("_color"):
            parse_color(v)
        elif k == "align":
            if v not in ("left", "center", "right"):
                raise RenderError(f"{where}.align: left, center або right")
        elif k == "uppercase":
            v = bool(v)
        elif k == "shadow_offset":
            if not (isinstance(v, list) and len(v) == 2):
                raise RenderError(f"{where}.shadow_offset: [x, y]")
            v = [max(-0.3, min(0.3, float(x))) for x in v]
        else:
            try:
                v = float(v)
            except (TypeError, ValueError):
                raise RenderError(f"{where}.{k}: очікується число")
            limits = {"max_size": (0.01, 0.4), "min_size": (0.005, 0.3), "line_spacing": (0.7, 3),
                      "condense": (0.5, 1.5), "stroke_width": (0, 0.3), "glow_radius": (0, 1.5),
                      "glow_strength": (0, 6), "shadow_blur": (0, 1), "opacity": (0, 1), "gap": (0, 3)}
            lo, hi = limits.get(k, (-1e9, 1e9))
            if not lo <= v <= hi:
                raise RenderError(f"{where}.{k}: допустимо {lo}…{hi}")
        out[k] = v
    return out


def validate_config(cfg: dict) -> dict:
    if not isinstance(cfg, dict):
        raise RenderError("Шаблон: очікується JSON-об'єкт")
    out = dict(cfg)
    out["name"] = str(cfg.get("name") or "Без назви")[:60]
    if out.get("default_size", "landscape") not in SIZES:
        raise RenderError(f"default_size: одна з {', '.join(SIZES)}")
    for key in ("box",):
        if key in cfg:
            b = cfg[key]
            if not (isinstance(b, list) and len(b) == 4 and 0 <= b[0] < b[2] <= 1 and 0 <= b[1] < b[3] <= 1):
                raise RenderError("box: [x0, y0, x1, y1] у частках 0…1, x0<x1, y0<y1")
    if "focus" in cfg:
        f = cfg["focus"]
        if not (isinstance(f, list) and len(f) == 2 and all(0 <= float(v) <= 1 for v in f)):
            raise RenderError("focus: [x, y] у частках 0…1")
    if cfg.get("valign", "center") not in ("top", "center", "bottom"):
        raise RenderError("valign: top, center або bottom")
    for part in ("title", "body", "footer"):
        if part in cfg:
            out[part] = validate_style(cfg[part], part)
    ov = cfg.get("overlay")
    if ov:
        if ov.get("color"):
            parse_color(ov["color"])
        if ov.get("panel") and ov["panel"].get("color"):
            parse_color(ov["panel"]["color"])
    return out


def photo_id(stem: str) -> str:
    s = "p-" + stem.lower()
    return s if len(s) <= 40 and ID_RE.fullmatch(s) else "p-" + hashlib.sha1(stem.encode("utf-8")).hexdigest()[:10]


class TemplateStore:
    def __init__(self, data_dir: Path, photos_dir: Path | None = None):
        self.photos_dir = photos_dir
        self._photo_cache: dict[tuple, dict | None] = {}
        self.custom_dir = data_dir / "templates"
        self.custom_dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()

    def _load(self, d: Path, custom: bool) -> Template | None:
        try:
            cfg = json.loads((d / "template.json").read_text("utf-8"))
            t = Template(d.name, d, cfg, custom)
            return t if t.background.is_file() else None
        except (OSError, ValueError):
            return None

    def _photo_config(self, p: Path) -> dict | None:
        """Назва й стиль для фото: з <назва>.json поруч, решта — автоматично за яскравістю центру."""
        side = p.with_suffix(".json")
        st = p.stat()
        key = (p.name, st.st_mtime, st.st_size, side.stat().st_mtime if side.is_file() else 0)
        if key in self._photo_cache:
            return self._photo_cache[key]
        cfg = None
        try:
            with Image.open(p) as im:
                if min(im.size) < 400:
                    raise RenderError("замале, потрібно щонайменше 400×400 px")
                im.draft("RGB", (400, 400))
                im = im.convert("RGB")
                im.thumbnail((200, 200))
            w, h = im.size
            mid = im.convert("L").crop((w // 8, h // 8, w - w // 8, h - h // 8))
            style = STYLE_ON_LIGHT if ImageStat.Stat(mid).mean[0] >= 140 else STYLE_ON_DARK
            name = p.stem.replace("-", " ").replace("_", " ").strip()
            cfg = {"name": name[:1].upper() + name[1:], "order": PHOTO_ORDER, **style}
            if side.is_file():
                try:
                    own = json.loads(side.read_text("utf-8"))
                    merged = {**cfg, **own}
                    for part in ("title", "body", "footer"):
                        merged[part] = {**cfg[part], **(own.get(part) or {})}
                    cfg = validate_config(merged)
                except (OSError, ValueError, TypeError, AttributeError, RenderError) as e:
                    log.warning("%s: стиль не застосовано: %s", side.name, e)
            cfg["background"] = p.name
        except (OSError, ValueError, RenderError, Image.DecompressionBombError) as e:
            log.warning("фон %s пропущено: %s", p.name, e)
        self._photo_cache[key] = cfg
        return cfg

    def photos(self) -> list[Template]:
        """Фони з папки фото; перечитується щоразу, тож нові файли з'являються без перезапуску."""
        if not self.photos_dir:
            return []
        out: dict[str, Template] = {}
        try:
            files = sorted(self.photos_dir.iterdir())
        except OSError:
            return []
        for p in files:
            if p.suffix.lower() not in PHOTO_EXT or p.name.startswith(".") or DATED_RE.fullmatch(p.stem):
                continue
            tid = photo_id(p.stem)
            try:
                cfg = self._photo_config(p) if tid not in out and p.is_file() else None
            except OSError:
                continue
            if cfg:
                out[tid] = Template(tid, self.photos_dir, cfg, custom=False, photo=True)
        return list(out.values())

    def all(self) -> list[Template]:
        out = self.photos()
        for base, custom in ((BUILTIN_DIR, False), (self.custom_dir, True)):
            if base.is_dir():
                for d in sorted(base.iterdir()):
                    if d.is_dir() and ID_RE.fullmatch(d.name):
                        t = self._load(d, custom)
                        if t and not (custom and any(x.id == t.id for x in out)):
                            out.append(t)
        out.sort(key=lambda t: (t.custom, t.config.get("order", 999), t.config.get("name", t.id)))
        return out

    def get(self, tid: str) -> Template:
        if not tid or not ID_RE.fullmatch(tid):
            raise KeyError(tid)
        if tid.startswith("p-"):
            for t in self.photos():
                if t.id == tid:
                    return t
        for base, custom in ((BUILTIN_DIR, False), (self.custom_dir, True)):
            d = base / tid
            if d.is_dir():
                t = self._load(d, custom)
                if t:
                    return t
        raise KeyError(tid)

    def create(self, name: str, image_bytes: bytes, base_id: str, focus=None) -> Template:
        base = self.get(base_id)
        try:
            im = Image.open(io.BytesIO(image_bytes))
            im.load()
        except Exception:
            raise RenderError("Не вдалося прочитати зображення (підтримуються JPEG, PNG, WebP, …)")
        im = ImageOps.exif_transpose(im)
        if im.width < 400 or im.height < 400:
            raise RenderError("Зображення замале: потрібно щонайменше 400×400 px")
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            bg = Image.new("RGB", im.size, (255, 255, 255))
            bg.paste(im, mask=im.getchannel("A"))
            im = bg
        im = im.convert("RGB")
        im.thumbnail((MAX_BG_SIDE, MAX_BG_SIDE), Image.LANCZOS)
        cfg = {k: v for k, v in base.config.items() if k not in ("order",)}
        cfg["name"] = (name or "Мій фон").strip()[:60] or "Мій фон"
        cfg["background"] = "background.jpg"
        cfg["based_on"] = base.id
        if focus:
            cfg["focus"] = focus
        cfg = validate_config(cfg)
        tid = "u-" + secrets.token_hex(4)
        tmp = self.custom_dir / f".{tid}.tmp"
        tmp.mkdir()
        try:
            im.save(tmp / "background.jpg", quality=90, optimize=True, progressive=True)
            (tmp / "template.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=2), "utf-8")
            os.replace(tmp, self.custom_dir / tid)
        except Exception:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        return self.get(tid)

    def update(self, tid: str, cfg: dict) -> Template:
        t = self.get(tid)
        if not t.custom:
            raise PermissionError("Вбудовані шаблони змінювати не можна: створіть власний на їхній основі")
        cfg = validate_config({**cfg, "background": "background.jpg"})
        with self.lock:
            p = t.dir / "template.json"
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), "utf-8")
            os.replace(tmp, p)
        return self.get(tid)

    def delete(self, tid: str) -> None:
        t = self.get(tid)
        if not t.custom:
            raise PermissionError("Вбудовані шаблони видаляти не можна")
        shutil.rmtree(t.dir)
