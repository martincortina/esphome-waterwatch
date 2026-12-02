"""Constrain optical hypotheses with counter mechanics and verified observations."""

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime
from itertools import product
from math import floor, prod
from statistics import median

from server.models import m3, micro_m3
from server.validation import max_increase_micro, timestamp_problem, validate

MIN_OPTICAL_SUPPORT = .5
INCOMING_DIGIT_SCORE_MARGIN = .15
MAX_HYPOTHESES = 512
MAX_DISPLAYED_HYPOTHESES = 16
CONFIRMATION_SECONDS = 120


@dataclass
class DigitCandidate:
    digit: str
    score: float
    sources: dict
    corroborated: bool = False
    exclusion: str | None = None


@dataclass(frozen=True)
class Observation:
    """One eligible interpretation of an independently retrieved camera frame."""

    value_micro: int
    captured_at: datetime
    image_sha256: str


def distinct_digits(passes, minimum=MIN_OPTICAL_SUPPORT):
    winners = {}
    for digit, score in passes:
        if isinstance(digit, str) and len(digit) == 1 and digit in "0123456789" and minimum <= score <= 1:
            winners[digit] = max(score, winners.get(digit, 0.))
    return winners


def winner(results, threshold):
    if len(results) == 2 and results[0][0] == results[1][0] and results[0][0] is not None:
        score = min(view[1] for view in results)
        if score >= threshold:
            return DigitCandidate(results[0][0], score, {"optical_consensus": score}, True)
    return None


def close_phases(views, distance):
    return len(views) == 2 and abs((views[0]["phase"] - views[1]["phase"] + 5) % 10 - 5) <= distance + 1e-9


def dial_candidates(views):
    if not close_phases(views, 4 / 36) or min(v["score"] for v in views) < MIN_OPTICAL_SUPPORT:
        return {}
    sectors = []
    for view in views:
        phase = view["phase"]
        uncertainty = view.get("uncertainty", 0.)
        if uncertainty > .3:
            return {}
        sectors.append({str(digit % 10) for digit in range(floor(phase - uncertainty - .08), floor(phase + uncertainty + .08) + 1)})
    return {digit: min(v["score"] for v in views) for digit in sectors[0] & sectors[1]}


def dial_tip_sector(tip, calibrated):
    # The tip can sharpen a *calibrated* estimate when colour changes broaden
    # its interval. Keep a margin from the tick and retain any conflict.
    if len(tip) != 4 or len(calibrated) != 2 or any(v.get("uncertainty", 1) > .2 for v in calibrated):
        return None
    # Three usable views still cover both colour representations and bands.
    # A weaker peak can contribute only with strong radial paint support.
    tip = [v for v in tip if v["score"] >= .58 and v["radial_support"] >= .78
           or v["score"] >= .5 and v["radial_support"] >= .85]
    if len(tip) < 3:
        return None
    anchor = calibrated[0]["phase"]
    nearby = [anchor + (v["phase"] - anchor + 5) % 10 - 5 for v in tip]
    center = median(nearby)
    if max(abs(phase - center) for phase in nearby) > .06:
        return None
    if any(abs((center - reference["phase"] + 5) % 10 - 5) > .22 for reference in calibrated):
        return None
    sector = floor(center) % 10
    if any(floor(center + margin) % 10 != sector for margin in (-.12, .12)):
        return None
    if any(floor(reference["phase"]) % 10 != sector for reference in calibrated):
        return None
    return str(sector)


def mechanical_transition(detail):
    """A visible split at a sector boundary may be checked against the next wheel."""
    views = detail.get("wheel_views", [])
    pair = detail.get("possible_transition")
    if not pair or len(pair) != 2 or not close_phases(views, .2):
        return None
    boundary = int(pair[1])
    if (str((boundary - 1) % 10) == pair[0]
            and all(abs((v["phase"] - boundary + 5) % 10 - 5) <= .2 + 1e-9 for v in views)):
        return pair
    return None


def sector_candidates(views):
    if not close_phases(views, .2):
        return {}
    first, second = views
    score = min(first["score"], second["score"])
    if (first["completed_digit"] == second["completed_digit"] and score >= MIN_OPTICAL_SUPPORT
            and all(.2 < v["phase"] % 1 < .8 for v in views)):
        return {first["completed_digit"]: score}
    return {}


def centered_candidate(views):
    if not close_phases(views, .2):
        return None
    digits = [floor(view["phase"] + .5) % 10 for view in views]
    if digits[0] != digits[1] or any(abs((view["phase"] - digit + 5) % 10 - 5) > .2 + 1e-9
                                    for view, digit in zip(views, digits, strict=True)):
        return None
    return str(digits[0]), min(view["center_score"] for view in views)


def digit_candidates(detail, threshold):
    if detail.get("status") == "poor_image_quality":
        return []
    verified = winner(detail.get("recognitions", []), threshold)
    if verified:
        return [verified]
    scores = defaultdict(dict)

    def add(source, options):
        for digit, score in options.items():
            scores[digit][source] = score

    if detail["kind"] == "analog":
        calibrated = detail.get("analog_views", [])
        add("pointer_bands", dial_candidates(calibrated))
        tip = dial_tip_sector(detail.get("pointer_tip_views", []), calibrated)
        return [DigitCandidate(d, evidence["pointer_bands"], evidence, True,
                               "outside_pointer_tip_sector" if tip in scores and d != tip else None)
                for d, evidence in sorted(scores.items())]

    primary = detail.get("primary_recognitions", [])
    assisted = detail.get("assist_recognitions", [])
    add("primary_model", distinct_digits(primary))
    add("secondary_model", distinct_digits(assisted))
    add("text_views", distinct_digits(detail.get("text_recognitions", detail.get("recognitions", []))))
    add("glyph_shape", detail.get("glyph_candidates", {}))
    views = detail.get("wheel_views", [])
    lifted_views = detail.get("enhanced_wheel_views", [])
    centered = centered_candidate(views)
    if centered:
        digit, score = centered
        lifted = centered_candidate(lifted_views)
        if lifted and lifted[0] == digit:
            score = max(score, lifted[1])
        if score >= MIN_OPTICAL_SUPPORT:
            add("wheel_center", {digit: score})
    else:
        raw_sectors = sector_candidates(views)
        add("wheel_sector", raw_sectors)
        enhanced = sector_candidates(lifted_views)
        add("wheel_exposure", {digit: score for digit, score in enhanced.items() if digit in raw_sectors})

    candidates = []
    for digit, evidence in scores.items():
        # A selected text result can be derived from either text model. Count
        # it as separate evidence only for adapters that expose no raw views.
        independent = [score for source, score in evidence.items()
                       if (source != "text_views" or not (primary or assisted)) and source != "wheel_exposure"]
        corroborated = len(independent) >= 2 or evidence.get("glyph_shape", 0.) >= threshold
        score = sorted(independent, reverse=True)[1] if len(independent) >= 2 else max(evidence.values())
        # A labelled shape is already supported by distinct photographs. A
        # weaker agreeing model view must not lower that independent score.
        score = max(score, evidence.get("glyph_shape", 0.))
        candidates.append(DigitCandidate(digit, score, evidence, corroborated))
    return sorted(candidates, key=lambda candidate: (-candidate.score, candidate.digit))


def corroborate_with_dial(choices, details, threshold):
    for index, (wheel, lower) in enumerate(zip(details, details[1:], strict=False)):
        pointer = winner(lower.get("recognitions", []), threshold)
        if wheel["kind"] != "digit" or lower["kind"] != "analog" or not pointer:
            continue
        views = wheel.get("enhanced_wheel_views", [])
        # The next dial marks the fractional progress of this wheel. Compare
        # against the entire verified sector, allowing limited phase-model error.
        low = int(pointer.digit) / 10 - .2
        high = low + .5
        if not views or not all(low <= v["phase"] % 1 <= high for v in views):
            continue
        for candidate in choices[index]:
            score = candidate.sources.get("wheel_exposure", 0.)
            if score >= threshold:
                candidate.corroborated = True
                candidate.sources["neighbor_dial"] = pointer.score
                candidate.score = max(candidate.score, min(score, pointer.score))
                # The digit entering the window can be mistaken for the completed
                # digit by character OCR. Discard only that weak text-only rival,
                # away from rollover and when both phase exposures agree.
                raw_views = wheel.get("wheel_views", [])
                if (int(pointer.digit) in range(2, 8) and len(raw_views) == len(views) == 2
                        and all(abs(raw["phase"] - lifted["phase"]) <= .2 + 1e-9
                                for raw, lifted in zip(raw_views, views, strict=True))):
                    incoming = str((int(candidate.digit) + 1) % 10)
                    for rival in choices[index]:
                        if (rival.digit == incoming and not rival.corroborated and rival.score < threshold
                                and rival.sources.keys() <= {"primary_model", "secondary_model", "text_views"}
                                and candidate.score - rival.score >= INCOMING_DIGIT_SCORE_MARGIN):
                            rival.exclusion = "visible_incoming_digit"


def respects_carry(digits, details):
    for pos, (digit, lower) in enumerate(zip(digits, digits[1:], strict=False)):
        pair = mechanical_transition(details[pos])
        # Use the next decimal decade only when it is on one side of the
        # rollover. Mid-cycle neighbours give no reliable directional cue.
        if pair and ((digit == pair[0] and int(lower) <= 2) or (digit == pair[1] and int(lower) >= 7)):
            return False
    return True


def usual_flow(history):
    rates = []
    for row in history:
        if row.get("source") in {"replacement", "reset", "rollover"}:
            break
        if row.get("rate_lph") is not None:
            rates.append(row["rate_lph"])
    return round(median(rates), 3) if len(rates) >= 3 else None


def frame_agrees(value, now, digest, observation, cfg, decimals):
    if observation is None or digest == observation.image_sha256:
        return False
    elapsed = (now - observation.captured_at).total_seconds()
    # Allow one display unit of quantisation between distinct snapshots.
    return 0 < elapsed <= CONFIRMATION_SECONDS and 0 <= value - observation.value_micro <= max_increase_micro(
        cfg, elapsed, tolerance=10**-decimals)


def resolve_reading(result, cfg, captured_at, now, previous, history=(), observation=None, image_sha256=""):
    """Return the optical interpretation, validation report and a possible confirmation frame."""
    details = [d for d in result.details.get("digits", []) if d.get("used_for_reading") and "kind" in d]
    decimals = cfg.decimal_places - cfg.ignored_decimal_digits
    choices = [digit_candidates(d, cfg.min_confidence) for d in details]
    corroborate_with_dial(choices, details, cfg.min_confidence)
    report = {"raw_value": result.raw_value, "raw_confidence": result.confidence, "selected_value": None, "resolved_digits": [],
              "candidates": {str(d["digit"]): [vars(c) for c in options] for d, options in zip(details, choices, strict=True)},
              "hypotheses": [], "eliminated": {}, "usual_flow_lph": usual_flow(history)}
    problem = timestamp_problem(cfg, captured_at, now, previous)
    if observation and not problem:
        age = (captured_at - observation.captured_at).total_seconds()
        if age > CONFIRMATION_SECONDS or previous and observation.captured_at <= datetime.fromisoformat(previous["captured_at"]):
            observation = None
    if previous and not problem:
        elapsed = (captured_at - datetime.fromisoformat(previous["captured_at"])).total_seconds()
        limit = previous["value_micro"] + max_increase_micro(cfg, elapsed)
        report["window"] = {"previous": m3(previous["value_micro"]), "maximum": m3(limit), "elapsed_seconds": elapsed}

    selected = result
    inferred = result.reason == "ambiguous_digit" or result.reason == "candidate" and result.confidence < cfg.min_confidence
    if inferred and previous and not problem and len(choices) > decimals and all(choices):
        if prod(map(len, choices)) > MAX_HYPOTHESES:
            report["status"] = "hypothesis_limit"
        else:
            viable = []
            eliminated = defaultdict(int)
            excluded_digits = defaultdict(lambda: [set() for _ in choices])

            def eliminate(note, combination, rejection):
                eliminated[rejection] += 1
                for position, candidate in enumerate(combination):
                    excluded_digits[rejection][position].add(candidate.digit)
                if len(report["hypotheses"]) < MAX_DISPLAYED_HYPOTHESES:
                    report["hypotheses"].append({**note, "reason": rejection})

            for combination in product(*choices):
                digits = "".join(c.digit for c in combination)
                text = digits[:-decimals] + "." + digits[-decimals:] if decimals else digits
                try:
                    value = micro_m3(text)
                except ValueError:
                    continue
                score = min(c.score for c in combination)
                note = {"value": text, "score": score}
                if value < previous["value_micro"]:
                    rejection = "below_last_reading"
                elif value > limit:
                    rejection = "above_physical_flow_limit"
                elif not respects_carry(digits, details):
                    rejection = "inconsistent_wheel_carry"
                else:
                    rejection = next((candidate.exclusion for candidate in combination if candidate.exclusion), None)
                if rejection:
                    eliminate(note, combination, rejection)
                    continue
                seconds = report["window"]["elapsed_seconds"]
                note["flow_lph"] = round((value - previous["value_micro"]) * 3.6 / seconds, 3)
                note["supported"] = score >= cfg.min_confidence and all(c.corroborated for c in combination)
                viable.append((note, combination))
            if observation:
                agreement = [frame_agrees(micro_m3(note["value"]), captured_at, image_sha256, observation, cfg, decimals)
                             for note, _ in viable]
                if any(agreement):
                    for (note, combination), agrees in zip(viable, agreement, strict=True):
                        if not agrees:
                            eliminate(note, combination, "inconsistent_with_previous_photo")
                    viable = [item for item, agrees in zip(viable, agreement, strict=True) if agrees]
            typical = report["usual_flow_lph"]
            viable.sort(key=lambda item: (-item[0]["score"], abs(item[0]["flow_lph"] - typical) if typical is not None else 0))
            report["hypotheses"] = ([note for note, _ in viable] + report["hypotheses"])[:MAX_DISPLAYED_HYPOTHESES]
            report["eliminated"] = dict(eliminated)
            report["viable_count"] = len(viable)
            if len(viable) == 1 and viable[0][0]["supported"]:
                interpretation, combination = viable[0]
                selected = replace(result, raw_value=interpretation["value"], confidence=interpretation["score"], reason="candidate")
                report["resolved_digits"] = [{"index": d["digit"], "digit": c.digit, "score": c.score, "sources": c.sources,
                                              "constraints": [reason for reason, digits in excluded_digits.items()
                                                              if digits[index] - {c.digit}]}
                                             for index, (d, c) in enumerate(zip(details, combination, strict=True))
                                             if not winner(d.get("recognitions", []), cfg.min_confidence)]
            else:
                report["status"] = "multiple_plausible" if len(viable) > 1 else "insufficient_evidence"

    value, reason, rate = validate(selected, cfg, captured_at, now, previous)
    if reason in {"accepted", "large_step_needs_confirmation"}:
        numeric = micro_m3(selected.raw_value)
        confirmed = frame_agrees(numeric, captured_at, image_sha256, observation, cfg, decimals)
        needs_confirmation = selected is not result or reason == "large_step_needs_confirmation"
        report["proposed_value"] = selected.raw_value
        report["image_sha256"] = image_sha256
        if observation is not None and not confirmed:
            value, rate, reason = None, None, "conflicting_captures"
            report["status"] = "awaiting_confirmation"
        elif needs_confirmation and not confirmed:
            value, rate = None, None
            if reason == "accepted":
                reason = "reading_needs_confirmation"
            report["status"] = "awaiting_confirmation"
        else:
            if confirmed and reason == "large_step_needs_confirmation":
                value, reason, rate = validate(selected, cfg, captured_at, now, previous, confirmed=True)
            report.update(selected_value=selected.raw_value, status="confirmed" if confirmed else "optical_consensus")
    report.setdefault("status", reason)
    report["reason"] = reason
    return selected, value, reason, rate, report
