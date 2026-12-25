"""Live Linux Desktop verification for #154, #155, and #156 on ubuntu-24.04 (Xvfb + openbox + AT-SPI2).

Exercises BOTH:
1. A real Java Swing + Java ATK Wrapper (`libatk-wrapper-java`) desktop app mirroring
   Compose Multiplatform Desktop's ATK bridge stack (PassVault #154/#155 and Kirabot #156).
2. A real GTK 3 desktop app (`python3-gi`) with dynamic widget mutations, enabled-state flips,
   and password entry via `X11Session.press_keys` + `_linux_x11_paste_once`.

Designed to run strictly on GitHub Actions `ubuntu-24.04` runners inside `xvfb-run` + `dbus-run-session`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from automation import Automation
from desktop_driver import DesktopDriver
import snapshot_engine


SWING_APP_JAVA = r"""
import javax.swing.*;
import javax.swing.event.DocumentEvent;
import javax.swing.event.DocumentListener;
import java.awt.*;
import java.io.File;
import java.io.FileWriter;

public class SwingRegressionFixture {
    private static String lastPassword = "";
    private static String lastUsername = "";
    private static String lastDirectPaste = "";

    private static void writeState(File outFile) {
        try (FileWriter fw = new FileWriter(outFile, false)) {
            fw.write("{\"username\":\"" + esc(lastUsername)
                    + "\",\"password\":\"" + esc(lastPassword)
                    + "\",\"direct_paste\":\"" + esc(lastDirectPaste) + "\"}\n");
        } catch (Exception ignored) {}
    }

    private static String esc(String s) {
        return s.replace("\\", "\\\\").replace("\"", "\\\"");
    }

    public static void main(String[] args) {
        final File stateFile = new File(args[0]);
        SwingUtilities.invokeLater(() -> {
            JFrame frame = new JFrame("UITA Swing Regression Fixture");
            frame.setDefaultCloseOperation(JFrame.EXIT_ON_CLOSE);
            frame.setSize(640, 440);
            frame.setLocation(60, 60);

            JPanel root = new JPanel(new BorderLayout());

            // Screen 1: Welcome (reproduces #155 stale Welcome screen; Onboarding is NOT created until clicked!)
            JPanel welcome = new JPanel(new FlowLayout(FlowLayout.CENTER, 20, 40));
            JLabel welcomeLbl = new JLabel("Welcome to Regression Fixture");
            JButton getStarted = new JButton("Get started");
            getStarted.getAccessibleContext().setAccessibleName("Get started");
            welcome.add(welcomeLbl);
            welcome.add(getStarted);

            getStarted.addActionListener(e -> {
                JPanel onboarding = new JPanel();
                onboarding.setLayout(new BoxLayout(onboarding, BoxLayout.Y_AXIS));
                JTextField userField = new JTextField(20);
                userField.getAccessibleContext().setAccessibleName("Username");
                JPasswordField passField = new JPasswordField(20);
                passField.getAccessibleContext().setAccessibleName("Master password");
                JPasswordField directPasteField = new JPasswordField(20);
                directPasteField.getAccessibleContext().setAccessibleName("Confirm password");
                JButton continueBtn = new JButton("Continue");
                continueBtn.getAccessibleContext().setAccessibleName("Continue");
                continueBtn.setEnabled(false);
                JButton openDialogBtn = new JButton("Change model");
                openDialogBtn.getAccessibleContext().setAccessibleName("Change model");
                JPanel dynamicPanel = new JPanel(new FlowLayout());

                Runnable updateState = () -> {
                    lastUsername = userField.getText();
                    lastPassword = new String(passField.getPassword());
                    lastDirectPaste = new String(directPasteField.getPassword());
                    continueBtn.setEnabled(!lastUsername.isEmpty() && !lastPassword.isEmpty());
                    writeState(stateFile);
                };
                DocumentListener dl = new DocumentListener() {
                    public void insertUpdate(DocumentEvent ev) { updateState.run(); }
                    public void removeUpdate(DocumentEvent ev) { updateState.run(); }
                    public void changedUpdate(DocumentEvent ev) { updateState.run(); }
                };
                userField.getDocument().addDocumentListener(dl);
                passField.getDocument().addDocumentListener(dl);
                directPasteField.getDocument().addDocumentListener(dl);

                openDialogBtn.addActionListener(ev0 -> {
                    dynamicPanel.removeAll();
                    JButton setupBtn = new JButton("Set up provider");
                    setupBtn.getAccessibleContext().setAccessibleName("Set up provider");
                    setupBtn.addActionListener(ev -> {
                        dynamicPanel.removeAll();
                        dynamicPanel.revalidate();
                        dynamicPanel.repaint();
                    });
                    dynamicPanel.add(setupBtn);
                    dynamicPanel.revalidate();
                    dynamicPanel.repaint();
                });

                onboarding.add(new JLabel("Onboarding Form"));
                onboarding.add(userField);
                onboarding.add(passField);
                onboarding.add(directPasteField);
                onboarding.add(continueBtn);
                onboarding.add(openDialogBtn);
                onboarding.add(dynamicPanel);

                root.removeAll();
                root.add(onboarding, BorderLayout.CENTER);
                root.revalidate();
                root.repaint();
            });

            root.add(welcome, BorderLayout.CENTER);
            frame.setContentPane(root);
            frame.setVisible(true);
            frame.toFront();
            writeState(stateFile);
        });
    }
}
"""


GTK_APP_PY = r"""
import json
import sys
from pathlib import Path
import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk

state_path = Path(sys.argv[1])
win = Gtk.Window(title="UITA GTK Regression Fixture")
win.set_default_size(560, 360)
win.move(80, 80)
win.connect("destroy", Gtk.main_quit)

box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
win.add(box)

pw_entry = Gtk.Entry()
pw_entry.set_visibility(False)
pw_entry.get_accessible().set_name("GTK Secret")
box.pack_start(pw_entry, False, False, 4)

save_btn = Gtk.Button(label="GTK Continue")
save_btn.set_sensitive(False)
box.pack_start(save_btn, False, False, 4)

modal_btn = Gtk.Button(label="Open GTK Panel")
box.pack_start(modal_btn, False, False, 4)

extra_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
box.pack_start(extra_box, False, False, 4)

def dump_state(*_a):
    txt = pw_entry.get_text()
    save_btn.set_sensitive(bool(txt))
    state_path.write_text(json.dumps({"gtk_password": txt}), encoding="utf-8")

pw_entry.connect("changed", dump_state)

def on_open(_btn):
    for child in list(extra_box.get_children()):
        extra_box.remove(child)
    added = Gtk.Button(label="GTK Dynamic Action")
    def on_close(_b):
        for child in list(extra_box.get_children()):
            extra_box.remove(child)
        extra_box.show_all()
    added.connect("clicked", on_close)
    extra_box.pack_start(added, False, False, 4)
    extra_box.show_all()

modal_btn.connect("clicked", on_open)
dump_state()
win.show_all()
win.present()
Gtk.main()
"""


class _LiveSession:
    id = "live-linux-reg"
    target = "linux"
    size = (1280, 800)

    def __init__(self):
        self.deadline = time.monotonic() + 300.0

    def capture(self):
        return None


def _wait_node(driver: DesktopDriver, predicate, *, timeout_s=20.0, desc="node"):
    deadline = time.monotonic() + timeout_s
    last = None
    while time.monotonic() < deadline:
        snap = driver.tree({"limit": 600})
        last = snap
        for n in snap.get("nodes") or ():
            if predicate(n):
                return snap, n
        time.sleep(0.25)
    raise AssertionError(f"Timed out waiting for {desc}; last snapshot nodes={len((last or {}).get('nodes') or ())}")


def _focus_window(driver: DesktopDriver, title_substr: str):
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        for w in driver.windows():
            if title_substr in (w.get("title") or ""):
                driver.window_action("windows.focus", {"id": w["id"]})
                time.sleep(0.25)
                return w["id"]
        time.sleep(0.25)
    raise AssertionError(f"Window matching {title_substr!r} never appeared")


def verify_swing_jaw(tmp: Path):
    print("=== Verifying live Swing + Java ATK Wrapper (#154, #155, #156) ===", flush=True)
    java_file = tmp / "SwingRegressionFixture.java"
    java_file.write_text(SWING_APP_JAVA, encoding="utf-8")
    subprocess.run(["javac", str(java_file)], check=True)
    state_file = tmp / "swing_state.json"

    jaw_jar = Path("/usr/share/java/java-atk-wrapper.jar")
    jni_dir = "/usr/lib/x86_64-linux-gnu/jni"
    assert jaw_jar.is_file(), f"Missing {jaw_jar}"
    cmd = [
        "java",
        f"-Djava.library.path={jni_dir}",
        "-Djavax.accessibility.assistive_technologies=org.GNOME.Accessibility.AtkWrapper",
        "-cp",
        f"{tmp}:{jaw_jar}",
        "SwingRegressionFixture",
        str(state_file),
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    driver = DesktopDriver(None, "linux")
    auto = Automation(_LiveSession(), driver)
    try:
        _focus_window(driver, "UITA Swing Regression Fixture")
        # Quick diagnostic check on standalone desktop_linux_atspi --atspi-serve worker startup/timing
        import select as _select
        probe = subprocess.Popen(
            ["/usr/bin/python3", str(ROOT / "desktop_linux_atspi.py"), "--atspi-serve"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1,
        )
        try:
            t_p0 = time.monotonic()
            r1, _, _ = _select.select([probe.stdout], [], [], 10.0)
            ready_line = probe.stdout.readline().strip() if r1 else "<TIMEOUT_READY>"
            t_ready = (time.monotonic() - t_p0) * 1000
            snap_line = "<SKIPPED>"
            t_snap = 0.0
            if ready_line == "READY":
                probe.stdin.write("SNAPSHOT 600\n")
                probe.stdin.flush()
                t_s0 = time.monotonic()
                r2, _, _ = _select.select([probe.stdout], [], [], 10.0)
                snap_line = probe.stdout.readline() if r2 else "<TIMEOUT_SNAP>"
                t_snap = (time.monotonic() - t_s0) * 1000
                probe.stdin.write("QUIT\n")
                probe.stdin.flush()
            try:
                _, perr = probe.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                probe.kill()
                _, perr = probe.communicate(timeout=2)
            print(
                f"Worker probe: ready={ready_line!r} ({t_ready:.1f}ms) snap_len={len(snap_line)} "
                f"snap_preview={snap_line[:80]!r} ({t_snap:.1f}ms) stderr={perr!r}",
                flush=True,
            )
        finally:
            if probe.poll() is None:
                probe.kill()
        snap1, get_started = _wait_node(
            driver,
            lambda n: (n.get("name") or "") == "Get started" and n.get("enabled"),
            desc="Swing 'Get started' button",
        )
        assert snap1["performance"]["engine"] == "linux_atspi_worker", snap1["performance"]
        assert not any((n.get("name") or "") == "Continue" for n in snap1["nodes"]), "Onboarding should not exist yet"
        print(f"Swing snap1 ok: engine={snap1['performance']['engine']} nodes={len(snap1['nodes'])}", flush=True)

        # Click 'Get started' and verify next persistent snapshot is NOT frozen on Welcome (#155/#156)
        status, reply = auto.execute(
            {"request_id": "sw-1", "command": "element.click", "params": {"selector": {"name": "Get started"}}}
        )
        assert status == 200 and reply["ok"], reply

        snap2, cont_before = _wait_node(
            driver,
            lambda n: (n.get("name") or "") == "Continue",
            desc="Swing 'Continue' button after screen switch",
        )
        assert not cont_before["enabled"], f"Expected Continue initially disabled, got {cont_before}"
        print("Swing screen transition reflected live in persistent --atspi-serve worker!", flush=True)
        print(
            "Swing onboarding nodes:",
            [
                (n.get("id"), n.get("role"), n.get("name"), n.get("enabled"), (n.get("properties") or {}).get("password"))
                for n in snap2.get("nodes") or ()
            ],
            flush=True,
        )

        # Fill Username via text.replace
        status, reply = auto.execute(
            {
                "request_id": "sw-2",
                "command": "text.replace",
                "params": {"selector": {"name": "Username"}, "text": "alice@passvault.test"},
            }
        )
        assert status == 200 and reply["ok"], reply

        # Fill Master password via sensitive text.replace (_linux_x11_paste_once + X11Session.press_keys Ctrl+V #154).
        # Linux AT-SPI keeps native role names ("password text") with properties.password=True and redacted name="".
        secret_pw = "Vault#Pass!2026"
        pw_sel_1 = {"selector": {"role": "password text", "properties": {"password": True}}, "index": 0}
        pw_sel_2 = {"selector": {"role": "password text", "properties": {"password": True}}, "index": 1}
        status, reply = auto.execute(
            {"request_id": "sw-3", "command": "text.replace", "params": {**pw_sel_1, "text": secret_pw}}
        )
        assert status == 200 and reply["ok"], reply
        assert driver.clipboard_read() == "", f"Clipboard leaked secret: {driver.clipboard_read()!r}"

        # Verify Continue flipped enabled=False -> enabled=True in the SAME persistent worker (#155)
        snap3, cont_after = _wait_node(
            driver,
            lambda n: (n.get("name") or "") == "Continue" and n.get("enabled") is True,
            desc="Swing 'Continue' enabled=True after password entry",
        )
        assert snap3["performance"]["engine"] == "linux_atspi_worker"
        print("Swing Continue enabled=False -> enabled=True verified live (#154 + #155)!", flush=True)

        # Direct clipboard.set + keyboard.press(['ctrl', 'v']) into Confirm password (#154 comment 3)
        status, reply = auto.execute(
            {"request_id": "sw-4", "command": "element.focus", "params": pw_sel_2}
        )
        assert status == 200 and reply["ok"], reply
        time.sleep(0.15)
        driver.clipboard_write("DirectCtrlV#99")
        time.sleep(0.15)
        driver.press(["ctrl", "v"])
        time.sleep(0.35)

        # Verify actual JVM widget values independently of AT-SPI
        state = json.loads(state_file.read_text(encoding="utf-8"))
        assert state["username"] == "alice@passvault.test", state
        assert state["password"] == secret_pw, state
        assert state["direct_paste"] == "DirectCtrlV#99", state
        print(f"Swing JVM ground-truth verified: username & both password fields matched 100%!", flush=True)

        # Dynamic widget add/remove + tree.diff check (#156)
        before_modal = driver.tree({"limit": 600})
        status, reply = auto.execute(
            {"request_id": "sw-5", "command": "element.click", "params": {"selector": {"name": "Change model"}}}
        )
        assert status == 200 and reply["ok"], reply
        after_modal, setup_btn = _wait_node(
            driver,
            lambda n: (n.get("name") or "") == "Set up provider",
            desc="Swing dynamic 'Set up provider' button",
        )
        c1 = snapshot_engine.build_compact_snapshot({"snapshot_id": "m1", **before_modal}, generation=1, viewport=(1280, 800))
        prev = {
            "generation": 1, "snapshot_id": "m1", "raw": {"snapshot_id": "m1", **before_modal},
            "compact": c1, "viewport": (1280, 800),
            "identity_to_ref": c1.get("_identity_to_ref", {}),
            "next_ref_counter": c1.get("_next_ref_counter", 1),
        }
        diff = snapshot_engine.diff_snapshots(prev, {"snapshot_id": "m2", **after_modal}, curr_generation=2, curr_viewport=(1280, 800))
        assert not diff["unchanged"] and diff["counts"]["added"] >= 1, diff
        print(f"Swing modal tree.diff verified live: added={diff['counts']['added']} (#156)!", flush=True)

        # Click 'Set up provider' to remove it and confirm removal appears in next snapshot
        status, reply = auto.execute(
            {"request_id": "sw-6", "command": "element.click", "params": {"selector": {"name": "Set up provider"}}}
        )
        assert status == 200 and reply["ok"], reply
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            cur = driver.tree({"limit": 600})
            if not any((n.get("name") or "") == "Set up provider" for n in cur.get("nodes") or ()):
                break
            time.sleep(0.2)
        else:
            raise AssertionError("'Set up provider' never disappeared from persistent AT-SPI worker")
        print("LIVE_SWING_JAW_REGRESSIONS_PASSED", flush=True)
    except Exception:
        try:
            proc.terminate()
            out, err = proc.communicate(timeout=3)
            print("Swing stdout:", out.decode("utf-8", errors="replace"), flush=True)
            print("Swing stderr:", err.decode("utf-8", errors="replace"), flush=True)
        except Exception:
            pass
        raise
    finally:
        driver.close()
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


def verify_gtk3(tmp: Path):
    print("=== Verifying live GTK3 + AT-SPI2 + X11Session (#154, #155, #156) ===", flush=True)
    gtk_file = tmp / "gtk_fixture.py"
    gtk_file.write_text(GTK_APP_PY, encoding="utf-8")
    state_file = tmp / "gtk_state.json"

    proc = subprocess.Popen(["/usr/bin/python3", str(gtk_file), str(state_file)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    driver = DesktopDriver(None, "linux")
    auto = Automation(_LiveSession(), driver)
    try:
        _focus_window(driver, "UITA GTK Regression Fixture")
        snap1, cont_before = _wait_node(
            driver,
            lambda n: (n.get("name") or "") == "GTK Continue",
            desc="GTK Continue button",
        )
        assert snap1["performance"]["engine"] == "linux_atspi_worker"
        assert not cont_before["enabled"], cont_before

        # Sensitive password replace into GTK password entry via X11Session Ctrl+V
        gtk_pw = "GtkSecret#42"
        status, reply = auto.execute(
            {
                "request_id": "gtk-1",
                "command": "text.replace",
                "params": {"selector": {"role": "password text", "properties": {"password": True}}, "text": gtk_pw},
            }
        )
        assert status == 200 and reply["ok"], reply
        assert driver.clipboard_read() == "", f"GTK password clipboard leaked: {driver.clipboard_read()!r}"

        _wait_node(
            driver,
            lambda n: (n.get("name") or "") == "GTK Continue" and n.get("enabled") is True,
            desc="GTK Continue enabled=True",
        )
        state = json.loads(state_file.read_text(encoding="utf-8"))
        assert state["gtk_password"] == gtk_pw, state

        # Open dynamic GTK button, verify added, click to close, verify removed
        before_gtk_modal = driver.tree({"limit": 600})
        status, reply = auto.execute(
            {"request_id": "gtk-2", "command": "element.click", "params": {"selector": {"name": "Open GTK Panel"}}}
        )
        assert status == 200 and reply["ok"], reply
        after_gtk_modal, dyn_node = _wait_node(
            driver,
            lambda n: (n.get("name") or "") == "GTK Dynamic Action" and n.get("visible") and n.get("bounds"),
            desc="GTK Dynamic Action visible with bounds",
        )
        print(f"GTK dynamic node visible: {dyn_node}", flush=True)
        c1 = snapshot_engine.build_compact_snapshot({"snapshot_id": "g1", **before_gtk_modal}, generation=1, viewport=(1280, 800))
        prev = {
            "generation": 1, "snapshot_id": "g1", "raw": {"snapshot_id": "g1", **before_gtk_modal},
            "compact": c1, "viewport": (1280, 800),
            "identity_to_ref": c1.get("_identity_to_ref", {}),
            "next_ref_counter": c1.get("_next_ref_counter", 1),
        }
        diff = snapshot_engine.diff_snapshots(prev, {"snapshot_id": "g2", **after_gtk_modal}, curr_generation=2, curr_viewport=(1280, 800))
        assert not diff["unchanged"] and diff["counts"]["added"] >= 1, diff
        print(f"GTK modal tree.diff verified live: added={diff['counts']['added']} (#156)!", flush=True)

        status, reply = auto.execute(
            {"request_id": "gtk-3", "command": "element.click", "params": {"selector": {"name": "GTK Dynamic Action"}}}
        )
        assert status == 200 and reply["ok"], reply
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            cur = driver.tree({"limit": 600})
            if not any((n.get("name") or "") == "GTK Dynamic Action" for n in cur.get("nodes") or ()):
                break
            time.sleep(0.2)
        else:
            raise AssertionError("GTK Dynamic Action never disappeared from persistent AT-SPI worker")
        # Verify empty clipboard_read() returns "" cleanly (v5.8 regression check)
        driver.clipboard_write("")
        assert driver.clipboard_read() == "", f"Expected empty clipboard, got {driver.clipboard_read()!r}"
        print("LIVE_GTK3_REGRESSIONS_PASSED", flush=True)
    except Exception:
        try:
            cur = driver.tree({"limit": 600})
            print(
                "GTK worker nodes on error:",
                [(n.get("id"), n.get("role"), n.get("name"), n.get("visible"), n.get("enabled"), n.get("bounds")) for n in cur.get("nodes") or ()],
                flush=True,
            )
            oneshot = subprocess.run(
                ["/usr/bin/python3", str(ROOT / "desktop_driver.py"), "--atspi"],
                capture_output=True, text=True, timeout=14,
            )
            if oneshot.returncode == 0:
                os_nodes = json.loads(oneshot.stdout).get("nodes") or []
                print(
                    "GTK oneshot --atspi nodes on error:",
                    [(n.get("id"), n.get("role"), n.get("name"), n.get("visible"), n.get("enabled"), n.get("bounds")) for n in os_nodes],
                    flush=True,
                )
        except Exception as diag_err:
            print(f"GTK diag failed: {diag_err!r}", flush=True)
        raise
    finally:
        driver.close()
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def main():
    with tempfile.TemporaryDirectory(prefix="uita-linux-reg-") as td:
        tmp = Path(td)
        verify_swing_jaw(tmp)
        verify_gtk3(tmp)
    print("ALL_LIVE_LINUX_REGRESSIONS_154_156_PASSED", flush=True)


if __name__ == "__main__":
    main()
