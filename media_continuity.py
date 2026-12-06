"""Muse Hub 媒体连续创作引擎：
1. 安全本地 media:// 与同源 /v1/media/<name> 零拷贝解析（严格限定 media_dir，零路径穿越、零 SSRF）；
2. 跨账号防关联元数据清洗（剥离 EXIF / XMP / C2PA / MP4 metadata，防止多号上传同源平台元数据触发关联风控）；
3. 零外部依赖跨平台视频处理：
   - 优先使用系统 ffmpeg（Linux / 已装 Homebrew 的 macOS）；
   - macOS 无 ffmpeg 时自动按需编译并缓存极简原生 AVFoundation 命令行工具（data/.bin/muse-media-tool），
     支持精准抽取视频首帧/中帧/尾帧 PNG、无损剥离 MP4 元数据以及多段续拍视频无缝拼接成长视频！
"""
from __future__ import annotations

import base64
import hashlib
import logging
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import unquote, urlsplit

log = logging.getLogger("muse2api.media_continuity")

_SAFE_MEDIA_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,160}$")
_TOOL_LOCK = threading.Lock()

# macOS 原生 AVFoundation 轻量媒体工具（零外部依赖，支持抽帧 / 拼接 / 去元数据）
_SWIFT_MEDIA_TOOL_SRC = r'''
import AVFoundation
import CoreGraphics
import Foundation
import ImageIO
import UniformTypeIdentifiers

func exitErr(_ msg: String) -> Never {
    FileHandle.standardError.write(Data((msg + "\n").utf8))
    exit(1)
}

func savePNG(_ cgImage: CGImage, to url: URL) throws {
    guard let dest = CGImageDestinationCreateWithURL(url as CFURL, UTType.png.identifier as CFString, 1, nil) else {
        throw NSError(domain: "MediaTool", code: 2, userInfo: [NSLocalizedDescriptionKey: "无法创建 PNG 写入目标"])
    }
    // 不写入任何原图/原视频元数据，天然剥离 EXIF/XMP/C2PA
    CGImageDestinationAddImage(dest, cgImage, nil)
    if !CGImageDestinationFinalize(dest) {
        throw NSError(domain: "MediaTool", code: 3, userInfo: [NSLocalizedDescriptionKey: "PNG 写入失败"])
    }
}

func extractFrame(videoPath: String, outPath: String, pos: String) {
    let asset = AVURLAsset(url: URL(fileURLWithPath: videoPath))
    let durSec = CMTimeGetSeconds(asset.duration)
    if !durSec.isFinite || durSec <= 0 {
        exitErr("无法读取视频时长")
    }
    let targetSec: Double
    switch pos.lowercased() {
    case "first", "start":
        targetSec = min(0.05, max(0, durSec * 0.02))
    case "middle", "mid":
        targetSec = durSec * 0.5
    case "last", "end":
        targetSec = max(0, durSec - 0.08)
    default:
        if let custom = Double(pos), custom.isFinite {
            targetSec = max(0, min(durSec - 0.04, custom))
        } else {
            targetSec = max(0, durSec - 0.08)
        }
    }

    let gen = AVAssetImageGenerator(asset: asset)
    gen.appliesPreferredTrackTransform = true
    gen.requestedTimeToleranceBefore = CMTime(seconds: 0.15, preferredTimescale: 600)
    gen.requestedTimeToleranceAfter = CMTime(seconds: 0.15, preferredTimescale: 600)

    let candidates = [
        CMTime(seconds: targetSec, preferredTimescale: 600),
        CMTime(seconds: max(0, durSec - 0.25), preferredTimescale: 600),
        CMTime(seconds: max(0, durSec * 0.5), preferredTimescale: 600),
        CMTime.zero,
    ]
    for t in candidates {
        if let cg = try? gen.copyCGImage(at: t, actualTime: nil) {
            do {
                try savePNG(cg, to: URL(fileURLWithPath: outPath))
                exit(0)
            } catch {
                exitErr(error.localizedDescription)
            }
        }
    }
    exitErr("提取视频帧失败")
}

func exportComposition(_ comp: AVMutableComposition, to outPath: String) {
    let outURL = URL(fileURLWithPath: outPath)
    try? FileManager.default.removeItem(at: outURL)
    let preset = AVAssetExportPresetHighestQuality
    guard let exporter = AVAssetExportSession(asset: comp, presetName: preset) else {
        exitErr("无法初始化 AVAssetExportSession")
    }
    exporter.outputURL = outURL
    exporter.outputFileType = .mp4
    exporter.shouldOptimizeForNetworkUse = true
    // 清空全部容器元数据，防止跨账号文件元数据关联
    exporter.metadata = []
    let sem = DispatchSemaphore(value: 0)
    exporter.exportAsynchronously { sem.signal() }
    sem.wait()
    if exporter.status != .completed {
        exitErr(exporter.error?.localizedDescription ?? "导出 MP4 失败")
    }
}

func stripMetadata(inPath: String, outPath: String) {
    let asset = AVURLAsset(url: URL(fileURLWithPath: inPath))
    let comp = AVMutableComposition()
    let timeRange = CMTimeRange(start: .zero, duration: asset.duration)
    if let vTrack = asset.tracks(withMediaType: .video).first,
       let compV = comp.addMutableTrack(withMediaType: .video, preferredTrackID: kCMPersistentTrackID_Invalid) {
        try? compV.insertTimeRange(timeRange, of: vTrack, at: .zero)
        compV.preferredTransform = vTrack.preferredTransform
    }
    if let aTrack = asset.tracks(withMediaType: .audio).first,
       let compA = comp.addMutableTrack(withMediaType: .audio, preferredTrackID: kCMPersistentTrackID_Invalid) {
        try? compA.insertTimeRange(timeRange, of: aTrack, at: .zero)
    }
    exportComposition(comp, to: outPath)
}

func concatClips(outPath: String, inputs: [String]) {
    if inputs.count < 2 { exitErr("至少需要 2 段视频进行拼接") }
    let comp = AVMutableComposition()
    guard let compV = comp.addMutableTrack(withMediaType: .video, preferredTrackID: kCMPersistentTrackID_Invalid) else {
        exitErr("无法创建视频轨")
    }
    // 懒创建音轨：Muse 生成的无声视频若预先加入空音轨，会导致 AVAssetExportSession 失败 (-11800)
    var compA: AVMutableCompositionTrack? = nil
    var cursor = CMTime.zero
    var firstTransformSet = false
    for p in inputs {
        let asset = AVURLAsset(url: URL(fileURLWithPath: p))
        let dur = asset.duration
        if !CMTimeGetSeconds(dur).isFinite || CMTimeGetSeconds(dur) <= 0.02 { continue }
        let range = CMTimeRange(start: .zero, duration: dur)
        if let vt = asset.tracks(withMediaType: .video).first {
            do {
                try compV.insertTimeRange(range, of: vt, at: cursor)
                if !firstTransformSet {
                    compV.preferredTransform = vt.preferredTransform
                    firstTransformSet = true
                }
            } catch {
                exitErr("拼接视频轨失败: \(error.localizedDescription)")
            }
        }
        if let at = asset.tracks(withMediaType: .audio).first {
            if compA == nil {
                compA = comp.addMutableTrack(withMediaType: .audio, preferredTrackID: kCMPersistentTrackID_Invalid)
            }
            if let ca = compA {
                try? ca.insertTimeRange(range, of: at, at: cursor)
            }
        }
        cursor = CMTimeAdd(cursor, dur)
    }
    exportComposition(comp, to: outPath)
}

let args = CommandLine.arguments
if args.count < 2 { exitErr("用法: muse-media-tool <extract-frame|concat|strip-meta> ...") }
switch args[1] {
case "extract-frame":
    guard args.count >= 4 else { exitErr("参数不足") }
    extractFrame(videoPath: args[2], outPath: args[3], pos: args.count >= 5 ? args[4] : "last")
case "strip-meta":
    guard args.count >= 4 else { exitErr("参数不足") }
    stripMetadata(inPath: args[2], outPath: args[3])
case "concat":
    guard args.count >= 5 else { exitErr("参数不足") }
    concatClips(outPath: args[2], inputs: Array(args[3...]))
default:
    exitErr("未知命令: \(args[1])")
}
'''


def _ensure_macos_media_tool(data_dir: str) -> str | None:
    """在 macOS 上按需编译并缓存轻量原生 AVFoundation 工具（零外部依赖）。"""
    if sys.platform != "darwin":
        return None
    swiftc = shutil.which("swiftc")
    if not swiftc:
        return None
    bin_dir = os.path.join(data_dir, ".bin")
    src_hash = hashlib.sha256(_SWIFT_MEDIA_TOOL_SRC.encode("utf-8")).hexdigest()[:10]
    bin_path = os.path.join(bin_dir, f"muse-media-tool-{src_hash}")
    if os.path.isfile(bin_path) and os.access(bin_path, os.X_OK):
        return bin_path
    with _TOOL_LOCK:
        if os.path.isfile(bin_path) and os.access(bin_path, os.X_OK):
            return bin_path
        os.makedirs(bin_dir, exist_ok=True)
        src_path = os.path.join(bin_dir, f"muse-media-tool-{src_hash}.swift")
        tmp_out = bin_path + ".tmp"
        try:
            with open(src_path, "w", encoding="utf-8") as f:
                f.write(_SWIFT_MEDIA_TOOL_SRC)
            res = subprocess.run(
                [swiftc, "-O", src_path, "-framework", "AVFoundation",
                 "-framework", "CoreGraphics", "-framework", "ImageIO",
                 "-framework", "UniformTypeIdentifiers", "-o", tmp_out],
                capture_output=True, text=True, timeout=45, check=False,
            )
            if res.returncode != 0:
                log.warning("编译 macOS 原生媒体工具失败: %s", (res.stderr or "")[:240])
                return None
            os.chmod(tmp_out, 0o755)
            os.replace(tmp_out, bin_path)
            return bin_path
        except Exception as exc:  # noqa: BLE001
            log.warning("准备 macOS 原生媒体工具异常: %s", exc)
            return None
        finally:
            for p in (src_path, tmp_out):
                try:
                    if os.path.exists(p):
                        os.remove(p)
                except OSError:
                    pass


def safe_media_filename(name: str) -> str | None:
    """严格校验媒体文件名，防止任何路径穿越。"""
    raw = unquote(str(name or "").strip())
    if not raw or "/" in raw or "\\" in raw or ".." in raw:
        return None
    if not _SAFE_MEDIA_NAME_RE.match(raw):
        return None
    return raw


def extract_local_media_name(ref: str, public_base: str = "") -> str | None:
    """从 media://<name> 或同源 /v1/media/<name>（含本机 loopback 或配置的 public_base）提取安全文件名。"""
    s = str(ref or "").strip()
    if not s:
        return None
    if s.startswith("media://"):
        return safe_media_filename(s[8:].split("?", 1)[0])
    if s.startswith("/v1/media/"):
        return safe_media_filename(s[10:].split("?", 1)[0])
    if s.startswith(("http://", "https://")):
        u = urlsplit(s)
        if not u.path.startswith("/v1/media/"):
            return None
        host = (u.hostname or "").lower()
        pub_host = (urlsplit(public_base).hostname or "").lower() if public_base else ""
        if host in ("127.0.0.1", "localhost", "::1") or (pub_host and host == pub_host):
            return safe_media_filename(u.path[10:])
    return None


def resolve_safe_media_path(ref: str, media_dir: str, public_base: str = "") -> tuple[str | None, str | None]:
    """返回 (绝对路径, 安全文件名)；不属于受管 media_dir 时返回 (None, None)。"""
    fname = extract_local_media_name(ref, public_base=public_base)
    if not fname:
        return None, None
    real_root = os.path.realpath(media_dir)
    full = os.path.realpath(os.path.join(real_root, fname))
    if not full.startswith(real_root + os.sep) or not os.path.isfile(full):
        return None, None
    return full, fname


def natural_upload_filename(mime: str) -> str:
    """生成贴近真实用户习惯的自然随机上传文件名，避免暴露内部任务 ID / 固定 reference_1 模式。"""
    ext_map = {
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/webp": ".webp",
        "image/gif": ".gif",
        "video/mp4": ".mp4",
        "video/webm": ".webm",
        "video/quicktime": ".mov",
        "audio/mpeg": ".mp3",
        "audio/wav": ".wav",
        "audio/ogg": ".ogg",
        "application/pdf": ".pdf",
    }
    ext = ext_map.get(mime, ".bin")
    num = secrets.randbelow(9000) + 1000
    if mime.startswith("image/"):
        prefix = secrets.choice(("IMG", "photo", "shot", "frame", "pic"))
        return f"{prefix}_{num}{ext}"
    if mime.startswith("video/"):
        prefix = secrets.choice(("VID", "clip", "scene", "movie"))
        return f"{prefix}_{num}{ext}"
    if mime.startswith("audio/"):
        prefix = secrets.choice(("audio", "track", "voice"))
        return f"{prefix}_{num}{ext}"
    return f"doc_{num}{ext}"


def strip_media_metadata_bytes(path: str, data_dir: str, force_reencode_image: bool = False) -> tuple[bytes, str]:
    """读取本地媒体并剥离 EXIF / XMP / C2PA / 容器元数据，防止跨账号同文件哈希与平台元数据关联。"""
    mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    ext = os.path.splitext(path)[1].lower()
    if ext == ".mp4":
        mime = "video/mp4"
    elif ext == ".png":
        mime = "image/png"
    elif ext in (".jpg", ".jpeg"):
        mime = "image/jpeg"
    elif ext == ".webp":
        mime = "image/webp"

    ffmpeg = shutil.which("ffmpeg")

    # 1. 视频去元数据（不重编码或原生重封装，彻底清除 Meta/Muse 容器标签并刷新容器哈希）
    if mime.startswith("video/"):
        tmp_fd, tmp_out = tempfile.mkstemp(suffix=".mp4", prefix="muse-clean-")
        os.close(tmp_fd)
        try:
            cleaned = False
            if ffmpeg:
                r = subprocess.run(
                    [ffmpeg, "-nostdin", "-y", "-protocol_whitelist", "file", "-i", path, "-map_metadata", "-1",
                     "-c", "copy", "-movflags", "+faststart", tmp_out],
                    capture_output=True, timeout=30, check=False,
                )
                cleaned = (r.returncode == 0 and os.path.isfile(tmp_out) and os.path.getsize(tmp_out) > 1024)
            elif sys.platform == "darwin":
                tool = _ensure_macos_media_tool(data_dir)
                if tool:
                    r = subprocess.run([tool, "strip-meta", path, tmp_out],
                                       capture_output=True, timeout=45, check=False)
                    cleaned = (r.returncode == 0 and os.path.isfile(tmp_out) and os.path.getsize(tmp_out) > 1024)
            if cleaned:
                with open(tmp_out, "rb") as f:
                    return f.read(), "video/mp4"
        except Exception as exc:  # noqa: BLE001
            log.debug("视频去元数据降级原文件读取: %s", exc)
        finally:
            try:
                if os.path.exists(tmp_out):
                    os.remove(tmp_out)
            except OSError:
                pass

    # 2. 图片去元数据（剥离 PNG tEXt/iTXt/zTXt/eXIf 块或用 sips/ffmpeg 重写干净图像）
    if mime.startswith("image/"):
        with open(path, "rb") as f:
            raw = f.read()
        if mime == "image/png" and raw.startswith(b"\x89PNG\r\n\x1a\n"):
            cleaned_png = _strip_png_ancillary_chunks(raw)
            if cleaned_png:
                return cleaned_png, "image/png"
        if force_reencode_image and sys.platform == "darwin" and shutil.which("sips"):
            tmp_fd, tmp_out = tempfile.mkstemp(suffix=".png", prefix="muse-clean-")
            os.close(tmp_fd)
            try:
                r = subprocess.run(
                    ["sips", "-s", "format", "png", path, "--out", tmp_out],
                    capture_output=True, timeout=15, check=False,
                )
                if r.returncode == 0 and os.path.isfile(tmp_out) and os.path.getsize(tmp_out) > 256:
                    with open(tmp_out, "rb") as f:
                        b = _strip_png_ancillary_chunks(f.read())
                        if b:
                            return b, "image/png"
            except Exception:  # noqa: BLE001
                pass
            finally:
                try:
                    if os.path.exists(tmp_out):
                        os.remove(tmp_out)
                except OSError:
                    pass
        elif force_reencode_image and ffmpeg:
            # Linux 端使用 ffmpeg 重写纯净 PNG 剥离 JPEG/WebP 中所有 EXIF/XMP/C2PA 关联元数据
            tmp_fd, tmp_out = tempfile.mkstemp(suffix=".png", prefix="muse-clean-")
            os.close(tmp_fd)
            try:
                r = subprocess.run(
                    [ffmpeg, "-nostdin", "-y", "-protocol_whitelist", "file", "-i", path,
                     "-frames:v", "1", "-map_metadata", "-1", tmp_out],
                    capture_output=True, timeout=15, check=False,
                )
                if r.returncode == 0 and os.path.isfile(tmp_out) and os.path.getsize(tmp_out) > 256:
                    with open(tmp_out, "rb") as f:
                        b = _strip_png_ancillary_chunks(f.read())
                        if b:
                            return b, "image/png"
            except Exception:  # noqa: BLE001
                pass
            finally:
                try:
                    if os.path.exists(tmp_out):
                        os.remove(tmp_out)
                except OSError:
                    pass
        return raw, mime

    with open(path, "rb") as f:
        return f.read(), mime


def _strip_png_ancillary_chunks(data: bytes) -> bytes | None:
    """纯 Python 移除 PNG 中非像素必需的文本/元数据块（tEXt/zTXt/iTXt/eXIf/tIME），零画质损耗。"""
    if len(data) < 16 or data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    out = bytearray(data[:8])
    pos = 8
    drop_types = {b"tEXt", b"zTXt", b"iTXt", b"eXIf", b"tIME"}
    n = len(data)
    while pos + 12 <= n:
        length = int.from_bytes(data[pos:pos + 4], "big")
        ctype = data[pos + 4:pos + 8]
        chunk_end = pos + 12 + length
        if chunk_end > n:
            return None
        if ctype not in drop_types:
            out.extend(data[pos:chunk_end])
        pos = chunk_end
        if ctype == b"IEND":
            break
    return bytes(out) if len(out) > 16 else None


def load_local_media_as_data_url(path: str, data_dir: str, strip_meta: bool = True) -> str:
    """把受管 media_dir 中的图片/视频安全转为 data URL（默认剥离元数据防跨号关联）。"""
    if strip_meta:
        raw, mime = strip_media_metadata_bytes(path, data_dir, force_reencode_image=True)
    else:
        mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
        with open(path, "rb") as f:
            raw = f.read()
    b64 = base64.b64encode(raw).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _probe_video_duration_sec(src: str) -> float | None:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    try:
        r = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", src],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if r.returncode == 0:
            val = float((r.stdout or "").strip())
            if val > 0 and val < 86400:
                return val
    except Exception:  # noqa: BLE001
        pass
    return None


def _normalize_frame_position(position: str | float | int | None) -> tuple[str, str]:
    """校验抽帧位置，返回 (传给抽帧器的安全参数, 用于文件名的安全短标签)。"""
    raw = str(position if position is not None else "last").strip().lower()
    if raw in ("first", "start"):
        return "first", "first"
    if raw in ("last", "end"):
        return "last", "last"
    if raw in ("middle", "mid"):
        return "middle", "middle"
    try:
        sec = float(raw)
    except (TypeError, ValueError):
        raise ValueError("抽帧位置无效，仅支持 first/middle/last 或非负秒数") from None
    if not (sec == sec) or sec < 0.0 or sec > 36000.0:  # 排除 NaN/Inf/负值/超大值
        raise ValueError("抽帧秒数必须在 0 ~ 36000 之间")
    sec_str = f"{sec:.2f}"
    tag = "t" + sec_str.replace(".", "_")
    return sec_str, tag


def extract_video_frame(media_dir: str, data_dir: str, video_filename: str, position: str = "last") -> dict:
    """抽取视频的首帧/中帧/尾帧或指定秒数帧为纯净 PNG 并原子落盘到 media_dir。"""
    fname = safe_media_filename(video_filename)
    if not fname:
        raise ValueError("视频文件名无效")
    src = os.path.realpath(os.path.join(media_dir, fname))
    real_root = os.path.realpath(media_dir)
    if not src.startswith(real_root + os.sep) or not os.path.isfile(src):
        raise FileNotFoundError(f"视频文件不存在: {fname}")

    pos, safe_tag = _normalize_frame_position(position)
    out_name = f"frame_{safe_tag}_{int(time.time())}_{secrets.token_hex(3)}.png"
    out_path = os.path.realpath(os.path.join(real_root, out_name))
    if not out_path.startswith(real_root + os.sep):
        raise ValueError("输出路径越界")

    tmp_fd, tmp_path = tempfile.mkstemp(prefix=".frame-", suffix=".png", dir=real_root)
    os.close(tmp_fd)
    try:
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg:
            if pos == "first":
                cmd = [ffmpeg, "-nostdin", "-y", "-protocol_whitelist", "file", "-ss", "0.05", "-i", src, "-frames:v", "1", "-map_metadata", "-1", tmp_path]
            elif pos == "last":
                cmd = [ffmpeg, "-nostdin", "-y", "-protocol_whitelist", "file", "-sseof", "-0.15", "-i", src, "-frames:v", "1", "-map_metadata", "-1", tmp_path]
            elif pos == "middle":
                dur = _probe_video_duration_sec(src)
                mid_sec = f"{max(0.1, dur * 0.5):.2f}" if dur else "2.5"
                cmd = [ffmpeg, "-nostdin", "-y", "-protocol_whitelist", "file", "-ss", mid_sec, "-i", src, "-frames:v", "1", "-map_metadata", "-1", tmp_path]
            else:
                cmd = [ffmpeg, "-nostdin", "-y", "-protocol_whitelist", "file", "-ss", pos, "-i", src, "-frames:v", "1", "-map_metadata", "-1", tmp_path]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
            if res.returncode != 0 or not os.path.isfile(tmp_path) or os.path.getsize(tmp_path) < 256:
                res2 = subprocess.run(
                    [ffmpeg, "-nostdin", "-y", "-protocol_whitelist", "file", "-i", src, "-frames:v", "1", "-map_metadata", "-1", tmp_path],
                    capture_output=True, text=True, timeout=30, check=False,
                )
                if res2.returncode != 0 or not os.path.isfile(tmp_path) or os.path.getsize(tmp_path) < 256:
                    raise RuntimeError(f"ffmpeg 抽帧失败: {(res.stderr or res2.stderr or '')[:200]}")
        else:
            tool = _ensure_macos_media_tool(data_dir)
            if not tool:
                raise RuntimeError("当前环境缺少 ffmpeg 且不支持原生 AVFoundation 抽帧；Linux 请安装 ffmpeg")
            res = subprocess.run([tool, "extract-frame", src, tmp_path, pos],
                                 capture_output=True, text=True, timeout=30, check=False)
            if res.returncode != 0 or not os.path.isfile(tmp_path) or os.path.getsize(tmp_path) < 256:
                raise RuntimeError(f"原生抽帧失败: {(res.stderr or '')[:200]}")

        # 二次确认 PNG 零元数据块并原子替换到正式路径
        try:
            with open(tmp_path, "rb") as f:
                cleaned = _strip_png_ancillary_chunks(f.read())
            if cleaned:
                with open(tmp_path, "wb") as f:
                    f.write(cleaned)
        except OSError:
            pass
        os.replace(tmp_path, out_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    return {
        "filename": out_name,
        "path": out_path,
        "size": os.path.getsize(out_path),
        "kind": "image",
        "mime": "image/png",
        "position": pos,
        "source_video": fname,
    }


def concat_video_clips(media_dir: str, data_dir: str, filenames: list[str]) -> dict:
    """将多段视频按顺序无缝拼接成完整长视频并原子落盘到 media_dir（全程离线，零上游请求）。"""
    real_root = os.path.realpath(media_dir)
    paths: list[str] = []
    clean_names: list[str] = []
    for raw in filenames:
        fn = safe_media_filename(raw)
        if not fn:
            raise ValueError(f"无效视频文件名: {raw}")
        full = os.path.realpath(os.path.join(real_root, fn))
        if not full.startswith(real_root + os.sep) or not os.path.isfile(full):
            raise FileNotFoundError(f"视频文件不存在: {fn}")
        paths.append(full)
        clean_names.append(fn)
    if len(paths) < 2:
        raise ValueError("至少需要 2 段视频才能拼接")

    out_name = f"merged_{int(time.time())}_{secrets.token_hex(3)}.mp4"
    out_path = os.path.realpath(os.path.join(real_root, out_name))
    if not out_path.startswith(real_root + os.sep):
        raise ValueError("输出路径越界")

    tmp_fd, tmp_path = tempfile.mkstemp(prefix=".merged-", suffix=".mp4", dir=real_root)
    os.close(tmp_fd)
    try:
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg:
            list_fd, list_path = tempfile.mkstemp(suffix=".txt", prefix="muse-concat-")
            try:
                with os.fdopen(list_fd, "w", encoding="utf-8") as f:
                    for p in paths:
                        escaped = p.replace("'", "'\\''")
                        f.write(f"file '{escaped}'\n")
                r = subprocess.run(
                    [ffmpeg, "-nostdin", "-y", "-protocol_whitelist", "file", "-f", "concat", "-safe", "0", "-i", list_path,
                     "-map_metadata", "-1", "-c", "copy", "-movflags", "+faststart", tmp_path],
                    capture_output=True, text=True, timeout=90, check=False,
                )
                if r.returncode != 0 or not os.path.isfile(tmp_path) or os.path.getsize(tmp_path) < 1024:
                    r2 = subprocess.run(
                        [ffmpeg, "-nostdin", "-y", "-protocol_whitelist", "file", "-f", "concat", "-safe", "0", "-i", list_path,
                         "-map_metadata", "-1", "-c:v", "libx264", "-preset", "fast",
                         "-c:a", "aac", "-movflags", "+faststart", tmp_path],
                        capture_output=True, text=True, timeout=180, check=False,
                    )
                    if r2.returncode != 0 or not os.path.isfile(tmp_path) or os.path.getsize(tmp_path) < 1024:
                        raise RuntimeError(f"ffmpeg 拼接失败: {(r2.stderr or r.stderr or '')[:220]}")
            finally:
                try:
                    if os.path.exists(list_path):
                        os.remove(list_path)
                except OSError:
                    pass
        else:
            tool = _ensure_macos_media_tool(data_dir)
            if not tool:
                raise RuntimeError("当前环境缺少 ffmpeg 且不支持原生 AVFoundation 拼接；Linux 请安装 ffmpeg")
            r = subprocess.run([tool, "concat", tmp_path, *paths],
                               capture_output=True, text=True, timeout=180, check=False)
            if r.returncode != 0 or not os.path.isfile(tmp_path) or os.path.getsize(tmp_path) < 1024:
                raise RuntimeError(f"原生视频拼接失败: {(r.stderr or '')[:220]}")
        os.replace(tmp_path, out_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    return {
        "filename": out_name,
        "path": out_path,
        "size": os.path.getsize(out_path),
        "kind": "video",
        "mime": "video/mp4",
        "clips": clean_names,
    }
