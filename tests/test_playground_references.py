"""API Playground reference inputs (admin.html only): the Image card and the
Video card must offer URL + file-picker references with previews, and
runImage()/runVideo() must send them as `images` / `videos` — the exact
field names the backend already accepts. No live server, no browser."""
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

checks = 0


def expect(cond, msg):
    global checks
    checks += 1
    if not cond:
        raise AssertionError(msg)


def main():
    html = (ROOT / "admin.html").read_text(encoding="utf-8")

    # --- 1) The inline <script> must parse as valid JS ---
    scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
    expect(len(scripts) == 1, f"expected exactly one inline script block, got {len(scripts)}")
    node = shutil.which("node")
    if node:
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
            f.write(scripts[0])
            path = f.name
        try:
            rc = subprocess.run([node, "--check", path], capture_output=True).returncode
        finally:
            os.unlink(path)
        expect(rc == 0, "admin.html inline script must be valid JS (node --check failed)")
    else:
        print("  (node not available; JS syntax check skipped)")

    # --- 2) Image card: URL input + image file picker + preview list ---
    for token in ('id="imgRefUrl"', 'id="imgRefFile" accept="image/*" multiple',
                  'id="imgRefList"', "addRefUrl('img')", "addRefFiles(this,'img')",
                  "Reference image (optional)"):
        expect(token in html, f"image card missing {token!r}")

    # --- 3) Video card: image group + video group ---
    for token in ('id="vidImgRefUrl"', 'id="vidImgRefFile" accept="image/*" multiple',
                  'id="vidImgRefList"', "addRefUrl('vidImg')",
                  'id="vidRefUrl"', 'id="vidRefFile" accept="video/*"',
                  'id="vidRefList"', "addRefUrl('vid')", "addRefFiles(this,'vid')",
                  "Reference video (optional)", "Motion reference"):
        expect(token in html, f"video card missing {token!r}")
    expect('id="vidRefFile" accept="video/*" multiple' not in html,
           "video reference picker must take a single motion reference")

    # --- 4) runImage / runVideo send references only when attached ---
    img_fn = re.search(r"async function runImage\(\)\{(.*?)\n\}\n\nasync function runVideo",
                       html, re.S)
    expect(img_fn is not None, "runImage() not found")
    img_src = img_fn.group(1)
    expect("if (imgRefs.length) body.images = imgRefs.map(r => r.value);" in img_src,
           "runImage must add images only when references are attached")
    expect("'/v1/images/tasks'" in img_src, "runImage must still post to /v1/images/tasks")
    expect("JSON.stringify({prompt, size:" not in img_src,
           "runImage must build the body conditionally, not as one inline literal")

    vid_fn = re.search(r"async function runVideo\(\)\{(.*?)\n\}\n\n/\* =+ Official repo",
                       html, re.S)
    expect(vid_fn is not None, "runVideo() not found")
    vid_src = vid_fn.group(1)
    expect("if (vidImgRefs.length) body.images = vidImgRefs.map(r => r.value);" in vid_src,
           "runVideo must add images only when image references are attached")
    expect("if (vidRefs.length) body.videos = vidRefs.map(r => r.value);" in vid_src,
           "runVideo must add videos only when a video reference is attached")
    expect("'/v1/videos'" in vid_src, "runVideo must still post to /v1/videos")
    expect("setTimeout(tick, 4000)" in vid_src, "runVideo polling must be untouched")

    # --- 5) Reference helpers: previews with remove, 10-item cap ---
    for token in ("const imgRefs = []", "const vidImgRefs = []", "const vidRefs = []",
                  "function addRefUrl", "function addRefFiles", "function removeRef",
                  "function renderRefs", "MAX_PLAY_REFS = 10",
                  'new FileReader()', 'readAsDataURL',
                  '<video src="${esc(it.value)}" preload="metadata"',
                  '<img src="${esc(it.value)}"'):
        expect(token in html, f"reference helpers missing {token!r}")

    # --- 6) CSS for the preview list exists ---
    expect(".ref-list{" in html and ".ref-item{" in html,
           "preview CSS (.ref-list / .ref-item) missing")

    # --- 7) i18n entries for the new strings ---
    for s in ("Reference image (optional)", "Reference video (optional)",
              "The model keeps the character / style from the reference image.",
              "Motion reference: the model copies the movement from this video",
              "Add URL", "Choose files…", "Choose file…",
              "Please enter a URL first", "At most 10 reference items in total"):
        expect(f'"{s}' in html, f"i18n entry missing for {s!r}")

    # --- 8) The field names the UI sends are the ones the backend reads ---
    with tempfile.TemporaryDirectory() as home:
        os.environ.update(MUSE2API_HOME=home, MUSE2API_PROFILE_ROOT=home,
                          MUSE2API_KEY="test-only")
        spec = importlib.util.spec_from_file_location(
            "muse_playground_candidate", ROOT / "app.py")
        app = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = app
        spec.loader.exec_module(app)
        expect(app._image_references(app.ImageRequest(
            prompt="x", images=["https://example.com/a.png",
                                "data:image/png;base64,AAAA"])) ==
            ["https://example.com/a.png", "data:image/png;base64,AAAA"],
            "image task endpoint must accept the images list the UI sends")
        expect(app._video_references(app.VideoRequest(
            prompt="x", images=["https://example.com/a.png"],
            videos=["https://example.com/b.mp4"])) ==
            ["https://example.com/a.png", "https://example.com/b.mp4"],
            "video endpoint must accept the images + videos lists the UI sends")
        expect(app.MAX_REFERENCE_IMAGES == 10,
               "client cap (10) must match the server cap")

    # --- 9) Chat card: account picker + send + serving account ---
    for token in ('id="chatInput"', 'id="chatAccount"', 'id="chatBtn"',
                  'onclick="runChat()"', 'onclick="clearChat()"',
                  'id="chatRes"', 'id="chatLog"', 'Chat test',
                  'POST /v1/chat/completions', 'Auto (rotate)',
                  'function runChat', 'function clearChat',
                  'function refreshPlaygroundAccounts',
                  'function accountLabel',
                  'body.account_id = accountId',
                  "res.headers.get('x-muse-account')",
                  'if (opts.returnHeaders) return {data, headers: r.headers};',
                  '.chat-log{', '.chat-msg.user{', '.chat-msg.assistant{'):
        expect(token in html, f"chat card missing {token!r}")
    expect('refreshPlaygroundAccounts();' in html,
           "playground account dropdowns must refresh when the pool loads")
    chat_fn = re.search(r"async function runChat\(\)\{(.*?)\n\}\nfunction clearChat",
                        html, re.S)
    expect(chat_fn is not None, "runChat() not found")
    expect("'/v1/chat/completions'" in chat_fn.group(1),
           "runChat must post to /v1/chat/completions")
    expect("chatHistory.push({role: 'user', content: text})" in chat_fn.group(1),
           "runChat must keep the conversation history")
    expect("messages: chatHistory" in chat_fn.group(1),
           "runChat must send the full history")

    # --- 10) Image + video cards: account picker + serving account ---
    for token in ('id="imgAccount"', 'id="vidAccount"',
                  'const imgAcc = $(\'imgAccount\').value;',
                  'const vidAcc = $(\'vidAccount\').value;',
                  'if (imgAcc) body.account_id = imgAcc;',
                  'if (vidAcc) body.account_id = vidAcc;',
                  'accountLabel(r.account)', 'accountLabel(s.account)'):
        expect(token in html, f"media card missing {token!r}")

    print(f"test_playground_references: {checks} checks passed")


if __name__ == "__main__":
    main()
