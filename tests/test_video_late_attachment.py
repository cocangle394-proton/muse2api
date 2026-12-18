"""Deterministic regression for successful media text preceding a late video.

Run directly. --probe PATH prints the same fixture outcomes for any engine source.
No account, network, browser, sleeps, or third-party test framework is required.
"""
import ast
import json
from pathlib import Path
import re
import sys
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]


def load_waiter(path):
    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    engine = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "MuseEngine")
    names = {"_wait_attachment", "_clean_model_text", "_media_refusal_text", "_media_status_pending",
             "_media_service_busy", "_media_quota_exhausted", "_click_builtin_option", "_open_video_viewer"}
    methods = [n for n in engine.body if (isinstance(n, ast.FunctionDef) and n.name in names) or (
        isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and (
            t.id.startswith("_SERVICE_BUSY") or t.id.startswith("_QUOTA_EXHAUSTED"))
                                          for t in n.targets))]
    module = ast.Module(body=[
        ast.ClassDef(name="MuseGenerationError", bases=[ast.Name(id="RuntimeError", ctx=ast.Load())],
                     keywords=[], body=[ast.Pass()], decorator_list=[]),
        ast.ClassDef(name="MuseModelRefusalError", bases=[ast.Name(id="MuseGenerationError", ctx=ast.Load())],
                     keywords=[], body=[ast.Pass()], decorator_list=[]),
        ast.ClassDef(name="MuseServiceBusyError", bases=[ast.Name(id="MuseGenerationError", ctx=ast.Load())],
                     keywords=[], body=[ast.Pass()], decorator_list=[]),
        ast.ClassDef(name="MuseQuotaExhaustedError", bases=[ast.Name(id="MuseGenerationError", ctx=ast.Load())],
                     keywords=[], body=[ast.Pass()], decorator_list=[]),
        ast.ClassDef(name="Waiter", bases=[], keywords=[], body=methods, decorator_list=[]),
    ], type_ignores=[])
    scope = {"re": re, "json": json,
             "log": SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None,
                                    debug=lambda *a, **k: None)}
    exec(compile(ast.fix_missing_locations(module), str(path), "exec"), scope)
    return scope


def scenario(source, text, ready_at=25, timeout=90, later_text=None, stop_until=0, cover=False,
             viewer=None, option_click="", wrapper=False):
    scope = load_waiter(source)
    clock = SimpleNamespace(now=0.0)
    def sleep(seconds):
        clock.now += seconds
    scope["time"] = SimpleNamespace(time=lambda: clock.now, sleep=sleep)
    waiter = scope["Waiter"]()
    def state(_script):
        current = later_text[1] if later_text and clock.now >= later_text[0] else text
        return json.dumps({"cnt": 1, "txt": current, "tail": current,
                           "stop": clock.now < stop_until, "path": "/thread/fixture"})
    waiter.page = SimpleNamespace(js=state)
    waiter._scroll_bottom = lambda: None
    def attachments():
        if ready_at is not None and clock.now >= ready_at:
            return [{"tid": "hatch-chat-attachment-presentation-video", "src": "blob:result",
                     "vSrc": "blob:result", "hasVideo": True, "w": 720, "h": 1280}]
        if cover:
            return [{"tid": "hatch-chat-attachment-presentation-video", "src": "blob:cover",
                     "vSrc": "", "hasVideo": False, "hasImg": True, "w": 720, "h": 1280,
                     "videoWrapper": wrapper}]
        return []
    waiter.attachments = attachments
    # Since Dec 2026 the chat only draws a video cover: the viewer must supply
    # the real source before it counts; when the assistant only replies with
    # text and offers a channel choice, _click_builtin_option is the fallback
    # (stubbed here to count the calls).
    option_calls = []
    waiter._open_video_viewer = lambda att, deadline: (
        {"src": viewer["src"], "vSrc": viewer["src"], "w": viewer["w"],
         "h": viewer["h"], "hasVideo": True} if viewer else None)
    def click_option():
        option_calls.append(clock.now)
        return option_click
    waiter._click_builtin_option = click_option
    try:
        result = waiter._wait_attachment("", timeout, "video")
        outcome = "video" if result and result.get("vSrc") else "timeout"
        return {"outcome": outcome, "elapsed": round(clock.now, 1),
                "vSrc": (result or {}).get("vSrc"), "option_calls": len(option_calls)}
    except scope["MuseGenerationError"] as exc:
        return {"outcome": type(exc).__name__, "elapsed": round(clock.now, 1), "error": str(exc),
                "option_calls": len(option_calls)}


def cases(source):
    claim = "The video has been generated, with exactly the requested specs: 720x1280 portrait, 6 seconds long. Video not found"
    first_frame = "I generated it using the image you uploaded this round as the first frame, with no post-processing. Verified: 720x1280, 9:16 portrait, 10.00 seconds."
    en = "The video has been generated successfully. Video not found"
    result = {}
    for label, text in (("cn_claim", claim), ("cn_claim_first_frame", first_frame),
                        ("cn_ready", "The video is ready, 6 seconds long."),
                        ("cn_short", "Generated, waiting for the attachment to load."),
                        ("en_claim", en), ("en_ready", "Your video is ready."),
                        ("verified_report", "verified generated artifact")):
        for delay in (15, 30, 60):
            result[f"{label}_{delay}"] = scenario(source, text, ready_at=delay)
    result["claim_no_attachment"] = scenario(source, claim, ready_at=None, timeout=45)
    result["first_frame_no_attachment"] = scenario(source, first_frame, ready_at=None, timeout=45)
    result["claim_only_cover"] = scenario(source, claim, ready_at=None, timeout=45, cover=True)
    # New poster-only attachment (data-hatch-video-wrapper): only a viewer-resolved
    # real source counts as a delivery; an unresolvable cover keeps waiting.
    result["cover_viewer_resolved"] = scenario(source, claim, ready_at=None, timeout=45, cover=True,
                                               wrapper=True,
                                               viewer={"src": "blob:viewer", "w": 1280, "h": 720})
    result["cover_viewer_unavailable"] = scenario(source, claim, ready_at=None, timeout=45, cover=True,
                                                  wrapper=True, viewer=None)
    # Assistant only replies with text and offers a "use the built-in channel"
    # option: it should be auto-clicked instead of waiting forever.
    option_text = ("Pick one way to proceed: wait until the Muse channel is available, "
                   "then generate this kitten video — or use the built-in channel "
                   "for this kitten video only")
    result["builtin_option_clicked"] = scenario(source, option_text, ready_at=None, timeout=45,
                                                option_click="use the built-in channel for this kitten video only")
    result["builtin_option_absent"] = scenario(source, option_text, ready_at=None, timeout=45)
    result["stop_lifecycle"] = scenario(source, claim, ready_at=30, stop_until=20)
    quota_reply = ("This one still can't be generated: the built-in video channel's rolling 24-hour quota "
                   "is still in its exhausted cycle; it will auto-generate and deliver this version after the quota recovers.")
    result["quota_exhausted_fast_fail"] = scenario(source, quota_reply, ready_at=None, timeout=45,
                                                   option_click="it will auto-generate and deliver this version after the quota recovers")
    result["quota_recovered_not_false_positive"] = scenario(
        source, "Rolling 24-hour video quota has recovered; video generated, waiting for attachment.", ready_at=20)
    refusal = "The video was not generated: video generation is not supported in your account's country/region yet."
    result["explicit_refusal"] = scenario(source, refusal)
    result["claim_then_refusal"] = scenario(source, claim, later_text=(12, refusal))
    for label, text in (
        ("negated_cn", "The video was not generated successfully. Please try again."),
        ("first_frame_prompt_only", "I generated a prompt using the image you uploaded as the first frame."),
        ("first_frame_question", "Have I generated it using the image you uploaded as the first frame?"),
        ("first_frame_delivery_failed", "I generated it using the image you uploaded as the first frame, but could not provide the video."),
        ("negated_en", "The video has not been generated successfully. Please try again."),
        ("negated_contraction", "Your video hasn't been generated. Please try again."),
        ("negated_could_not", "The video could not be generated."),
        ("negated_couldnt", "The video couldn't be generated."),
        ("negated_none", "No video has been generated."),
        ("claim_then_upload_failed", "The video was generated, but the upload failed."),
        ("failed_after_claim", "The video was generated, but later processing failed, so no video is available."),
    ):
        result[label] = scenario(source, text)
    return result


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--probe":
        print(json.dumps(cases(sys.argv[2]), ensure_ascii=False, sort_keys=True))
        return
    source = ROOT / "engine.py"
    result = cases(source)
    for name, item in result.items():
        if name.startswith(("cn_claim_", "cn_ready_", "cn_short_", "en_claim_", "en_ready_", "verified_report_")):
            assert item["outcome"] == "video", (name, item)
            assert item["elapsed"] >= int(name.rsplit("_", 1)[1]), (name, item)
        elif name in ("claim_no_attachment", "claim_only_cover", "cover_viewer_unavailable",
                      "first_frame_no_attachment"):
            assert item["outcome"] == "timeout" and 45 <= item["elapsed"] < 46, (name, item)
        elif name == "cover_viewer_resolved":
            assert item["outcome"] == "video" and item["vSrc"] == "blob:viewer", (name, item)
        elif name == "builtin_option_clicked":
            # The stub never answers, so it clicks up to the limit of 3; on a real page one click makes the assistant continue generating
            assert item["option_calls"] == 3, (name, item)
        elif name == "builtin_option_absent":
            # With no clickable option, only a limited number of probes (one per 3 s), never every poll
            assert 1 <= item["option_calls"] <= 4, (name, item)
        elif name == "stop_lifecycle":
            assert item["outcome"] == "video" and item["elapsed"] >= 30, (name, item)
        elif name == "quota_exhausted_fast_fail":
            assert item["outcome"] == "MuseQuotaExhaustedError" and item["elapsed"] < 15, (name, item)
            assert item["option_calls"] == 0, (name, item)
        elif name == "quota_recovered_not_false_positive":
            assert item["outcome"] == "video" and item["elapsed"] >= 20, (name, item)
        else:
            assert item["outcome"] == "MuseModelRefusalError", (name, item)
            assert item["elapsed"] < 25, (name, item)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    print(f"PASS: {len(result)} late-video, deadline, cover and refusal cases")


if __name__ == "__main__":
    main()
