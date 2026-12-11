"""Cover-only video harvest: open the viewer with a real mouse click.

Regression for the 2026-12-11 OOTD test, where muse.ai labelled the
attachment ...-presentation-video and showed only a poster <img> (blob: URL)
while the <video> element never mounted on its own, so _wait_attachment
waited out the full 10-minute timeout and the generated video was lost.

Run directly. --probe PATH prints the same fixture outcomes for any engine
source. No account, network, browser, sleeps, or third-party test framework
is required.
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
    names = {"_wait_attachment", "_open_video_viewer", "_click_point",
             "_clean_model_text", "_media_refusal_text", "_media_status_pending",
             "_media_service_busy"}
    methods = [n for n in engine.body if (isinstance(n, ast.FunctionDef) and n.name in names) or (
        isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and (
            t.id.startswith("_SERVICE_BUSY") or t.id.startswith("_VIDEO_"))
            for t in n.targets))]
    module = ast.Module(body=[
        ast.ClassDef(name="MuseGenerationError", bases=[ast.Name(id="RuntimeError", ctx=ast.Load())],
                     keywords=[], body=[ast.Pass()], decorator_list=[]),
        ast.ClassDef(name="MuseModelRefusalError", bases=[ast.Name(id="MuseGenerationError", ctx=ast.Load())],
                     keywords=[], body=[ast.Pass()], decorator_list=[]),
        ast.ClassDef(name="MuseServiceBusyError", bases=[ast.Name(id="MuseGenerationError", ctx=ast.Load())],
                     keywords=[], body=[ast.Pass()], decorator_list=[]),
        ast.ClassDef(name="Waiter", bases=[], keywords=[], body=methods, decorator_list=[]),
    ], type_ignores=[])
    scope = {"re": re, "json": json,
             "log": SimpleNamespace(warning=lambda *a, **k: None, info=lambda *a, **k: None)}
    exec(compile(ast.fix_missing_locations(module), str(path), "exec"), scope)
    return scope


def scenario(source, timeout=45, mount_at=None, baseline_sources=None):
    """Cover-only video attachment; the viewer mounts a real <video> at
    mount_at (fake seconds) after the click, or never when mount_at is None."""
    scope = load_waiter(source)
    clock = SimpleNamespace(now=0.0)

    def sleep(seconds):
        clock.now += seconds
    scope["time"] = SimpleNamespace(time=lambda: clock.now, sleep=sleep)
    waiter = scope["Waiter"]()
    clicks = []

    def js(script):
        if "getBoundingClientRect" in script:
            return json.dumps({"x": 100, "y": 200})
        if "querySelectorAll('video')" in script:
            if mount_at is not None and clock.now >= mount_at:
                return json.dumps({"src": "blob:generated-video", "w": 720, "h": 1280,
                                   "area": 720 * 1280})
            return json.dumps(None)
        return json.dumps({"cnt": 1, "txt": "Here's your video", "tail": "Here's your video",
                           "stop": False, "path": "/thread/fixture"})
    waiter.page = SimpleNamespace(js=js, send=lambda *a, **k: clicks.append(a))
    waiter._scroll_bottom = lambda: None
    waiter.attachments = lambda: [{"tid": "hatch-chat-attachment-presentation-video",
                                   "src": "blob:cover", "vSrc": "", "iSrc": "blob:cover",
                                   "hasVideo": False, "hasImg": True, "w": 720, "h": 1280}]
    try:
        result = waiter._wait_attachment("", timeout, "video",
                                         baseline_sources=set(baseline_sources or ()))
        outcome = "video" if result and result.get("vSrc") else "timeout"
        return {"outcome": outcome, "elapsed": round(clock.now, 1), "clicks": len(clicks),
                "vSrc": (result or {}).get("vSrc")}
    except scope["MuseGenerationError"] as exc:
        return {"outcome": type(exc).__name__, "elapsed": round(clock.now, 1),
                "clicks": len(clicks), "error": str(exc)}


def cases(source):
    return {
        # The viewer opens and the <video> mounts: the harvest succeeds fast.
        "viewer_opens": scenario(source, mount_at=2.0),
        # The viewer never mounts a video: still times out, cover never counts.
        "viewer_never_mounts": scenario(source, mount_at=None),
        # The cover is a reference item uploaded this time: never attempted.
        "cover_is_baseline": scenario(source, mount_at=2.0,
                                       baseline_sources={"blob:cover"}),
    }


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--probe":
        print(json.dumps(cases(sys.argv[2]), ensure_ascii=False, sort_keys=True))
        return
    source = ROOT / "engine.py"
    result = cases(source)
    opened = result["viewer_opens"]
    assert opened["outcome"] == "video", opened
    assert opened["vSrc"] == "blob:generated-video", opened
    assert opened["clicks"] == 2, opened  # one real click = press + release
    assert opened["elapsed"] < 10, opened
    never = result["viewer_never_mounts"]
    assert never["outcome"] == "timeout" and 45 <= never["elapsed"] < 46, never
    assert never["clicks"] == 2, never  # attempted once, then kept waiting
    baseline = result["cover_is_baseline"]
    assert baseline["outcome"] == "timeout" and 45 <= baseline["elapsed"] < 46, baseline
    assert baseline["clicks"] == 0, baseline
    # The mounted-video scan must exclude the Muse avatar/charm animation.
    text = (ROOT / "engine.py").read_text(encoding="utf-8")
    assert "charm" in text and "avatar" in text, "avatar/charm exclusion missing"
    assert "data-hatch-video-wrapper" in text, "video wrapper selector missing"
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    print(f"PASS: {len(result)} cover-only video viewer cases")


if __name__ == "__main__":
    main()
