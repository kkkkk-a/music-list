#!/usr/bin/env python3
"""Build the media library JSON using resilient, optional integrations.

Core scanning and JSON generation use only the Python standard library.
Mutagen, Pillow, FFprobe and FFmpeg are optional enhancements.
"""
from __future__ import annotations

import hashlib
import json
import mimetypes
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
MEDIA = ROOT / "media"
THUMBNAILS = ROOT / "thumbnails"
DATA = ROOT / "data"
OUTPUT = DATA / "library.json"
GENERATOR_VERSION = "3.0.0"
SCHEMA_VERSION = 2

AUDIO_EXTENSIONS = {".mp3", ".m4a", ".aac", ".ogg", ".flac", ".wav", ".opus", ".wma", ".aiff", ".aif"}
VIDEO_EXTENSIONS = {".mp4", ".m4v", ".webm", ".mov", ".mkv", ".avi", ".wmv", ".mpeg", ".mpg", ".3gp"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
SIDECAR_NAMES = ("folder.jpg", "folder.png", "cover.jpg", "cover.png", "thumb.jpg", "thumb.png")

# Optional dependencies are isolated here. A broken/missing package must not
# prevent the standard-library scanner from starting.
MUTAGEN_FILE = None
PIL_IMAGE = None
OPTIONAL_STATUS: dict[str, str] = {}

try:
    from mutagen import File as MUTAGEN_FILE  # type: ignore
    OPTIONAL_STATUS["mutagen"] = "available"
except Exception as exc:  # ImportError and broken installations
    OPTIONAL_STATUS["mutagen"] = f"unavailable: {type(exc).__name__}"

try:
    from PIL import Image as PIL_IMAGE  # type: ignore
    OPTIONAL_STATUS["pillow"] = "available"
except Exception as exc:
    OPTIONAL_STATUS["pillow"] = f"unavailable: {type(exc).__name__}"

FFPROBE = shutil.which("ffprobe")
FFMPEG = shutil.which("ffmpeg")
OPTIONAL_STATUS["ffprobe"] = "available" if FFPROBE else "unavailable"
OPTIONAL_STATUS["ffmpeg"] = "available" if FFMPEG else "unavailable"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def relative(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def safe_text(value: Any) -> str:
    """Convert common metadata values to a clean display string."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return safe_text(value[0]) if value else ""
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8", errors="replace").strip("\x00\ufeff ")
        except Exception:
            return ""
    return str(value).strip()


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def stable_id(path: Path) -> str:
    """Path-based ID: duplicate content in different paths remains distinct."""
    key = relative(path).casefold().encode("utf-8")
    return hashlib.sha256(key).hexdigest()[:20]


def read_previous() -> dict[str, dict[str, Any]]:
    try:
        raw = json.loads(OUTPUT.read_text(encoding="utf-8"))
        return {
            str(item.get("url")): item
            for item in raw.get("items", [])
            if isinstance(item, dict) and item.get("url")
        }
    except FileNotFoundError:
        return {}
    except Exception as exc:
        print(f"[警告] 既存JSONを読み込めません。新規生成として扱います: {exc}")
        return {}


def run_command(args: list[str], timeout: int = 45) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def probe_media(path: Path) -> dict[str, Any]:
    if not FFPROBE:
        return {}
    result = run_command([
        FFPROBE, "-v", "error", "-show_entries",
        "format=duration,bit_rate:stream=codec_type,codec_name,width,height,r_frame_rate,sample_rate,channels,bit_rate",
        "-of", "json", str(path),
    ], timeout=30)
    if not result or result.returncode != 0:
        return {}
    try:
        payload = json.loads(result.stdout or "{}")
        streams = payload.get("streams") or []
        fmt = payload.get("format") or {}
        video_stream = next((s for s in streams if s.get("codec_type") == "video"), {})
        audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), {})
        duration = float(fmt.get("duration") or 0)
        fps = ""
        rate = video_stream.get("r_frame_rate")
        if rate and "/" in str(rate):
            numerator, denominator = str(rate).split("/", 1)
            denominator_value = float(denominator or 0)
            if denominator_value:
                fps = round(float(numerator) / denominator_value, 3)
        return {
            "duration_seconds": max(0, round(duration)),
            "bitrate": int(fmt.get("bit_rate") or audio_stream.get("bit_rate") or video_stream.get("bit_rate") or 0),
            "codec": safe_text(video_stream.get("codec_name") or audio_stream.get("codec_name")),
            "width": int(video_stream.get("width") or 0),
            "height": int(video_stream.get("height") or 0),
            "fps": fps,
            "sample_rate": int(audio_stream.get("sample_rate") or 0),
            "channels": int(audio_stream.get("channels") or 0),
        }
    except (ValueError, TypeError, json.JSONDecodeError):
        return {}


def mutagen_metadata(path: Path) -> tuple[dict[str, Any], bytes | None]:
    if not MUTAGEN_FILE:
        return {}, None
    try:
        media = MUTAGEN_FILE(path)
        if media is None:
            return {}, None
        tags = media.tags or {}
        info = getattr(media, "info", None)
        result: dict[str, Any] = {}
        duration = getattr(info, "length", 0) if info else 0
        if duration:
            result["duration_seconds"] = max(0, round(float(duration)))
        result["bitrate"] = int(getattr(info, "bitrate", 0) or 0) if info else 0
        result["sample_rate"] = int(getattr(info, "sample_rate", 0) or 0) if info else 0
        result["channels"] = int(getattr(info, "channels", 0) or 0) if info else 0

        def first_tag(keys: tuple[str, ...]) -> str:
            for key in keys:
                try:
                    value = tags.get(key)
                    if value is not None:
                        text = safe_text(value)
                        if text:
                            return text
                except Exception:
                    continue
            return ""

        result["title"] = first_tag(("title", "TIT2", "©nam"))
        result["artist"] = first_tag(("artist", "TPE1", "©ART", "aART"))
        result["album"] = first_tag(("album", "TALB", "©alb"))
        result["genre"] = first_tag(("genre", "TCON", "©gen"))

        cover: bytes | None = None
        # ID3 APIC frames and MP4 covr atoms expose image bytes differently.
        try:
            for value in tags.values():
                data = getattr(value, "data", None)
                if isinstance(data, bytes) and len(data) > 256:
                    cover = data
                    break
                if isinstance(value, (list, tuple)):
                    for candidate in value:
                        data = getattr(candidate, "data", None)
                        if isinstance(data, bytes) and len(data) > 256:
                            cover = data
                            break
                if cover:
                    break
        except Exception:
            cover = None
        return result, cover
    except Exception:
        return {}, None


def sidecar_for(path: Path) -> Path | None:
    candidates = [path.with_suffix(ext) for ext in (".jpg", ".jpeg", ".png", ".webp")]
    candidates.extend(path.parent / name for name in SIDECAR_NAMES)
    for candidate in candidates:
        try:
            if candidate.is_file() and candidate.suffix.lower() in IMAGE_EXTENSIONS:
                return candidate
        except OSError:
            continue
    return None


def sidecar_signature(path: Path | None) -> dict[str, Any] | None:
    if not path:
        return None
    try:
        stat = path.stat()
        return {"path": relative(path), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}
    except OSError:
        return None


def write_embedded_cover(data: bytes, destination: Path) -> bool:
    if not PIL_IMAGE:
        return False
    try:
        import io
        destination.parent.mkdir(parents=True, exist_ok=True)
        with PIL_IMAGE.open(io.BytesIO(data)) as image:
            image.convert("RGB").save(destination, "JPEG", quality=88, optimize=True)
        return True
    except Exception:
        return False


def make_video_thumbnail(source: Path, destination: Path) -> bool:
    if not FFMPEG:
        return False
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Try a few timestamps. Very short clips may not have a frame at 2 seconds.
    for timestamp in ("2", "0.5", "0"):
        try:
            destination.unlink(missing_ok=True)
        except OSError:
            pass
        result = run_command([
            FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
            "-ss", timestamp, "-i", str(source), "-frames:v", "1",
            "-vf", "scale=640:-2:force_original_aspect_ratio=decrease",
            "-q:v", "3", str(destination),
        ], timeout=60)
        if result and result.returncode == 0 and destination.is_file() and destination.stat().st_size > 0:
            return True
    return False


def format_duration(seconds: int) -> str:
    if seconds <= 0:
        return ""
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def auto_tags(kind: str, extension: str, metadata: dict[str, Any]) -> list[str]:
    tags = [kind, extension.lstrip(".").upper()]
    width, height = int(metadata.get("width") or 0), int(metadata.get("height") or 0)
    if kind == "video" and width and height:
        short_side = min(width, height)
        if short_side >= 2000:
            tags.append("高解像度")
        elif short_side >= 1000:
            tags.append("Full HD以上")
        elif short_side >= 700:
            tags.append("HD")
        else:
            tags.append("SD")
    duration = int(metadata.get("duration_seconds") or 0)
    if duration:
        tags.append("長尺" if duration >= 3600 else "短尺" if duration < 300 else "標準尺")
    return list(dict.fromkeys(tags))


def build_item(path: Path, old: dict[str, Any] | None, force_parse: bool) -> dict[str, Any]:
    stat = path.stat()
    url = relative(path)
    ext = path.suffix.lower()
    kind = "audio" if ext in AUDIO_EXTENSIONS else "video"
    identifier = stable_id(path)
    sidecar = sidecar_for(path)
    sidecar_info = sidecar_signature(sidecar)
    changed = force_parse or not old or old.get("size_bytes") != stat.st_size or old.get("mtime_ns") != stat.st_mtime_ns

    if not changed and old:
        # Reuse expensive analysis, but still repair a missing generated thumbnail
        # or react to a changed/removed sidecar image.
        item = dict(old)
        item.update({"id": identifier, "url": url, "file": path.name, "folder": path.parent.relative_to(MEDIA).as_posix() or "未分類"})
        old_sidecar = old.get("thumbnail_source")
        thumb_path = ROOT / str(old.get("thumbnail") or "")
        sidecar_changed = old_sidecar != (sidecar_info or {}).get("path") or old.get("thumbnail_source_signature") != sidecar_info
        thumb_missing = not thumb_path.is_file() if old.get("thumbnail") and str(old.get("thumbnail")).startswith("thumbnails/") else False
        if not sidecar_changed and not thumb_missing:
            item["size_bytes"] = stat.st_size
            item["mtime_ns"] = stat.st_mtime_ns
            return item
        changed = sidecar_changed or thumb_missing
        # Preserve media metadata and hash if only thumbnail inputs changed.
        if not changed:
            return item
        return finish_thumbnail(path, item, sidecar, sidecar_info, None, None, kind, identifier)

    try:
        digest = file_sha256(path)
    except OSError as exc:
        digest = old.get("sha256", "") if old else ""
        print(f"[警告] ハッシュ取得失敗: {url}: {exc}")

    title = re.sub(r"[_]+", " ", path.stem).strip() or path.name
    metadata: dict[str, Any] = {}
    cover: bytes | None = None
    if kind == "audio":
        metadata, cover = mutagen_metadata(path)
    probed = probe_media(path)
    # FFprobe values fill gaps; Mutagen values are preferred for audio metadata.
    for key, value in probed.items():
        if value not in (None, "", 0) and metadata.get(key) in (None, "", 0):
            metadata[key] = value
    title = safe_text(metadata.get("title")) or title
    artist = safe_text(metadata.get("artist"))
    duration = int(metadata.get("duration_seconds") or 0)
    thumb_rel = str(old.get("thumbnail") if old else "thumbnails/default.svg")
    item = {
        "id": identifier,
        "title": title,
        "artist": artist,
        "album": safe_text(metadata.get("album")),
        "genre": safe_text(metadata.get("genre")),
        "type": kind,
        "folder": path.parent.relative_to(MEDIA).as_posix() or "未分類",
        "file": path.name,
        "url": url,
        "thumbnail": thumb_rel,
        "duration_seconds": duration,
        "duration": format_duration(duration),
        "size_bytes": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "sha256": digest,
        "codec": safe_text(metadata.get("codec")),
        "width": int(metadata.get("width") or 0),
        "height": int(metadata.get("height") or 0),
        "fps": metadata.get("fps") or "",
        "bitrate": int(metadata.get("bitrate") or 0),
        "sample_rate": int(metadata.get("sample_rate") or 0),
        "channels": int(metadata.get("channels") or 0),
        "duplicate_of": None,
        "added": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
        "tags": auto_tags(kind, ext, metadata),
        "metadata_status": "complete" if metadata else "basic",
        "thumbnail_source": None,
        "thumbnail_source_signature": sidecar_info,
    }
    return finish_thumbnail(path, item, sidecar, sidecar_info, cover, old, kind, identifier)


def finish_thumbnail(
    path: Path,
    item: dict[str, Any],
    sidecar: Path | None,
    sidecar_info: dict[str, Any] | None,
    cover: bytes | None,
    old: dict[str, Any] | None,
    kind: str,
    identifier: str,
) -> dict[str, Any]:
    generated = THUMBNAILS / f"{identifier}.jpg"
    item["thumbnail_source_signature"] = sidecar_info
    if sidecar:
        item["thumbnail"] = relative(sidecar)
        item["thumbnail_source"] = relative(sidecar)
        return item
    item["thumbnail_source"] = "embedded-cover" if cover else ("video-frame" if kind == "video" else None)
    if cover and write_embedded_cover(cover, generated):
        item["thumbnail"] = relative(generated)
    elif kind == "video" and make_video_thumbnail(path, generated):
        item["thumbnail"] = relative(generated)
    elif old and old.get("thumbnail") and (ROOT / str(old["thumbnail"])).is_file():
        item["thumbnail"] = old["thumbnail"]
    else:
        item["thumbnail"] = "thumbnails/default.svg"
    return item


def atomic_write(payload: dict[str, Any]) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=OUTPUT.parent, delete=False, suffix=".tmp") as handle:
            temporary = Path(handle.name)
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        temporary.replace(OUTPUT)
    finally:
        if temporary and temporary.exists():
            temporary.unlink(missing_ok=True)


def cleanup_removed_thumbnails(previous: dict[str, dict[str, Any]], current_urls: set[str]) -> int:
    removed = 0
    for url, item in previous.items():
        if url in current_urls:
            continue
        thumb = str(item.get("thumbnail") or "")
        # Only delete files generated by this script, never user-supplied sidecars.
        if thumb.startswith("thumbnails/") and Path(thumb).stem == str(item.get("id", "")):
            target = ROOT / thumb
            try:
                if target.is_file():
                    target.unlink()
                    removed += 1
            except OSError:
                pass
    return removed


def main() -> int:
    MEDIA.mkdir(parents=True, exist_ok=True)
    THUMBNAILS.mkdir(parents=True, exist_ok=True)
    DATA.mkdir(parents=True, exist_ok=True)
    previous = read_previous()
    files = sorted(
        (p for p in MEDIA.rglob("*") if p.is_file() and p.suffix.lower() in AUDIO_EXTENSIONS | VIDEO_EXTENSIONS),
        key=lambda p: relative(p).casefold(),
    )
    items: list[dict[str, Any]] = []
    errors: list[str] = []
    unchanged = updated = added = 0
    seen_hashes: dict[str, str] = {}

    print(f"My Media Library generator {GENERATOR_VERSION}")
    print(f"検出ファイル: {len(files)} 件")
    for path in files:
        url = relative(path)
        old = previous.get(url)
        try:
            stat = path.stat()
            is_new = old is None
            was_unchanged = bool(old and old.get("size_bytes") == stat.st_size and old.get("mtime_ns") == stat.st_mtime_ns)
            item = build_item(path, old, force_parse=False)
            if is_new:
                added += 1
            elif was_unchanged:
                unchanged += 1
            else:
                updated += 1
            digest = item.get("sha256")
            if digest:
                item["duplicate_of"] = seen_hashes.get(digest)
                seen_hashes.setdefault(digest, url)
            items.append(item)
        except Exception as exc:
            errors.append(f"{url}: {type(exc).__name__}: {exc}")
            print(f"[警告] スキップ: {url}: {type(exc).__name__}: {exc}")
            # A transient read/metadata failure should not discard a previous valid record.
            if old:
                items.append(dict(old))

    current_urls = {str(item.get("url")) for item in items}
    removed_count = len(set(previous) - current_urls)
    removed_thumbnails = cleanup_removed_thumbnails(previous, current_urls)
    items.sort(key=lambda item: str(item.get("url", "")).casefold())

    payload = {
        "schema_version": SCHEMA_VERSION,
        "generator_version": GENERATOR_VERSION,
        "generated_at": utc_now(),
        "capabilities": OPTIONAL_STATUS,
        "summary": {
            "total": len(items),
            "audio": sum(item.get("type") == "audio" for item in items),
            "video": sum(item.get("type") == "video" for item in items),
            "errors": len(errors),
        },
        "items": items,
    }
    try:
        atomic_write(payload)
    except Exception as exc:
        print(f"[エラー] JSONを書き込めません。既存ファイルは可能な限り保護しました: {exc}")
        return 1

    print("\n--- 実行結果 ---")
    print(f"登録: {len(items)} 件（音楽 {payload['summary']['audio']} / 動画 {payload['summary']['video']}）")
    print(f"新規: {added} / 更新: {updated} / 未変更: {unchanged} / 削除: {removed_count}")
    if removed_thumbnails:
        print(f"不要になった生成サムネイル: {removed_thumbnails} 件削除")
    if errors:
        print(f"警告・失敗: {len(errors)} 件（上記を確認してください）")
    else:
        print("ファイル処理エラー: なし")
    print(f"出力: {relative(OUTPUT)}")

    unavailable = [name for name, status in OPTIONAL_STATUS.items() if status != "available"]
    if unavailable:
        print("\n利用できない任意機能:")
        for name in unavailable:
            print(f"- {name}: {OPTIONAL_STATUS[name]}")
        print("基本的なファイル一覧生成は継続しました。READMEの任意機能を確認してください。")
    return 0 if not errors else 0  # Per-file failures are reported; valid items remain usable.


if __name__ == "__main__":
    raise SystemExit(main())
