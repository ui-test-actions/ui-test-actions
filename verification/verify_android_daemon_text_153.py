"""Live Android API 35 emulator verification for #153 on GitHub Actions ubuntu-24.04.

Builds and installs a multi-field Android fixture APK (with resource_id field, no-resource_id
Compose-style field, password field, and a custom field that silently drops ACTION_SET_TEXT to
exercise automatic AndroidIme fallback) strictly on the GitHub Actions Linux runner, then runs
MobileDriver + Automation with live AndroidAccessibilityDaemon + AndroidIme end-to-end.
"""

from __future__ import annotations

import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from automation import Automation
import mobile
import mobile_driver


APP_PKG = "dev.uitest.multifield"
APP_ACT = f"{APP_PKG}/.MultiFieldActivity"

MANIFEST_XML = """<?xml version="1.0" encoding="utf-8"?>
<manifest xmlns:android="http://schemas.android.com/apk/res/android"
    package="dev.uitest.multifield"
    android:versionCode="1"
    android:versionName="1.0">
    <uses-sdk android:minSdkVersion="26" android:targetSdkVersion="35" />
    <application android:label="UITA MultiField Fixture">
        <activity android:name=".MultiFieldActivity" android:exported="true">
            <intent-filter>
                <action android:name="android.intent.action.MAIN" />
                <category android:name="android.intent.category.LAUNCHER" />
            </intent-filter>
        </activity>
    </application>
</manifest>
"""

ACTIVITY_JAVA = r"""
package dev.uitest.multifield;

import android.app.Activity;
import android.graphics.Color;
import android.os.Build;
import android.os.Bundle;
import android.text.InputType;
import android.view.View;
import android.view.accessibility.AccessibilityNodeInfo;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

public class MultiFieldActivity extends Activity {
    private static void disableAutofill(View v) {
        if (Build.VERSION.SDK_INT >= 26) {
            v.setImportantForAutofill(View.IMPORTANT_FOR_AUTOFILL_NO);
        }
    }

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        ScrollView scroll = new ScrollView(this);
        scroll.setBackgroundColor(Color.WHITE);
        LinearLayout form = new LinearLayout(this);
        form.setOrientation(LinearLayout.VERTICAL);
        // Keep all fields well below Android 15 edge-to-edge status bar (~48px) and above nav bar on 320x640 AVD.
        form.setPadding(24, 96, 24, 24);
        form.setBackgroundColor(Color.WHITE);

        // Field 1: Standard field with an explicit resource-id (android:id/text1)
        EditText titleField = new EditText(this);
        titleField.setId(android.R.id.text1);
        titleField.setSingleLine(true);
        titleField.setHint("ui_title");
        titleField.setContentDescription("ui_title");
        titleField.setTextColor(Color.BLACK);
        disableAutofill(titleField);
        form.addView(titleField, new LinearLayout.LayoutParams(-1, -2));

        // Field 2: Compose-like field WITHOUT resource-id (View.NO_ID)
        EditText userField = new EditText(this);
        userField.setId(View.NO_ID);
        userField.setSingleLine(true);
        userField.setHint("ui_username");
        userField.setContentDescription("ui_username");
        userField.setTextColor(Color.BLACK);
        disableAutofill(userField);
        form.addView(userField, new LinearLayout.LayoutParams(-1, -2));

        // Field 3: Password field WITHOUT resource-id
        EditText passField = new EditText(this);
        passField.setId(View.NO_ID);
        passField.setSingleLine(true);
        passField.setHint("ui_password_optional");
        passField.setContentDescription("ui_password_optional");
        passField.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD);
        passField.setTextColor(Color.BLACK);
        disableAutofill(passField);
        form.addView(passField, new LinearLayout.LayoutParams(-1, -2));

        // Field 4: Custom field that accepts ACTION_SET_TEXT (returns true) but drops the text
        // (exercises set_text_not_reflected -> automatic fallback to AndroidIme!)
        EditText dropField = new EditText(this) {
            @Override
            public boolean performAccessibilityAction(int action, Bundle arguments) {
                if (action == AccessibilityNodeInfo.ACTION_SET_TEXT) {
                    return true; // silently drop!
                }
                return super.performAccessibilityAction(action, arguments);
            }
        };
        dropField.setId(View.NO_ID);
        dropField.setSingleLine(true);
        dropField.setHint("ui_notes_drop_set_text");
        dropField.setContentDescription("ui_notes_drop_set_text");
        dropField.setTextColor(Color.BLACK);
        disableAutofill(dropField);
        form.addView(dropField, new LinearLayout.LayoutParams(-1, -2));

        Button save = new Button(this);
        save.setText("action_save");
        save.setContentDescription("action_save");
        form.addView(save, new LinearLayout.LayoutParams(-1, -2));

        save.setOnClickListener(v -> {
            ScrollView detailScroll = new ScrollView(this);
            detailScroll.setBackgroundColor(Color.WHITE);
            LinearLayout detail = new LinearLayout(this);
            detail.setOrientation(LinearLayout.VERTICAL);
            detail.setPadding(24, 96, 24, 96);
            detail.setBackgroundColor(Color.WHITE);

            TextView summary = new TextView(this);
            String pw = passField.getText().toString();
            summary.setText("SAVED:"
                    + "title=" + titleField.getText().toString()
                    + "|user=" + userField.getText().toString()
                    + "|pw=" + pw
                    + "|notes=" + dropField.getText().toString());
            summary.setContentDescription("saved_summary");
            summary.setTextColor(Color.BLACK);
            detail.addView(summary);

            Button topTarget = new Button(this);
            topTarget.setText("top_scroll_target");
            topTarget.setContentDescription("top_scroll_target");
            detail.addView(topTarget, new LinearLayout.LayoutParams(-1, -2));

            for (int i = 1; i <= 24; i++) {
                TextView row = new TextView(this);
                row.setText("Scroll spacer row " + i);
                row.setTextColor(Color.DKGRAY);
                row.setPadding(8, 28, 8, 28);
                detail.addView(row, new LinearLayout.LayoutParams(-1, -2));
            }

            Button bottomTarget = new Button(this);
            bottomTarget.setText("bottom_scroll_target");
            bottomTarget.setContentDescription("bottom_scroll_target");
            detail.addView(bottomTarget, new LinearLayout.LayoutParams(-1, -2));

            detailScroll.addView(detail, new LinearLayout.LayoutParams(-1, -2));
            // Hide top_scroll_target with View.INVISIBLE whenever scrolled past 350px so layout
            // height stays constant while ViewGroup.addChildrenForAccessibility() omits it even
            // under FLAG_INCLUDE_NOT_IMPORTANT_VIEWS, matching Compose LazyColumn unmounting (#190).
            detailScroll.setOnScrollChangeListener((sv, sx, sy, oldX, oldY) -> {
                int vis = sy > 350 ? View.INVISIBLE : View.VISIBLE;
                if (topTarget.getVisibility() != vis) {
                    topTarget.setVisibility(vis);
                }
            });
            setContentView(detailScroll);
        });

        scroll.addView(form, new LinearLayout.LayoutParams(-1, -2));
        setContentView(scroll);
    }
}
"""


def build_fixture_apk(out_apk: Path):
    tools, jar = mobile_driver._android_sdk_tools()
    assert tools and jar, "ANDROID_HOME build-tools/platforms required"
    with tempfile.TemporaryDirectory(prefix="uita-153-apk-") as td:
        build = Path(td)
        src = build / "src" / "dev" / "uitest" / "multifield"
        src.mkdir(parents=True)
        java_file = src / "MultiFieldActivity.java"
        java_file.write_text(ACTIVITY_JAVA, encoding="utf-8")
        manifest = build / "AndroidManifest.xml"
        manifest.write_text(MANIFEST_XML, encoding="utf-8")
        classes = build / "classes"
        dex = build / "dex"
        classes.mkdir()
        dex.mkdir()
        subprocess.run(
            ["javac", "--release", "8", "-encoding", "UTF-8", "-classpath", str(jar), "-d", str(classes), str(java_file)],
            check=True,
        )
        class_files = sorted(str(p) for p in classes.rglob("*.class"))
        subprocess.run(
            [str(tools / "d8"), "--lib", str(jar), "--min-api", "26", "--output", str(dex), *class_files],
            check=True,
        )
        subprocess.run(
            [str(tools / "aapt"), "package", "-f", "-M", str(manifest), "-I", str(jar), "-F", str(out_apk)],
            check=True,
        )
        subprocess.run([str(tools / "aapt"), "add", str(out_apk), "classes.dex"], cwd=dex, check=True)
        ks = mobile_driver._cached_debug_keystore(build)
        subprocess.run(
            [str(tools / "apksigner"), "sign", "--ks", str(ks), "--ks-pass", "pass:android", str(out_apk)],
            check=True,
        )


class _AndroidSession:
    id = "live-android-153"
    target = "android"

    def __init__(self, backend):
        self.backend = backend
        self.deadline = time.monotonic() + 300.0
        png = backend.capture()
        self.size = struct.unpack_from(">II", png, 16)

    def capture(self):
        return self.backend.capture()


def main():
    device = os.environ.get("ANDROID_SERIAL", "emulator-5554")
    with tempfile.TemporaryDirectory(prefix="uita-153-run-") as td:
        apk = Path(td) / "multifield.apk"
        build_fixture_apk(apk)
        subprocess.run(["adb", "-s", device, "install", "-r", str(apk)], check=True)
        subprocess.run(["adb", "-s", device, "shell", "am", "start", "-W", "-n", APP_ACT], check=True)
        time.sleep(1.0)

    os.environ["UI_TEST_DEVICE"] = device
    os.environ["UI_TEST_APP_IDS"] = APP_PKG
    backend = mobile.Android(device)
    driver = mobile_driver.MobileDriver(backend, "android")
    sess = _AndroidSession(backend)
    auto = Automation(sess, driver)
    try:
        assert driver.a11y_daemon is not None, "AndroidAccessibilityDaemon must be active"
        assert driver.ime is not None, "AndroidIme must be active"
        init_snap = driver._snapshot({"force_refresh": True})
        editable_bounds = [
            (n.get("name"), n.get("resource_id"), n.get("bounds"), n.get("properties", {}).get("password"))
            for n in init_snap.get("nodes") or ()
            if (n.get("properties") or {}).get("editable")
        ]
        print(f"Live AndroidAccessibilityDaemon + AndroidIme started! screen={sess.size} fields={editable_bounds}", flush=True)

        # Rapid sequential multi-field fill (mirrors PassVault credential-create #153)
        r_title = auto.execute(
            {
                "request_id": "a1",
                "command": "text.replace",
                "params": {"selector": {"label": "ui_title", "role": "textbox"}, "text": "GitHub Vault"},
            }
        )
        assert r_title[0] == 200 and r_title[1]["ok"], r_title
        print(f"Field 1 (Title) result: {r_title[1]['result']}", flush=True)

        r_user = auto.execute(
            {
                "request_id": "a2",
                "command": "text.replace",
                "params": {"selector": {"label": "ui_username", "role": "textbox"}, "text": "alice@example.com"},
            }
        )
        assert r_user[0] == 200 and r_user[1]["ok"], r_user
        assert r_user[1]["result"].get("text_verification") == "verified", r_user[1]
        print(f"Field 2 (Username, no resource_id) result: {r_user[1]['result']}", flush=True)

        # Direct daemon mis-target protection test: Username is focused; request Title's bounds!
        snap_now = driver._snapshot({"force_refresh": True})
        title_node = next(n for n in snap_now["nodes"] if "ui_title" in (n.get("name") or n.get("label") or ""))
        user_node = next(n for n in snap_now["nodes"] if "ui_username" in (n.get("name") or n.get("label") or ""))
        try:
            driver.a11y_daemon.set_text(
                "CORRUPTED_TITLE",
                replace=True,
                target_bounds=title_node["bounds"],
                wait_ms=150,
                verify=True,
            )
            raise AssertionError("Daemon should have rejected mismatched target bounds!")
        except RuntimeError as exc:
            assert "focus_target_mismatch" in str(exc), f"Unexpected daemon error: {exc}"
            print(f"Direct mis-target protection verified: {exc}", flush=True)

        # Confirm Username was NOT overwritten!
        snap_check = driver._snapshot({"force_refresh": True})
        user_after = next(n for n in snap_check["nodes"] if n.get("bounds") == user_node["bounds"] and n.get("properties", {}).get("editable"))
        assert user_after["text"] == "alice@example.com", f"Username corrupted: {user_after}"

        # Verify scoped text.clear with target bounds clears Username cleanly, then restore it
        r_clear = auto.execute(
            {
                "request_id": "a2-clear",
                "command": "text.clear",
                "params": {"selector": {"label": "ui_username", "role": "textbox"}},
            }
        )
        assert r_clear[0] == 200 and r_clear[1]["ok"], r_clear
        r_user_restore = auto.execute(
            {
                "request_id": "a2-restore",
                "command": "text.replace",
                "params": {"selector": {"label": "ui_username", "role": "textbox"}, "text": "alice@example.com"},
            }
        )
        assert r_user_restore[0] == 200 and r_user_restore[1]["ok"], r_user_restore
        assert r_user_restore[1]["result"].get("text_verification") == "verified", r_user_restore[1]
        print("Scoped text.clear + restore on no-resource-id field verified!", flush=True)

        # Field 3: Password field without resource_id (password redacts contentDesc/text in snapshot)
        r_pw = auto.execute(
            {
                "request_id": "a3",
                "command": "text.replace",
                "params": {"selector": {"role": "textbox", "properties": {"password": True}}, "text": "P@ssw0rd!99"},
            }
        )
        assert r_pw[0] == 200 and r_pw[1]["ok"], r_pw
        print(f"Field 3 (Password) result: {r_pw[1]['result']}", flush=True)

        # Field 4: Custom field that drops ACTION_SET_TEXT -> daemon detects set_text_not_reflected -> IME fallback!
        r_notes = auto.execute(
            {
                "request_id": "a4",
                "command": "text.replace",
                "params": {"selector": {"label": "ui_notes_drop_set_text", "role": "textbox"}, "text": "FallbackWorked"},
            }
        )
        assert r_notes[0] == 200 and r_notes[1]["ok"], r_notes
        assert r_notes[1]["result"].get("text_verification") == "verified", r_notes[1]
        print(f"Field 4 (ACTION_SET_TEXT drop -> AndroidIme fallback) result: {r_notes[1]['result']}", flush=True)

        # Tap Save and verify ALL 4 fields persisted to the exact right fields!
        r_save = auto.execute(
            {
                "request_id": "a5",
                "command": "element.click",
                "params": {"selector": {"label": "action_save", "role": "button"}},
            }
        )
        assert r_save[0] == 200 and r_save[1]["ok"], r_save

        expected = "SAVED:title=GitHub Vault|user=alice@example.com|pw=P@ssw0rd!99|notes=FallbackWorked"
        deadline = time.monotonic() + 10.0
        seen = ""
        while time.monotonic() < deadline:
            tree = driver._snapshot({"force_refresh": True})
            for n in tree.get("nodes") or ():
                if (n.get("name") or "") == "saved_summary" or (n.get("text") or "").startswith("SAVED:"):
                    seen = n.get("text") or ""
                    if seen == expected:
                        break
            if seen == expected:
                break
            time.sleep(0.25)
        assert seen == expected, f"Expected {expected!r}, got {seen!r}"
        print(f"LIVE_ANDROID_MULTIFIELD_153_PASSED: {seen}", flush=True)

        # Issue #190 live Android API 35 regression test:
        # Scroll to the bottom overscroll boundary of the tall ScrollView, then call
        # element.scroll_into_view with default direction="auto" to locate top_scroll_target
        # scrolled far above the viewport.
        r_down = auto.execute(
            {
                "request_id": "scroll-190-down",
                "command": "element.scroll_into_view",
                "params": {"selector": {"label": "bottom_scroll_target", "role": "button"}, "max_scrolls": 12},
            }
        )
        assert r_down[0] == 200 and r_down[1]["ok"] and r_down[1]["result"]["found"], r_down
        r_end = auto.execute(
            {
                "request_id": "scroll-190-end",
                "command": "element.scroll_to_end",
                "params": {"direction": "vertical", "max_scrolls": 5},
            }
        )
        assert r_end[0] == 200 and r_end[1]["ok"], r_end
        bottom_snap = driver._snapshot({"force_refresh": True})
        assert not any(
            (n.get("label") or n.get("text") or n.get("name") or "") == "top_scroll_target"
            for n in bottom_snap.get("nodes") or ()
        ), "top_scroll_target must be absent from a11y tree at bottom to exercise #190 reversal"
        r_auto_up = auto.execute(
            {
                "request_id": "scroll-190-auto-up",
                "command": "element.scroll_into_view",
                "params": {"selector": {"label": "top_scroll_target", "role": "button"}, "max_scrolls": 12},
            }
        )
        assert r_auto_up[0] == 200 and r_auto_up[1]["ok"] and r_auto_up[1]["result"]["found"], r_auto_up
        assert r_auto_up[1]["result"]["scrolls"] >= 2, r_auto_up
        print(f"LIVE_ANDROID_SCROLL_190_PASSED: scrolls={r_auto_up[1]['result']['scrolls']}", flush=True)

        # v5.8 live Android daemon verification:
        # 1. Fast a11y_daemon.windows() RPC
        wins_res = driver.a11y_daemon.windows()
        assert isinstance(wins_res.get("windows"), list) and len(wins_res["windows"]) >= 1, wins_res
        print(f"Daemon windows RPC verified: count={len(wins_res['windows'])} total_ms={wins_res.get('total_ms')}", flush=True)

        # 2. scope="active" snapshot forwarding
        active_snap = driver._snapshot({"scope": "active", "force_refresh": True})
        assert len(active_snap.get("nodes") or ()) >= 1, active_snap

        # 3. Fast async-ACTION_MOVE swipe timing (target 300ms should complete well under 900ms, not 1500ms+)
        t_sw0 = time.monotonic()
        sw_res = driver.a11y_daemon.swipe(160, 480, 160, 200, duration_ms=300, steps=12)
        sw_ms = round((time.monotonic() - t_sw0) * 1000, 1)
        assert sw_res.get("ok"), sw_res
        assert sw_ms < 1200.0, f"Async ACTION_MOVE swipe unexpectedly slow: {sw_ms}ms"
        print(f"Daemon async-MOVE swipe verified: host_ms={sw_ms} daemon_ms={sw_res.get('elapsed_ms')}", flush=True)

        # 4. Concurrent thread-safety smoke test exercising AndroidAccessibilityDaemon._io_lock
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f_snap = pool.submit(driver.a11y_daemon.snapshot, force_refresh=True)
            f_wins = pool.submit(driver.a11y_daemon.windows)
            r_s = f_snap.result(timeout=15)
            r_w = f_wins.result(timeout=15)
        assert r_s.get("ok") and r_w.get("ok"), (r_s, r_w)
        print("Daemon concurrent _io_lock smoke test verified!", flush=True)

        # 5. Cached screen dimensions on pointer.scroll + lightweight app.status
        sz1 = driver._screen_dimensions()
        assert sz1 == sess.size, (sz1, sess.size)
        app_st = driver.execute("app.status", {"id": APP_PKG})
        assert app_st.get("running") is True and app_st.get("pid"), app_st
        print(f"Lightweight app.status verified: {app_st}", flush=True)

        # 6. Issue #161 live cold/idle socket recovery before mutating tap (zero action_outcome_unknown)
        driver.a11y_daemon._last_ok_at = time.monotonic() - (driver.a11y_daemon.IDLE_PING_S + 5.0)
        tap_ok = driver.a11y_daemon.tap(160, 320)
        assert tap_ok.get("ok") is True, tap_ok
        # Simulate a stale disconnected socket before tap -> must reconnect cleanly without 503!
        driver.a11y_daemon._disconnect()
        tap_ok2 = driver.a11y_daemon.tap(160, 320)
        assert tap_ok2.get("ok") is True, tap_ok2
        print("Issue #161 idle pre-flight ping + reconnect before mutating tap verified live!", flush=True)
    finally:
        driver.close()
        subprocess.run(["adb", "-s", device, "uninstall", APP_PKG], check=False)


if __name__ == "__main__":
    main()
