"""Sample with ab-av1 and decide whether a full encode is worthwhile."""

import json
import logging
import math
import re
import statistics
import time
from dataclasses import dataclass

from . import grain, history, media, monitor
from .history import event as log_event
from .history import stage

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class VideoBudget:
    total: int
    retained: float
    seconds: float

    def predict(self, video_bytes):
        size = video_bytes + self.retained
        return {
            "predicted_bytes": round(size),
            "predicted_video_kbps": media.video_kbps(video_bytes, self.seconds),
            "savings_percent": (self.total - size) * 100 / self.total,
        }


class SearchProgress:
    """Sample counts are per CRF. The search chooses how many CRFs to try."""

    def __init__(self, target, encode, budget):
        self.budget = budget
        self.limits = {
            "target_vmaf": target,
            "max_encoded_percent": encode["max_encoded_percent"],
            "min_savings": encode["min_savings"],
            "max_average_video_kbps": encode.get("max_average_video_kbps", 0),
        }
        self.pending = {}
        self.counts = {}
        self.scores = {}
        self.fields = {"target": target, "attempt": 1, "phase": "Preparing samples"}
        self.publish()

    def publish(self, **fields):
        self.fields.update(fields, updated=time.time(), paused_seconds=monitor.paused_seconds())
        monitor.update(search=self.fields.copy())

    def report(self, crf, *, finished=False):
        # The JSON result and individual scores arrive on separate pipes in either order.
        if crf not in self.pending:
            return
        count = self.counts.get(crf)
        scores = self.scores.get(crf, {})
        sample = self.pending[crf]
        median = None
        if count == 1:
            median = sample["vmaf"]
        elif count and len(scores) == count:
            median = statistics.median(scores.values())
        elif not finished:
            return
        fields = {
            **self.limits,
            **self.budget.predict(sample["predicted_encode_size"]),
            "crf": crf,
            "sample_vmaf": sample["vmaf"],
            "median_vmaf": median,
            "sample": sample,
        }
        del self.pending[crf]
        log_event("sample", "%s", history.trial_text(fields), **fields)
        if self.fields.get("mean_crf") == crf:
            self.publish(median=median, savings_percent=fields["savings_percent"])

    def finish(self):
        for crf in list(self.pending):
            self.report(crf, finished=True)

    def __call__(self, stream, line):
        if stream is None:
            age = int(monitor.search_age(self.fields, monitor.paused_seconds(), time.time()))
            log_event(
                "search_wait",
                "ab-av1 still running. No progress update for %ds",
                age,
                quiet_seconds=age,
            )
            return
        if stream == "stdout":
            try:
                result = json.loads(line)
            except ValueError:
                return  # parse_search checks the complete protocol after exit.
            if isinstance(result, dict) and result.get("type") == "sample-encode-done":
                crf, mean = result.get("crf"), result.get("vmaf")
                size = result.get("predicted_encode_size")
                if not all(type(v) in (int, float) and math.isfinite(v) for v in (crf, mean, size)):
                    return
                self.pending[crf] = result
                self.publish(
                    mean=mean, mean_crf=crf, video_bytes=size, median=None, savings_percent=None
                )
                self.report(crf)
            return

        # Verbose output adds per-clip milestones. Only publish numeric fields,
        # since the raw diagnostics include paths to the video and samples.
        if "ab_av1::vmaf] vmaf " in line and self.fields.get("sample"):
            self.publish(phase="Scoring")
            return
        match = re.search(
            r"\] (encoding )?sample (\d+)/(\d+) crf (\d+(?:\.\d+)?)(?: VMAF (\d+(?:\.\d+)?))?", line
        )
        if not match:
            return
        encoding, index, total, crf, score = match.groups()
        index, total, crf = int(index), int(total), float(crf)
        self.counts[crf] = total
        if score:
            self.scores.setdefault(crf, {})[index] = float(score)
        if self.fields.get("crf", crf) != crf:
            self.fields["attempt"] += 1
        phase = "Encoding" if encoding else "Scored"
        self.publish(
            phase=phase,
            crf=crf,
            sample=index,
            total=total,
            completed=index - 1 if encoding else index,
        )
        log_event(
            "search_progress",
            "CRF %s · %s sample %s/%s%s",
            crf,
            phase,
            index,
            total,
            f" · VMAF {score}" if score else "",
            crf=crf,
            sample_index=index,
            sample_count=total,
            sample_vmaf=float(score) if score else None,
        )
        self.report(crf)


def parse_search(result):
    final = None
    for line in result.stdout.splitlines():
        event = json.loads(line)
        if event["type"] in ("crf-search-done", "crf-search-error"):
            final = event
    if result.returncode and final and final["type"] == "crf-search-error":
        return None
    if result.returncode or not final or final["type"] != "crf-search-done":
        raise RuntimeError(f"ab-av1 search failed: {result.stderr[-1500:]}")
    for field in ("crf", "vmaf", "predicted_encode_size", "predicted_encode_seconds"):
        if not math.isfinite(final[field]) or final[field] < 0:
            raise ValueError(f"Invalid search result for {field}")
    if not final["predicted_encode_size"]:
        raise ValueError("Empty size prediction")
    return final


def search(path, e, target, temp, scale=None, *, budget):
    cmd = [
        "ab-av1",
        "crf-search",
        "-i",
        path,
        "--encoder",
        "libsvtav1",
        "--preset",
        str(e["preset"]),
        "--pix-format",
        e["pixel_format"],
        "--min-vmaf",
        str(target),
        "--max-encoded-percent",
        str(e["max_encoded_percent"]),
        "--sample-every",
        e["sample_every"],
        "--min-samples",
        str(e["min_samples"]),
        "--sample-duration",
        e["sample_duration"],
        "--stdout-format",
        "json",
        "--temp-dir",
        temp,
    ]
    if "keyint" in e:
        cmd += ["--keyint", str(e["keyint"]), "--scd", "true"]
    for param in media.svt_params(e):
        cmd += ["--svt", param]
    if scale:
        # ab-av1 also applies --vfilter to the reference used to calculate VMAF.
        cmd += ["--vfilter", scale.filter]
    cmd.append("-v")
    stage("search")
    limit = e.get("max_video_kbps", 0)
    log_event(
        "search",
        "Searching VMAF %s%s",
        target,
        f" with a {limit} kbps video cap" if limit else "",
        target_vmaf=target,
        max_video_kbps=limit,
    )
    progress = SearchProgress(target, e, budget)
    result = media.execute(cmd, progress=progress)
    progress.finish()
    try:
        match = parse_search(result)
        if not match or match["vmaf"] < target:
            log_event(
                "search_miss",
                "No CRF met VMAF %s within the %s%% sample size limit",
                target,
                e["max_encoded_percent"],
                target_vmaf=target,
            )
        return match
    except ValueError, KeyError, TypeError, RuntimeError:
        log_event(
            "search_error",
            "Invalid or failed search",
            level=logging.ERROR,
            stdout=result.stdout,
            stderr=result.stderr,
        )
        raise


def candidate(e, profile, v, kbps, savings):
    base = e["baseline_vmaf"]
    if (
        not kbps
        or e["quality"] == "degraded"
        or v["codec_name"] not in profile
        or not e["min_height"] <= v["height"] <= e["max_height"]
        or v["width"] > e["max_width"]
    ):
        return base
    low, high, a, b, c = profile[v["codec_name"]]
    floor = a if kbps < low else b if kbps <= high else c
    proposed = next((score for threshold, score in e["candidates"] if savings >= threshold), base)
    return min(base, max(floor, proposed))


def estimate(result, prediction, target, min_savings):
    savings = prediction["savings_percent"]
    seconds = result["predicted_encode_seconds"]
    log_event(
        "estimate",
        "VMAF %s · mean %.2f · CRF %s · %s estimated · %.1f%% savings%s · %s",
        target,
        result["vmaf"],
        result["crf"],
        history.size(prediction["predicted_bytes"]),
        savings,
        f" (below {min_savings:g}% minimum)" if savings < min_savings else "",
        history.duration(seconds),
        target_vmaf=target,
        sample_vmaf=result["vmaf"],
        crf=result["crf"],
        **prediction,
        min_savings=min_savings,
        predicted_encode_seconds=seconds,
    )
    return savings


def can_encode(v, e):
    return (
        e["enabled"]
        and v["codec_name"] in e["codecs"]
        and v.get("field_order") in (None, "unknown", "progressive")
        and v.get("pix_fmt") in ("yuv420p", "yuv420p10le")
    )


def below_input_minimum(kbps, encode):
    return kbps is not None and kbps < encode.get("min_input_video_kbps", 0)


def grain_skip_reason(info, config, preview):
    detection = config.get("grain_detection", {})
    if detection.get("mode", "off") == "off":
        return "grain detection is off"
    if config.get("route", "default") != "default" or config["encode"]["profile"] != "live":
        return "automatic grain detection only runs on the default VQ profile"
    if media.duration(info) < detection["min_seconds"]:
        return f"shorter than {detection['min_seconds']} seconds"
    video = media.main_video(info)
    if not preview and not can_encode(video, config["encode"]):
        return "encoding disabled or unsupported input format"
    if video["width"] < grain.WIDTH or video["height"] < grain.HEIGHT:
        return f"smaller than the {grain.WIDTH}×{grain.HEIGHT} sample"
    return None


def tune_job(path, info, config, temp, metrics, *, preview=False):
    """Resolve one isolated config for both the search and the final mux."""
    e = config["encode"].copy()
    name = e["profile"]
    route = config.get("route", "default")
    reason = grain_skip_reason(info, config, preview)
    if not reason and not preview and e.get("min_input_video_kbps"):
        # Reuse the measurement in decide() so packet_scan reads the source only once.
        stage("bitrate")
        budget = media.budget(path, info, media.main_video(info), config["media"])
        config = {**config, "input_budget": budget}
        if below_input_minimum(budget[0], e):
            reason = "below minimum input video bitrate"
    if reason:
        metrics["grain_skipped"] = reason
    else:
        stage("grain_detection")
        hint = grain.suggest(path, info, config, temp, metrics)
        metrics["grain_hint"] = hint
        if config["grain_detection"]["mode"] == "auto" and hint == "grain":
            name, route = "grain", "auto"
    e["profile"] = name
    profile = config["profiles"][name]
    for key in ("preset", "tune"):
        if key in profile:
            e[key] = profile[key]
    history.set_profile(name)
    metrics.update(profile=name, route=route, preset=e["preset"], tune=e["tune"])
    log_event(
        "profile",
        "Profile %s (%s), preset %s, tune %s",
        name,
        route,
        e["preset"],
        e["tune"],
        **metrics,
    )
    return {**config, "encode": e}


def decide(path, info, config, temp, metrics=None):
    if metrics is None:
        metrics = {}
    e = config["encode"]
    v = media.main_video(info)
    metrics.update(
        source_codec=v["codec_name"],
        width=v["width"],
        height=v["height"],
        fps=media.fps(v),
        duration_seconds=media.duration(info),
        video_seconds=media.video_seconds(v, info),
        tracks=[s.get("codec_name") for s in info["streams"]],
    )
    log.info(
        "%s %sx%s %.3f fps %s transfer=%s %.1fs %s tracks=%s",
        v["codec_name"],
        v["width"],
        v["height"],
        media.fps(v),
        v.get("pix_fmt"),
        v.get("color_transfer"),
        media.duration(info),
        history.size(int(info["format"]["size"])),
        [s.get("codec_name") for s in info["streams"]],
    )
    if not can_encode(v, e):
        if rate := media.stream_rate(v):
            metrics["video_kbps"] = rate / 1000
        return None, "encoding disabled or outside supported encode formats", None
    stage("bitrate")
    kbps, retained = config.get("input_budget") or media.budget(path, info, v, config["media"])
    metrics.update(video_kbps=kbps, estimated_retained_bytes=round(retained))
    total = int(info["format"]["size"])
    if not kbps and 0 < retained < total:
        metrics["estimated_input_video_kbps"] = media.video_kbps(
            total - retained, metrics["video_seconds"]
        )
    log.info("Video kbps=%s estimated retained %s", kbps or "unknown", history.size(retained))
    if below_input_minimum(kbps, e):
        metrics["min_input_video_kbps"] = e["min_input_video_kbps"]
        return None, "below minimum input video bitrate", None
    metrics["encode_bit_depth"] = 10 if e["pixel_format"] == "yuv420p10le" else 8
    metrics["keyint_frames"] = media.keyframes(info, e)
    scale = media.plan_scale(v, e)
    if scale:
        metrics.update(search_width=scale.width, search_height=scale.height)
        log_event(
            "scale",
            "Testing %sx%s against a scaled reference",
            *scale,
            video_filter=scale.filter,
            search_width=scale.width,
            search_height=scale.height,
        )
    base = e["baseline_vmaf"]
    metrics["max_video_kbps"] = e.get("max_video_kbps", 0)
    average_limit = e.get("max_average_video_kbps", 0)
    metrics["max_average_video_kbps"] = average_limit
    budget = VideoBudget(total, retained, metrics["video_seconds"])

    def record_prediction(result, prediction, score):
        metrics.update(
            target_vmaf=score,
            sample_vmaf=result["vmaf"],
            search_crf=result["crf"],
            predicted_video_bytes=result["predicted_encode_size"],
            predicted_encode_seconds=result["predicted_encode_seconds"],
            **prediction,
        )

    targets = []
    if average_limit and e["quality"] != "degraded":
        targets = e.get("bitrate_vmaf_targets", [])
    reason = "no CRF met quality and size constraints"
    over_budget = None
    for target in (base, *targets):
        if over_budget is None:
            metrics["target_vmaf"] = target
        best = search(path, e, target, temp, scale, budget=budget)
        if not best or best["vmaf"] < target:
            continue
        prediction = budget.predict(best["predicted_encode_size"])
        savings = estimate(best, prediction, target, e["min_savings"])
        if savings < e["min_savings"]:
            reason = "insufficient whole-file savings"
            continue
        record_prediction(best, prediction, target)
        if not average_limit:
            break
        rate = prediction["predicted_video_kbps"]
        log_event(
            "bitrate_budget",
            "VMAF %s, CRF %s: estimated %.1f kbps video, limit %d kbps (%s)",
            target,
            best["crf"],
            rate,
            average_limit,
            "fits" if rate <= average_limit else "over budget",
            target_vmaf=target,
            crf=best["crf"],
            predicted_video_kbps=rate,
            max_average_video_kbps=average_limit,
        )
        if rate <= average_limit:
            return best["crf"], f"VMAF {target} within {average_limit} kbps video budget", scale
        over_budget = rate
    else:
        if over_budget is not None:
            raise media.Review(
                f"No eligible CRF met the {average_limit} kbps video average. "
                f"Last qualifying estimate was {over_budget:.1f} kbps at VMAF {metrics['target_vmaf']}."
            )
        return None, reason, None

    profile = config["profiles"][e["profile"]]
    target = candidate(e, profile, v, kbps, savings)
    if target < base:
        auto = profile["auto_lower"] and e["quality"] == "clean"
        log.info("Lower candidate %s, automatic selection=%s", target, auto)
        if auto:
            other = search(path, e, target, temp, scale, budget=budget)
            if other and other["vmaf"] >= target:
                prediction = budget.predict(other["predicted_encode_size"])
                gain = estimate(other, prediction, target, e["min_savings"]) - savings
                if gain >= e["min_extra_savings"]:
                    record_prediction(other, prediction, target)
                    return other["crf"], f"VMAF {target}, additional {gain:.2f}% savings", scale
            log.info("Lower target infeasible or too little gain")
    return best["crf"], f"baseline VMAF {base}", scale
