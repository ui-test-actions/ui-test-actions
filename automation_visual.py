"""Screenshot capture, stability polling, and visual diff mixin for Automation."""

import base64
import hashlib
import io
import sys

from contract import CommandError


def _auto():
    mod = sys.modules.get("automation")
    if mod is None:
        import automation as mod
    return mod


class AutomationVisualMixin:
    def capture_stable_screenshot(self, params):
        auto = _auto()
        wait_stable_ms = params.get("wait_stable_ms", 0)
        timeout_ms = params.get("timeout_ms", 4000)
        threshold = params.get("threshold", 2)
        region = params.get("region")
        bind_snapshot = params.get("bind_snapshot", True)
        include_base64 = params.get("include_base64", False)

        started = auto.time.monotonic()
        deadline = started + max(0.1, timeout_ms / 1000.0)
        prior_png = self.latest_screenshot
        ui_changed_since_shot = (
            prior_png is not None
            and self._ui_state_epoch != self._last_screenshot_epoch
        )
        flush_lag_ms, stale_flush_ms = self._driver_flush_budgets()
        stale_wait_ms = (
            min(stale_flush_ms, timeout_ms * 0.65)
            if (stale_flush_ms > 0 and ui_changed_since_shot)
            else 0.0
        )

        png = self.session.capture()
        frames = 1
        stable = wait_stable_ms == 0
        timed_out = False

        if wait_stable_ms == 0 and stale_wait_ms > 0 and png == prior_png:
            stale_deadline = min(deadline, started + stale_wait_ms / 1000.0)
            while True:
                remaining = stale_deadline - auto.time.monotonic()
                if remaining <= 0:
                    break
                auto.time.sleep(min(0.12, remaining))
                self.check_live()
                png = self.session.capture()
                frames += 1
                if png != prior_png:
                    break
        elif wait_stable_ms > 0:
            Image = getattr(auto, "Image", None)
            if Image is None:
                from PIL import Image
            from PIL import ImageChops, ImageStat

            def sample_image(raw_png):
                with Image.open(io.BytesIO(raw_png)) as img:
                    if region:
                        x, y = region["x"], region["y"]
                        img = img.crop((x, y, x + region["width"], y + region["height"]))
                    if img.mode not in ("RGB", "RGBA", "RGBX", "L"):
                        img = img.convert("RGB")
                    rgb = img.resize((64, 64), Image.Resampling.BILINEAR)
                    if rgb.mode != "RGB":
                        rgb = rgb.convert("RGB")
                    return rgb, rgb.tobytes()

            min_flush_wait_ms = min(flush_lag_ms, timeout_ms * 0.6) if flush_lag_ms > 0 else 0.0
            prev_img, prev_bytes = sample_image(png)
            prev_png = png
            prev_was_prior = bool(stale_wait_ms > 0 and png == prior_png)
            stable_since = None
            saw_frame_change = False
            while auto.time.monotonic() < deadline:
                remaining = deadline - auto.time.monotonic()
                auto.time.sleep(min(0.12, max(0.0, remaining)))
                self.check_live()
                png = self.session.capture()
                frames += 1
                cur_is_prior = bool(stale_wait_ms > 0 and png == prior_png)
                if png == prev_png:
                    diff = 0.0
                else:
                    cur_img, cur_bytes = sample_image(png)
                    if cur_bytes == prev_bytes:
                        diff = 0.0
                    else:
                        mean_ch = ImageStat.Stat(ImageChops.difference(prev_img, cur_img)).mean
                        diff = sum(mean_ch) / len(mean_ch) if mean_ch else 0.0
                    prev_img, prev_bytes = cur_img, cur_bytes
                    prev_png = png
                now = auto.time.monotonic()
                if prev_was_prior and not cur_is_prior and not saw_frame_change:
                    # Transitioned off a stale byte-identical prior frame; re-settle on the new frame
                    # even when a localized change stays under the downscaled mean threshold (#163).
                    prev_was_prior = False
                    saw_frame_change = True
                    stable_since = None
                    continue
                if not saw_frame_change:
                    prev_was_prior = cur_is_prior
                if diff <= threshold:
                    stable_since = stable_since if stable_since is not None else now
                    if (now - stable_since) * 1000 >= wait_stable_ms:
                        if min_flush_wait_ms > 0 and not saw_frame_change and self._last_ui_transition_at > 0:
                            if (now - self._last_ui_transition_at) * 1000 < min_flush_wait_ms:
                                continue
                        if stale_wait_ms > 0 and not saw_frame_change and cur_is_prior:
                            if (now - started) * 1000 < stale_wait_ms:
                                continue
                        stable = True
                        break
                else:
                    saw_frame_change = True
                    stable_since = None
            if not stable:
                timed_out = True

        epoch_before_bind = self._ui_state_epoch
        snapshot_id = None
        obs_interval_ms = 0.0
        correlation = "uncorrelated"
        if bind_snapshot and "tree.snapshot" in self.capabilities():
            t0 = auto.time.monotonic()
            snap = self.observe_live_tree()
            obs_interval_ms = round((auto.time.monotonic() - t0) * 1000, 2)
            snapshot_id = snap["snapshot_id"]
            correlation = "post_capture_bounded"

        meta = {
            "timestamp_utc": auto._utc_now(),
            "bytes": len(png),
            "sha256": hashlib.sha256(png).hexdigest(),
            "viewport": list(self.session.size),
            "stable": stable,
            "timed_out": timed_out,
            "frames_sampled": frames,
            "elapsed_ms": round((auto.time.monotonic() - started) * 1000, 1),
            "snapshot_id": snapshot_id,
            "action_id": self.last_action_id,
            "observation_interval_ms": obs_interval_ms,
            "correlation": correlation,
            "target": self.session.target,
            "harness_revision": auto.HARNESS_REVISION,
        }
        self.latest_screenshot = png
        self.latest_screenshot_meta = meta
        self._last_screenshot_epoch = self._ui_state_epoch if png != prior_png else epoch_before_bind
        result = dict(meta)
        if include_base64:
            result["base64"] = base64.b64encode(png).decode("ascii")
        return result

    def wait_for(self, observe, timeout_ms):
        auto = _auto()
        deadline = auto.time.monotonic() + timeout_ms / 1000
        while True:
            self.check_live()
            observation = observe()
            self.check_live()
            if observation["satisfied"]:
                return observation
            remaining = deadline - auto.time.monotonic()
            if remaining <= 0:
                raise CommandError("condition_timeout", "The condition was not observed before timeout.", 408)
            auto.time.sleep(min(remaining, 0.2))

    def image(self, region):
        Image = getattr(_auto(), "Image", None)
        if Image is None:
            from PIL import Image
        self.check_live()
        with Image.open(io.BytesIO(self.session.capture())) as png:
            image = png.convert("RGB")
        if region:
            x, y = region["x"], region["y"]
            right, bottom = x + region["width"], y + region["height"]
            if right > image.width or bottom > image.height:
                raise CommandError("invalid_arguments", "The region must lie within the screen.")
            image = image.crop((x, y, right, bottom))
        return image.resize((96, 96)).tobytes()

    def visual(self, name, params):
        auto = _auto()
        if name == "visual.sample":
            region = params.get("region")
            image = self.image(region)
            identifier = auto.secrets.token_hex(12)
            self.baselines[identifier] = (region, image, self.session.size)
            if len(self.baselines) > 16:
                self.baselines.popitem(last=False)
            return {"baseline": identifier, "screen": list(self.session.size)}
        if params["baseline"] not in self.baselines:
            raise CommandError("unknown_baseline", "Capture a visual baseline in this session first.", 404)
        region, baseline, size = self.baselines[params["baseline"]]
        threshold = params.get("threshold", 3)
        condition = params.get("condition", "changed")
        stable_since = None

        def observe():
            nonlocal stable_since
            sample = self.image(region)
            if size != self.session.size:
                raise CommandError("display_changed", "Capture a new baseline after the display changed.", 409)
            difference = sum(abs(a - b) for a, b in zip(baseline, sample)) / len(baseline)
            if condition == "changed":
                satisfied = difference >= threshold
            elif difference >= threshold:
                stable_since = None
                satisfied = False
            else:
                stable_since = stable_since if stable_since is not None else auto.time.monotonic()
                satisfied = auto.time.monotonic() - stable_since >= 0.5
            return {"difference": round(difference, 3), "satisfied": satisfied}
        return self.wait_for(observe, params.get("timeout_ms", 4000))
