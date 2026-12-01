"""A WKWebView window (the engine Tauri uses on macOS) with a labelled checkbox that gates a button (#49).

    python fixtures/webkit_checkbox.py <dir>          runs the window; writes <dir>/ready and <dir>/state.json
    python fixtures/webkit_checkbox.py <dir> verify   checks state.json independently of the client
"""

import json
from pathlib import Path
import sys

PAGE = """<!doctype html><html><head><meta charset="utf-8"><style>
body { font: 15px -apple-system, sans-serif; margin: 32px; background: #fff; }
label.ack { display: flex; align-items: center; gap: 10px; width: 560px; padding: 12px; border: 1px solid #ccc; }
button { margin-top: 18px; padding: 8px 14px; }
</style></head><body>
<h3>Review exact copy choices</h3>
<label class="ack"><input type="checkbox" id="ack"><span>I reviewed every destination, replacement and final order.</span></label>
<button id="copy" disabled>Confirm local image copy</button>
<p id="state">Not confirmed</p>
<script>
let changes = 0;
const ack = document.getElementById("ack"), copy = document.getElementById("copy"), state = document.getElementById("state");
function report() {
  copy.disabled = !ack.checked;
  state.textContent = ack.checked ? "Confirmed" : "Not confirmed";
  webkit.messageHandlers.state.postMessage(JSON.stringify({checked: ack.checked, changes: changes}));
}
ack.addEventListener("change", () => { changes += 1; report(); });
report();
</script></body></html>"""


def run(directory):
    import AppKit
    import Foundation
    import objc
    import WebKit

    directory.mkdir(parents=True, exist_ok=True)

    class StateHandler(AppKit.NSObject, protocols=[objc.protocolNamed("WKScriptMessageHandler")]):
        def userContentController_didReceiveScriptMessage_(self, controller, message):
            pending = directory / "state.tmp"
            pending.write_text(str(message.body()) + "\n", encoding="utf-8")
            pending.replace(directory / "state.json")
            (directory / "ready").touch()

    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyRegular)
    frame = Foundation.NSMakeRect(80, 120, 720, 420)
    style = AppKit.NSWindowStyleMaskTitled | AppKit.NSWindowStyleMaskClosable
    window = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        frame, style, AppKit.NSBackingStoreBuffered, False)
    window.setTitle_("Store listing")
    config = WebKit.WKWebViewConfiguration.alloc().init()
    handler = StateHandler.alloc().init()
    config.userContentController().addScriptMessageHandler_name_(handler, "state")
    view = WebKit.WKWebView.alloc().initWithFrame_configuration_(window.contentView().bounds(), config)
    window.setContentView_(view)
    view.loadHTMLString_baseURL_(PAGE, None)
    window.makeKeyAndOrderFront_(None)
    app.activateIgnoringOtherApps_(True)
    app.run()


def verify(directory):
    state = json.loads((directory / "state.json").read_text(encoding="utf-8"))
    print(json.dumps(state))
    # The client clicks the checkbox once (checked) and toggles it back once (unchecked).
    if state != {"checked": False, "changes": 2}:
        raise SystemExit(f"expected exactly two checkbox changes ending unchecked, got {state}")
    print("Exactly two checkbox changes, ending unchecked, recorded by the page itself")


if __name__ == "__main__":
    target = Path(sys.argv[1])
    verify(target) if sys.argv[2:] == ["verify"] else run(target)
