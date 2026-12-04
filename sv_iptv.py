#!/usr/bin/env python3
"""SV IPTV 3: unique channels, bounded live HLS checks, persistent observations.

Python 3.10+ and ffmpeg/ffprobe; no third-party Python packages.
Media is downloaded through Python's normal system proxy settings, decoded
locally and deleted. No video is hosted or retained by this project.
"""
from __future__ import annotations

import argparse
from collections import Counter
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from functools import lru_cache
from http.client import IncompleteRead
import placeholder_filter
import dash_probe
from format_review import MAX_PAGE_BYTES, html_sources
from expansion_check import Campaign, compact_failed_history, MEDIA_PROBE_VERSION
from research_queue import archive_items
from direct_probe import DirectMedia, UnsupportedMedia, check_direct, urlopen, validate_url
from response_diagnostics import DIRECT_REVIEW_ONLY, PREFIX_BYTES, body_kind, describe_response
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlparse
from urllib.request import Request

ROOT = Path(__file__).resolve().parent
VALIDATION_ROOT = ROOT
CHECKER_VERSION = "3.2-wide-checks"
ATTR = re.compile(r'([\w-]+)=(?:"([^"]*)"|\'([^\']*)\')')
QUALITY = re.compile(r'^(?:SD|HD|FHD|UHD|4K|8K|\d{3,4}[pi])$', re.I)
HOST_LOCKS: dict[str, threading.Semaphore] = {}
LOCK = threading.Lock()


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def timestamp(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def read_json(path: Path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def atomic_write(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="",
                                     dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        f.write(value)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def write_json(path: Path, value) -> None:
    atomic_write(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def clean(value: str) -> str:
    return re.sub(r'[\x00-\x1f\x7f]', ' ', str(value)).replace('"', "'").strip()


def header_value(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        value = value[1:-1]
    return re.sub(r'[\x00-\x1f\x7f]', '', value)


def name_key(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")
    value = re.sub(r'\s*\((?:\d{3,4}[pi]|sd|hd|fhd|uhd|4k)\)\s*$', '', value)
    value = re.sub(r'\s+(?:sd|hd|fhd|uhd|4k)\s*$', '', value)
    return re.sub(r'[^\w]', '', value)


def base_id(tvg_id: str) -> str:
    """Only collapse picture-quality feeds. A time shift is not a backup."""
    channel, sep, feed = tvg_id.strip().partition("@")
    return (channel if not sep or QUALITY.fullmatch(feed) else tvg_id).casefold()


def split_info(line: str) -> tuple[str, str]:
    quote = None
    for pos, ch in enumerate(line):
        if ch in ('"', "'"):
            if quote == ch:
                quote = None
            elif quote is None:
                quote = ch
        elif ch == "," and quote is None:
            return line[:pos], line[pos + 1:]
    return line, "Канал"


def parse_m3u(text: str) -> list[dict]:
    if not text.lstrip("\ufeff \t\r\n").startswith("#EXTM3U"):
        raise ValueError("invalid M3U header")
    streams, info, extras = [], None, []
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#EXTINF:"):
            info, extras = line, []
        elif line.startswith(("#EXTVLCOPT:", "#KODIPROP:")) and info:
            extras.append(line)
        elif not line or line.startswith("#"):
            continue
        elif info:
            try:
                validate_url(line)
            except ValueError:
                info = None
                continue
            prefix, name = split_info(info)
            attrs = {k: a or b for k, a, b in ATTR.findall(prefix)}
            headers = {}
            mapping = {"http-user-agent": "User-Agent", "http-referrer": "Referer"}
            for key, target in mapping.items():
                if attrs.get(key):
                    headers[target] = clean(attrs[key])
                for extra in extras:
                    if extra.startswith(f"#EXTVLCOPT:{key}="):
                        headers[target] = header_value(extra.split("=", 1)[1])
            unsupported = any("license" in x.casefold() or "drm" in x.casefold()
                              for x in extras if x.startswith("#KODIPROP:"))
            streams.append({"url": line, "attrs": attrs, "name": name.strip(),
                            "headers": headers, "unsupported": unsupported})
            info, extras = None, []
    return streams


def stream_key(item: dict) -> str:
    payload = json.dumps([item["url"], item.get("headers", {})], sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def fetch_bytes(url: str, headers=None, timeout=12, limit=4_000_000, expect_hls=False,
                *, byte_range=None, resolved=None, response_info=None, review_page=False) -> bytes:
    validate_url(url)
    request_headers = {"User-Agent": "Mozilla/5.0 SV-IPTV/3.0", "Accept-Encoding": "identity"}
    request_headers.update(headers or {})
    request_headers["Cache-Control"] = "no-cache"
    if byte_range:
        offset, length = byte_range
        if offset < 0 or not 0 < length <= limit:
            raise UnsupportedMedia('HLS byte range exceeds the download budget')
        last = offset + length - 1
        request_headers['Range'] = f'bytes={offset}-{last}'
        limit = length
    started = time.monotonic()
    with urlopen(Request(url, headers=request_headers), timeout=timeout) as response:
        validate_url(response.url)
        if expect_hls and placeholder_filter.is_cinerama_slate_manifest(response.url):
            raise VisualInspectionError({
                "state": "blocked_frame", "id": "cinerama-blocked-manifest",
                "reason": "поток ведёт на рекламную заставку CINERAMA",
                "evidence": "known_placeholder_manifest", "frames_checked": 0,
            })
        if response_info is not None:
            response_info.update(describe_response(response, None))
        if resolved is not None:
            resolved[url] = response.url
        if byte_range:
            span = re.fullmatch(r'bytes ([0-9]+)-([0-9]+)/(\*|[0-9]+)',
                                response.headers.get('Content-Range', '').strip(), re.I)
            if (response.status != 206 or not span or int(span[1]) != offset or int(span[2]) != last
                    or (span[3] != '*' and int(span[3]) <= last)
                    or response.headers.get('Content-Encoding', 'identity').lower() != 'identity'):
                raise UnsupportedMedia('server did not return the requested HLS byte range')
        chunks, size = [], 0
        reading_page = False
        while size <= limit:
            try:
                if time.monotonic() - started > timeout:
                    raise TimeoutError("total response deadline")
                chunk = response.read1(min(65536, limit + 1 - size))
            except (OSError, IncompleteRead):
                if reading_page:
                    raise UnsupportedMedia('HTML page read incomplete', diagnostic={'body_kind': 'html',
                                           'content_type': 'text/html', 'format_review': 'html_incomplete'})
                raise
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
            if expect_hls and size >= 16 and size - len(chunk) < 512:
                sample = b''.join(chunks)[:PREFIX_BYTES]
                prefix = sample[:512].lstrip(b'\xef\xbb\xbf \t\r\n').lower()
                if (prefix.startswith((b'<!doctype html', b'<html', b'<head', b'<body'))
                        or (review_page and body_kind(sample) == 'html')):
                    if not review_page:
                        raise UnsupportedMedia.from_response(response, sample, 'HTML response requires player or access review')
                    reading_page = True
                    limit = min(limit, MAX_PAGE_BYTES)
                if prefix.startswith(b'[playlist]'):
                    raise UnsupportedMedia.from_response(response, sample, 'PLS playlist requires format review')
                if prefix.startswith((b'{', b'[')):
                    raise UnsupportedMedia.from_response(response, sample, 'JSON response requires player or access review')
                if not reading_page and prefix and not b'#extm3u'.startswith(prefix) and not prefix.startswith((b'#extm3u', b'<', b'\x1f\x8b')):
                    raise DirectMedia.from_response(response, sample, 'non-playlist media response')
        data = b''.join(chunks)
        if reading_page and len(data) > limit:
            detail = describe_response(response, data[:PREFIX_BYTES])
            detail['format_review'] = 'html_too_large'
            raise UnsupportedMedia('HTML page exceeds the review budget', diagnostic=detail)
    if byte_range:
        if len(data) != length:
            raise UnsupportedMedia('incomplete HLS byte range')
        return data
    if len(data) > limit:
        raise ValueError("response size limit")
    if data.startswith(b"\x1f\x8b"):
        import io
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as f:
            data = f.read(limit + 1)
        if len(data) > limit:
            raise ValueError("uncompressed size limit")
    return data


def manifest(url: str, headers: dict, cfg: dict) -> str:
    detail = describe_response(None, None)
    review_page = url == cfg.get('_format_review_url')
    try:
        data = fetch_bytes(url, headers, cfg.get("network_timeout_seconds", 10), 2_000_000,
                           expect_hls=True, resolved=cfg.get('_manifest_urls'), response_info=detail,
                           **({'review_page': True} if review_page else {}))
        detail.update(body_kind=body_kind(data), prefix_bytes=min(len(data), PREFIX_BYTES))
        if review_page and detail['body_kind'] == 'html':
            if len(data) > MAX_PAGE_BYTES:
                detail['format_review'] = 'html_too_large'
            else:
                page_url = cfg.get('_manifest_urls', {}).get(url, url)
                sources, overflow = html_sources(data, page_url, headers, validate_url, stream_key)
                detail.update(format_review='html_declared_media' if sources else 'html_no_declared_media',
                              source_keys=sorted(sources), additional_sources=overflow)
                if cfg.get('_format_source_dir') and sources:
                    # Kept on the VPS only. Published diagnostics contain independent request hashes.
                    write_json(Path(cfg['_format_source_dir']) / (cfg['_inspection_key'] + '.json'),
                               {'checked_utc': utcnow(), 'page_key': cfg['_inspection_key'], 'sources': sources})
            raise UnsupportedMedia('HTML page requires a separate TV source', diagnostic=detail)
        text = data.decode("utf-8-sig")
    except (UnicodeDecodeError, ValueError) as exc:
        if isinstance(exc, UnicodeDecodeError):
            raise DirectMedia('non-playlist media response', diagnostic=detail) from exc
        if str(exc) in ('response size limit', 'uncompressed size limit'):
            raise UnsupportedMedia('playlist exceeds the manifest budget') from exc
        raise
    text = text.lstrip()
    if detail['body_kind'] == 'html' or text.lower().startswith(('<!doctype html', '<html', '<head', '<body')):
        detail['body_kind'] = 'html'
        raise UnsupportedMedia('HTML response requires player or access review', diagnostic=detail)
    if detail['body_kind'] == 'pls':
        raise UnsupportedMedia('PLS playlist requires format review', diagnostic=detail)
    if text.startswith(('{', '[')):
        raise UnsupportedMedia('JSON response requires player or access review', diagnostic=detail)
    if not text.startswith(('#EXTM3U', '<')):
        raise DirectMedia('non-playlist media response', diagnostic=detail)
    if text.startswith('<') and '_manifest_diagnostics' in cfg:
        cfg['_manifest_diagnostics'][url] = detail
    return text


def hls_attrs(line: str) -> dict:
    return {m.group(1): m.group(2) if m.group(2) is not None else m.group(3)
            for m in re.finditer(r'([A-Z0-9-]+)=(?:"([^"]*)"|([^,]*))', line)}


def require_clear_hls(text):
    for line in text.splitlines():
        if line.strip().startswith(('#EXT-X-KEY:', '#EXT-X-SESSION-KEY:')) and hls_attrs(line).get('METHOD') != 'NONE':
            raise UnsupportedMedia('encrypted media requires an authorized player')


def choose_media(url: str, headers: dict, cfg: dict) -> tuple[str, str, str | None]:
    entry_url = url
    selected_audio = None
    for _ in range(5):
        try:
            text = manifest(url, headers, cfg)
        except DirectMedia as exc:
            if url != entry_url:
                # The bytes came from a child. Reopening the master as a raw
                # transport would diagnose a different response under this key.
                raise UnsupportedMedia('HLS rendition returned direct data and requires format review',
                                       diagnostic=exc.diagnostic) from exc
            raise
        base = cfg.get('_manifest_urls', {}).get(url, url)
        if '#EXT-X-SESSION-KEY:' in text and any(hls_attrs(line).get('METHOD') != 'NONE'
                for line in text.splitlines() if line.startswith('#EXT-X-SESSION-KEY:')):
            raise UnsupportedMedia('encrypted media requires an authorized player')
        if not text.startswith("#EXTM3U"):
            return url, text, None
        if "#EXT-X-STREAM-INF:" not in text:
            return url, text, selected_audio
        require_clear_hls(text)
        pending, variants = None, []
        external_audio = {}
        for line in text.splitlines():
            if line.startswith("#EXT-X-MEDIA:"):
                attrs = hls_attrs(line)
                if attrs.get("TYPE") == "AUDIO" and attrs.get("URI"):
                    group = attrs.get("GROUP-ID")
                    rank = (attrs.get("LANGUAGE", "").casefold() in ("ru", "rus"), attrs.get("DEFAULT") == "YES")
                    if group not in external_audio or rank > external_audio[group][0]:
                        external_audio[group] = (rank, urljoin(base, attrs["URI"]))
        for line in text.splitlines():
            if line.startswith("#EXT-X-STREAM-INF:"):
                pending = hls_attrs(line)
            elif pending and line and not line.startswith("#"):
                resolution = pending.get("RESOLUTION", "0x0").split("x")
                height = int(resolution[-1]) if resolution[-1].isdigit() else 0
                bitrate = int(pending.get("AVERAGE-BANDWIDTH", pending.get("BANDWIDTH", 0)))
                audio = external_audio.get(pending.get("AUDIO"))
                variants.append((height, bitrate, urljoin(base, line.strip()), audio[1] if audio else None))
                pending = None
        if not variants:
            raise UnsupportedMedia("no playable HLS rendition")
        cap_h, cap_b = cfg.get("preferred_max_height", 720), cfg.get("preferred_max_bitrate", 4_000_000)
        suitable = [v for v in variants if v[0] <= cap_h and v[1] <= cap_b]
        chosen = max(suitable, key=lambda v: (v[0], v[1])) if suitable else min(variants, key=lambda v: v[1])
        url = chosen[2]
        selected_audio = chosen[3] or selected_audio
    raise UnsupportedMedia("HLS nesting limit")


def hls_range(spec, uri, previous):
    match = re.fullmatch(r'([0-9]{1,19})(?:@([0-9]{1,19}))?', spec)
    if not match or int(match[1]) == 0:
        raise UnsupportedMedia('invalid HLS byte range')
    length = int(match[1])
    if match[2] is not None:
        offset = int(match[2])
    elif previous and previous['url'] == uri and previous.get('byte_range'):
        offset = sum(previous['byte_range'])
    else:
        raise UnsupportedMedia('ambiguous implicit HLS byte range')
    if offset + length > 2**63 - 1:
        raise UnsupportedMedia('HLS byte range exceeds supported offsets')
    return offset, length


def media_segments(text: str, url: str) -> dict:
    if not text.lstrip().startswith('#EXTM3U'):
        raise UnsupportedMedia('expected an HLS media playlist')
    require_clear_hls(text)
    if "#EXT-X-ENDLIST" in text:
        raise UnsupportedMedia("ended stream / VOD requires live review")
    seq, target, duration, init, segments, discontinuity = 0, 6.0, None, None, [], False
    pending_range, init_range = None, None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXT-X-BYTERANGE"):
            if not line.startswith('#EXT-X-BYTERANGE:') or pending_range is not None:
                raise UnsupportedMedia('ambiguous HLS byte-range tags')
            pending_range = line.split(':', 1)[1]
        if line.startswith("#EXT-X-MAP:"):
            attrs = hls_attrs(line)
            if not attrs.get('URI'):
                raise UnsupportedMedia('HLS initialization URI missing')
            init = urljoin(url, attrs["URI"])
            init_range = hls_range(attrs['BYTERANGE'], init, segments[-1] if segments else None) if 'BYTERANGE' in attrs else None
        elif line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            seq = int(line.split(":", 1)[1])
        elif line.startswith("#EXT-X-TARGETDURATION:"):
            target = float(line.split(":", 1)[1])
        elif line.startswith("#EXT-X-DISCONTINUITY") and not line.startswith("#EXT-X-DISCONTINUITY-SEQUENCE"):
            discontinuity = True
        elif line.startswith("#EXTINF:"):
            duration = float(line.split(":", 1)[1].split(",")[0])
        elif line and not line.startswith("#") and duration is not None:
            uri = urljoin(url, line)
            segment = {"url": uri, "seconds": duration, "sequence": seq + len(segments),
                       "init": init, "discontinuity": discontinuity}
            if pending_range is not None:
                segment['byte_range'] = hls_range(pending_range, uri, segments[-1] if segments else None)
                pending_range = None
            if init_range:
                segment['init_range'] = init_range
            segments.append(segment)
            duration, discontinuity = None, False
    if pending_range is not None:
        raise UnsupportedMedia('incomplete HLS byte-range playlist')
    if not segments:
        raise UnsupportedMedia("no media segments")
    return {"target": target, "segments": segments}


def run_command(args: list[str], timeout: int) -> tuple[int, str, str]:
    try:
        result = subprocess.run(args, text=True, capture_output=True, timeout=timeout,
                                encoding="utf-8", errors="replace")
        return result.returncode, result.stdout, result.stderr[-1200:]
    except subprocess.TimeoutExpired:
        return 124, "", "decode timeout"


@lru_cache(maxsize=1)
def visual_signature() -> str:
    """Scope new visual-history evidence to this algorithm and template set."""
    data = (VALIDATION_ROOT / "placeholder-templates.json").read_bytes()
    refs = placeholder_filter.templates(str(VALIDATION_ROOT / "placeholder-templates.json"),
                                       (VALIDATION_ROOT / "placeholder-templates.json").stat().st_mtime_ns)
    if not refs:
        raise ValueError("empty placeholder template set")
    return hashlib.sha256(CHECKER_VERSION.encode() + data +
                          (VALIDATION_ROOT / "placeholder_filter.py").read_bytes()).hexdigest()


class VisualInspectionError(ValueError):
    def __init__(self, inspection: dict):
        self.inspection = inspection
        message = ("video placeholder: " + inspection["reason"] if inspection.get("state") == "blocked_frame"
                   else "visual inspection incomplete: " + inspection.get("state", "unknown"))
        super().__init__(message)


def inspect_sample(path: Path, cfg: dict, seconds: float, input_args: list[str]) -> dict:
    """Inspect two frames in every decoded window, including newly found feeds."""
    evidence = []
    for index, at in enumerate(sorted({min(2, seconds / 3), max(0, seconds - 1)})):
        frame = path.parent / f"review-{index}.jpg"
        rc, _, _ = run_command(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-threads", "1"] +
            input_args + ["-i", str(path), "-ss", str(round(at, 3)), "-frames:v", "1", "-vf", "scale=480:-2",
                          "-threads", "1", "-y", str(frame)], 15)
        inspection = ({"state": "frame_decode_failed"} if rc else
                      placeholder_filter.inspect(frame, VALIDATION_ROOT))
        item = {**inspection, "sample_time_seconds": round(at, 3)}
        key = cfg.get("_inspection_key", "")
        if cfg.get("_inspection_dir") and re.fullmatch(r"[0-9a-f]{64}", key):
            folder = Path(cfg["_inspection_dir"]); folder.mkdir(parents=True, exist_ok=True)
            number = cfg.setdefault("_inspection_counter", [0]); number[0] += 1
            name = f"{key}-{number[0]:02d}"
            if frame.exists():
                shutil.copyfile(frame, folder / (name + ".jpg"))
                item["frame"] = "review-frames/" + name + ".jpg"
            write_json(folder / (name + ".json"), {**item, "checked_utc": utcnow(), "stream_key": key})
        evidence.append(item)
        if inspection["state"] != "no_known_placeholder":
            raise VisualInspectionError({**item, "frames": evidence})
    return {"state": "no_known_placeholder", "frames_checked": len(evidence), "frames": evidence}


def decode_sample(segments: list[dict], headers: dict, cfg: dict, audio_segments: list[dict] | None = None) -> dict:
    """Download complete segments, then verify both tracks and actual decoded frames."""
    with tempfile.TemporaryDirectory(prefix="sv-iptv-") as tmp:
        folder = Path(tmp)
        init_files, total_bytes, download_started = {}, 0, time.monotonic()
        paths, segment_hashes = [], []
        def download(url, span, limit):
            nonlocal total_bytes
            budget = cfg.get("sample_max_bytes", 70_000_000) - total_bytes
            if budget <= 0:
                raise ValueError("sample byte limit")
            timeout = cfg.get("network_timeout_seconds", 10)
            if span:
                try:
                    data = fetch_bytes(url, headers, timeout, min(limit, budget), byte_range=span)
                except IncompleteRead as exc:
                    raise UnsupportedMedia('incomplete HLS byte range') from exc
                except HTTPError as exc:
                    if exc.code == 416:
                        raise UnsupportedMedia('requested HLS byte range is unavailable') from exc
                    raise
            else:
                data = fetch_bytes(url, headers, timeout, min(limit, budget))
            total_bytes += len(data)
            return data

        groups = [segments] + ([audio_segments] if audio_segments is not None else [])
        for track, parts in enumerate(groups):
            hashes = set()
            lines = ["#EXTM3U", "#EXT-X-VERSION:7", f'#EXT-X-TARGETDURATION:{math.ceil(max(x["seconds"] for x in parts))}',
                     "#EXT-X-MEDIA-SEQUENCE:0"]
            for pos, seg in enumerate(parts):
                if seg.get("init"):
                    init = (seg["init"], seg.get("init_range"))
                    if init not in init_files:
                        init_name = f"init{len(init_files)}.mp4"
                        data = download(*init, 4_000_000)
                        if any(marker in data for marker in (b'pssh', b'tenc', b'encv', b'enca')):
                            raise UnsupportedMedia("encrypted initialization requires an authorized player")
                        (folder / init_name).write_bytes(data)
                        init_files[init] = init_name
                    lines.append(f'#EXT-X-MAP:URI="{init_files[init]}"')
                data = download(seg["url"], seg.get("byte_range"), cfg.get("segment_max_bytes", 20_000_000))
                if cfg.get('_verify_segment_bytes'):
                    hashes.add(hashlib.sha256(data).hexdigest())
                if len(data) < 188:
                    raise ValueError("empty media segment")
                name = f"seg{track}_{pos}." + ("m4s" if seg.get("init") else "ts")
                (folder / name).write_bytes(data)
                if seg.get("discontinuity"):
                    lines.append("#EXT-X-DISCONTINUITY")
                lines += [f'#EXTINF:{seg["seconds"]},', name]
            lines.append("#EXT-X-ENDLIST")
            path = folder / f"sample{track}.m3u8"
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            paths.append(path)
            segment_hashes.append(hashes)
        download_seconds = time.monotonic() - download_started
        safe_input = ["-protocol_whitelist", "file,crypto,data", "-allowed_extensions", "ALL"]
        tracks = []
        for path in paths:
            rc, out, err = run_command(["ffprobe", "-v", "error"] + safe_input + [
                "-show_entries", "stream=codec_type,width,height", "-of", "json", str(path)], 15)
            if rc:
                raise ValueError("sample probe failed")
            tracks.append(json.loads(out).get("streams", []))
        videos = [x for x in tracks[0] if x.get("codec_type") == "video" and x.get("width", 0) > 0 and x.get("height", 0) > 0]
        audios = [x for x in tracks[-1] if x.get("codec_type") == "audio"]
        if not videos or not audios:
            raise ValueError("missing video or audio")
        inputs = [arg for path in paths for arg in safe_input + ["-i", str(path)]]
        strict = ['-xerror'] if cfg.get('_verify_segment_bytes') else []
        rc, out, err = run_command(["ffmpeg", "-nostdin", "-hide_banner", "-v", "error",
            "-threads", "1"] + strict + inputs + ["-map", "0:v:0", "-map", f"{len(paths)-1}:a:0",
            "-threads", "1", "-shortest", "-progress", "pipe:1", "-f", "null", "-"], cfg.get("decode_timeout_seconds", 30))
        times = re.findall(r"^out_time_us=(\d+)$", out, re.M)
        frames = re.findall(r"^frame=(\d+)$", out, re.M)
        seconds = max((int(x) for x in times), default=0) / 1_000_000
        expected = min(sum(x["seconds"] for x in parts) for parts in groups)
        if rc or seconds < expected * .85 or max((int(x) for x in frames), default=0) < expected * 5:
            raise ValueError("incomplete video/audio decode")
        # The null output muxer can complain about duplicate DTS while decoded
        # frames/audio are complete. This is not a decoder corruption error.
        errors = [line for line in err.splitlines() if line.strip() and
                  'non monotonically increasing dts to muxer' not in line]
        if errors:
            summary = re.sub(r'\[[^\]]+\]', '', errors[-1]).strip()
            raise ValueError("decode errors: " + summary[:110])
        if download_seconds > max(8, expected * cfg.get("max_download_duration_ratio", 1.0)):
            raise ValueError("media download slower than playback")
        inspection = inspect_sample(paths[0], cfg, seconds, safe_input)
        result = {"pixels": max(int(x.get("width", 0)) * int(x.get("height", 0)) for x in videos),
                "played_seconds": round(seconds, 2), "download_seconds": round(download_seconds, 2),
                "bytes": total_bytes, "frame_inspection": inspection}
        if cfg.get('_verify_segment_bytes'):
            result['segment_hashes'] = [sorted(group) for group in segment_hashes]
        return result


def recent_segments(track, target):
    parts, seconds = [], 0
    for seg in reversed(track['segments']):
        parts.append(seg)
        seconds += seg['seconds']
        if seconds >= target:
            break
    if seconds < 1 or len(parts) > 12:
        raise ValueError('insufficient live sample')
    return list(reversed(parts))


def fresh_segments(old, new):
    if old.get('track_id') != new.get('track_id'):
        raise UnsupportedMedia('live representation changed during the probe')
    previous = {}
    for seg in old['segments']:
        previous.setdefault(seg['url'], []).append(seg.get('byte_range'))
    fresh = []
    for seg in new['segments']:
        if seg['sequence'] <= old['segments'][-1]['sequence']:
            continue
        if seg['url'] in previous:
            span = seg.get('byte_range')
            if not span or any(not p or (span[0] < sum(p) and p[0] < sum(span)) for p in previous[seg['url']]):
                continue
        fresh.append(seg)
    return fresh


def check_segmented(media_url, text, audio_url, headers, cfg, started):
    dash = text.startswith('<')

    def tracks(body):
        locations = cfg.get('_manifest_urls', {})
        base = locations.get(media_url, media_url)
        if dash:
            try:
                return dash_probe.tracks(body, base, cfg)
            except UnsupportedMedia as exc:
                exc.diagnostic = cfg.get('_manifest_diagnostics', {}).get(media_url)
                raise
        video = media_segments(body, base)
        audio = None
        if audio_url:
            audio_text = manifest(audio_url, headers, cfg)
            audio = media_segments(audio_text, locations.get(audio_url, audio_url))
        return video, audio

    def uses_ranges(video, audio):
        return any(s.get('byte_range') or s.get('init_range') for t in (video, audio) if t for s in t['segments'])

    # Once a byte-range or DASH playlist is identified, ambiguous windows
    # and decoder limitations stay pending. HTTP/network errors remain distinct.
    guarded = dash or '#EXT-X-BYTERANGE' in text or 'BYTERANGE=' in text
    try:
        video, audio = tracks(text)
        initial_ranges = uses_ranges(video, audio)
        guarded = guarded or initial_ranges
        cfg = {**cfg, '_verify_segment_bytes': guarded}
        target = cfg.get('test_seconds', 12)
        chosen = recent_segments(video, target)
        chosen_audio = None
        if audio:
            chosen_audio = dash_probe.aligned_audio(chosen, audio['segments']) if dash else recent_segments(audio, target)
        sample = decode_sample(chosen, headers, cfg, chosen_audio)
        frames = list(sample['frame_inspection']['frames'])
        seen = [set(group) for group in sample.get('segment_hashes', ())]
        played, last_read = sample['played_seconds'], started
        for _ in range(6):
            window = max(video['target'], audio['target'] if audio else 0)
            wait = min(32, window * 1.15 + 1) - (time.monotonic() - last_read)
            if wait > 0:
                time.sleep(wait)
            next_video, next_audio = tracks(manifest(media_url, headers, cfg))
            last_read = time.monotonic()
            if uses_ranges(next_video, next_audio) != initial_ranges:
                raise UnsupportedMedia('HLS segment addressing changed during the probe')
            fresh = fresh_segments(video, next_video)
            if not fresh:
                raise ValueError('live manifest did not advance')
            fresh_audio = None
            if audio:
                fresh_audio = fresh_segments(audio, next_audio)
                if not fresh_audio:
                    raise ValueError('audio manifest did not advance')
                fresh_audio = dash_probe.aligned_audio(fresh[-1:], fresh_audio) if dash else fresh_audio[-1:]
            later = decode_sample(fresh[-1:], headers, cfg, fresh_audio)
            if guarded:
                if len(seen) != (2 if audio else 1) or not all(seen):
                    raise UnsupportedMedia('segment playback evidence is incomplete')
                for prior, observed in zip(seen, later['segment_hashes'], strict=True):
                    if not observed or not prior.isdisjoint(observed):
                        raise UnsupportedMedia('live playlist repeated media bytes')
                    prior.update(observed)
            frames.extend(later['frame_inspection']['frames'])
            played += later['played_seconds']
            if played >= target:
                break
            video, audio = next_video, next_audio
        else:
            raise ValueError('insufficient live sample across updates')
    except (VisualInspectionError, UnsupportedMedia):
        raise
    except (ValueError, KeyError, OverflowError) as exc:
        if guarded:
            raise UnsupportedMedia('DASH or byte-range playback incomplete: ' + str(exc)[:100]) from exc
        raise
    result = {'ok': True, 'reason': 'decoded live samples; manifest advancing; sampled frames checked',
              'pixels': sample['pixels'], 'played_seconds': round(played, 2),
              'elapsed': round(time.monotonic() - started, 2), 'download_seconds': sample['download_seconds'],
              'media_url': media_url, 'audio_url': audio_url, 'advanced': True,
              'visual_criteria': visual_signature(),
              'frame_inspection': {'state': 'no_known_placeholder', 'frames_checked': len(frames), 'frames': frames}}
    if guarded:
        result.update(transport='dash' if dash else 'hls_byte_range', identity_review_required=True)
    return result


def check_stream(item: dict, cfg: dict) -> dict:
    cfg = {**cfg, "_inspection_key": stream_key(item), "_inspection_counter": [0],
           "_manifest_urls": {}, "_manifest_diagnostics": {}}
    if cfg.get('_review_held_format'):
        cfg['_format_review_url'] = item['url']
    host = urlparse(item["url"]).hostname
    with LOCK:
        semaphore = HOST_LOCKS.setdefault(host, threading.Semaphore(cfg.get("per_host_workers", 2)))
    with semaphore:
        started = time.monotonic()
        inconclusive = False
        diagnostic = None
        try:
            if item.get('unsupported'):
                raise UnsupportedMedia('encrypted media requires an authorized player')
            headers = item.get('headers', {})
            try:
                media_url, text, audio_url = choose_media(item['url'], headers, cfg)
            except DirectMedia as exc:
                if (exc.diagnostic and exc.diagnostic['body_kind'] in DIRECT_REVIEW_ONLY
                        and exc.diagnostic.get('prefix_bytes', 0) >= 3 * 204):
                    kind = exc.diagnostic['body_kind']
                    raise UnsupportedMedia(f'HTTP response ({kind}) requires format or access review',
                                           diagnostic=exc.diagnostic) from exc
                try:
                    return check_direct(item, cfg)
                except (UnsupportedMedia, VisualInspectionError):
                    raise
                except ValueError as exc:
                    raise UnsupportedMedia(str(exc)) from exc
            return check_segmented(media_url, text, audio_url, headers, cfg, started)
        except VisualInspectionError as exc:
            blocked = exc.inspection.get('state') == 'blocked_frame'
            decoded = exc.inspection.get('evidence') != 'known_placeholder_manifest'
            return {'ok': False, 'reason': str(exc), 'technical_decode_ok': decoded, 'pixels': 0,
                    'inconclusive': not blocked, 'media_probe_version': MEDIA_PROBE_VERSION,
                    'elapsed': round(time.monotonic() - started, 2),
                    'visual_criteria': visual_signature(), 'frame_inspection': exc.inspection}
        except UnsupportedMedia as exc:
            reason, inconclusive, diagnostic = str(exc), True, exc.diagnostic
        except HTTPError as exc:
            inconclusive = exc.code in (401, 403, 407, 429, 451)
            reason = f'HTTP {exc.code}' + (' requires access or rate-limit review' if inconclusive else '')
            if inconclusive:
                diagnostic = describe_response(exc, None)
        except (URLError, TimeoutError, ConnectionError):
            reason = 'network timeout or unavailable'
        except ValueError as exc:
            reason = str(exc)[:160]
            inconclusive = reason in ('unsupported URL', 'local endpoint', 'non-public endpoint')
        except Exception as exc:
            reason, inconclusive = 'local checker could not finish: ' + type(exc).__name__, True
        result = {'ok': False, 'reason': reason[:160], 'elapsed': round(time.monotonic() - started, 2),
                  'pixels': 0, 'inconclusive': inconclusive, 'media_probe_version': MEDIA_PROBE_VERSION}
        if diagnostic:
            result['response_diagnostic'] = diagnostic
        return result


def discover_catalog(catalog: list[dict], cfg: dict, now: str) -> tuple[list[dict], dict]:
    """Discover identified feeds, including Russia's domestic national languages."""
    discovery = cfg.get("catalog_discovery", {})
    if not discovery.get("enabled"):
        return catalog, {"state": "disabled", "added": 0}
    snapshot_path = ROOT / "seed/catalog-discovery.json"
    excluded = Counter()
    candidates = []
    sources = list(dict.fromkeys([discovery["playlist_url"]] + discovery.get("additional_playlist_urls", [])))
    report = {"state": "fresh", "added": 0, "source": discovery["playlist_url"], "sources": sources}
    try:
        metadata = json.loads(fetch_bytes(discovery["metadata_url"], timeout=30,
                                          limit=20_000_000).decode("utf-8-sig"))
        if not isinstance(metadata, list):
            raise ValueError("invalid discovery catalog")
        by_id = {c["id"].casefold(): c for c in metadata if isinstance(c, dict) and c.get("id")}
        seen = set()
        for source in sources:
            text = fetch_bytes(source, timeout=30, limit=5_000_000).decode("utf-8-sig")
            for item in parse_m3u(text):
                identity = item["attrs"].get("tvg-id", "")
                cid = base_id(identity)
                meta = by_id.get(cid)
                if not meta:
                    excluded["unknown_id_or_nonmain_feed"] += 1
                    continue
                if cid in seen:
                    continue
                seen.add(cid)
                if meta.get("is_nsfw") or meta.get("closed") or meta.get("replaced_by"):
                    excluded["adult_closed_or_replaced"] += 1
                    continue
                candidates.append({**meta, "logo": item["attrs"].get("tvg-logo", ""),
                                   "catalog_source": source})
        # Save a small, bounded snapshot instead of the worldwide metadata database.
        if len(candidates) > discovery.get("max_candidate_channels", 1500):
            raise ValueError("unexpected discovery catalog growth")
        write_json(snapshot_path, {"fetched_utc": now, "source": discovery["playlist_url"], "sources": sources,
                                   "metadata_url": discovery["metadata_url"], "channels": candidates})
    except Exception as exc:
        report.update(state="failed", error=str(exc)[:160])
        snapshot = read_json(snapshot_path, {})
        try:
            age = (timestamp(now) - timestamp(snapshot["fetched_utc"])) / 3600
        except (KeyError, ValueError, TypeError):
            age = float("inf")
        if (snapshot.get("source") == discovery["playlist_url"]
                and snapshot.get("sources", [snapshot.get("source")]) == sources
                and snapshot.get("metadata_url") == discovery["metadata_url"]
                and 0 <= age <= cfg.get("source_fallback_hours", 72)):
            candidates = snapshot.get("channels", [])
            report["state"] = "snapshot"
        else:
            candidates = []
    known_ids = {c["id"].casefold() for c in catalog}
    known_names = {name_key(n) for c in catalog for n in [c["name"]] + c.get("aliases", []) if n}
    excluded_ids = {x.casefold() for x in discovery.get("excluded_ids", [])}
    excluded_ids.update(x.casefold() for x in cfg.get("channel_scope", {}).get("excluded_ids", []))
    groups = {"movies": "Кино и сериалы", "series": "Кино и сериалы", "kids": "Детские", "animation": "Развлекательные",
              "music": "Музыка", "news": "Новости", "sports": "Спорт", "documentary": "Познавательные",
              "science": "Познавательные", "education": "Познавательные", "cooking": "Кулинария",
              "nature": "Природа и животные", "wildlife": "Природа и животные",
              "travel": "Путешествия", "outdoor": "Путешествия", "auto": "Авто и техника",
              "culture": "Культура", "lifestyle": "Здоровье и образ жизни", "shop": "Телемагазины",
              "religious": "Религиозные", "entertainment": "Развлекательные", "comedy": "Развлекательные"}
    expanded = list(catalog)
    added = []
    for meta in sorted(candidates, key=lambda c: c["id"].casefold()):
        cid = meta["id"].casefold()
        if cid in known_ids:
            continue
        if cid in excluded_ids or meta.get("is_nsfw") or meta.get("closed") or meta.get("replaced_by"):
            excluded["excluded_channel"] += 1
            continue
        aliases = list(dict.fromkeys(clean(n) for n in [meta.get("name", "")] + meta.get("alt_names", []) if n))
        if not aliases or any(name_key(n) in known_names for n in aliases):
            excluded["name_collision"] += 1
            continue
        name = next((n for n in aliases[1:] if re.search(r"[А-Яа-яЁё]", n)), aliases[0])
        name = re.sub(r"\s+(?:SD|HD|FHD|UHD|4K|8K)$", "", name, flags=re.I).strip()
        if not name_key(name) or name_key(name) in known_names:
            excluded["name_collision"] += 1
            continue
        categories = meta.get("categories", [])
        group = next((groups[c] for c in categories if c in groups), "Общие")
        channel = {"id": meta["id"], "name": name, "group": group, "aliases": aliases,
                   "website": meta.get("website") or "", "logo": meta.get("logo") or "",
                   "country": meta.get("country"), "catalog_source": meta.get("catalog_source", discovery["playlist_url"]),
                   "identity_review_required": True}
        expanded.append(channel)
        added.append(channel["id"])
        known_ids.add(cid)
        known_names.update(name_key(n) for n in aliases + [name])
    report.update(added=len(added), added_ids=added, excluded=dict(excluded))
    return expanded, report


def load_sources(cfg: dict, catalog: list[dict] | None = None) -> tuple[list[dict], list[dict]]:
    records, reports = [], []
    for source in cfg["sources"]:
        url = source["url"] if isinstance(source, dict) else source
        seed = source.get("fallback") if isinstance(source, dict) else None
        try:
            if url.startswith(("https://", "http://")):
                data = fetch_bytes(url, timeout=25, limit=5_000_000).decode("utf-8-sig")
            else:
                path = (ROOT / url).resolve()
                if not path.is_relative_to(ROOT.resolve()):
                    raise ValueError("source outside project")
                data = path.read_text(encoding="utf-8-sig")
            if isinstance(source, dict) and source.get("format") == "iptv-org-streams":
                allowed = {c["id"] for c in (catalog if catalog is not None else read_json(ROOT / "channels.json", []))}
                lines = ["#EXTM3U"]
                for row in json.loads(data):
                    if row.get("channel") not in allowed:
                        continue
                    identity = row["channel"] + ("@" + row["feed"] if row.get("feed") else "")
                    labels = ''.join(' [' + clean(v) + ']' for v in row.get("labels", []))
                    lines.append(f'#EXTINF:-1 tvg-id="{clean(identity)}",{clean(row["title"])}{labels}')
                    if row.get("user_agent"):
                        lines.append('#EXTVLCOPT:http-user-agent=' + header_value(row["user_agent"]))
                    if row.get("referrer"):
                        lines.append('#EXTVLCOPT:http-referrer=' + header_value(row["referrer"]))
                    lines.append(row["url"])
                data = '\n'.join(lines) + '\n'
            items = parse_m3u(data)
            state = "fresh"
        except Exception as exc:
            items, state = [], "failed"
            if seed:
                snapshot = read_json(ROOT / seed, {})
                age = (time.time() - timestamp(snapshot["fetched_utc"])) / 3600 if snapshot else 1e6
                if age <= cfg.get("source_fallback_hours", 72):
                    items = parse_m3u(snapshot["m3u"])
                    state = "snapshot"
            reports.append({"source": url, "state": state, "records": len(items), "error": str(exc)[:120]})
        else:
            reports.append({"source": url, "state": state, "records": len(items)})
            if seed and items:
                write_json(ROOT / seed, {"source": url, "fetched_utc": utcnow(), "m3u": data})
        for item in items:
            if isinstance(source, dict):
                mapped_id = source.get("id_map", {}).get(item["attrs"].get("tvg-id", ""))
                if mapped_id:
                    item["attrs"]["tvg-id"] = mapped_id
            item["match_by_name"] = isinstance(source, dict) and source.get("match_by_name", False)
            item["source_priority"] = source.get("priority", 20) if isinstance(source, dict) else 0
            item["source"] = url
        excluded_urls = source.get("excluded_urls", []) if isinstance(source, dict) else []
        records.extend(item for item in items if item["url"] not in excluded_urls)
    return records, reports


def group_candidates(records: list[dict], catalog: list[dict], cfg: dict) -> tuple[dict, dict]:
    found = {c["id"].casefold(): [] for c in catalog}
    scope_excluded = {cid.casefold() for cid in cfg.get("channel_scope", {}).get("excluded_ids", [])}
    scope_excluded.update(cid.casefold() for cid in cfg.get("check_exclusions", {}).get("channel_ids", []))
    quality = cfg.get("candidate_quality", {})
    aliases = {a.casefold(): b.casefold() for a, b in quality.get("id_aliases", {}).items()}
    rejected_urls = set(quality.get("rejected_urls", {}))
    by_name = {}
    for channel in catalog:
        for name in [channel["name"]] + channel.get("aliases", []):
            key = name_key(name)
            if key in by_name and by_name[key] != channel["id"].casefold():
                by_name[key] = None  # An ambiguous name must never silently merge channels.
            else:
                by_name[key] = channel["id"].casefold()
    excluded = Counter()
    tagged_geo = {i["url"] for i in records if "[geo-blocked]" in i["name"].casefold()}
    tagged_part_time = {i["url"] for i in records if "[not 24/7]" in i["name"].casefold()}
    seen = set()
    for item in records:
        if item["url"] in rejected_urls:
            excluded["rejected_placeholder_endpoint"] += 1
            continue
        if item.get("unsupported"):
            excluded["drm_or_unsupported"] += 1
            continue
        if cfg.get("skip_tagged_geo_blocked", True) and item["url"] in tagged_geo:
            excluded["geo_blocked"] += 1
            continue
        if cfg.get("skip_tagged_not_24_7", True) and item["url"] in tagged_part_time:
            excluded["not_24_7"] += 1
            continue
        identity = item["attrs"].get("tvg-id", "")
        if identity and base_id(identity) in scope_excluded:
            excluded["outside_playlist_scope"] += 1
            continue
        channel_id = base_id(identity) if identity else by_name.get(name_key(item["name"]))
        channel_id = aliases.get(channel_id, channel_id)
        if channel_id in scope_excluded:
            excluded["excluded_canonical_identity"] += 1
            continue
        if channel_id not in found and item.get("match_by_name") and "@" not in identity:
            channel_id = by_name.get(name_key(item["name"]))
        if channel_id not in found:
            excluded["outside_catalog_or_nonmain_feed"] += 1
            continue
        key = (channel_id, stream_key(item))
        if key in seen:
            excluded["duplicate_candidate"] += 1
            continue
        seen.add(key)
        found[channel_id].append(item)
    return found, dict(excluded)


def candidate_review_reason(channel, item, history, cfg, now, conflicts=()):
    """Playback, identity and language are separate evidence, bound to a request.

    A successful decoder or a metadata website never creates an identity approval.
    In particular, PC evidence protects a request from pruning, not from this gate.
    """
    quality = cfg.get("candidate_quality", {})
    if not quality.get("enabled"):
        return None
    key = stream_key(item)
    live_review = history.get('live_broadcast_review_required') or history.get('last_result', {}).get('live_broadcast_review_required')
    new_request = bool(channel.get("identity_review_required") or item.get("identity_review_required")
                       or history.get('identity_review_required') or history.get('last_result', {}).get('identity_review_required')
                       or live_review or key in quality.get("review_required_request_keys", ()))
    required = new_request or key in conflicts
    if not required:
        return None
    valid = False
    for review in quality.get("identity_reviews", []):
        if (review.get("channel_id", "").casefold() != channel["id"].casefold()
                or review.get("stream_key") != key):
            continue
        try:
            dated = 0 < timestamp(review.get("reviewed_utc", "")) <= timestamp(now)
        except (ValueError, TypeError, AttributeError, OverflowError):
            dated = False
        # A Russian domestic channel may use a national language. This is an
        # explicit audiovisual review, not an inference from a .ru URL or name.
        domestic_audio = bool(quality.get("allow_domestic_languages")
                              and channel.get("country") == "RU"
                              and review.get("domestic_channel_confirmed") is True
                              and review.get("domestic_language_audio") is True
                              and isinstance(review.get("audio_language"), str)
                              and review["audio_language"].strip())
        valid = bool(dated and review.get("reviewer") and review.get("evidence")
                     and review.get("environment") in ("ru-vps", "pc", "local-network")
                     and review.get("identity_matches") is True
                     and (review.get("russian_audio") is True or domestic_audio)
                     and review.get("no_placeholder") is True)
        if live_review:
            valid = valid and review.get('live_broadcast_confirmed') is True
        if valid:
            break
    if not valid:
        return "conflicting_channel_identity" if key in conflicts else "identity_and_language_review_required"
    if new_request and quality.get("require_stable", True) and not history.get("stable"):
        return "independent_stability_history_required"
    return None


def prune_unreviewed_candidates(path, catalog, history, cfg, now, conflicts):
    """A retained automatic playlist must not bypass the new quality gate."""
    if not cfg.get("candidate_quality", {}).get("enabled") or not path.exists():
        return 0
    channels = {c["id"].casefold(): c for c in catalog}
    quality = cfg["candidate_quality"]
    retired = {x.casefold() for x in quality.get("id_aliases", {})}
    rejected = set(quality.get("rejected_urls", {}))
    kept, removed = [], 0
    for block in re.split(r"(?m)(?=^#EXTINF:)", path.read_text(encoding="utf-8")):
        items = parse_m3u("#EXTM3U\n" + block) if block.startswith("#EXTINF:") else []
        if items:
            item = items[0]
            cid = base_id(item["attrs"].get("tvg-id", ""))
            channel = channels.get(cid)
            if (item["url"] in rejected or cid in retired or channel is None
                    or candidate_review_reason(channel, item, history.get(stream_key(item), {}), cfg, now, conflicts)):
                removed += 1
                continue
        kept.append(block)
    if removed:
        atomic_write(path, "".join(kept))
    return removed


def frozen_campaign_items(config):
    queues = ([config["frozen_queue"]] if config.get("frozen_queue") else [])
    queues += config.get("additional_frozen_queues", [])
    items = []
    for frozen in queues:
        name = frozen.get("path", "")
        path = (VALIDATION_ROOT / name).resolve()
        if not name or not path.is_relative_to(VALIDATION_ROOT.resolve()):
            raise ValueError("invalid frozen campaign queue path")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != frozen.get("sha256"):
            raise ValueError("frozen campaign queue hash mismatch")
        part = parse_m3u(data.decode("utf-8-sig"))
        if len({stream_key(i) for i in part}) != frozen.get("request_count"):
            raise ValueError("frozen campaign queue request count mismatch")
        items.extend(part)
    existing = {stream_key(i) for i in items}
    items.extend(archive_items(VALIDATION_ROOT, config.get('frozen_research_archives', []),
                               existing, stream_key, validate_url))
    if "frozen_union_request_count" in config and len({stream_key(i) for i in items}) != config["frozen_union_request_count"]:
        raise ValueError("frozen campaign queue union count mismatch")
    return items


def observation(old: dict, result: dict, now: str, cfg: dict) -> dict:
    checks = list(old.get("checks", []))
    # v2 boolean histories have no observation times; do not inflate v3 confidence.
    checks = [c for c in checks if isinstance(c, dict) and "at" in c]
    cutoff = timestamp(now) - cfg.get("history_days", 14) * 86400
    checks = [c for c in checks if timestamp(c["at"]) >= cutoff]
    criteria = visual_signature()
    entry = {"at": now, "ok": bool(result["ok"]),
             "visual_criteria": result.get("visual_criteria") if
             result.get("frame_inspection", {}).get("state") in ("blocked_frame", "no_known_placeholder") else None}
    if checks and timestamp(now) - timestamp(checks[-1]["at"]) < cfg.get("sample_spacing_hours", 2) * 3600:
        # Repeating a command within minutes does not create days of reliability.
        entry["at"] = checks[-1]["at"]
        # A quick retry must not erase a failure already seen in this interval.
        entry["ok"] = bool(checks[-1]["ok"] and entry["ok"])
        if checks[-1].get("visual_criteria") != entry["visual_criteria"]:
            entry["visual_criteria"] = None
        checks[-1] = entry
    else:
        checks.append(entry)
    checks = checks[-cfg.get("history_size", 56):]
    rate = sum(c["ok"] for c in checks) / len(checks)
    span = (timestamp(now) - timestamp(checks[0]["at"])) / 3600
    visual_checks = [c for c in checks if c.get("visual_criteria") == criteria]
    visual_span = ((timestamp(now) - timestamp(visual_checks[0]["at"])) / 3600) if visual_checks else 0
    stable = (result["ok"] and len(checks) >= cfg.get("stable_min_samples", 8)
              and span >= cfg.get("stable_min_hours", 42)
              and len(visual_checks) >= cfg.get("stable_min_samples", 8)
              and visual_span >= cfg.get("stable_min_hours", 42)
              and rate >= cfg.get("minimum_success_rate", .9))
    updated = {"checks": checks, "last_checked": now, "last_result": result,
            "samples": len(checks), "success_rate": round(rate, 4),
            "observation_hours": round(span, 2), "stable": bool(stable),
            "visual_samples": len(visual_checks), "visual_observation_hours": round(visual_span, 2)}
    for flag in ('identity_review_required', 'live_broadcast_review_required'):
        if result.get(flag) or old.get(flag) or old.get('last_result', {}).get(flag):
            updated[flag] = True
    return updated


def select_candidates(items: list[dict], old: dict, previous: str | None, cfg: dict, now: str) -> list[dict]:
    limit = cfg.get("max_variants_per_channel", 4)
    def rank(item):
        h = old.get(stream_key(item), {})
        healthy = h.get("last_result", {}).get("ok", False)
        return (stream_key(item) == previous, healthy, h.get("success_rate", 0),
                -item.get("source_priority", 20),
                item["url"].startswith("https://"))
    ordered = sorted(items, key=rank, reverse=True)
    if len(ordered) <= limit:
        return ordered
    # Reserve discovery capacity even when all old candidates used to be healthy.
    keep = ordered[:max(1, limit - 1)]
    rotation = ordered[len(keep):]
    rotation.sort(key=lambda i: (old.get(stream_key(i), {}).get("last_checked", ""), stream_key(i)))
    return keep + rotation[:limit - len(keep)]


def allowed_channel_ids(cfg: dict) -> set[str] | None:
    """A reviewed scope is explicit; source refreshes cannot silently widen it."""
    scope = cfg.get("channel_scope")
    if scope is None:
        return None
    if not isinstance(scope, dict) or scope.get("mode") != "reviewed-allowlist":
        raise ValueError("invalid channel scope")
    ids = scope.get("allowed_ids")
    if not isinstance(ids, list) or not ids or any(not isinstance(cid, str) or not cid.strip() for cid in ids):
        raise ValueError("channel scope requires a nonempty list of reviewed IDs")
    return {cid.casefold() for cid in ids}


def apply_channel_scope(catalog: list[dict], cfg: dict) -> list[dict]:
    allowed = allowed_channel_ids(cfg)
    return list(catalog) if allowed is None else [c for c in catalog if c["id"].casefold() in allowed]


def apply_channel_groups(catalog: list[dict]) -> list[dict]:
    """Reviewed channel identity overrides unreliable source-list categories."""
    rules = read_json(ROOT / "channel-groups.json", {})
    overrides = {cid.casefold(): group for cid, group in rules.get("groups", {}).items()}
    legacy = {"Региональные и общие": "Общие", "Кино": "Кино и сериалы", "Сериалы": "Кино и сериалы",
              "Авто": "Авто и техника", "Образ жизни": "Здоровье и образ жизни"}
    return [{**c, "group": overrides.get(c["id"].casefold(),
             legacy.get(c.get("group", ""), c.get("group") or "Общие"))} for c in catalog]


def render_m3u(pairs: list[tuple[dict, dict]], cfg: dict, *, unverified=False) -> str:
    allowed = allowed_channel_ids(cfg)
    if allowed is not None:
        pairs = [(channel, item) for channel, item in pairs if channel["id"].casefold() in allowed]
    title = "SV IPTV — проверка GitHub" if cfg.get("publication_mode") == "reviewed-local" else "SV IPTV"
    header = f'#EXTM3U x-playlist-name="{title}"'
    if cfg.get("epg_url"):
        header += f' x-tvg-url="{clean(cfg["epg_url"])}"'
    lines = [header]
    if unverified:
        lines.append("# UNVERIFIED CANDIDATES: not a tested or stable playlist")
    rules = read_json(ROOT / "channel-groups.json", {})
    order = {group: index for index, group in enumerate(rules.get("group_order", []))}
    pairs = list(zip(apply_channel_groups([c for c, _ in pairs]), [i for _, i in pairs]))
    # Keep the familiar federal order; group all other channels and sort their names.
    if order:
        pairs.sort(key=lambda p: (order.get(p[0]["group"], len(order)),
                   "" if p[0]["group"] == "Федеральные" else name_key(p[0]["name"])))
    for channel, item in pairs:
        attrs = f'tvg-id="{clean(channel["id"])}" tvg-name="{clean(channel["name"])}" group-title="{clean(channel["group"])}"'
        if channel.get("logo"):
            attrs += f' tvg-logo="{clean(channel["logo"])}"'
        for key, value in item.get("headers", {}).items():
            attrs += f' {"http-user-agent" if key == "User-Agent" else "http-referrer"}="{clean(value)}"'
        lines.append(f'#EXTINF:-1 {attrs},{clean(channel["name"])}')
        for key, value in item.get("headers", {}).items():
            lines.append(f'#EXTVLCOPT:{"http-user-agent" if key == "User-Agent" else "http-referrer"}={clean(value)}')
        lines.append(item["url"])
    return "\r\n".join(lines) + "\r\n"


def prune_confirmed_placeholders(path: Path, results: dict) -> int:
    """A count guard must not preserve an exact URL observed serving a slate."""
    rejected = {key for key, r in results.items() if r.get("frame_inspection", {}).get("state") == "blocked_frame"}
    if not rejected or not path.exists():
        return 0
    blocks = re.split(r"(?m)(?=^#EXTINF:)", path.read_text(encoding="utf-8"))
    kept, removed = [], 0
    for block in blocks:
        entries = parse_m3u("#EXTM3U\n" + block) if block.startswith("#EXTINF:") else []
        if entries and stream_key(entries[0]) in rejected:
            removed += 1
        else:
            kept.append(block)
    if removed:
        atomic_write(path, "".join(kept))
    return removed


def build(cfg: dict, *, tester=check_stream, now: str | None = None, inventory=False) -> dict:
    now = now or utcnow()
    if cfg.get("candidate_quality", {}).get("enabled"):
        # Wide intakes contain tens of thousands of request-bound reviews.
        # Use constant-time membership without mutating the saved config.
        cfg = {**cfg, "candidate_quality": {**cfg["candidate_quality"],
            "review_required_request_keys": set(cfg["candidate_quality"].get("review_required_request_keys", ()))}}
    campaign_options = cfg.get("expansion_campaign", {})
    if campaign_options.get("enabled") and cfg.get("check_environment") in campaign_options.get("environments", ["ru-vps"]):
        cfg = {**cfg, "skip_tagged_not_24_7": not campaign_options.get("include_part_time", True)}
    mode = cfg.get("publication_mode", "automatic")
    if mode not in ("automatic", "reviewed-local"):
        raise ValueError("unknown publication mode")
    playlist_path = "cloud.m3u" if mode == "reviewed-local" else "tv.m3u"
    catalog = read_json(ROOT / "channels.json", [])
    base_catalog_count = len(catalog)
    catalog, discovery_report = discover_catalog(catalog, cfg, now)
    discovered_catalog_count = len(catalog)
    catalog = apply_channel_scope(catalog, cfg)
    discovery_report["excluded_by_playlist_scope"] = discovered_catalog_count - len(catalog)
    catalog = apply_channel_groups(catalog)
    ids = [c["id"].casefold() for c in catalog]
    names = [name_key(c["name"]) for c in catalog]
    if not catalog or len(set(ids)) != len(ids) or len(set(names)) != len(names):
        raise ValueError("empty catalog or duplicate channel IDs/names")
    records, source_reports = load_sources(cfg, catalog)
    found, excluded = group_candidates(records, catalog, cfg)
    identities = {}
    for cid, items in found.items():
        for item in items:
            identities.setdefault(stream_key(item), set()).add(cid)
    identity_conflicts = {key for key, cids in identities.items() if len(cids) > 1}
    if inventory:
        pairs, used = [], set()
        for channel in catalog:
            item = next((i for i in found[channel["id"].casefold()] if i["url"] not in used), None)
            if item:
                pairs.append((channel, item))
                used.add(item["url"])
        atomic_write(ROOT / "candidates-unverified.m3u", render_m3u(pairs, cfg, unverified=True))
        report = {"generated_utc": now, "unverified_channels": len(pairs), "candidate_streams": sum(map(len, found.values())),
                  "catalog_channels": len(catalog), "base_catalog_channels": base_catalog_count,
                  "catalog_discovery": discovery_report, "source_reports": source_reports, "excluded": excluded}
        write_json(ROOT / "inventory.json", report)
        print(json.dumps(report, ensure_ascii=False), flush=True)
        return report
    if tester is check_stream and (not shutil.which("ffmpeg") or not shutil.which("ffprobe")):
        raise RuntimeError("Install ffmpeg and ffprobe before checking streams")
    historic = read_json(ROOT / "history.json", {"streams": {}, "last_selected": {}})
    old, previous = historic.get("streams", {}), historic.get("last_selected", {})
    campaign = None
    campaign_cfg = cfg.get("expansion_campaign", {})
    if campaign_cfg.get("enabled") and cfg.get("check_environment") in campaign_cfg.get("environments", ["ru-vps"]):
        evidence_name = campaign_cfg.get("evidence_file", "")
        evidence_path = (VALIDATION_ROOT / evidence_name).resolve()
        if not evidence_name or not evidence_path.is_relative_to(VALIDATION_ROOT.resolve()):
            raise ValueError("invalid campaign evidence path")
        evidence = read_json(evidence_path, {})
        if evidence.get("campaign_id") != campaign_cfg.get("id"):
            raise ValueError("campaign evidence is missing or mismatched")
        frozen_items = frozen_campaign_items(campaign_cfg)
        if cfg.get("candidate_quality", {}).get("enabled"):
            cfg["candidate_quality"]["review_required_request_keys"].update(
                stream_key(i) for i in frozen_items if i.get("identity_review_required"))
        campaign = Campaign({**campaign_cfg, "environment": cfg["check_environment"]},
                            historic.get("expansion_campaign", {}), found, old, evidence, stream_key, now,
                            verification_items=frozen_items)
        chosen = {cid: campaign.choose(items, old, previous.get(cid), cfg, select_candidates)
                  for cid, items in found.items()}
    else:
        chosen = {cid: select_candidates(items, old, previous.get(cid), cfg, now) for cid, items in found.items()}
    all_items = {stream_key(i): i for items in chosen.values() for i in items}
    if campaign:
        all_items.update((stream_key(i), i) for i in campaign.verification_only_due())
    scheduled_requests = len(all_items)
    batch_partial = False
    if campaign:
        all_items = campaign.batch(all_items)
        batch_partial = len(all_items) < scheduled_requests
        chosen = {cid: [i for i in items if stream_key(i) in all_items] for cid, items in chosen.items()}
    print(f'Testing {len(all_items)} streams for {sum(bool(v) for v in chosen.values())} channels', flush=True)
    if campaign:
        summary = campaign.report()
        print(f'Campaign {campaign_cfg["id"]}: {summary["frozen_queue_requests"]} frozen requests; '
              f'{summary["request_categories"]["pending"]} pending; '
              f'{summary["completed_frozen_queue_passes"]} complete independent frozen passes', flush=True)
    results = {}
    signature_options = {"checker": CHECKER_VERSION, "media_probe_version": MEDIA_PROBE_VERSION, "visual_criteria": visual_signature(),
        "environment": cfg.get("check_environment"), "campaign": campaign_cfg.get("id") if campaign else None,
        **{k: cfg.get(k) for k in
        ("test_seconds", "preferred_max_height", "preferred_max_bitrate", "network_timeout_seconds",
         "max_download_duration_ratio", "decode_timeout_seconds")}}
    if campaign and campaign.sweep_enabled:
        signature_options['frozen_retry_round'] = [campaign.state['frozen_retry_policy'], campaign.batch_phase]
    signature = hashlib.sha256(json.dumps({**signature_options, 'queue': sorted(all_items)}, sort_keys=True).encode()).hexdigest()
    criteria_signature = hashlib.sha256(json.dumps(signature_options, sort_keys=True).encode()).hexdigest()
    if tester is check_stream and cfg.get("resume_checks"):
        checkpoint = read_json(ROOT / "probe-progress.json", {})
        compatible = checkpoint.get('signature') == signature or checkpoint.get('criteria_signature') == criteria_signature
        if checkpoint and checkpoint.get('signature') != signature and not checkpoint.get('completed'):
            previous_signature = checkpoint.get('signature', '')
            if re.fullmatch(r'[0-9a-f]{64}', previous_signature):
                archive = ROOT / 'checkpoints' / (previous_signature + '.json')
                if not archive.exists():
                    write_json(archive, checkpoint)
                print('Earlier unfinished checkpoint preserved in checkpoints/; no synthetic samples imported', flush=True)
        if compatible and not checkpoint.get("completed"):
            for key, result in checkpoint.get("results", {}).items():
                if (campaign and key in campaign.scheduled_format_reviews
                        and result.get('format_review_version') != MEDIA_PROBE_VERSION):
                    continue
                if result.get("reason") in ("insufficient live sample", "separate audio rendition: not supported by this checker"):
                    continue  # Compatible extension: retry formats older checks could not test.
                if result.get("ok") and result.get("played_seconds", 0) < cfg.get("test_seconds", 12):
                    continue
                age_limit = 48 * 3600 if campaign else 3600
                if (key in all_items and result.get("checked_utc")
                        and 0 <= time.time() - timestamp(result["checked_utc"]) < age_limit
                        and (not campaign or key not in campaign.scheduled_sweep
                             or campaign.sweep_due(key, timestamp(result["checked_utc"])))):
                    results[key] = result
            print(f'Resumed {len(results)} recent probe results', flush=True)
    by_host = {}
    for key, item in all_items.items():
        if key not in results:
            by_host.setdefault(urlparse(item["url"]).hostname, deque()).append((key, item))
    queue = []
    while any(by_host.values()):
        for bucket in by_host.values():
            if bucket:
                queue.append(bucket.popleft())
    last_checkpoint = time.monotonic()
    with ThreadPoolExecutor(max_workers=max(1, min(cfg.get("workers", 8), 16))) as pool:
        check_cfg = {**cfg, "_inspection_dir": str(ROOT / "review-frames")}
        review_keys = campaign.scheduled_format_reviews if campaign else set()
        review_cfg = {**check_cfg, '_review_held_format': True, '_format_source_dir': str(ROOT / 'format-review-sources')}
        futures = {pool.submit(tester, item, review_cfg if key in review_keys else check_cfg): key for key, item in queue}
        for f in as_completed(futures):
            key = futures[f]
            try:
                results[key] = f.result()
            except Exception as exc:
                results[key] = {"ok": False, "reason": "local checker could not finish: " + type(exc).__name__,
                                "inconclusive": True, "media_probe_version": MEDIA_PROBE_VERSION, "pixels": 0}
            results[key]["checked_utc"] = utcnow() if tester is check_stream else now
            if key in review_keys:
                results[key]['format_review_version'] = MEDIA_PROBE_VERSION
            if tester is check_stream and (time.monotonic() - last_checkpoint >= 60 or len(results) == len(all_items)):
                write_json(ROOT / "probe-progress.json", {"signature": signature, "criteria_signature": criteria_signature,
                    "started_utc": now, "updated_utc": utcnow(), "queue_requests": len(all_items),
                    "frozen_requests": len(campaign.verification_keys) if campaign else None, "results": results})
                last_checkpoint = time.monotonic()
            if len(results) % 25 == 0 or len(results) == len(all_items):
                print(f'Checked {len(results)}/{len(all_items)}; passed {sum(bool(r["ok"]) for r in results.values())}', flush=True)
    updated = {k: v for k, v in old.items() if k in all_items or (campaign and k in campaign.items) or
               (v.get("last_checked") and timestamp(now) - timestamp(v["last_checked"]) < cfg.get("history_days", 14) * 86400)}
    for key, result in results.items():
        at = result.get("checked_utc", now)
        prior = old.get(key, {})
        prior_review = prior.get('last_inconclusive')
        prior_review_at = prior_review.get('at') if isinstance(prior_review, dict) else prior_review
        if any(t and timestamp(t) >= timestamp(at) for t in (prior.get('last_checked'), prior_review_at)):
            updated[key] = prior
        elif result.get('inconclusive'):
            updated[key] = {**prior, 'last_inconclusive': {'at': at, 'reason': result.get('reason', 'format review required')}}
        else:
            updated[key] = observation(old.get(key, {}), result, at, cfg)
    if campaign:
        campaign.record(results)
        if campaign_cfg.get("compact_research_history"):
            # Campaign requests retain every counted trial, success, spacing
            # anchor and weekly-recheck counter. Unidentified research entries
            # have no publication rating; do not duplicate their decoder detail
            # into rated stream history. Never discard pre-existing or PC data.
            for key in campaign.verification_keys - campaign.eligible_keys:
                if key not in old and key not in campaign.pc:
                    updated.pop(key, None)
    pairs, selected, unavailable, backups, used_urls, used_media = [], [], [], {}, set(), set()
    held_candidates = []
    next_previous = {}
    for channel in catalog:
        cid = channel["id"].casefold()
        eligible = []
        held = []
        technical_passed = 0
        for item in chosen[cid]:
            key = stream_key(item)
            h, result = updated[key], results[key]
            if not result["ok"]:
                continue
            technical_passed += 1
            review_reason = candidate_review_reason(channel, item, h, cfg, now, identity_conflicts)
            if review_reason:
                held.append({"stream_key": key, "reason": review_reason,
                             "technically_stable": bool(h.get("stable"))})
                continue
            if campaign and not campaign.publishable(key):
                continue
            if h["samples"] >= cfg.get("minimum_samples_for_rating", 4) and h["success_rate"] < cfg.get("minimum_success_rate", .9):
                continue
            eligible.append(item)
        if held:
            held_candidates.append({"id": channel["id"], "channel": channel["name"],
                                    "candidate_kind": channel.get("candidate_kind", "unclassified"),
                                    "technical_streams_passed": technical_passed, "held_streams": held})
        def ranking(i):
            h, r = updated[stream_key(i)], results[stream_key(i)]
            return (h["stable"], h["success_rate"], stream_key(i) == previous.get(cid),
                    -r.get("download_seconds", 100), min(r.get("pixels", 0), 1280 * 720))
        eligible.sort(key=ranking, reverse=True)
        winner = next((i for i in eligible if i["url"] not in used_urls and
                       results[stream_key(i)].get("media_url", i["url"]) not in used_media), None)
        if winner is None:
            unavailable.append({"id": channel["id"], "channel": channel["name"],
                                "reason": "quality review pending" if held else "no eligible unique stream",
                                "candidates": len(chosen[cid])})
            continue
        key, h = stream_key(winner), updated[stream_key(winner)]
        # Keep the stable entry URL. A CDN rendition discovered inside a master
        # can carry an expiring signature; the player should refresh it itself.
        playable = winner
        used_urls.add(winner["url"])
        used_media.add(results[key].get("media_url", winner["url"]))
        pairs.append((channel, playable))
        next_previous[cid] = key
        selected.append({"id": channel["id"], "channel": channel["name"], "group": channel["group"],
                         "url": playable["url"], "source_url": winner["url"], "ok_last_check": True,
                         "rating": "observed_stable" if h["stable"] else "probation",
                         "success_rate": h["success_rate"], "samples": h["samples"],
                         "observation_hours": h["observation_hours"], "test": results[key],
                         "alternatives_passed": len(eligible) - 1})
        backups[channel["id"]] = [{"url": i["url"],
                                    "headers": i.get("headers", {}), "success_rate": updated[stream_key(i)]["success_rate"]}
                                   for i in eligible if stream_key(i) != key]
    old_status = read_json(ROOT / "status.json", {})
    prior_count = old_status.get("last_published_count", old_status.get("channels_published", 0))
    minimum = cfg.get("minimum_channels", 100)
    guard = None
    if batch_partial:
        guard = "partial campaign batch; previous playlist retained"
    elif len(pairs) < minimum:
        guard = f"only {len(pairs)} passed unique channels; minimum is {minimum}"
    elif prior_count and len(pairs) < prior_count * cfg.get("minimum_retained_fraction", .75):
        guard = "large simultaneous loss; previous playlist retained"
    fresh_count = sum(r["state"] == "fresh" and r["source"].startswith("http") for r in source_reports)
    if not fresh_count and cfg.get("require_fresh_remote_source", True):
        guard = "all remote catalogs unavailable; previous playlist retained"
    finished = utcnow() if tester is check_stream else now
    pruned = prune_confirmed_placeholders(ROOT / playlist_path, results) if guard else 0
    quality_pruned = prune_unreviewed_candidates(ROOT / playlist_path, catalog, updated, cfg,
                                                finished, identity_conflicts) if guard else 0
    if quality_pruned:
        prior_count = len(parse_m3u((ROOT / playlist_path).read_text(encoding="utf-8")))
        guard += f"; removed {quality_pruned} entries lacking quality approval"
    if pruned:
        prior_count = len(parse_m3u((ROOT / playlist_path).read_text(encoding="utf-8")))
        guard += f"; removed {pruned} confirmed placeholder streams from retained playlist"
        rejected = {k for k,r in results.items() if r.get("frame_inspection", {}).get("state") == "blocked_frame"}
        previous = {cid: key for cid,key in previous.items() if key not in rejected}
        saved_backups = read_json(ROOT / "backups.json", {})
        if "channels" in saved_backups:
            saved_backups["channels"] = {cid: [e for e in entries if stream_key(e) not in rejected]
                                         for cid,entries in saved_backups["channels"].items()}
            write_json(ROOT / "backups.json", saved_backups)
    if guard and cfg.get("candidate_quality", {}).get("enabled"):
        # A retained playlist and its backup list obey the same admission gate.
        path = ROOT / playlist_path
        retained_keys = {stream_key(i) for i in parse_m3u(path.read_text(encoding="utf-8"))} if path.exists() else set()
        previous = {cid: key for cid, key in previous.items() if key in retained_keys}
        channels_by_id = {c["id"].casefold(): c for c in catalog}
        rejected_urls = set(cfg["candidate_quality"].get("rejected_urls", {}))
        saved_backups = read_json(ROOT / "backups.json", {})
        if "channels" in saved_backups:
            saved_backups["channels"] = {cid: [e for e in entries if e["url"] not in rejected_urls
                and not candidate_review_reason(channels_by_id[cid.casefold()], e,
                    updated.get(stream_key(e), {}), cfg, finished, identity_conflicts)]
                for cid, entries in saved_backups["channels"].items() if cid.casefold() in channels_by_id}
            write_json(ROOT / "backups.json", saved_backups)
    report = {"version": CHECKER_VERSION, "media_probe_version": MEDIA_PROBE_VERSION, "started_utc": now, "checked_utc": finished,
              "candidate_quality": {"policy_version": cfg.get("candidate_quality", {}).get("policy_version", 1), "enabled": bool(cfg.get("candidate_quality", {}).get("enabled")),
                  "review_required_request_count": len(cfg.get("candidate_quality", {}).get("review_required_request_keys", ())),
                  "identity_conflict_requests": len(identity_conflicts),
                  "held_channels": len(held_candidates), "held": held_candidates,
                  "retained_playlist_entries_removed": quality_pruned,
                  "decoder_success_is_identity_approval": False},
              "visual_criteria": visual_signature(),
              "retained_playlist_placeholders_removed": pruned,
              "known_placeholder_streams": sum(r.get("frame_inspection", {}).get("state") == "blocked_frame" for r in results.values()),
              "visually_checked_streams": sum(r.get("visual_criteria") == visual_signature() and
                  r.get("frame_inspection", {}).get("evidence") != "known_placeholder_manifest" and
                  r.get("frame_inspection", {}).get("state") in ("blocked_frame", "no_known_placeholder") for r in results.values()),
              "check_environment": cfg.get("check_environment", "github-actions" if os.environ.get("GITHUB_ACTIONS") == "true" else "local-default"),
              "catalog_channels": len(catalog), "base_catalog_channels": base_catalog_count,
              "catalog_discovery": discovery_report,
              "publication": "blocked" if guard else "published",
              "published_playlist": playlist_path,
              "publication_reason": guard, "minimum_channels": minimum,
              "candidate_streams_tested": len(results), "streams_passed": sum(bool(r["ok"]) for r in results.values()),
              "inconclusive_requests_this_batch": sum(bool(r.get('inconclusive')) for r in results.values()),
              "scheduled_requests_before_batch": scheduled_requests, "partial_campaign_batch": batch_partial,
              "unique_channels_passed": len(pairs), "stable_channels": sum(x["rating"] == "observed_stable" for x in selected),
              "probation_channels": sum(x["rating"] == "probation" for x in selected),
              "last_published_count": prior_count if guard else len(pairs),
              "last_published_utc": old_status.get("last_published_utc") if guard and not (pruned or quality_pruned) else finished,
              "source_reports": source_reports, "excluded": excluded,
              "failure_reasons": dict(Counter(r["reason"] for r in results.values() if not r["ok"])),
              "selected": selected, "unavailable": unavailable}
    if campaign:
        report["expansion_campaign"] = campaign.report()
    if mode == "reviewed-local":
        home = read_json(ROOT / "home-review.json", {})
        report["reviewed_local_playlist"] = {k: v for k, v in home.items()
            if k not in ("channel_ids", "stability_rules", "source_archive_sha256")}
    # Always save failed observations. Otherwise a bad day would disappear from ratings.
    next_history = {"version": 3, "streams": updated,
                    "last_selected": previous if guard else next_previous}
    if campaign:
        next_history["expansion_campaign"] = campaign.state
    elif historic.get("expansion_campaign"):
        next_history["expansion_campaign"] = historic["expansion_campaign"]
    if campaign_cfg.get("compact_research_history") and campaign:
        compact_failed_history(next_history["streams"], campaign)
        next_history["history_storage"] = {"format": "compact-research-v1",
            "all_counted_trials_in": "expansion_campaign.requests",
            "quarantined_failure_dates_retained": True,
            "pc_and_previous_success_history_preserved": True}
        atomic_write(ROOT / "history.json", json.dumps(next_history, ensure_ascii=False, separators=(",", ":")) + "\n")
    else:
        write_json(ROOT / "history.json", next_history)
    if not guard:
        atomic_write(ROOT / playlist_path, render_m3u(pairs, cfg))
        write_json(ROOT / "backups.json", {"checked_utc": finished, "channels": backups})
    write_json(ROOT / "status.json", report)
    if tester is check_stream:
        # A finished pass is never reused as the next independent observation.
        write_json(ROOT / "probe-progress.json", {"signature": signature, "criteria_signature": criteria_signature, "started_utc": now,
                   "completed": True, "completed_utc": finished, "results": {}})
    print(f'{report["publication"].upper()}: {len(pairs)} unique channels; {report["stable_channels"]} with accumulated history', flush=True)
    return report


def prepare_local_workspace(cfg: dict) -> tuple[Path, dict]:
    """Keep home-network measurements independent of GitHub history and publication."""
    output = ROOT / "local-check"
    output.mkdir(exist_ok=True)
    for name in ("channels.json", "custom.m3u", "channel-groups.json"):
        source = ROOT / name
        if source.exists():
            atomic_write(output / name, source.read_text(encoding="utf-8"))
    # Seed files contain source catalogs only, never cloud check history or results.
    for source in (ROOT / "seed").glob("*.json"):
        target = output / "seed" / source.name
        if not target.exists():
            atomic_write(target, source.read_text(encoding="utf-8"))
    local_cfg = dict(cfg)
    local_cfg.update(skip_tagged_geo_blocked=False, check_environment="local-network",
                     publication_mode="automatic",
                     workers=min(4, cfg.get("workers", 4)))
    return output, local_cfg


def main():
    global ROOT
    parser = argparse.ArgumentParser(description="SV IPTV: check live streams and publish unique channels")
    parser.add_argument("--config", default="config.json")
    parser.add_argument("--inventory", action="store_true", help="export explicitly unverified candidates; no media tests")
    parser.add_argument("--resume", action="store_true", help="reuse matching probe results less than one hour old")
    parser.add_argument("--local", action="store_true", help="check this network in local-check/ with separate history; also test geo-tagged URLs")
    args = parser.parse_args()
    try:
        cfg = read_json(ROOT / args.config, {})
        if args.local:
            ROOT, cfg = prepare_local_workspace(cfg)
            print(f"Local-network check only. Results: {ROOT}; no automatic upload.", flush=True)
        cfg["resume_checks"] = args.resume
        report = build(cfg, inventory=args.inventory)
        if report.get("publication") == "blocked":
            raise SystemExit(2)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()

