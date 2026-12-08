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
import math
import mimetypes
import os
import re
import secrets
import shutil
import struct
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

func exportComposition(_ comp: AVMutableComposition, to outPath: String, audioMix: AVAudioMix? = nil, videoComp: AVVideoComposition? = nil) {
    let outURL = URL(fileURLWithPath: outPath)
    try? FileManager.default.removeItem(at: outURL)
    let preset = AVAssetExportPresetHighestQuality
    guard let exporter = AVAssetExportSession(asset: comp, presetName: preset) else {
        exitErr("无法初始化 AVAssetExportSession")
    }
    exporter.outputURL = outURL
    exporter.outputFileType = .mp4
    exporter.shouldOptimizeForNetworkUse = true
    if let am = audioMix { exporter.audioMix = am }
    if let vc = videoComp { exporter.videoComposition = vc }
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

func concatClips(outPath: String, inputs: [String], trimSeamSec: Double = 0.0, bgmPath: String = "", bgmVol: Float = 0.35, fadeSec: Double = 0.0, clipTrims: [Double] = []) {
    if inputs.count < 2 { exitErr("至少需要 2 段视频进行拼接") }
    let comp = AVMutableComposition()
    guard let compV = comp.addMutableTrack(withMediaType: .video, preferredTrackID: kCMPersistentTrackID_Invalid) else {
        exitErr("无法创建视频轨")
    }
    // 懒创建音轨：Muse 生成的无声视频若预先加入空音轨，会导致 AVAssetExportSession 失败 (-11800)
    var compA: AVMutableCompositionTrack? = nil
    var cursor = CMTime.zero
    var firstTransformSet = false
    var renderSize = CGSize(width: 1280, height: 720)
    var nominalFPS: Float = 30.0
    for (idx, p) in inputs.enumerated() {
        let asset = AVURLAsset(url: URL(fileURLWithPath: p))
        let dur = asset.duration
        let durSec = CMTimeGetSeconds(dur)
        if !durSec.isFinite || durSec <= 0.05 { continue }
        let skipSec = (idx > 0 && trimSeamSec > 0.0) ? min(trimSeamSec, durSec * 0.2) : 0.0
        let startT = CMTime(seconds: skipSec, preferredTimescale: 600)
        let availSec = max(0.0, durSec - skipSec)
        let reqTrim = (idx < clipTrims.count && clipTrims[idx] > 0.1) ? min(clipTrims[idx], availSec) : availSec
        let segDur = CMTime(seconds: reqTrim, preferredTimescale: 600)
        if CMTimeGetSeconds(segDur) <= 0.05 { continue }
        let range = CMTimeRange(start: startT, duration: segDur)
        if let vt = asset.tracks(withMediaType: .video).first {
            do {
                try compV.insertTimeRange(range, of: vt, at: cursor)
                if !firstTransformSet {
                    compV.preferredTransform = vt.preferredTransform
                    let tSize = vt.naturalSize.applying(vt.preferredTransform)
                    renderSize = CGSize(width: max(64, abs(tSize.width)), height: max(64, abs(tSize.height)))
                    if vt.nominalFrameRate > 5 && vt.nominalFrameRate <= 120 {
                        nominalFPS = vt.nominalFrameRate
                    }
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
        cursor = CMTimeAdd(cursor, segDur)
    }

    var audioMix: AVMutableAudioMix? = nil
    var mixParams: [AVMutableAudioMixInputParameters] = []
    let totalSec = CMTimeGetSeconds(cursor)
    if !bgmPath.isEmpty && FileManager.default.fileExists(atPath: bgmPath) && totalSec > 0.2 {
        let bgmAsset = AVURLAsset(url: URL(fileURLWithPath: bgmPath))
        let bgmDurSec = CMTimeGetSeconds(bgmAsset.duration)
        if let bgmTrack = bgmAsset.tracks(withMediaType: .audio).first,
           bgmDurSec.isFinite && bgmDurSec > 0.1,
           let compBgm = comp.addMutableTrack(withMediaType: .audio, preferredTrackID: kCMPersistentTrackID_Invalid) {
            var bgmCursor = CMTime.zero
            while CMTimeGetSeconds(bgmCursor) < totalSec - 0.02 {
                let remain = CMTimeSubtract(cursor, bgmCursor)
                let take = CMTimeMinimum(bgmAsset.duration, remain)
                if CMTimeGetSeconds(take) <= 0.02 { break }
                try? compBgm.insertTimeRange(CMTimeRange(start: .zero, duration: take), of: bgmTrack, at: bgmCursor)
                bgmCursor = CMTimeAdd(bgmCursor, take)
            }
            let p = AVMutableAudioMixInputParameters(track: compBgm)
            let clampedVol = max(0.02, min(1.0, bgmVol))
            p.setVolume(clampedVol, at: .zero)
            let audioFade = min(max(fadeSec, 0.8), totalSec * 0.25)
            if audioFade > 0.1 {
                let fadeStart = CMTime(seconds: max(0, totalSec - audioFade), preferredTimescale: 600)
                p.setVolumeRamp(fromStartVolume: clampedVol, toEndVolume: 0.0, timeRange: CMTimeRange(start: fadeStart, duration: CMTime(seconds: audioFade, preferredTimescale: 600)))
            }
            mixParams.append(p)
        }
    }
    if !mixParams.isEmpty {
        let am = AVMutableAudioMix()
        am.inputParameters = mixParams
        audioMix = am
    }

    var videoComp: AVMutableVideoComposition? = nil
    if fadeSec > 0.05 && totalSec > fadeSec * 2.2 {
        let vc = AVMutableVideoComposition()
        vc.renderSize = renderSize
        vc.frameDuration = CMTime(value: 1, timescale: Int32(max(24, min(60, round(nominalFPS)))))
        let instr = AVMutableVideoCompositionInstruction()
        instr.timeRange = CMTimeRange(start: .zero, duration: cursor)
        let layerInstr = AVMutableVideoCompositionLayerInstruction(assetTrack: compV)
        layerInstr.setTransform(compV.preferredTransform, at: .zero)
        let fd = CMTime(seconds: min(fadeSec, 1.5), preferredTimescale: 600)
        layerInstr.setOpacityRamp(fromStartOpacity: 0.0, toEndOpacity: 1.0, timeRange: CMTimeRange(start: .zero, duration: fd))
        let outStart = CMTimeSubtract(cursor, fd)
        layerInstr.setOpacityRamp(fromStartOpacity: 1.0, toEndOpacity: 0.0, timeRange: CMTimeRange(start: outStart, duration: fd))
        instr.layerInstructions = [layerInstr]
        vc.instructions = [instr]
        videoComp = vc
    }

    exportComposition(comp, to: outPath, audioMix: audioMix, videoComp: videoComp)
}

func extractKeyframes(videoPath: String, outDir: String, prefix: String, count: Int) {
    let asset = AVURLAsset(url: URL(fileURLWithPath: videoPath))
    let durSec = CMTimeGetSeconds(asset.duration)
    if !durSec.isFinite || durSec <= 0.05 {
        exitErr("无法读取视频时长")
    }
    let n = max(2, min(10, count))
    let gen = AVAssetImageGenerator(asset: asset)
    gen.appliesPreferredTrackTransform = true
    gen.requestedTimeToleranceBefore = CMTime(seconds: 0.2, preferredTimescale: 600)
    gen.requestedTimeToleranceAfter = CMTime(seconds: 0.2, preferredTimescale: 600)

    var lines: [String] = []
    for i in 0..<n {
        let ratio = (n == 1) ? 0.5 : (Double(i) / Double(n - 1))
        let sec = max(0.05, min(max(0.05, durSec - 0.08), durSec * (0.04 + ratio * 0.92)))
        let t = CMTime(seconds: sec, preferredTimescale: 600)
        if let cg = try? gen.copyCGImage(at: t, actualTime: nil) {
            let fname = "\(prefix)_\(i + 1).png"
            let outURL = URL(fileURLWithPath: outDir).appendingPathComponent(fname)
            do {
                try savePNG(cg, to: outURL)
                lines.append("\(fname)\t\(String(format: "%.2f", sec))")
            } catch {
                continue
            }
        }
    }
    if lines.isEmpty { exitErr("批量提取关键帧失败") }
    print(lines.joined(separator: "\n"))
}

let args = CommandLine.arguments
if args.count < 2 { exitErr("用法: muse-media-tool <extract-frame|extract-keyframes|concat|concat-adv|strip-meta> ...") }
switch args[1] {
case "extract-frame":
    guard args.count >= 4 else { exitErr("参数不足") }
    extractFrame(videoPath: args[2], outPath: args[3], pos: args.count >= 5 ? args[4] : "last")
case "extract-keyframes":
    guard args.count >= 6 else { exitErr("参数不足") }
    extractKeyframes(videoPath: args[2], outDir: args[3], prefix: args[4], count: Int(args[5]) ?? 4)
case "strip-meta":
    guard args.count >= 4 else { exitErr("参数不足") }
    stripMetadata(inPath: args[2], outPath: args[3])
case "concat":
    guard args.count >= 5 else { exitErr("参数不足") }
    concatClips(outPath: args[2], inputs: Array(args[3...]))
case "concat-adv":
    guard args.count >= 10 else { exitErr("参数不足") }
    let trimS = Double(args[3]) ?? 0.0
    let bgmP = args[4] == "-" ? "" : args[4]
    let bgmV = Float(args[5]) ?? 0.35
    let fadeS = Double(args[6]) ?? 0.0
    let trimsSpec = args[7] == "-" ? [] : args[7].split(separator: ",").map { Double($0) ?? 0.0 }
    concatClips(outPath: args[2], inputs: Array(args[8...]), trimSeamSec: trimS, bgmPath: bgmP, bgmVol: bgmV, fadeSec: fadeS, clipTrims: trimsSpec)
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


def probe_video_duration(path: str) -> float:
    """快速本地读取 MP4/MOV 视频真实时长（秒），纯 Python 零外部依赖优先，失败时回退 ffprobe。"""
    if not path or not os.path.isfile(path):
        return 0.0
    try:
        fsize = os.path.getsize(path)
        with open(path, "rb") as f:
            head = f.read(min(fsize, 524288))
            tail = b""
            if fsize > 524288:
                f.seek(max(0, fsize - 524288))
                tail = f.read(524288)
        for chunk in (head, tail):
            pos = 0
            while True:
                idx = chunk.find(b"mvhd", pos)
                if idx < 0 or idx + 36 > len(chunk):
                    break
                pos = idx + 4
                # 校验 box size 合理性与 version 字节，避免误命中视频数据内的 mvhd 字节序列
                if idx >= 4:
                    box_sz = struct.unpack(">I", chunk[idx - 4 : idx])[0]
                    if box_sz < 100 or box_sz > 2048:
                        continue
                ver = chunk[idx + 4]
                if ver == 0:
                    ts, dur = struct.unpack(">II", chunk[idx + 16 : idx + 24])
                elif ver == 1:
                    ts, dur = struct.unpack(">IQ", chunk[idx + 24 : idx + 36])
                else:
                    ts, dur = 0, 0
                if ts > 0 and dur > 0:
                    sec = dur / ts
                    if 0.05 <= sec <= 86400.0:
                        return round(sec, 2)
    except Exception:  # noqa: BLE001
        pass
    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        try:
            r = subprocess.run(
                [ffprobe, "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", path],
                capture_output=True, text=True, timeout=8, check=False,
            )
            val = float((r.stdout or "").strip())
            if val > 0:
                return round(val, 2)
        except Exception:  # noqa: BLE001
            pass
    return 0.0


def extract_video_keyframes(media_dir: str, data_dir: str, filename: str, count: int = 4) -> dict:
    """离线等距抽取参考视频的 N 张关键帧 PNG（用于一键拉片拆镜，零上游风控请求）。"""
    fname = safe_media_filename(filename)
    if not fname:
        raise ValueError("无效视频文件名")
    real_root = os.path.realpath(media_dir)
    src_path = os.path.realpath(os.path.join(real_root, fname))
    if not src_path.startswith(real_root + os.sep) or not os.path.isfile(src_path):
        raise FileNotFoundError(f"视频文件不存在: {fname}")

    n = max(2, min(8, int(count or 4)))
    dur_sec = probe_video_duration(src_path)
    prefix = f"kf_{int(time.time())}_{secrets.token_hex(3)}"
    frames: list[dict] = []

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg and dur_sec > 0.2:
        for i in range(n):
            ratio = 0.5 if n == 1 else (i / (n - 1))
            sec = max(0.05, min(max(0.05, dur_sec - 0.08), dur_sec * (0.04 + ratio * 0.92)))
            out_name = f"{prefix}_{i + 1}.png"
            out_path = os.path.realpath(os.path.join(real_root, out_name))
            if not out_path.startswith(real_root + os.sep):
                continue
            tmp_fd, tmp_kf = tempfile.mkstemp(prefix=".kf-", suffix=".png", dir=real_root)
            os.close(tmp_fd)
            try:
                r = subprocess.run(
                    [ffmpeg, "-nostdin", "-y", "-protocol_whitelist", "file", "-ss", f"{sec:.3f}", "-i", src_path,
                     "-frames:v", "1", "-map_metadata", "-1", tmp_kf],
                    capture_output=True, text=True, timeout=25, check=False,
                )
                if r.returncode == 0 and os.path.isfile(tmp_kf) and os.path.getsize(tmp_kf) > 128:
                    os.replace(tmp_kf, out_path)
                    frames.append({
                        "filename": out_name,
                        "sec": round(sec, 2),
                        "size": os.path.getsize(out_path),
                    })
                else:
                    if os.path.exists(tmp_kf):
                        os.remove(tmp_kf)
            except Exception:  # noqa: BLE001
                try:
                    if os.path.exists(tmp_kf):
                        os.remove(tmp_kf)
                except OSError:
                    pass
    else:
        tool = _ensure_macos_media_tool(data_dir)
        if not tool:
            raise RuntimeError("当前环境缺少 ffmpeg 且不支持原生 AVFoundation 抽帧；Linux 请安装 ffmpeg")
        r = subprocess.run(
            [tool, "extract-keyframes", src_path, real_root, prefix, str(n)],
            capture_output=True, text=True, timeout=60, check=False,
        )
        if r.returncode != 0:
            raise RuntimeError(f"原生关键帧批量提取失败: {(r.stderr or '')[:200]}")
        for line in (r.stdout or "").splitlines():
            parts = line.strip().split("\t")
            if not parts:
                continue
            out_name = safe_media_filename(parts[0])
            if not out_name:
                continue
            out_path = os.path.realpath(os.path.join(real_root, out_name))
            if out_path.startswith(real_root + os.sep) and os.path.isfile(out_path):
                sec = float(parts[1]) if len(parts) > 1 else 0.0
                frames.append({
                    "filename": out_name,
                    "sec": round(sec, 2),
                    "size": os.path.getsize(out_path),
                })

    if not frames:
        raise RuntimeError("未能从该视频抽取到有效关键帧")
    return {
        "frames": frames,
        "duration_sec": dur_sec,
        "source_video": fname,
    }


def concat_video_clips(
    media_dir: str,
    data_dir: str,
    filenames: list[str],
    trim_seam_sec: float = 0.0,
    bgm_filename: str = "",
    bgm_volume: float = 0.35,
    fade_sec: float = 0.0,
    clip_trims: list[float] | None = None,
) -> dict:
    """将多段视频按顺序无缝拼接成完整长视频并原子落盘到 media_dir（全程离线，零上游请求）。
    支持去接缝重复尾帧（trim_seam_sec）、单镜脚本时长裁剪（clip_trims）、混入本地 BGM（bgm_filename）与淡入淡出（fade_sec）。
    """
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

    def _safe_float(val, default: float, lo: float, hi: float) -> float:
        try:
            f = float(val if val is not None else default)
        except (TypeError, ValueError):
            f = default
        if not math.isfinite(f):
            f = default
        return max(lo, min(hi, f))

    trim_seam_sec = _safe_float(trim_seam_sec, 0.0, 0.0, 1.0)
    bgm_volume = _safe_float(bgm_volume, 0.35, 0.05, 1.0)
    fade_sec = _safe_float(fade_sec, 0.0, 0.0, 2.0)
    norm_trims: list[float] = []
    if isinstance(clip_trims, list):
        for i in range(len(paths)):
            raw_tv = clip_trims[i] if i < len(clip_trims) else 0.0
            norm_trims.append(round(_safe_float(raw_tv, 0.0, 0.0, 300.0), 2))
    has_clip_trims = any(t > 0.1 for t in norm_trims)
    bgm_path = ""
    if bgm_filename and str(bgm_filename).strip():
        bfn = safe_media_filename(bgm_filename)
        if not bfn:
            raise ValueError(f"无效背景音乐文件名: {bgm_filename}")
        bfull = os.path.realpath(os.path.join(real_root, bfn))
        if not bfull.startswith(real_root + os.sep) or not os.path.isfile(bfull):
            raise FileNotFoundError(f"背景音乐文件不存在: {bfn}")
        bgm_path = bfull

    out_name = f"merged_{int(time.time())}_{secrets.token_hex(3)}.mp4"
    out_path = os.path.realpath(os.path.join(real_root, out_name))
    if not out_path.startswith(real_root + os.sep):
        raise ValueError("输出路径越界")

    tmp_fd, tmp_path = tempfile.mkstemp(prefix=".merged-", suffix=".mp4", dir=real_root)
    os.close(tmp_fd)
    need_adv = bool(trim_seam_sec > 0.01 or bgm_path or fade_sec > 0.05 or has_clip_trims)
    try:
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg:
            if not need_adv:
                list_fd, list_path = tempfile.mkstemp(suffix=".txt", prefix="muse-concat-")
                try:
                    with os.fdopen(list_fd, "w", encoding="utf-8") as f:
                        for p in paths:
                            escaped = p.replace("'", "'\\''")
                            f.write(f"file '{escaped}'\n")
                    r = subprocess.run(
                        [ffmpeg, "-nostdin", "-y", "-protocol_whitelist", "file", "-f", "concat", "-safe", "0", "-i", list_path,
                         "-map_metadata", "-1", "-c", "copy", "-movflags", "+faststart", tmp_path],
                        capture_output=True, text=True, timeout=120, check=False,
                    )
                    if r.returncode != 0 or not os.path.isfile(tmp_path) or os.path.getsize(tmp_path) < 1024:
                        r2 = subprocess.run(
                            [ffmpeg, "-nostdin", "-y", "-protocol_whitelist", "file", "-f", "concat", "-safe", "0", "-i", list_path,
                             "-map_metadata", "-1", "-c:v", "libx264", "-preset", "fast",
                             "-c:a", "aac", "-movflags", "+faststart", tmp_path],
                            capture_output=True, text=True, timeout=240, check=False,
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
                ffprobe = shutil.which("ffprobe")

                def _probe_stream_meta(vpath: str) -> tuple[bool, int, int]:
                    has_a = False
                    w, h = 0, 0
                    if not ffprobe:
                        return has_a, w, h
                    try:
                        pr = subprocess.run(
                            [ffprobe, "-v", "error", "-show_entries", "stream=codec_type,width,height",
                             "-of", "csv=p=0", vpath],
                            capture_output=True, text=True, timeout=8, check=False,
                        )
                        for ln in (pr.stdout or "").splitlines():
                            parts = [x.strip() for x in ln.split(",")]
                            if not parts:
                                continue
                            if parts[0] == "audio":
                                has_a = True
                            elif parts[0] == "video" and len(parts) >= 3 and w == 0:
                                try:
                                    w = int(parts[1] or 0)
                                    h = int(parts[2] or 0)
                                except ValueError:
                                    pass
                    except Exception:  # noqa: BLE001
                        pass
                    return has_a, w, h

                clip_metas = [_probe_stream_meta(p) for p in paths]
                any_clip_audio = any(m[0] for m in clip_metas)
                target_w, target_h = 0, 0
                for _, cw, ch in clip_metas:
                    if cw > 0 and ch > 0:
                        target_w, target_h = cw, ch
                        break

                cmd = [ffmpeg, "-nostdin", "-y", "-protocol_whitelist", "file"]
                clip_durs: list[float] = []
                est_total = 0.0
                for idx, p in enumerate(paths):
                    if idx > 0 and trim_seam_sec > 0.01:
                        cmd.extend(["-ss", f"{trim_seam_sec:.3f}"])
                    if idx < len(norm_trims) and norm_trims[idx] > 0.1:
                        cmd.extend(["-t", f"{norm_trims[idx]:.3f}"])
                    cmd.extend(["-i", p])
                    avail = max(0.5, probe_video_duration(p) - (trim_seam_sec if idx > 0 else 0.0))
                    cdur = min(avail, norm_trims[idx]) if (idx < len(norm_trims) and norm_trims[idx] > 0.1) else avail
                    clip_durs.append(cdur)
                    est_total += cdur
                if bgm_path:
                    cmd.extend(["-stream_loop", "-1", "-i", bgm_path])
                n_clips = len(paths)
                fc_parts: list[str] = []
                concat_inputs: list[str] = []
                for i in range(n_clips):
                    if target_w > 0 and target_h > 0:
                        fc_parts.append(
                            f"[{i}:v:0]scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,"
                            f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2,setsar=1,setpts=PTS-STARTPTS[v{i}]"
                        )
                    else:
                        fc_parts.append(f"[{i}:v:0]setsar=1,setpts=PTS-STARTPTS[v{i}]")
                    concat_inputs.append(f"[v{i}]")
                    if any_clip_audio:
                        if clip_metas[i][0]:
                            fc_parts.append(
                                f"[{i}:a:0]aformat=sample_rates=48000:channel_layouts=stereo,asetpts=PTS-STARTPTS[a{i}]"
                            )
                        else:
                            fc_parts.append(
                                f"anullsrc=channel_layout=stereo:sample_rate=48000,atrim=0:{clip_durs[i]:.3f},asetpts=PTS-STARTPTS[a{i}]"
                            )
                        concat_inputs.append(f"[a{i}]")

                if any_clip_audio:
                    fc_parts.append(f"{''.join(concat_inputs)}concat=n={n_clips}:v=1:a=1[vcat][acat]")
                else:
                    fc_parts.append(f"{''.join(concat_inputs)}concat=n={n_clips}:v=1:a=0[vcat]")
                v_label = "[vcat]"
                if fade_sec > 0.05 and est_total > fade_sec * 2.2:
                    fade_out_st = max(0.1, est_total - fade_sec)
                    fc_parts.append(f"[vcat]fade=t=in:st=0:d={fade_sec:.2f},fade=t=out:st={fade_out_st:.2f}:d={fade_sec:.2f}[vout]")
                    v_label = "[vout]"
                if bgm_path:
                    bgm_idx = n_clips
                    af_fade = min(max(fade_sec, 0.8), max(0.5, est_total * 0.25))
                    af_st = max(0.1, est_total - af_fade)
                    fc_parts.append(
                        f"[{bgm_idx}:a:0]aformat=sample_rates=48000:channel_layouts=stereo,"
                        f"volume={bgm_volume:.2f},afade=t=out:st={af_st:.2f}:d={af_fade:.2f}[abgm]"
                    )
                    if any_clip_audio:
                        fc_parts.append("[acat][abgm]amix=inputs=2:duration=first:dropout_transition=2[aout]")
                    else:
                        fc_parts.append("[abgm]anull[aout]")
                    cmd.extend(["-filter_complex", ";".join(fc_parts), "-map", v_label, "-map", "[aout]",
                                "-shortest", "-map_metadata", "-1", "-c:v", "libx264", "-preset", "fast",
                                "-c:a", "aac", "-movflags", "+faststart", tmp_path])
                elif any_clip_audio:
                    cmd.extend(["-filter_complex", ";".join(fc_parts), "-map", v_label, "-map", "[acat]",
                                "-map_metadata", "-1", "-c:v", "libx264", "-preset", "fast",
                                "-c:a", "aac", "-movflags", "+faststart", tmp_path])
                else:
                    cmd.extend(["-filter_complex", ";".join(fc_parts), "-map", v_label,
                                "-map_metadata", "-1", "-c:v", "libx264", "-preset", "fast",
                                "-movflags", "+faststart", tmp_path])
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=300, check=False)
                if r.returncode != 0 or not os.path.isfile(tmp_path) or os.path.getsize(tmp_path) < 1024:
                    raise RuntimeError(f"ffmpeg 高级合片失败: {(r.stderr or '')[:220]}")
        else:
            tool = _ensure_macos_media_tool(data_dir)
            if not tool:
                raise RuntimeError("当前环境缺少 ffmpeg 且不支持原生 AVFoundation 拼接；Linux 请安装 ffmpeg")
            if need_adv:
                trims_arg = ",".join(f"{t:.2f}" for t in norm_trims) if has_clip_trims else "-"
                cmd = [
                    tool, "concat-adv", tmp_path,
                    f"{trim_seam_sec:.3f}",
                    bgm_path or "-",
                    f"{bgm_volume:.3f}",
                    f"{fade_sec:.3f}",
                    trims_arg,
                    *paths,
                ]
            else:
                cmd = [tool, "concat", tmp_path, *paths]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=300, check=False)
            if r.returncode != 0 or not os.path.isfile(tmp_path) or os.path.getsize(tmp_path) < 1024:
                raise RuntimeError(f"原生视频拼接失败: {(r.stderr or '')[:220]}")
        os.replace(tmp_path, out_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    real_dur = probe_video_duration(out_path)
    return {
        "filename": out_name,
        "path": out_path,
        "size": os.path.getsize(out_path),
        "kind": "video",
        "mime": "video/mp4",
        "clips": clean_names,
        "clip_count": len(clean_names),
        "duration_sec": real_dur,
    }
