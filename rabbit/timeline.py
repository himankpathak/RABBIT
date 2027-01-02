"""Readable job history built from worker events, including earlier log formats."""

import re

from .history import duration, size, trial_text


def profile_name(name):
    return {"live": "VQ", "grain": "Film grain", "anime": "Anime"}.get(name, name)


def log_message(row):
    """Format the visible technical summary. Leave the expandable JSON untouched."""
    if trial := trial_text(row):
        return trial
    text = row.get("message", "")
    text = re.sub(r"(?<![\w.])(\d{1,18}) bytes\b", lambda m: size(int(m[1])), text)
    return re.sub(r"retained bytes=(\d{1,18})\b", lambda m: f"retained {size(int(m[1]))}", text)


def source_details(result):
    info = []
    if result.get("source_codec"):
        info.append(result["source_codec"].upper())
    if result.get("width") and result.get("height"):
        info.append(f"{result['width']} × {result['height']}")
    if result.get("fps"):
        info.append(f"{result['fps']:g} fps")
    if result.get("duration_seconds"):
        info.append(duration(result["duration_seconds"]))
    if result.get("video_kbps"):
        info.append(f"{result['video_kbps']:,.0f} kbps video")
    if result.get("estimated_retained_bytes"):
        info.append(
            f"{size(result['estimated_retained_bytes'])} estimated for other streams and container"
        )
    return info


def profile_details(row):
    route = {
        "queue": "Queue override",
        "folder": "Folder rule",
        "auto": "Grain detection",
        "cli": "Command line",
        "default": "Default",
    }.get(row.get("route"))
    hint = row.get("grain_hint")
    return (
        route,
        f"Preset {row['preset']}" if "preset" in row else None,
        f"Tune {row['tune']}" if "tune" in row else None,
        f"Grain check suggested {profile_name(hint)}" if hint in ("live", "grain") else None,
    )


def describe_estimate(step, row, job):
    parts = step["parts"]
    crf = row.get("search_crf", row.get("crf"))
    if crf is not None:
        parts.append(f"CRF {crf}")
    if row.get("sample_vmaf") is not None:
        parts.append(f"VMAF {row['sample_vmaf']:.2f}")
    parts.append(f"{size(row['predicted_bytes'])} estimated")
    savings = row.get("savings_percent")
    total = row.get("input_bytes") or job.get("input_bytes")
    if savings is None and total:
        savings = 100 * (total - row["predicted_bytes"]) / total
    if savings is not None:
        parts.append(f"{abs(savings):.1f}% {'smaller' if savings >= 0 else 'larger'}")
        minimum = row.get("min_savings")
        if minimum is not None and savings < minimum:
            parts.append(f"Below {minimum:g}% minimum savings")
            step["tone"] = "warning"


def build(rows, job, masked):
    """Keep one summary per quality target, even when a search tests many CRFs."""
    steps = []
    result = job or {}
    search = None
    # Older workers recorded the winning estimate only in the decision.
    estimates = {}
    for entry in rows:
        if entry.get("event") in ("estimate", "decision") and entry.get("predicted_bytes"):
            estimates.setdefault(entry.get("target_vmaf"), entry)

    def add(title, *parts, tone=""):
        steps.append(
            {
                "time": row.get("timestamp"),
                "title": title,
                "parts": list(filter(None, parts)),
                "tone": tone,
            }
        )
        return steps[-1]

    for row in rows:
        kind = row.get("event") or "log"
        if kind in ("detected", "retry"):
            add(
                "Queued" if kind == "detected" else "Retrying",
                size(row.get("input_bytes", result.get("input_bytes"))),
            )
        elif kind == "started":
            add("Started", *source_details(result))
        elif kind == "profile":
            add(f"{profile_name(row.get('profile', 'live'))} profile", *profile_details(row))
        elif kind == "scale":
            width = row.get("search_width") or result.get("search_width")
            height = row.get("search_height") or result.get("search_height")
            add("Testing a downscale", f"{width} × {height}" if width and height else None)
        elif kind == "search":
            target = row.get("target_vmaf")
            search = add(f"VMAF target {target}" if target else "Searching for a CRF", tone="search")
            search["trials"] = []
            if estimate := estimates.get(target):
                describe_estimate(search, estimate, result)
        elif kind == "sample" and search is not None:
            estimate = estimates.get(row.get("target_vmaf"), {})
            if trial := trial_text(row, estimate.get("crf")):
                search["trials"].append(trial)
        elif kind == "search_miss" and search is not None:
            search["parts"].append("No CRF met the quality and size limits")
            search["tone"] = "warning"
        elif kind == "bitrate_budget" and search is not None:
            rate, limit = row.get("predicted_video_kbps"), row.get("max_average_video_kbps")
            if not search["parts"] and row.get("crf") is not None:
                search["parts"].append(f"CRF {row['crf']}")
            if rate is not None and limit:
                search["parts"].append(f"{rate:,.0f} kbps video")
                if rate > limit:
                    search["parts"].append(f"Over {limit:,} kbps limit")
                    search["tone"] = "warning"
        elif kind in ("decision", "fallback"):
            if kind == "fallback":
                add(
                    "Switched to passthrough",
                    "Encoded file saved too little space",
                    f"{size(row['discarded_encode_bytes'])} discarded"
                    if row.get("discarded_encode_bytes")
                    else None,
                    tone="warning",
                )
            elif row.get("action") == "encode":
                crf = row.get("crf")
                add(
                    f"Encoding AV1 at CRF {crf}" if crf is not None else "Encoding AV1",
                    f"Target VMAF {row['target_vmaf']}" if row.get("target_vmaf") else None,
                    f"{row['encode_bit_depth']}-bit" if row.get("encode_bit_depth") else None,
                    f"Estimated time {duration(row['predicted_encode_seconds'])}"
                    if row.get("predicted_encode_seconds")
                    else None,
                    tone="encode",
                )
            else:
                reason = row.get("reason")
                explanation = {
                    "encoding disabled or outside supported encode formats": "Encoding disabled or unsupported input format",
                    "no CRF met quality and size constraints": "No CRF met the quality and size limits",
                    "insufficient whole-file savings": "Estimated savings were too low",
                }.get(reason, None if masked else reason)
                if reason == "below minimum input video bitrate":
                    explanation = f"Input video below {row['min_input_video_kbps']:,} kbps"
                add("Passthrough", explanation, tone="Passthrough")
        elif kind == "suspended":
            add("Paused")
        elif kind == "pause_ended":
            add("Resumed", f"Paused for {duration(row.get('paused_seconds'))}")
        elif (
            kind in ("bitrate_check", "bitrate_warning")
            and row.get("predicted_video_kbps")
            and row.get("output_video_kbps")
        ):
            limit = row.get("max_average_video_kbps") if kind == "bitrate_warning" else None
            add(
                "Video bitrate above search limit" if limit else "Video bitrate checked",
                f"{row['predicted_video_kbps']:,.0f} kbps estimated",
                f"{round(row['output_video_kbps'], 4):,} kbps measured" if limit
                else f"{row['output_video_kbps']:,.0f} kbps measured",
                f"{limit:,} kbps limit" if limit else None,
                tone="warning" if limit else "",
            )
        elif kind == "published":
            add(
                "Validation passed",
                "Decode verified" if row.get("decode_checked") else None,
                "Metadata cleaned" if row.get("metadata_checked") else None,
                tone="validation",
            )
        elif kind == "done":
            saved = row.get("saved_bytes")
            parts = [f"{size(row['output_bytes'])} output"] if row.get("output_bytes") else []
            if saved is not None:
                parts.append(f"{size(abs(saved))} {'saved' if saved >= 0 else 'larger'}")
            add(
                "Saved output" if not row.get("recovered") else "Recovered output",
                *parts,
                tone=result.get("label", "Encoded"),
            )
        elif kind in ("review", "failed", "interrupted"):
            retry = row.get("retry_after_seconds")
            reason = row.get("error") or row.get("reason") or ""
            summary = reason.strip().partition("\n")[0][:200]
            add(
                {
                    "review": "Needs review",
                    "failed": "Failed",
                    "interrupted": "Stopped and removed from the queue"
                    if row.get("removed_from_queue")
                    else "Stopped and kept in the queue",
                }[kind],
                None if masked or kind == "interrupted" else summary,
                f"Retry in {duration(retry)}" if retry else None,
                tone=kind.capitalize(),
            )
        elif row.get("level") in ("WARNING", "ERROR") and kind not in (
            "search_wait",
            "command_exit",
        ):
            add(
                kind.replace("_", " ").capitalize(),
                None if masked else log_message(row).partition("\n")[0][:200],
                tone="warning",
            )

    return steps
