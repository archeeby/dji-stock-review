"""Profiled video validation and direct-from-original rendering."""

from collections.abc import Callable
from dataclasses import asdict, dataclass
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import shutil
import subprocess

from export_approved import (RENDER_REVISION, TRIM_MODES, approved_output_args,
                             frame_signature, frame_stats_args,
                             frame_stats_supported, render_command)
from stock.media import file_digest, probe_video
from trim_bounds import MIN_CLIP_SECONDS


@dataclass(frozen=True)
class Encoding:
    codec: str
    encoder: str
    profile: str
    bitrate: int
    tag: str
    passes: int = 1


@dataclass(frozen=True)
class VideoProfile:
    name: str
    revision: int
    width: int
    height: int
    encodings: tuple[Encoding, ...]
    container: str = "mp4"
    pixel_format: str = "yuv420p"
    minimum: float = MIN_CLIP_SECONDS
    allow_upscale: bool = False

    def fingerprint(self) -> str:
        value = json.dumps([RENDER_REVISION, asdict(self)], sort_keys=True)
        return hashlib.sha256(value.encode()).hexdigest()

    def encoding(self, codec: str) -> Encoding:
        for encoding in self.encodings:
            if encoding.codec == codec:
                return encoding
        raise ValueError(f"Unsupported original codec for {self.name}: {codec}")


def _probe(path: Path, *args: str) -> dict:
    try:
        result = subprocess.run(["ffprobe", "-v", "error", *args, "-of", "json", str(path)],
                                capture_output=True, check=True, timeout=30)
        return json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise ValueError(f"Could not inspect video: {path.name}") from error


def _streams(path: Path) -> tuple[dict, list, dict]:
    info = _probe(path, "-show_streams", "-show_format")
    streams = info.get("streams", [])
    video = next((stream for stream in streams if stream.get("codec_type") == "video"), None)
    if video is None:
        raise ValueError(f"No video stream: {path.name}")
    return video, streams, info.get("format", {})


def _sdr(video: dict) -> bool:
    return (video.get("color_range") == "tv" and
            all(video.get(field) == "bt709" for field in ("color_space", "color_transfer", "color_primaries")))


def _main_hevc_tier(path: Path) -> bool:
    info = _probe(path, "-select_streams", "v:0", "-show_data", "-show_entries", "stream=extradata")
    try:
        # ffprobe prints the MP4 HEVC configuration record as a hex dump.
        first_line = info["streams"][0]["extradata"].strip().splitlines()[0]
        header = bytes.fromhex(first_line.split(":", 1)[1].split()[0])
        return len(header) >= 2 and header[0] == 1 and not (header[1] & 0x20)
    except (IndexError, KeyError, TypeError, ValueError):
        return False


def _geometry(video: dict) -> bool:
    return (video.get("field_order") == "progressive" and video.get("sample_aspect_ratio") == "1:1"
            and not any(side.get("rotation") for side in video.get("side_data_list", ()))
            and video.get("tags", {}).get("rotate", "0") == "0")


def _duration(path: Path, minimum: float) -> Fraction:
    try:
        _, _, duration = probe_video(path)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise ValueError(f"Could not verify video duration: {path.name}") from error
    if duration < minimum:
        raise ValueError(f"{path.name}: video duration {float(duration):.9f} s is below {minimum:g} s")
    return duration


def validate(path: Path, profile: VideoProfile) -> None:
    """Check actual media, independently of nominal trim or encoder target bitrate."""
    video, streams, container = _streams(path)
    tags = container.get("tags", {})
    if (profile.container not in container.get("format_name", "").split(",")
            or tags.get("major_brand", "").strip() not in {"isom", "iso2", "mp41", "mp42",
                                                          "avc1", "iso5", "iso6"}):
        raise ValueError(f"{path.name}: expected an MP4 container")
    if len(streams) != 1:
        raise ValueError(f"{path.name}: expected one video stream and no audio or other streams")
    encoding = profile.encoding(video.get("codec_name", ""))
    if (video.get("profile", "").casefold() != encoding.profile.casefold()
            or video.get("codec_tag_string") != encoding.tag):
        raise ValueError(f"{path.name}: expected {encoding.profile} profile and {encoding.tag} tag")
    if encoding.codec == "hevc" and not _main_hevc_tier(path):
        raise ValueError(f"{path.name}: HEVC Main tier could not be verified")
    if (video.get("width"), video.get("height")) != (profile.width, profile.height):
        raise ValueError(f"{path.name}: expected {profile.width}×{profile.height}")
    if not _geometry(video) or not _sdr(video) or video.get("pix_fmt") != profile.pixel_format:
        raise ValueError(f"{path.name}: expected progressive square-pixel BT.709 {profile.pixel_format}")
    _duration(path, profile.minimum)
    _rate(video)


def _rate(video: dict) -> Fraction:
    try:
        rate = Fraction(video["avg_frame_rate"])
        if rate > 0:
            return rate
    except (KeyError, ValueError, TypeError, ZeroDivisionError):
        pass
    raise ValueError("Video frame rate could not be verified")


def _timeline(path: Path) -> tuple[Fraction, ...]:
    info = _probe(path, "-select_streams", "v:0", "-show_frames", "-show_streams",
                  "-show_entries", "stream=time_base:frame=best_effort_timestamp")
    try:
        time_base = Fraction(info["streams"][0]["time_base"])
        pts = [int(frame["best_effort_timestamp"]) for frame in info["frames"]]
        if not pts or any(a >= b for a, b in zip(pts, pts[1:])):
            raise ValueError
        return tuple((value - pts[0]) * time_base for value in pts)
    except (KeyError, IndexError, TypeError, ValueError, ZeroDivisionError) as error:
        raise ValueError(f"{path.name}: cannot verify frame presentation timestamps") from error


def _sample_timing(path: Path) -> tuple[tuple[Fraction, Fraction], ...]:
    info = _probe(path, "-select_streams", "v:0", "-show_packets", "-show_streams",
                  "-show_entries", "stream=time_base:packet=pts,duration")
    try:
        base = Fraction(info["streams"][0]["time_base"])
        samples = sorted((int(packet["pts"]), int(packet["duration"])) for packet in info["packets"])
        if not samples or base <= 0 or any(duration <= 0 for _, duration in samples):
            raise ValueError
        origin = samples[0][0]
        return tuple(((pts - origin) * base, duration * base) for pts, duration in samples)
    except (KeyError, IndexError, TypeError, ValueError, ZeroDivisionError) as error:
        raise ValueError(f"{path.name}: cannot verify MP4 sample timing") from error


def _movie_timescale(path: Path) -> int:
    """Read the MP4 movie header clock, without reading the media payload."""
    def boxes(stream, end):
        while stream.tell() + 8 <= end:
            start = stream.tell()
            header = stream.read(8)
            size = int.from_bytes(header[:4], "big")
            if size == 1:
                size = int.from_bytes(stream.read(8), "big")
            elif size == 0:
                size = end - start
            if stream.tell() > start + size or start + size > end:
                return
            yield header[4:], start + size
            stream.seek(start + size)

    with path.open("rb") as stream:
        for kind, end in boxes(stream, path.stat().st_size):
            if kind == b"moov":
                for child, child_end in boxes(stream, end):
                    if child == b"mvhd":
                        version = stream.read(1)
                        if version in (b"\x00", b"\x01"):
                            stream.seek(11 if version == b"\x00" else 19, 1)
                            if stream.tell() + 4 <= child_end:
                                scale = int.from_bytes(stream.read(4), "big")
                                if scale > 0:
                                    return scale
    raise ValueError(f"{path.name}: cannot verify MP4 movie timescale")


def _duration_matches_samples(path: Path, reported: Fraction, sample_end: Fraction) -> bool:
    if reported == sample_end:
        return True
    # MOV edit-list lengths are integral movie ticks. Permit exactly the two
    # adjacent representable endpoints, and only after sample timing matches.
    scale = _movie_timescale(path)
    if scale != 1000:
        return False
    ticks = sample_end * scale
    lower = ticks.numerator // ticks.denominator
    upper = -(-ticks.numerator // ticks.denominator)
    return reported in (Fraction(lower, scale), Fraction(upper, scale))


def matches_rounded_cfr_duration(path: Path, reported: Fraction, count: int, rate: Fraction) -> bool:
    """Verify every sample before accepting a rounded MP4 duration for CSV speed evidence."""
    samples = _sample_timing(path)
    return (len(samples) == count
            and all(pts == index / rate and duration == 1 / rate
                    for index, (pts, duration) in enumerate(samples))
            and _duration_matches_samples(path, reported, count / rate))


def _same_sample_timing(approved: Path, output: Path, approved_duration: Fraction,
                        output_duration: Fraction) -> bool:
    samples = _sample_timing(approved)
    if samples != _sample_timing(output):
        return False
    if approved_duration == output_duration:
        return True
    sample_end = max(start + length for start, length in samples)
    return (_duration_matches_samples(approved, approved_duration, sample_end)
            and _duration_matches_samples(output, output_duration, sample_end))


def _frame_hashes(command: list[str], lock_fd: int | None) -> tuple[str, ...]:
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=120,
                                pass_fds=() if lock_fd is None else (lock_fd,))
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError("Could not verify decoded frame identity") from error
    return tuple(line.rsplit(",", 1)[-1].strip() for line in result.stdout.decode().splitlines()
                 if line and not line.startswith("#"))


Progress = Callable[[str], None]
SPACE_MARGIN = 64 * 1024**2


def _recover_selection(original: Path, approved: Path, spec: dict, work: Path,
                       lock_fd: int | None, progress: Progress | None) -> tuple[str, str]:
    if shutil.disk_usage(work).free < approved.stat().st_size + SPACE_MARGIN:
        raise ValueError(f"{approved.name}: insufficient free space to verify the legacy export")
    expected = file_digest(approved)
    trial = work / "legacy.mp4"
    matches = {}
    for index, mode in enumerate(TRIM_MODES):
        if progress:
            progress(f"Verifying legacy export {index + 1}/{len(TRIM_MODES)} ({mode})")
        stats = work / f"legacy-{index}.pts"
        command = render_command(original, float(spec["start"]), float(spec["end"]), mode,
                                 [*frame_stats_args(stats), *approved_output_args(trial)])
        _encode(command, original, lock_fd)
        identical = file_digest(trial) == expected
        trial.unlink()
        if identical:
            signature = frame_signature(stats)
            if not signature:
                raise ValueError(f"{approved.name}: cannot verify reproduced source frame timestamps")
            # Different commands can select exactly the same original frames.
            matches.setdefault(signature, mode)
    return _unique_selection(approved, matches)


def _unique_selection(approved: Path, matches: dict[str, str]) -> tuple[str, str]:
    if len(matches) != 1:
        raise ValueError(f"{approved.name}: historical approved frames cannot be uniquely verified; "
                         "review and re-export the approved trim before preparing this clip")
    signature, mode = next(iter(matches.items()))
    return mode, signature


def selection_mode(original: Path, approved: Path, spec: dict, original_digest, work: Path,
                   lock_fd: int | None, progress: Progress | None = None) -> tuple[str, str]:
    if "rendering" not in spec:
        return _recover_selection(original, approved, spec, work, lock_fd, progress)

    provenance = spec.get("rendering")
    if provenance is not None:
        if (not isinstance(provenance, dict) or provenance.get("revision") != RENDER_REVISION
                or provenance.get("mode") not in TRIM_MODES
                or provenance.get("video_sha256") != file_digest(approved)
                or provenance.get("original_sha256") != original_digest(original)):
            raise ValueError(f"{approved.name}: approved rendering provenance does not match; review the export")
        if signature := provenance.get("frame_signature"):
            return provenance["mode"], signature

    # Keep decoded identity checks for exports recorded without frame stats.
    raw = ["-pix_fmt", "yuv420p", "-c:v", "rawvideo", "-threads", "1", "-f", "framehash", "-"]
    expected = _frame_hashes(["ffmpeg", "-v", "error", "-i", str(approved), "-map", "0:v:0",
                              "-an", "-fps_mode", "passthrough", *raw], lock_fd)
    matched = {}
    for index, mode in enumerate(TRIM_MODES):
        stats = work / f"legacy-{index}.pts"
        actual = _frame_hashes(render_command(original, float(spec["start"]), float(spec["end"]),
                                              mode, [*frame_stats_args(stats), *raw]), lock_fd)
        if expected and actual == expected and (signature := frame_signature(stats)):
            matched.setdefault(signature, mode)
    return _unique_selection(approved, matched)


def render(original: Path, approved: Path, spec: dict, profile: VideoProfile,
           output: Path, original_digest, *, lock_fd=None, progress: Progress | None = None) -> None:
    """Render the proven selection only, then validate the finished rendition."""
    approved_duration = _duration(approved, profile.minimum)
    approved_timeline = _timeline(approved)
    if not frame_stats_supported():
        raise ValueError("This FFmpeg build cannot verify original frame selection; install FFmpeg 6.1 or newer")
    mode, expected_frames = selection_mode(original, approved, spec, original_digest, output.parent, lock_fd, progress)
    video, _, _ = _streams(original)
    encoding = profile.encoding(video.get("codec_name", ""))
    if not _geometry(video) or not _sdr(video) or video.get("pix_fmt") != profile.pixel_format:
        raise ValueError(f"{original.name}: unsupported original's geometry, scan type or color")
    width, height = video["width"], video["height"]
    if width * profile.height != height * profile.width:
        raise ValueError(f"{original.name}: unsupported aspect ratio")
    if not profile.allow_upscale and (width < profile.width or height < profile.height):
        raise ValueError(f"{original.name}: profile would require upscaling")
    estimated = int(approved_duration * encoding.bitrate / 8)
    if shutil.disk_usage(output.parent).free < estimated * 2 + SPACE_MARGIN:
        raise ValueError("Insufficient free space for the marketplace rendition")
    filters = (f"scale={profile.width}:{profile.height}:flags=lanczos,setsar=1,"
               "setparams=range=limited:color_primaries=bt709:color_trc=bt709:colorspace=bt709")
    settings = ["-c:v", encoding.encoder, "-profile:v", encoding.profile.lower(),
                "-b:v", str(encoding.bitrate), "-pix_fmt", profile.pixel_format,
                "-color_range", "tv", "-colorspace", "bt709",
                "-color_trc", "bt709", "-color_primaries", "bt709"]
    if encoding.codec == "hevc":
        settings += ["-x265-params", "high-tier=0"]
    if progress:
        progress(f"Encoding pass 1/{encoding.passes}")
    if encoding.passes == 2:
        passlog = str(output.parent / "pass")
        command = render_command(original, float(spec["start"]), float(spec["end"]), mode,
                                 [*settings, "-pass", "1", "-passlogfile", passlog,
                                  "-f", "null", "-"], video_filter=filters)
        _encode(command, original, lock_fd)
        settings += ["-pass", "2", "-passlogfile", passlog]
        if progress:
            progress("Encoding pass 2/2")
    stats = output.parent / "render.pts"
    command = render_command(original, float(spec["start"]), float(spec["end"]), mode,
                             [*settings, *frame_stats_args(stats), "-tag:v", encoding.tag, "-movflags", "+faststart",
                              "-f", profile.container, str(output)], video_filter=filters)
    _encode(command, original, lock_fd)
    if progress:
        progress("Checking frames, timing and format")
    if frame_signature(stats) != expected_frames:
        raise ValueError(f"{approved.name}: rendition changed the selected original frames")
    validate(output, profile)
    output_duration = _duration(output, profile.minimum)
    if (_timeline(output) != approved_timeline
            or not _same_sample_timing(approved, output, approved_duration, output_duration)):
        raise ValueError(f"{approved.name}: rendition changed the approved frame timing or duration")
    rendition, _, _ = _streams(output)
    if _rate(rendition) != _rate(video):
        raise ValueError(f"{approved.name}: rendition changed the original frame rate")


def _encode(command: list[str], original: Path, lock_fd: int | None) -> None:
    try:
        # Inherit the preparation lock so a terminated parent cannot leave an
        # active encoder racing cleanup or a retry.
        subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=900,
                       pass_fds=() if lock_fd is None else (lock_fd,))
    except subprocess.CalledProcessError as error:
        detail = error.stderr.decode(errors="replace").strip().splitlines()
        raise ValueError(f"{original.name}: FFmpeg rendering failed ({detail[-1] if detail else error.returncode})") from error
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError(f"{original.name}: FFmpeg could not finish rendering") from error
