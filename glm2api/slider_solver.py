"""
slider_solver.py
================

Auto-solver for chat.z.ai's **login** slide-puzzle captcha (Aliyun PUZZLE, SceneId
``36qgs6xb``, Mode ``embed``).

Background
----------
Unlike the completion-flow captcha (SceneId ``didk33e0``, TRACELESS, auto-solved by
:mod:`captcha_worker`), the login flow shows a real **slider puzzle**: the user drags a
piece horizontally into a notch ("gap") cut out of a background photo. Aliyun's SDK,
running inside a real browser, records the drag trajectory + device telemetry and packs
it into an encrypted ``data`` blob that the server validates. That blob **cannot be
forged server-side** — it must be produced by an actual mouse drag in a real page.

So the only job here is, inside a live Playwright page that is showing the slider:

1. Grab the two images the SDK loaded — the background (``.../back.png``, 296x200 RGBA)
   and the "shadow"/piece image (``.../shadow.png``, 52x200 RGBA whose **alpha channel**
   encodes the puzzle-piece shape and its vertical position).
2. Compute, by pure CV, the horizontal pixel offset from the piece's home position to
   the gap (:func:`detect_gap_offset`).
3. Scale that natural-image offset to on-screen track pixels and drag the slider handle
   by that much with a human-like trajectory.

The SDK then mints a valid token on its own and fires its ``success`` callback.

Gap-detection approach (:func:`detect_gap_offset`)
--------------------------------------------------
The piece image's **alpha channel** gives us, for free, the exact piece silhouette and
the *y* row at which the gap lives (the notch is always on the same row as the piece).
The piece's home *x* is the alpha bbox left edge (typically x=2).

To locate the gap's *x* we score every candidate column in that y-band by a weighted
combination of three cues, all evaluated only under the piece-shaped mask:

* **Gradient-shape match** (primary): the notch border is a clean puzzle-shaped outline.
  We Sobel both the background and the mask, then ``matchTemplate`` (CCOEFF_NORMED) the
  mask's edge map against the background's gradient-magnitude map. This fires on the
  notch contour regardless of the underlying photo.
* **Low saturation**: the cut-out gap is rendered as a desaturated / whitish patch, so
  the mean saturation under the mask drops at the true location.
* **Brightness**: the gap is also brighter than its surroundings.

The home region (where the piece overlaps at rest) is masked out so we never "detect"
the piece itself. Measured error on clear scenes is 0px; on low-contrast gradient skies
it can drift ~15px, which the in-browser verify/retry loop absorbs.

This module is import-safe: ``cv2``/``numpy`` are imported lazily inside the functions
that need them so importing the module never hard-fails if CV deps are missing.
"""

from __future__ import annotations

import asyncio
import math
import random
import time
from typing import Optional, Tuple

# Piece geometry constants (the Aliyun PUZZLE renders are fixed-size).
_NATURAL_BG_W = 296            # background natural width in px
_ALPHA_THRESH = 10             # alpha value above which a pixel is "piece"


# --------------------------------------------------------------------------- CV core
def _load_rgba(data: bytes):
    """Decode PNG bytes to an RGBA (actually BGRA, OpenCV order) ndarray."""
    import cv2
    import numpy as np

    arr = np.frombuffer(data, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_UNCHANGED)
    if img is None:
        raise ValueError("could not decode image bytes")
    if img.ndim == 2:  # grayscale -> BGRA
        img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGRA)
    elif img.shape[2] == 3:  # BGR -> BGRA (fully opaque)
        img = cv2.cvtColor(img, cv2.COLOR_BGR2BGRA)
    return img


def _piece_geometry(piece_bgra):
    """Return (x0, x1, y0, y1, pw, ph, mask_f32) for the piece from its alpha channel."""
    import numpy as np

    alpha = piece_bgra[:, :, 3]
    ys, xs = np.where(alpha > _ALPHA_THRESH)
    if len(xs) == 0:
        raise ValueError("piece image has empty alpha channel")
    x0, x1 = int(xs.min()), int(xs.max())
    y0, y1 = int(ys.min()), int(ys.max())
    pw, ph = x1 - x0 + 1, y1 - y0 + 1
    mask = (alpha[y0:y1 + 1, x0:x1 + 1] > _ALPHA_THRESH).astype(np.float32)
    return x0, x1, y0, y1, pw, ph, mask


def detect_gap_offset(background_png: bytes, piece_png: Optional[bytes] = None) -> int:
    """Return the horizontal pixel offset (in natural background px) to slide the piece.

    Parameters
    ----------
    background_png:
        Raw bytes of the background image (``back.png``, the photo with a notch).
    piece_png:
        Raw bytes of the piece/shadow image (``shadow.png``). Its **alpha channel**
        encodes the piece shape + y-position and is required for a robust solve. If
        omitted, a fallback edge-only heuristic is used (less accurate).

    Returns
    -------
    int
        ``gap_left_x - piece_home_x`` — how far (natural px) the piece must travel.

    The approach is documented at module level.
    """
    import cv2
    import numpy as np

    bg_bgra = _load_rgba(background_png)
    bg = cv2.cvtColor(bg_bgra, cv2.COLOR_BGRA2BGR)
    H, W = bg.shape[:2]
    gray = cv2.cvtColor(bg, cv2.COLOR_BGR2GRAY).astype(np.float32)

    if piece_png is None:
        return _detect_gap_offset_edge_only(bg, gray)

    piece_bgra = _load_rgba(piece_png)
    x0, x1, y0, y1, pw, ph, mask = _piece_geometry(piece_bgra)

    # --- cue 1: gradient-shape match -------------------------------------------------
    gmag = cv2.magnitude(
        cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3),
        cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3),
    )
    medge = cv2.magnitude(
        cv2.Sobel(mask, cv2.CV_32F, 1, 0, ksize=3),
        cv2.Sobel(mask, cv2.CV_32F, 0, 1, ksize=3),
    )
    shape = cv2.matchTemplate(gmag, medge, cv2.TM_CCOEFF_NORMED)
    shape = cv2.normalize(shape, None, 0, 1, cv2.NORM_MINMAX)

    # --- cues 2 & 3: low-saturation / brightness under the mask ----------------------
    hsv = cv2.cvtColor(bg, cv2.COLOR_BGR2HSV).astype(np.float32)
    sat, val = hsv[:, :, 1], hsv[:, :, 2]
    k = mask / float(mask.sum())
    off_y, off_x = ph // 2, pw // 2

    def _band(channel):
        f = cv2.filter2D(channel, -1, k, borderType=cv2.BORDER_REPLICATE)
        c = f[off_y:off_y + shape.shape[0], off_x:off_x + shape.shape[1]]
        return cv2.normalize(c, None, 0, 1, cv2.NORM_MINMAX)

    low_sat = 1.0 - _band(sat)
    bright = _band(val)

    score = 0.45 * shape + 0.40 * low_sat + 0.15 * bright

    # restrict to the piece's own y row (the gap is on the same row) and drop the home
    # region so we never match the piece at rest.
    lo = max(0, y0 - 4)
    hi = min(score.shape[0], y0 + 5)
    sub = score[lo:hi, :].copy()
    sub[:, :x0 + pw + 3] = -1.0

    _, _, _, max_loc = cv2.minMaxLoc(sub)
    gap_x = int(max_loc[0])
    return max(0, gap_x - x0)


def _detect_gap_offset_edge_only(bg, gray) -> int:
    """Fallback when no piece image is available: strongest vertical-edge column.

    Far less reliable (scene clutter produces false edges) but gives *something* when
    the shadow image can't be fetched. Assumes piece home x ~= 2.
    """
    import cv2
    import numpy as np

    edges = cv2.Canny(gray.astype(np.uint8), 100, 200)
    colsum = edges.sum(axis=0).astype(float)
    colsum[:55] = 0  # skip the piece-home region
    gap_x = int(np.argmax(colsum))
    return max(0, gap_x - 2)


# ----------------------------------------------------------------- browser driving
# Selector hints for the Aliyun captcha container / slider. chat.z.ai's login page
# selectors aren't fixed, so we probe a list of likely ones and also fall back to
# class-substring discovery.
# chat.z.ai's embed renders the Aliyun PUZZLE captcha with stable #ids (confirmed live
# 2026-06): the slider handle is #aliyunCaptcha-sliding-slider inside the track
# #aliyunCaptcha-sliding-body; the background <img> is #aliyunCaptcha-img and the piece
# <img> is #aliyunCaptcha-puzzle. The puzzle is hidden inside #aliyunCaptcha-window-float
# (class window-hidden) until the "start verification" bar is clicked.
_HANDLE_SELECTORS = [
    "#aliyunCaptcha-sliding-slider",
    "[id*='sliding-slider']",
    ".slider-move",
    ".btn_slide",                       # classic Aliyun NoCaptcha slider button
    "[class*='btn_slide']",
    "[class*='slider'] [class*='btn']",
]
_TRACK_SELECTORS = [
    "#aliyunCaptcha-sliding-body",
    "[id*='sliding-body']",
    ".nc_scale",
    ".slideBg",
    "[class*='slidetounlock']",
    "[class*='sliderTrack']",
]
# The bar that opens the slider popup ("Click to start verification").
_TRIGGER_SELECTORS = [
    "#aliyunCaptcha-captcha-text-box",
    "#aliyunCaptcha-captcha-body",
    "[id*='captcha-text-box']",
    "[id*='start-icon']",
]
_BG_IMG_SELECTORS = ["#aliyunCaptcha-img", "img[class*='puzzle']", "[id*='aliyunCaptcha-img']"]
_PIECE_IMG_SELECTORS = ["#aliyunCaptcha-puzzle", "[id*='aliyunCaptcha-puzzle']"]
_BG_IMG_HINTS = ["back.png", "/PUZZLE/"]
_PIECE_IMG_HINTS = ["shadow.png", "/PUZZLE/"]


async def _query_first(page, selectors):
    """Return (selector, ElementHandle) for the first selector that resolves visibly."""
    for sel in selectors:
        try:
            el = await page.query_selector(sel)
            if el is None:
                continue
            box = await el.bounding_box()
            if box and box["width"] > 0 and box["height"] > 0:
                return sel, el
        except Exception:
            continue
    return None, None


async def _discover_in_frames(page, selectors):
    """Search the main frame and every child frame for the selectors."""
    sel, el = await _query_first(page, selectors)
    if el is not None:
        return page, sel, el
    for frame in page.frames:
        if frame is page.main_frame:
            continue
        for s in selectors:
            try:
                el = await frame.query_selector(s)
                if el is None:
                    continue
                box = await el.bounding_box()
                if box and box["width"] > 0 and box["height"] > 0:
                    return frame, s, el
            except Exception:
                continue
    return page, None, None


async def _glide(page, base_x, base_y, d_from, d_to):
    """Move the (already-pressed) handle from screen-offset ``d_from`` to ``d_to`` along
    an ease-in/out (smootherstep) velocity profile with sub-pixel vertical jitter.

    Deliberately **monotonic — no overshoot**. Overshoot was the old bug: the piece
    sailed past the gap. Here every approach to the gap is from the left and stops on
    arrival, which both reads as human (a steady settle) and can never overshoot.
    """
    dist = d_to - d_from
    n = max(10, min(36, int(abs(dist) // 5) + 8))
    for i in range(1, n + 1):
        t = i / n
        s = t * t * t * (t * (t * 6 - 15) + 10)  # smootherstep
        x = base_x + d_from + dist * s
        await page.mouse.move(x, base_y + random.uniform(-1.0, 1.0))
        # slower at the ends, faster in the middle
        await asyncio.sleep(random.uniform(0.008, 0.020) + 0.010 * (1 - math.sin(math.pi * t)))


async def _grab_captcha_images(frame, page) -> Tuple[Optional[bytes], Optional[bytes]]:
    """Fetch the background + piece PNGs the captcha rendered.

    Primary strategy: read the ``src`` of the on-screen ``<img>`` elements
    (#aliyunCaptcha-img = background, #aliyunCaptcha-puzzle = piece). Fallback: scan
    performance entries for the PUZZLE URLs. Either way the bytes are re-fetched *inside
    the page* via ``fetch().arrayBuffer()`` so Origin/Referer are correct. Returns
    ``(background_bytes, piece_bytes)``.
    """
    urls = await frame.evaluate(
        """(sels) => {
            const pick = (list) => {
                for (const s of list) {
                    const el = document.querySelector(s);
                    if (el && el.src) return el.src;
                }
                return null;
            };
            let bg = pick(sels.bg);
            let piece = pick(sels.piece);
            // fallback: perf entries / any matching <img>
            const all = [];
            for (const e of performance.getEntriesByType('resource')) all.push(e.name);
            for (const img of document.querySelectorAll('img')) if (img.src) all.push(img.src);
            if (!bg) bg = all.find(u => /back\\.png/.test(u)) || all.find(u => /PUZZLE.*back/i.test(u)) || null;
            if (!piece) piece = all.find(u => /shadow\\.png/.test(u)) || all.find(u => /PUZZLE.*shadow/i.test(u)) || null;
            return {bg, piece};
        }""",
        {"bg": _BG_IMG_SELECTORS, "piece": _PIECE_IMG_SELECTORS},
    )

    import base64

    async def _fetch(u):
        if not u:
            return None
        # 1) inline data: URI (initial render) — decode directly.
        if u.startswith("data:"):
            try:
                return base64.b64decode(u.split(",", 1)[1])
            except Exception:
                return None
        # 2) http(s) URL (appears after a refresh). A browser fetch() is CORS-blocked
        #    (images live on static-captcha-sgp.aliyuncs.com), so fetch via Playwright's
        #    request context, which is server-side and not subject to CORS.
        try:
            resp = await page.request.get(u, headers={"referer": "https://chat.z.ai/"})
            if resp.ok:
                return await resp.body()
        except Exception:
            pass
        # 3) last resort: in-page fetch (works for same-origin / permissive CORS).
        try:
            b64 = await frame.evaluate(
                """async (url) => {
                    const r = await fetch(url, {credentials: 'include'});
                    const buf = await r.arrayBuffer();
                    let s = ''; const bytes = new Uint8Array(buf);
                    for (let i = 0; i < bytes.length; i++) s += String.fromCharCode(bytes[i]);
                    return btoa(s);
                }""",
                u,
            )
            return base64.b64decode(b64)
        except Exception:
            return None

    return await _fetch(urls.get("bg")), await _fetch(urls.get("piece"))


async def _open_slider(page, log) -> bool:
    """Click the 'start verification' bar to reveal the slider popup, if present.

    Returns True if a trigger was clicked (or the slider is already visible)."""
    frame, sel, handle = await _discover_in_frames(page, _HANDLE_SELECTORS)
    if handle is not None:
        box = await handle.bounding_box()
        if box and box["width"] > 0:
            return True  # slider already visible
    # click the trigger bar
    tframe, tsel, trig = await _discover_in_frames(page, _TRIGGER_SELECTORS)
    if trig is not None:
        log(f"[slider] clicking verification trigger {tsel!r} to open slider")
        try:
            await trig.click()
        except Exception as e:  # noqa: BLE001
            log(f"[slider] trigger click failed: {e}")
        await asyncio.sleep(1.2)
        return True
    return False


async def solve_slider(
    page,
    *,
    slider_handle_selector: Optional[str] = None,
    bg_selector: Optional[str] = None,
    log=print,
    max_attempts: int = 6,
) -> bool:
    """Solve the on-screen Aliyun slider puzzle inside a live Playwright ``page``.

    Steps: discover the slider handle + track, grab the background/piece images, compute
    the gap offset, scale natural px -> on-screen track px, and drag the handle with a
    human-like trajectory. Retries (the SDK reshuffles the puzzle on failure) up to
    ``max_attempts`` times. Returns ``True`` once the SDK signals success.

    Success is detected by the captcha element disappearing, a success class appearing,
    or a page-level success flag the caller may set. Be defensive: selectors on
    chat.z.ai's login page are discovered at runtime.
    """
    context = page.context

    for attempt in range(1, max_attempts + 1):
        log(f"[slider] attempt {attempt}/{max_attempts}")

        # --- open the slider popup if it's behind a 'start verification' bar --------
        await _open_slider(page, log)

        # --- discover handle + track (search frames too) ----------------------------
        handle_frame = track_frame = page
        if slider_handle_selector:
            hsel, handle = slider_handle_selector, await page.query_selector(slider_handle_selector)
            if handle is None:
                handle_frame, hsel, handle = await _discover_in_frames(page, _HANDLE_SELECTORS)
        else:
            handle_frame, hsel, handle = await _discover_in_frames(page, _HANDLE_SELECTORS)

        track_frame, tsel, track = await _discover_in_frames(page, _TRACK_SELECTORS)

        if handle is None:
            log("[slider] could not find slider handle; dumping captcha-ish classes")
            await _dump_candidate_classes(page, log)
            await asyncio.sleep(0.8)
            continue
        log(f"[slider] handle selector = {hsel!r}; track selector = {tsel!r}")

        handle_box = await handle.bounding_box()
        track_box = await track.bounding_box() if track else None
        if not handle_box:
            log("[slider] handle has no bounding box")
            await asyncio.sleep(0.8)
            continue

        # --- grab images + detect offset --------------------------------------------
        bg_bytes, piece_bytes = await _grab_captcha_images(handle_frame, page)
        if not bg_bytes:
            # the popup may still be rendering its images; wait and retry once
            await asyncio.sleep(1.2)
            bg_bytes, piece_bytes = await _grab_captcha_images(handle_frame, page)
        if not bg_bytes:
            log("[slider] could not fetch background image; cannot solve this attempt")
            await asyncio.sleep(0.8)
            continue
        try:
            natural_offset = detect_gap_offset(bg_bytes, piece_bytes)
        except Exception as e:  # noqa: BLE001
            log(f"[slider] detect_gap_offset failed: {e}")
            await asyncio.sleep(0.8)
            continue

        # --- map natural offset -> target piece.left (displayed px) -----------------
        # The piece moves across the *displayed background image*. The on-screen target
        # for the piece's CSS `left` is natural_offset scaled by (displayed img width)/296.
        disp_w = await _displayed_bg_width(handle_frame)
        scale = (disp_w / float(_NATURAL_BG_W)) if disp_w else 1.0
        target_left = natural_offset * scale

        # The handle->piece.left relationship is LINEAR (the SDK maps handle travel to
        # piece translate by a constant ratio). We don't hardcode that ratio: _drag_to_target
        # MEASURES it live with a calibration probe, then approaches the gap from the left
        # and stops on arrival (forward-only, no overshoot). `scale` is only a fallback for
        # the rare case piece.left can't be read.
        travel = (track_box["width"] - handle_box["width"]) if track_box else 260.0
        log(f"[slider] natural offset={natural_offset}px disp_w={disp_w} scale={scale:.3f} "
            f"-> target piece.left={target_left:.1f}px (travel={travel:.0f}px)")

        start_x = handle_box["x"] + handle_box["width"] / 2
        start_y = handle_box["y"] + handle_box["height"] / 2

        await _drag_to_target(page, handle_frame, start_x, start_y, target_left, log,
                              travel=travel, scale=scale)

        # --- check success ----------------------------------------------------------
        if await _is_success(page, log):
            log(f"[slider] SUCCESS on attempt {attempt}")
            return True

        log("[slider] attempt did not succeed; SDK should reshuffle, retrying")
        await asyncio.sleep(1.0)
        # re-open / refresh for a fresh puzzle before the next attempt
        await _refresh_puzzle(page, log)

    log("[slider] exhausted attempts without success")
    return False


async def _read_piece_left(frame):
    """Return the piece's current CSS `left` in displayed px (or None)."""
    try:
        return await frame.evaluate(
            """() => {
                const e = document.querySelector('#aliyunCaptcha-puzzle') ||
                          document.querySelector('[id*=\"aliyunCaptcha-puzzle\"]');
                if (!e) return null;
                const v = parseFloat(getComputedStyle(e).left);
                return isNaN(v) ? null : v;
            }"""
        )
    except Exception:
        return None


async def _displayed_bg_width(frame):
    try:
        return await frame.evaluate(
            """(sels) => {
                for (const s of sels) {
                    const el = document.querySelector(s);
                    if (el) { const r = el.getBoundingClientRect(); if (r.width > 0) return r.width; }
                }
                return null;
            }""",
            _BG_IMG_SELECTORS,
        )
    except Exception:
        return None


async def _drag_to_target(page, frame, start_x, start_y, target_left, log, *,
                          travel=260.0, scale=1.0):
    """Drag the slider so the puzzle piece travels ``target_left`` displayed px.

    The handle->piece map is strongly **NON-LINEAR** (measured live: local slope ~0.12 px
    near the start, ~1.8 near the end — i.e. piece.left ≈ d²/travel). So we must NOT
    extrapolate one global linear slope from a small probe: at the start the slope is ~0.12
    and ``target/0.12`` runs clean off the end of the track (the "slides to the end" bug).

    Instead:
      1. **Seed** with the inverse of the empirical quadratic, ``d0 = sqrt(target·travel)`` —
         this lands within a few px immediately.
      2. **Closed loop** on the live ``piece.left`` using the *local* slope (secant of the
         last two samples, else the analytic ``2d/travel``), each correction capped and
         ``cur_d`` hard-clamped to the track so it can never slide past the end.

    Verified in simulation against the real measured curve: <1.5px for every realistic gap
    in ~3 steps, never pinned at the end.
    """
    home_pl = await _read_piece_left(frame)
    can_read = home_pl is not None
    home_pl = home_pl or 0.0
    target_abs = home_pl + target_left
    end_cap = travel * 0.99

    await page.mouse.move(start_x, start_y, steps=3)
    await page.mouse.down()
    await asyncio.sleep(random.uniform(0.06, 0.14))

    # --- 1) quadratic-inverse seed (piece.left ≈ d²/travel) -------------------------
    seed = math.sqrt(max(0.0, target_left) * max(1.0, travel))
    cur_d = min(seed, end_cap)
    await _glide(page, start_x, start_y, 0.0, cur_d)
    await asyncio.sleep(random.uniform(0.05, 0.10))

    if not can_read:
        log(f"[slider] piece.left unreadable; open-loop quadratic seed d={cur_d:.0f}px")
        await asyncio.sleep(random.uniform(0.10, 0.18))
        await page.mouse.up()
        return

    # --- 2) closed loop on live piece.left, LOCAL slope, clamped to the track ------
    prev_d, prev_pl = 0.0, home_pl
    for i in range(10):
        pl = await _read_piece_left(frame)
        if pl is None:
            break
        err = target_abs - pl
        log(f"[slider]   nudge {i}: d={cur_d:.1f} piece.left={pl:.1f} target={target_abs:.1f} err={err:+.1f}")
        if abs(err) <= 1.5:
            break
        dd, dpl = cur_d - prev_d, pl - prev_pl
        # local slope: secant when we have a clean delta, else analytic d(d²/travel)/dd
        slope = (dpl / dd) if (dd > 2 and dpl > 0.3) else max(0.1, 2.0 * max(cur_d, 4.0) / travel)
        slope = min(3.0, max(0.08, slope))
        step = max(-0.25 * travel, min(0.25 * travel, err / slope))  # capped per step
        prev_d, prev_pl = cur_d, pl
        cur_d = max(0.0, min(end_cap, cur_d + step))                  # never past the end
        await page.mouse.move(start_x + cur_d, start_y + random.uniform(-0.5, 0.5), steps=2)
        await asyncio.sleep(random.uniform(0.06, 0.12))

    await asyncio.sleep(random.uniform(0.10, 0.18))
    await page.mouse.up()


async def _refresh_puzzle(page, log):
    """Click the refresh button (or re-open the popup) to get a fresh puzzle."""
    for sel in ("#aliyunCaptcha-btn-refresh", "[id*='btn-refresh']", "[class*='refresh']"):
        try:
            el = await page.query_selector(sel)
            if el:
                await el.click()
                await asyncio.sleep(1.2)
                return
        except Exception:
            continue


async def _is_success(page, log) -> bool:
    """Poll for the SDK's validation result after a drag.

    The chat.z.ai embed renders an explicit text state on the captcha bar
    ("Verification Passed!" on success, "...try again" on failure). We poll that, plus
    a couple of fallback signals, for up to a few seconds (the server round-trip takes
    ~0.5-2s). Returns True only on a positive success signal.
    """
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            result = await page.evaluate(
                """() => {
                    if (window.__SLIDER_SOLVED === true) return 'flag';
                    const txt = (document.body.innerText || '');
                    if (/verification\\s*passed|verified|验证通过|success/i.test(txt)) return 'passed-text';
                    if (/try again|failed|失败/i.test(txt)) return 'failed-text';
                    if (document.querySelector('.nc_iconfont.btn_ok, [class*="btn_ok"]')) return 'class';
                    return '';
                }"""
            )
        except Exception:
            result = ""
        if result in ("flag", "passed-text", "class"):
            log(f"[slider] success signal: {result}")
            return True
        if result == "failed-text":
            log("[slider] failure signal: failed-text")
            return False
        await asyncio.sleep(0.3)
    log("[slider] no definitive success/failure signal before timeout")
    return False


async def _dump_candidate_classes(page, log):
    """Log elements whose class/id looks captcha/slider related (discovery aid)."""
    try:
        info = await page.evaluate(
            """() => {
                const hits = [];
                const re = /captcha|slider|nc_|btn_slide|aliyun/i;
                for (const el of document.querySelectorAll('*')) {
                    const c = (el.className && el.className.toString) ? el.className.toString() : '';
                    if (re.test(c) || re.test(el.id || '')) {
                        hits.push((el.tagName.toLowerCase()) + ' #' + (el.id||'') + ' .' + c);
                    }
                    if (hits.length > 40) break;
                }
                const frames = Array.from(document.querySelectorAll('iframe')).map(f => f.src);
                return {hits, frames};
            }"""
        )
        log(f"[slider] candidate elements: {info['hits']}")
        log(f"[slider] iframes: {info['frames']}")
    except Exception as e:  # noqa: BLE001
        log(f"[slider] class dump failed: {e}")
