from datetime import timedelta

import pytest

from server.home_assistant import CameraCollector
from server.models import (
    ROI,
    ImageSource,
    MeterConfig,
    VisualReference,
    micro_m3,
    timestamp,
    utcnow,
)
from server.ocr import Pipeline, Recognition
from server.reading_resolution import Observation, resolve_reading


def views(*pairs):
    return list(pairs)


def reading(raw, alternatives, wheel=None, dial=None):
    details = []
    for i, digit in enumerate(raw.replace(".", "")):
        detail = {"digit": i, "used_for_reading": True, "kind": "digit",
                  "recognitions": [(digit, .98)] * 2 if digit != "?" else [(None, 0.)] * 2}
        if i in alternatives:
            groups = alternatives[i]
            detail.update(primary_recognitions=groups[0], assist_recognitions=groups[1])
        if wheel and i == wheel[0]:
            detail.update(wheel[1])
        if dial and i == dial[0]:
            detail.update(kind="analog", **dial[1])
        details.append(detail)
    return Recognition(raw, 0 if "?" in raw else .98, "ambiguous_digit" if "?" in raw else "candidate", {"digits": details})


def run(candidate, previous="00420.8742", elapsed=1800, observation=None, cfg=None, history=()):
    now = utcnow()
    checkpoint = {"value_micro": micro_m3(previous), "captured_at": timestamp(now - timedelta(seconds=elapsed)), "source": "Docker"}
    config = cfg or MeterConfig(id="water", name="Water", decimal_places=4, min_confidence=.8)
    return resolve_reading(candidate, config, now, now, checkpoint, history, observation, "latest")


def test_history_filters_optical_candidates_for_all_digits_and_requires_confirmation():
    candidate = reading("0042?.5772", {4: (views(("0", .92), ("1", .96), ("2", .90)),
                                               views(("0", .95), ("1", .94), ("2", .91)))})
    final, value, reason, _, audit = run(candidate, elapsed=1800)
    assert candidate.raw_value == "0042?.5772" and final.raw_value == "00421.5772"
    assert value is None and reason == "reading_needs_confirmation"
    assert audit["eliminated"] == {"below_last_reading": 1, "above_physical_flow_limit": 1}
    assert set(audit["resolved_digits"][0]["constraints"]) == set(audit["eliminated"])
    prior = Observation(micro_m3(final.raw_value), utcnow() - timedelta(seconds=2), "previous")
    final, value, reason, _, audit = run(candidate, observation=prior)
    assert (value, reason, audit["selected_value"]) == (421577200, "accepted", "00421.5772")


def test_history_never_fills_an_unobserved_digit_and_typical_flow_never_breaks_a_tie():
    candidate = reading("0042?.57?2", {4: (views(("1", .99)), views(("1", .95)))})
    _, value, reason, _, audit = run(candidate)
    assert value is None and reason == "ambiguous_digit" and audit["candidates"]["7"] == []
    candidate.details["digits"][7].update(primary_recognitions=views(("3", .91), ("4", .94)),
                                          assist_recognitions=views(("3", .93), ("4", .96)))
    _, value, reason, _, audit = run(candidate, history=[{"rate_lph": 30., "source": "Docker"}] * 4)
    assert value is None and reason == "ambiguous_digit"
    assert audit["status"] == "multiple_plausible" and audit["usual_flow_lph"] == 30


def test_repeated_model_agreement_cannot_bypass_whole_wheel_calibration():
    wheel = (4, {"wheel_policy": "calibration_required",
                 "wheel_views": [{"phase": 7., "completed_digit": "7", "score": .7, "center_score": .86}] * 2})
    raw = reading("0042?.0252", {4: (views(("7", .96)), views(("7", .84)))}, wheel=wheel)
    repeated = Observation(micro_m3("00427.0252"), utcnow() - timedelta(seconds=2), "previous")
    _, value, reason, _, audit = run(raw, previous="00423.4977", elapsed=86400, observation=repeated)
    assert value is None and reason == "ambiguous_digit"
    assert "proposed_value" not in audit
    assert audit["eliminated"] == {"whole_wheel_needs_calibration": 1}
    assert audit["candidates"]["4"][0]["digit"] == "7"

    raw.details["digits"][4]["glyph_candidates"] = {"4": .91}
    _, value, reason, _, audit = run(raw, previous="00423.4977", elapsed=86400)
    assert value is None and reason == "reading_needs_confirmation" and audit["proposed_value"] == "00424.0252"
    matching = Observation(micro_m3("00424.0251"), utcnow() - timedelta(seconds=2), "previous")
    _, value, reason, _, audit = run(raw, previous="00423.4977", elapsed=86400, observation=matching)
    assert (value, reason, audit["selected_value"]) == (424025200, "accepted", "00424.0252")


@pytest.mark.parametrize("low,expected", [("8", "00420.5998"), ("1", "00420.5901")])
def test_wheel_carry_uses_completed_lower_decade_and_wraps(low, expected):
    wheel = (7, {"wheel_views": [{"phase": 9.9, "completed_digit": "9", "score": .92, "center_score": .98},
                                {"phase": 0.1, "completed_digit": "0", "score": .93, "center_score": .98}],
                 "possible_transition": ["9", "0"]})
    candidate = reading(f"00420.59?{low}", {7: (views(("9", .94), ("0", .96)), views(("9", .93), ("0", .94)))}, wheel=wheel)
    selected, _, reason, _, audit = run(candidate, previous="00420.5800")
    assert selected.raw_value == expected and reason == "reading_needs_confirmation"
    assert audit["eliminated"] == {"inconsistent_wheel_carry": 1}


def test_coupled_carries_constrain_two_uncertain_wheels_in_the_same_reading():
    split = {"wheel_views": [{"phase": 9.9, "completed_digit": "9", "score": .92, "center_score": .98},
                             {"phase": 0.1, "completed_digit": "0", "score": .93, "center_score": .98}],
             "possible_transition": ["9", "0"]}
    models = (views(("9", .94), ("0", .96)), views(("9", .93), ("0", .94)))
    candidate = reading("0042?.?902", {4: models, 5: models}, wheel=(4, split))
    candidate.details["digits"][5].update(split)
    config = MeterConfig(id="water", name="Water", decimal_places=4, max_step_m3=30)
    selected, _, reason, _, audit = run(candidate, previous="00420.0000", elapsed=86400, cfg=config)
    assert selected.raw_value == "00429.9902" and reason == "reading_needs_confirmation"
    assert audit["eliminated"] == {"inconsistent_wheel_carry": 3}


def test_needle_near_tick_resolves_only_when_supported_and_bounds_eliminate_a_sector():
    pointer = (8, {"analog_views": [{"phase": 2.98, "score": .91, "uncertainty": .04},
                                    {"phase": 3.03, "score": .94, "uncertainty": .04}]})
    raw = reading("00420.874?", {}, dial=pointer)
    _, value, reason, _, audit = run(raw, previous="00420.8743")
    assert value is None and reason == "reading_needs_confirmation"
    assert audit["eliminated"] == {"below_last_reading": 1}
    assert audit["proposed_value"] == "00420.8743"


def test_second_photo_can_advance_after_independent_resolution():
    observation = Observation(420874200, utcnow() - timedelta(seconds=2), "earlier")
    cfg = MeterConfig(id="water", name="Water", decimal_places=4, min_confidence=.8, max_rate_lph=80)
    candidate = reading("00420.87?3", {7: (views(("4", .94)), views(("4", .95)))})
    _, value, reason, _, audit = run(candidate, observation=observation, cfg=cfg)
    assert (value, reason) == (420874300, "accepted")
    assert audit["status"] == "confirmed"


def test_provisional_reading_cannot_make_its_own_ambiguous_confirmation():
    observation = Observation(420874400, utcnow() - timedelta(seconds=2), "earlier")
    pointer = (8, {"analog_views":[{"phase":3.98,"score":.94,"uncertainty":.13},
                                 {"phase":3.91,"score":.95,"uncertainty":.13}]})
    candidate = reading("00420.874?", {}, dial=pointer)
    _, value, reason, _, audit = run(candidate, observation=observation)
    assert value is None and reason == "ambiguous_digit"
    assert audit["viable_count"] == 2 and audit["selected_value"] is None


def test_hard_flow_limit_holds_after_confirmation_and_long_gap_can_exceed_review_threshold():
    raw = reading("00423.3007", {})
    observation = Observation(423300700, utcnow() - timedelta(seconds=2), "earlier")
    _, value, reason, _, _ = run(raw, elapsed=1, observation=observation)
    assert value is None and reason == "implausible_increase"
    _, value, reason, rate, _ = run(raw, elapsed=86400, observation=observation)
    assert (value, reason, rate) == (423300700, "accepted", None)
    _, value, reason, _, _ = run(raw, elapsed=86400)
    assert value is None and reason == "large_step_needs_confirmation"


def test_stale_confirmation_does_not_block_a_new_clean_reading():
    raw = reading("00420.8742", {})
    expired = Observation(160875000, utcnow() - timedelta(seconds=121), "expired")
    _, value, reason, rate, _ = run(raw, observation=expired)
    assert (value, reason, rate) == (420874200, "accepted", 0.)


def test_phase_model_needs_independent_corroboration_from_the_next_dial():
    wheel = (7, {"wheel_views": [{"phase": .6, "completed_digit": "0", "score": .71, "center_score": .01}]*2,
                 "enhanced_wheel_views": [{"phase": .6, "completed_digit": "0", "score": .93, "center_score": .01}]*2})
    candidate = reading("00420.87?7", {}, wheel=wheel, dial=(8, {}))
    _, value, reason, _, audit = run(candidate, previous="00420.8700")
    assert value is None and reason == "reading_needs_confirmation"
    assert audit["resolved_digits"][0]["sources"]["neighbor_dial"] == .98
    impossible_phase = reading("00420.87?1", {}, wheel=wheel, dial=(8, {}))
    _, value, reason, _, audit = run(impossible_phase, previous="00420.8700")
    assert value is None and reason == "ambiguous_digit" and audit["viable_count"] == 1


@pytest.mark.parametrize("completed,incoming", [(0, "1"), (9, "0")])
def test_weak_incoming_digit_is_eliminated_before_carry_but_not_near_rollover(completed, incoming):
    wheel = (7, {"wheel_views": [{"phase": completed+.6, "completed_digit": str(completed), "score": .71}]*2,
                 "enhanced_wheel_views": [{"phase": completed+.6, "completed_digit": str(completed), "score": .93}]*2})
    alternatives = {7: (views((incoming, .66)), [])}
    candidate = reading("00420.87?7", alternatives, wheel=wheel, dial=(8, {}))
    _, value, reason, _, audit = run(candidate, previous="00420.8700")
    assert value is None and reason == "reading_needs_confirmation"
    assert audit["proposed_value"] == f"00420.87{completed}7"
    assert audit["eliminated"] == {"visible_incoming_digit": 1}
    # A model really corroborating the second character leaves both readings open.
    strong = reading("00420.87?7", {7:(views((incoming, .85)), views((incoming, .86)))}, wheel=wheel, dial=(8, {}))
    assert run(strong, previous="00420.8700")[4]["viable_count"] == 2
    near_carry = reading("00420.87?8", alternatives, wheel=wheel, dial=(8, {}))
    assert run(near_carry, previous="00420.8700")[4]["viable_count"] == 2


def test_pointer_tip_can_narrow_a_sector_but_preserves_a_tick_conflict():
    calibrated = [{"phase": 3.9,"score": .94,"uncertainty": .13}, {"phase": 3.93,"score": .95,"uncertainty": .13}]
    tip = [{"phase":phase,"score": .65,"radial_support": .91} for phase in (3.8,3.83,3.81,3.82)]
    tip[3]["score"] = .52
    candidate = reading("00420.875?", {}, dial=(8,{"analog_views":calibrated,"pointer_tip_views":tip}))
    _, _, reason, _, audit = run(candidate)
    assert reason == "reading_needs_confirmation"
    assert audit["proposed_value"] == "00420.8753"
    assert audit["eliminated"] == {"outside_pointer_tip_sector": 1}
    tip[2]["phase"] = 3.98
    _, _, reason, _, audit = run(candidate)
    assert reason == "ambiguous_digit" and audit["viable_count"] == 2


def test_dark_pointer_tip_needs_radial_support_and_calibration_on_the_same_side():
    calibrated = [{"phase": 3.9,"score": .94,"uncertainty": .13}, {"phase": 3.93,"score": .95,"uncertainty": .13}]
    tip = [{"phase":phase,"score": .53,"radial_support": .94} for phase in (3.83,3.8,3.82,3.81)]
    candidate = reading("00420.875?", {}, dial=(8,{"analog_views":calibrated,"pointer_tip_views":tip}))
    assert run(candidate)[4]["proposed_value"] == "00420.8753"
    calibrated[1]["phase"] = 4.01
    assert run(candidate)[4]["viable_count"] == 2
    calibrated[1]["phase"] = 3.93
    tip[0]["radial_support"] = tip[1]["radial_support"] = .82
    assert run(candidate)[4]["viable_count"] == 2


def test_pointer_tip_and_precise_position_can_veto_opposite_sector_reference(image, monkeypatch):
    position = {"analog_views":[{"phase":3.9,"score":.94,"uncertainty":.13}, {"phase":3.89,"score":.95,"uncertainty":.13}],
                "pointer_position_verified":True,"analog_policy":"verified_pointer_shape"}
    tip = [{"phase":phase,"score":.67,"radial_support":.92} for phase in (3.83,3.8,3.82,3.81)]
    monkeypatch.setattr("server.ocr.recognize_pointer", lambda *args: position)
    monkeypatch.setattr("server.ocr.recognize_sector", lambda *args: {"results":[("4",.94),("4",.98)],
        "analog_policy":"verified_sector_consensus"})
    monkeypatch.setattr("server.ocr.pointer_tip_evidence", lambda *args: tip)
    cfg = MeterConfig(id="water",name="Water",decimal_places=1,rois=[ROI(x=0,y=0,w=.5,h=1),
        ROI(x=.5,y=0,w=.5,h=1,kind="analog",visual_references=[VisualReference(id="a"*32,value=4,kind="sector")])])

    class Text:
        def digit(self, _patch):
            return "1",.98

    result = Pipeline(Text(),recognition_loader=lambda _cfg,_index:[object()]).run(image,cfg)
    assert result.raw_value == "1.?"
    assert result.details["digits"][1]["rejected_sector_reference"] == "4"
    assert result.details["digits"][1]["pointer_tip_views"] == tip
    monkeypatch.setattr("server.ocr.recognize_sector", lambda *args: {"results":[("4",.99),("4",.99)],
        "analog_policy":"verified_sector_reference"})
    assert Pipeline(Text(),recognition_loader=lambda _cfg,_index:[object()]).run(image,cfg).raw_value == "1.4"


def test_better_agreeing_exposure_and_glyph_are_not_penalized_by_a_weaker_view():
    base = {"phase": 3.1, "completed_digit": "3", "score": .78, "center_score": .76}
    wheel = {"wheel_views": [base]*2, "enhanced_wheel_views": [{**base,"center_score": .89}]*2}
    candidate = reading("00420.87?7", {7:(views(("3", .92)), [])}, wheel=(7,wheel))
    _, _, reason, _, audit = run(candidate, previous="00420.8700")
    assert reason == "reading_needs_confirmation" and audit["candidates"]["7"][0]["score"] == .89
    candidate = reading("00420.87?7", {}, wheel=(7,{"wheel_views":[base]*2,"glyph_candidates":{"3":.84}}))
    _, _, reason, _, audit = run(candidate, previous="00420.8700")
    assert reason == "reading_needs_confirmation" and audit["candidates"]["7"][0]["score"] == .84


@pytest.mark.parametrize("test_only", [True, False])
def test_camera_resolves_with_same_logic_and_preserves_raw_ocr(client, image, test_only, monkeypatch):
    cfg = client.service.store.config("house")
    cfg.source = ImageSource(kind="home_assistant", camera_entity="camera.meter")
    client.service.save_config(cfg)

    class Camera:
        count = 0

        def snapshot(self, entity):
            self.count += 1
            return image + bytes([self.count])

    camera = Camera()
    start = utcnow() - timedelta(seconds=5)
    monkeypatch.setattr("server.home_assistant.utcnow", lambda: start + timedelta(seconds=camera.count))
    collector = CameraCollector(client.service, camera)
    client.pipeline.run = lambda _data, _cfg: reading("123.?57", {3: (views(("3", .95), ("4", .98)),
                                                                       views(("3", .95), ("4", .98)))})
    before = len(client.service.store.all("SELECT * FROM readings"))
    result = collector.capture("house", test_only=test_only)
    assert camera.count == 2 and result.get("would_accept", result.get("accepted"))
    assert result["raw_value"] == "123.?57"
    assert result["details"]["reading_resolution"]["selected_value"] == "123.457"
    assert result["details"]["capture"]["attempts"][0]["reason"] == "reading_needs_confirmation"
    assert len(client.service.store.all("SELECT * FROM readings")) == before + (0 if test_only else 1)


def test_upload_confirmation_rejects_repeated_image(client, image):
    client.pipeline.run = lambda _data, _cfg: reading("123.?57", {3: (views(("3", .95), ("4", .98)),
                                                                       views(("3", .95), ("4", .98)))})
    service = client.service
    begin = utcnow() - timedelta(seconds=6)
    first = service.process("house", "first", begin, image)
    duplicate = service.process("house", "next", begin + timedelta(seconds=2), image)
    confirmed = service.process("house", "third", begin + timedelta(seconds=4), image + b"second-frame")
    assert first["reason"] == "reading_needs_confirmation" and not first["accepted"]
    assert duplicate["reason"] == "conflicting_captures" and not duplicate["accepted"]
    assert confirmed["accepted"] and confirmed["value_m3"] == "123.457000"


def test_first_proposal_on_last_retry_gets_one_confirmation_photo(client, image, monkeypatch):
    cfg = client.service.store.config("house")
    cfg.source = ImageSource(kind="home_assistant", camera_entity="camera.meter")
    client.service.save_config(cfg)

    class Camera:
        count = 0

        def snapshot(self, entity):
            self.count += 1
            return image + bytes([self.count])

    camera = Camera()
    start = utcnow() - timedelta(seconds=5)
    monkeypatch.setattr("server.home_assistant.utcnow", lambda: start + timedelta(seconds=camera.count))
    collector = CameraCollector(client.service,camera)

    def recognize(_data, _cfg):
        alternatives = {3:(views(("4", .94)), views(("4", .95)))} if camera.count >= 3 else {}
        return reading("123.?57",alternatives)

    client.pipeline.run = recognize
    result = collector.capture("house")
    assert camera.count == 4 and result["would_accept"]
    assert result["resolved_value"] == "123.457"
    assert len(client.service.store.all("SELECT * FROM readings")) == 1
