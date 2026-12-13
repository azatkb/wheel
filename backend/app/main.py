"""
main.py — FastAPI server — full pipeline.

Endpoints:
  POST /upload              Upload video + job params
  GET  /status/{id}         Poll job
  GET  /progress/{id}       Live detection data
  GET  /frames/{id}         SSE stream of detection JSON
  GET  /download/{id}       Download processed video
  GET  /results/{id}        JSON samples
  GET  /csv/{id}            Download CSV
  GET  /physics/{id}        Physics calculation results
  WS   /stream              Real-time webcam detection
  GET  /health
"""

from dotenv import load_dotenv; load_dotenv()
import uuid, os, shutil, asyncio, json, logging, math, datetime, hashlib, secrets, string as _string
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

import cv2
import numpy as np
from fastapi import FastAPI, UploadFile, File, Form, WebSocket, WebSocketDisconnect, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.middleware.cors import CORSMiddleware

from app.config import (
    INPUTS_DIR, OUTPUTS_DIR, SAMPLES_PER_SECOND,
    SUPABASE_URL, BAR_HEIGHT,
    DEFAULT_DIRECTION, DEFAULT_MEDIUM, DEFAULT_HAND, DEFAULT_INFO_LEVEL,
    PREPROCESS_ENABLED, DETECT_OTHER_COLORS, DRAW_MESH_OVERLAY,
)
from app.detector_seg import (
    load_yolo_seg, detect_seg,
    find_spoke_tips, find_orange_tip, find_all_tip_colors,
    orange_angle, unwrap,
    draw_seg_overlay,
    YOLO_EVERY, SMOOTH_N as SEG_SMOOTH_N,
)
from app.physics import (
    detect_phases, calculate, build_csv_row,
    build_user_message, format_si, format_sci, format_math,
)
from app.preprocessor import preprocess_video, get_video_info
from app.database import (
    create_job, finish_job, make_sample,
    persist_samples, read_samples, get_csv_path,
    get_user_history, save_physics_result, get_all_jobs, get_group_averages,
    get_master_data, get_user_bar_data, export_to_master_csv,
)
from app.stabilizer import Stabilizer

logging.basicConfig(level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s")
log = logging.getLogger(__name__)

# ── App settings ───────────────────────────────────────────────────────────
WATERMARK_TEXT       = "LAJTNER.com"
MAX_ANGLE_JUMP       = 30.0   # degrees — reject spoke-hop jumps
DEFAULT_LANG         = "en"
DEFAULT_VERSION      = "basic"
SAMPLE_INTERVAL_MS   = 1000
OUTLIER_THRESHOLD_DEG= 3600
DEFAULT_AVERAGES     = {
    "cumulative_deg": 90.0,
    "omega_max":      0.5,
    "W_total_air":    1e-8,
    "F_max_air":      1e-6,
}

# ── CORS ───────────────────────────────────────────────────────────────────
app = FastAPI(title="Wheel Tracker", version="5.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], allow_credentials=True,
    allow_methods=["*"], allow_headers=["*"], expose_headers=["*"],
)

# NTAG 424 DNA SUN verification routes (/verify etc.) live in app/ntag_routes.py.
# Mount them here — without this, tapping a chip hits /verify and gets 404.
try:
    from app.ntag_routes import router as ntag_router
    app.include_router(ntag_router)
    log.info("[NTAG] verify router mounted")
except Exception as e:
    log.warning(f"[NTAG] router not mounted: {e}")

executor = ThreadPoolExecutor(max_workers=2)
jobs: dict = {}
_seg  = load_yolo_seg()          # segmentation model (cpica)
_TMPL = Path(__file__).parent / "templates"

# ── Frontend ───────────────────────────────────────────────────────────────
def _tmpl(name):
    p = _TMPL / name
    if p.exists(): return p.read_text(encoding="utf-8")
    raise HTTPException(404, f"{name} not found")

@app.get("/", response_class=HTMLResponse)
@app.get("/upload.html", response_class=HTMLResponse)
async def page_upload():
    return HTMLResponse(_tmpl("upload.html"),
                        headers={"Content-Type":"text/html; charset=utf-8"})

@app.get("/stream.html", response_class=HTMLResponse)
@app.get("/stream-test", response_class=HTMLResponse)
async def page_stream():
    return HTMLResponse(_tmpl("stream.html"),
                        headers={"Content-Type":"text/html; charset=utf-8"})

@app.get("/history.html", response_class=HTMLResponse)
@app.get("/history", response_class=HTMLResponse)
async def page_history():
    return HTMLResponse(_tmpl("history.html"),
                        headers={"Content-Type":"text/html; charset=utf-8"})

# ── Physics helper ─────────────────────────────────────────────────────────
def _run_physics(samples, medium, direction, user_email, job_id, version, lang):
    if not samples:
        return {}
    timestamps = [s["timestamp_sec"] for s in samples]
    _cum_raw   = [s["cumulative_deg"] or 0 for s in samples]

    # Filter cumulative by selected direction:
    # CW = negative angles, CCW = positive angles
    # If wheel moved in WRONG direction → set to 0 (no valid motion)
    _dir = (direction or 'cw').lower().split('+')[0].strip()
    if _dir == 'cw':
        # CW: keep negative values, zero out positive
        _cum_filtered = [min(c, 0) for c in _cum_raw]
    elif _dir == 'ccw':
        # CCW: keep positive values, zero out negative
        _cum_filtered = [max(c, 0) for c in _cum_raw]
    else:
        _cum_filtered = _cum_raw

    angles_rad = [math.radians(c) for c in _cum_filtered]
    phases = detect_phases(timestamps, angles_rad, direction_filter=direction)
    result = calculate(phases)
    max_cum_deg = max((abs(c) for c in _cum_filtered), default=0)
    result["max_cum_deg"] = max_cum_deg

    cum_deg    = abs(samples[-1].get("cumulative_deg", 0))
    is_outlier = cum_deg > OUTLIER_THRESHOLD_DEG
    history = []
    try:
        history = get_user_history(user_email)
    except Exception:
        pass
    if len(history) < 2:
        user_avg = DEFAULT_AVERAGES.copy()
    else:
        user_avg = {
            "cumulative_deg": sum(abs(h.get("cumulative_deg",0)) for h in history)/len(history),  # abs for ranking
            "W_total_air":    sum(h.get("W_total_air",0) for h in history)/len(history),
            "F_max_air":      sum(h.get("F_max_air",0)  for h in history)/len(history),
        }
    msg_data = build_user_message(result=result, medium=medium, version=version, lang=lang)
    if version == "pro" and user_avg:
        val     = cum_deg
        avg_val = user_avg.get("cumulative_deg", val)
        pct     = (val - avg_val) / avg_val * 100 if avg_val else 0
        if pct > 5:
            rank_msg   = {"en":"Congrats, You are excellent! 🥇","hu":"Gratulálok, kiváló vagy! 🥇"}.get(lang,"Congrats! 🥇")
            rank_medal = "gold"
        elif pct >= -5:
            rank_msg   = {"en":"Congrats, You are in good shape! 🥈","hu":"Gratulálok, jó formában vagy! 🥈"}.get(lang,"Good shape! 🥈")
            rank_medal = "silver"
        else:
            rank_msg   = {"en":"Congrats, your power works! 🥉","hu":"Gratulálok, az erőd működik! 🥉"}.get(lang,"Keep going! 🥉")
            rank_medal = "bronze"
        msg_data["rank_message"] = rank_msg
        msg_data["rank_medal"]   = rank_medal
        msg_data["pct_vs_avg"]   = round(pct, 1)
    # ── Group ranking (shown to all users) ────────────────────────────────
    if version == "pro":
        try:
            group_avg = get_group_averages()
            group_count = group_avg.get("count", 0)
            if group_count >= 2:
                g_avg_val = group_avg.get("cumulative_deg", 0)
                g_pct = (cum_deg - g_avg_val) / g_avg_val * 100 if g_avg_val else 0
                msg_data["group_intro"] = {
                    "en": f"Let's see your ranking among {group_count} people!",
                    "hu": f"Nézzük az eredményed {group_count} ember között!",
                }.get(lang, f"Let's see your ranking among {group_count} people!")
                if g_pct > 5:
                    msg_data["group_message"] = {
                        "en": "Congrats, this is above average! 🏆",
                        "hu": "Gratulálok, ez átlag feletti! 🏆",
                    }.get(lang, "Congrats, this is above average! 🏆")
                    msg_data["group_medal"] = "gold"
                elif g_pct >= -5:
                    msg_data["group_message"] = {
                        "en": "Congrats, Your result is great, only a few will beat you! 🥈",
                        "hu": "Gratulálok, nagyszerű eredmény, csak kevesen előznek meg! 🥈",
                    }.get(lang, "Great result! 🥈")
                    msg_data["group_medal"] = "silver"
                else:
                    msg_data["group_message"] = {
                        "en": "Congrats, You're not above average yet, but with practice you'll soon be! 🥉",
                        "hu": "Gratulálok, még nem vagy átlag felett, de gyakorlással hamarosan leszel! 🥉",
                    }.get(lang, "Keep going! 🥉")
                    msg_data["group_medal"] = "bronze"
                msg_data["pct_vs_group_avg"] = round(g_pct, 1)

                # ── Power comparison: weak / strong vs average power of all users ──
                # (client spec: below avg power = weak, at/above = strong)
                try:
                    avg_power = group_avg.get("P_peak_air", 0) or 0
                    my_power  = result.get("P_peak", 0) or result.get("p_peak_air", 0) or 0
                    if avg_power > 0 and my_power > 0:
                        msg_data["avg_power_W"]   = avg_power
                        msg_data["my_power_W"]    = my_power
                        if my_power < avg_power:
                            msg_data["power_class"]   = "low"
                            msg_data["power_verdict"] = {
                                "en": "Your power is below average — you are weaker.",
                                "hu": "Az erőd átlag alatti — gyengébb vagy.",
                            }.get(lang, "Your power is below average.")
                        else:
                            msg_data["power_class"]   = "high"
                            msg_data["power_verdict"] = {
                                "en": "Your power is at or above average — you are strong!",
                                "hu": "Az erőd átlagos vagy a feletti — erős vagy!",
                            }.get(lang, "Your power is at or above average — strong!")
                except Exception as _pe:
                    log.warning(f"[PHYSICS] power class: {_pe}")
        except Exception as e:
            log.warning(f"[PHYSICS] group ranking: {e}")

    if is_outlier:
        msg_data["warning"] = {"en":"Are you sure this result came out correctly? ⚠️",
                               "hu":"Biztos, hogy ez az eredmény helyes? ⚠️"}.get(lang,"Check result ⚠️")
    msg_data["t_lajtner_s"] = round(result.get("t_lajtner", 0), 3)
    msg_data["a_lajtner"]   = format_si(result.get("a_lajtner", 0), "rad/s³")
    now = datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    csv_row = build_csv_row(
        email=user_email, job_id=job_id, timestamp=now,
        sample_interval_ms=SAMPLE_INTERVAL_MS, medium=medium,
        phases=phases, result=result,
    )
    for _attempt in range(3):
        try:
            save_physics_result(job_id, user_email, medium, result, csv_row)
            log.info(f"[PHYSICS] Saved to DB: {job_id}")
            break
        except Exception as e:
            log.warning(f"[PHYSICS] save attempt {_attempt+1} failed: {e}")
            if _attempt == 2:
                log.error(f"[PHYSICS] All save attempts failed for {job_id}")
    return {"phases":phases,"result":result,"message":msg_data,"csv_row":csv_row,"is_outlier":is_outlier}


# ── Video file processing (seg model) ─────────────────────────────────────
def _process_video_seg(video_path, out_path, job_id="local",
                       direction="auto", medium="air",
                       progress_cb=None, watermark="", upload_dt=""):
    """Process uploaded video with seg model — draw mask + orange on each frame."""
    from app.detector_seg import draw_seg_overlay
    import time as _time

    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        raise RuntimeError(f"Cannot open: {video_path}")

    fps   = cap.get(cv2.CAP_PROP_FPS) or 30.0
    W     = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    H     = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))

    # Try H.264 (avc1) first for Android/Chrome compatibility
    fourcc  = cv2.VideoWriter_fourcc(*"avc1")
    out_vid = cv2.VideoWriter(str(out_path), fourcc, fps, (W, H + BAR_HEIGHT))
    if not out_vid.isOpened():
        log.warning("[VIDEO] avc1 failed, trying mp4v")
        fourcc  = cv2.VideoWriter_fourcc(*"mp4v")
        out_vid = cv2.VideoWriter(str(out_path), fourcc, fps, (W, H + BAR_HEIGHT))
    if not out_vid.isOpened():
        log.warning("[VIDEO] mp4v failed, trying XVID")
        fourcc  = cv2.VideoWriter_fourcc(*"XVID")
        out_vid = cv2.VideoWriter(str(out_path.with_suffix(".avi")), fourcc, fps, (W, H + BAR_HEIGHT))
    log.info(f"[VIDEO] writer opened={out_vid.isOpened()} path={out_path} size={W}x{H}+{BAR_HEIGHT} fps={fps:.1f}")

    stab        = Stabilizer()
    rot_prev    = None
    rot_cum     = 0.0
    rot_buf     = []
    zero_offset = None
    vel_dps     = 0.0
    last_ora    = None
    _last_mask  = None
    _last_hub     = None
    _last_contour = None
    _last_tips    = []
    _last_bbox        = None
    _last_yolo_orange = None

    sample_interval = 1.0 / SAMPLES_PER_SECOND
    next_sample_at  = 0.0
    all_samples     = []
    fi = 0

    while True:
        ret, frame = cap.read()
        if not ret: break

        t_sec   = fi / fps
        frame_s = frame  # no stabilizer for upload — use raw frame
        preproc = cv2.bilateralFilter(frame_s, 7, 50, 50)
        hsv     = cv2.cvtColor(preproc, cv2.COLOR_BGR2HSV)

        if fi % YOLO_EVERY == 0:
            _mask_d, _hub_d, _cont_d, _conf_d, _bbox_d, _yolo_ora_d = detect_seg(_seg, preproc)
            if _mask_d is not None:
                _last_mask       = _mask_d
                _last_hub        = _hub_d
                _last_contour    = _cont_d
                _last_tips       = find_spoke_tips(_mask_d, _hub_d)
                _last_bbox       = _bbox_d
            if _yolo_ora_d is not None:
                _last_yolo_orange = _yolo_ora_d

        hub      = _last_hub
        tips     = _last_tips
        contour  = _last_contour
        mask     = _last_mask
        bbox     = _last_bbox
        has_hub  = hub is not None

        # Priority 1: YOLO orange (class 1 from model)
        yolo_orange = _last_yolo_orange
        if yolo_orange is not None and has_hub:
            if tips:
                max_r = max(math.hypot(tx-hub[0], ty-hub[1]) for tx,ty in tips) * 1.2
                ora_dist = math.hypot(yolo_orange[0]-hub[0], yolo_orange[1]-hub[1])
                ora_blob = yolo_orange if ora_dist <= max_r else None
            else:
                ora_blob = yolo_orange
        else:
            ora_blob = None
        # Priority 2: HSV fallback
        if ora_blob is None and has_hub:
            ora_blob = find_orange_tip(hsv, tips, hub, last_ora)

        if ora_blob is not None:
            last_ora = ora_blob
            has_orange = True
        elif last_ora is not None:
            ora_blob = last_ora
            has_orange = True
        else:
            has_orange = False

        # Detect all tip colors for video overlay (controlled by DETECT_OTHER_COLORS)
        tip_colors = find_all_tip_colors(hsv, tips, hub) if (DETECT_OTHER_COLORS and has_hub and tips) else []

        rot_raw = None
        if has_hub and has_orange:
            rot_raw = orange_angle(ora_blob, hub)
        if rot_raw is not None and zero_offset is None:
            zero_offset = rot_raw
        # rot_z: signed angle relative to zero, range -180..+180
        if rot_raw is not None and zero_offset is not None:
            rot_z = rot_raw - zero_offset
            # Normalize to -180..+180
            if rot_z >  180: rot_z -= 360
            if rot_z < -180: rot_z += 360
        else:
            rot_z = None
        # Reject angle jumps > MAX_ANGLE_JUMP (spoke-hopping filter)
        if rot_z is not None and rot_buf:
            diff = rot_z - rot_buf[-1]
            if diff >  180: diff -= 360
            if diff < -180: diff += 360
            if abs(diff) > MAX_ANGLE_JUMP:
                rot_z = None  # reject this measurement
        if rot_z is not None:
            rot_buf.append(rot_z)
            if len(rot_buf) > SEG_SMOOTH_N: rot_buf.pop(0)
            # Signed smooth angle (no % 360 — preserve sign for CW/CCW)
            rot_smooth = math.degrees(math.atan2(
                np.mean([math.sin(math.radians(x)) for x in rot_buf]),
                np.mean([math.cos(math.radians(x)) for x in rot_buf])))
        else:
            rot_smooth = rot_buf[-1] if rot_buf else None
        if rot_smooth is not None:
            if rot_prev is not None:
                rot_cum = unwrap(rot_prev, rot_smooth, rot_cum)
            rot_prev = rot_smooth
        if len(rot_buf) >= 2:
            d = rot_buf[-1] - rot_buf[-2]
            if d >  180: d -= 360
            if d < -180: d += 360
            vel_dps = d * fps

        # Confidence
        conf_disp = 100 if has_orange else (60 if has_hub else 0)

        # Draw
        ann = frame_s.copy()
        draw_seg_overlay(ann, mask, hub, contour, tips, ora_blob, rot_smooth, rot_cum, bbox, tip_colors=tip_colors, draw_mesh=DRAW_MESH_OVERLAY)


        # Draw info bar below frame
        bar = np.full((BAR_HEIGHT, W, 3), (18, 18, 18), np.uint8)
        cv2.line(bar, (0, 0), (W, 0), (55, 55, 55), 1)
        # Time, rotation, cumulative, velocity, confidence
        GREEN  = (0, 255, 128); WHITE = (230, 230, 230)
        GRAY   = (120, 120, 120); YELLOW = (0, 220, 220)
        rot_s  = f"{rot_smooth:.1f}" if rot_smooth is not None else "---"
        cum_s  = f"{-rot_cum:+.1f}"
        vel_s  = f"{-vel_dps:+.1f}" if vel_dps else "0.0"
        conf_c = (40,200,40) if conf_disp>=80 else ((0,200,220) if conf_disp>=50 else (40,40,220))
        t_s    = f"{t_sec:.2f} s"
        col1, col2, col3 = 14, W//3, 2*W//3
        # Time
        cv2.putText(bar,"TIME",(col1,22),cv2.FONT_HERSHEY_SIMPLEX,0.38,GRAY,1)
        cv2.putText(bar,t_s,(col1,50),cv2.FONT_HERSHEY_SIMPLEX,0.85,WHITE,2,cv2.LINE_AA)
        # Rotation
        cv2.putText(bar,"ROTATION",(col1,78),cv2.FONT_HERSHEY_SIMPLEX,0.38,GRAY,1)
        cv2.putText(bar,rot_s,(col1,108),cv2.FONT_HERSHEY_SIMPLEX,0.95,YELLOW,2,cv2.LINE_AA)
        cv2.putText(bar,"deg",(col1+90,108),cv2.FONT_HERSHEY_SIMPLEX,0.50,YELLOW,1)
        # Cumulative
        cv2.putText(bar,"TOTAL",(col1,150),cv2.FONT_HERSHEY_SIMPLEX,0.38,GRAY,1)
        cv2.putText(bar,cum_s,(col1,192),cv2.FONT_HERSHEY_SIMPLEX,1.25,GREEN,3,cv2.LINE_AA)
        cv2.putText(bar,"deg",(col1+130,192),cv2.FONT_HERSHEY_SIMPLEX,0.55,GREEN,2)
        cv2.putText(bar,f"vel: {vel_s} deg/s",(col1,228),cv2.FONT_HERSHEY_SIMPLEX,0.38,GRAY,1)
        # Confidence
        cv2.putText(bar,"SIGNIFICANCE",(col2,22),cv2.FONT_HERSHEY_SIMPLEX,0.38,GRAY,1)
        cv2.putText(bar,f"{conf_disp}%",(col2,68),cv2.FONT_HERSHEY_SIMPLEX,1.15,conf_c,2,cv2.LINE_AA)
        bw = col3 - col2 - 20
        cv2.rectangle(bar,(col2,76),(col2+bw,92),(40,40,40),-1)
        fw = int(bw * conf_disp / 100)
        if fw > 0: cv2.rectangle(bar,(col2,76),(col2+fw,92),conf_c,-1)
        cv2.rectangle(bar,(col2,76),(col2+bw,92),(70,70,70),1)
        # Source + Medium
        if hub is not None:
            cv2.putText(bar,"Hub: SEG",(col2,118),cv2.FONT_HERSHEY_SIMPLEX,0.40,WHITE,1)
        med_str = (medium or "air").upper()
        med_col = (200,180,100) if med_str == "WATER" else (180,180,180)
        cv2.putText(bar, med_str, (col2, 148), cv2.FONT_HERSHEY_SIMPLEX, 0.55, med_col, 1, cv2.LINE_AA)
        # Dial
        dcx = col3 + (W-col3)//2; dcy = 100; dr = 68
        cv2.circle(bar,(dcx,dcy),dr,(45,45,45),-1)
        cv2.circle(bar,(dcx,dcy),dr,(80,80,80),1)
        cv2.putText(bar,"+",(dcx-dr+4,dcy-dr+14),cv2.FONT_HERSHEY_SIMPLEX,0.40,(80,200,80),1)
        cv2.putText(bar,"-",(dcx+dr-14,dcy-dr+14),cv2.FONT_HERSHEY_SIMPLEX,0.40,(80,80,200),1)
        cv2.line(bar,(dcx,dcy-dr),(dcx,dcy-dr+8),(90,90,90),1)
        if rot_smooth is not None:
            rad_a = math.radians(rot_smooth)
            ncol  = (40,200,40) if rot_cum<=0 else (40,40,200)
            cv2.line(bar,(dcx,dcy),(int(dcx+(dr-10)*math.sin(rad_a)),
                     int(dcy-(dr-10)*math.cos(rad_a))),ncol,2,cv2.LINE_AA)
        cv2.circle(bar,(dcx,dcy),4,conf_c,-1)
        cv2.putText(bar,f"{rot_smooth:.1f} deg" if rot_smooth else "---",
                    (dcx-32,dcy+dr+18),cv2.FONT_HERSHEY_SIMPLEX,0.46,conf_c,1,cv2.LINE_AA)
        # Watermark


        # Watermark - top right corner of video frame
        _wm = WATERMARK_TEXT
        _wm_scale = max(0.6, W / 1000.0)
        _wm_thick = max(2, int(W / 500))
        (wm_w, wm_h), _ = cv2.getTextSize(_wm, cv2.FONT_HERSHEY_SIMPLEX, _wm_scale, _wm_thick)
        _wx = ann.shape[1] - wm_w - 12
        _wy = wm_h + 12
        # Shadow
        cv2.putText(ann, _wm, (_wx + 2, _wy + 2), cv2.FONT_HERSHEY_SIMPLEX,
                    _wm_scale, (0, 0, 0), _wm_thick + 2, cv2.LINE_AA)
        # White text
        cv2.putText(ann, _wm, (_wx, _wy), cv2.FONT_HERSHEY_SIMPLEX,
                    _wm_scale, (255, 255, 255), _wm_thick, cv2.LINE_AA)
        # Write frame + bar
        if ann.shape[1] != W or ann.shape[0] != H:
            ann = cv2.resize(ann, (W, H))
        out_vid.write(np.vstack([ann, bar]))

        # Sample
        if t_sec >= next_sample_at:
            conf_disp = 100 if has_orange else (60 if has_hub else 0)
            # rotation_deg: signed current spoke position (CW=neg, CCW=pos)
            # cumulative_deg: signed running total (CW=neg, CCW=pos)
            all_samples.append(make_sample(
                job_id=job_id, timestamp_sec=t_sec,
                rotation_deg=round(rot_smooth, 2) if rot_smooth is not None else None,
                cumulative_deg=-rot_cum,
                angular_vel_dps=-vel_dps, confidence_pct=conf_disp, source="SEG",
            ))
            next_sample_at += sample_interval
            if len(all_samples) % 20 == 0:
                persist_samples(job_id, all_samples[-20:])

        if progress_cb:
            pct = int(fi / total * 100) if total > 0 else 0
            progress_cb({
                "frame": fi, "total": total, "pct": pct,
                "t_sec": round(t_sec, 2), "total_sec": round(total/fps, 2) if fps > 0 else 0, "vid_w": W, "vid_h": H,
                "hub": [round(hub[0]), round(hub[1])] if hub else None,
                "orange": [ora_blob[0], ora_blob[1], ora_blob[4]] if ora_blob else None,
                "no_ground": hub is None,
                "no_orange": not has_orange,
                "rotation_deg": round(abs(rot_smooth) % 360, 1) if rot_smooth else None,
                "cumulative_deg": round(-rot_cum, 1),
                "angular_vel_dps": round(-vel_dps, 1) if vel_dps else 0.0,
                "confidence_pct": 100 if has_orange else (60 if has_hub else 0),
            })
        fi += 1

    cap.release()

    # LR overlay added later after physics (see add_lr_overlay_to_video)
    planck_freq_val = None  # placeholder

    # Add Lajtner Resonance overlay on last 3 seconds of video
    try:
        if planck_freq_val and planck_freq_val > 0:
            import math as _math
            exp = int(_math.floor(_math.log10(abs(planck_freq_val))))
            mant = planck_freq_val / (10 ** exp)
            lr_str = f"Lajtner Resonance: {mant:.2f}L {exp:+d}R"
            # Re-open video to add overlay on last frames
            out_vid.release()
            _tmp_lr = out_path + ".lr.mp4" if isinstance(out_path, str) else str(out_path) + ".lr.mp4"
            cap2 = cv2.VideoCapture(str(out_path))
            total_frames2 = int(cap2.get(cv2.CAP_PROP_FRAME_COUNT))
            fps2 = cap2.get(cv2.CAP_PROP_FPS) or fps
            W2 = int(cap2.get(cv2.CAP_PROP_FRAME_WIDTH))
            H2 = int(cap2.get(cv2.CAP_PROP_FRAME_HEIGHT))
            last_n = int(fps2 * 3)  # last 3 seconds
            fourcc2 = cv2.VideoWriter_fourcc(*"mp4v")
            out2 = cv2.VideoWriter(_tmp_lr, fourcc2, fps2, (W2, H2))
            fi = 0
            while True:
                ret2, frm2 = cap2.read()
                if not ret2: break
                if fi >= total_frames2 - last_n:
                    # Dark overlay background
                    overlay = frm2.copy()
                    cv2.rectangle(overlay, (0, H2//2 - 60), (W2, H2//2 + 60), (0,0,0), -1)
                    cv2.addWeighted(overlay, 0.6, frm2, 0.4, 0, frm2)
                    # LR text
                    scale = max(0.7, W2/800)
                    thick = max(2, int(W2/400))
                    (tw, th), _ = cv2.getTextSize(lr_str, cv2.FONT_HERSHEY_SIMPLEX, scale, thick)
                    tx = (W2 - tw) // 2
                    ty = H2 // 2 + th // 2
                    cv2.putText(frm2, lr_str, (tx, ty),
                        cv2.FONT_HERSHEY_SIMPLEX, scale, (0,0,0), thick+2, cv2.LINE_AA)
                    cv2.putText(frm2, lr_str, (tx, ty),
                        cv2.FONT_HERSHEY_SIMPLEX, scale, (255,165,0), thick, cv2.LINE_AA)
                    # subtitle
                    sub = "based on Planck constant"
                    (sw, sh), _ = cv2.getTextSize(sub, cv2.FONT_HERSHEY_SIMPLEX, scale*0.55, 1)
                    cv2.putText(frm2, sub, ((W2-sw)//2, ty + th + 12),
                        cv2.FONT_HERSHEY_SIMPLEX, scale*0.55, (200,200,200), 1, cv2.LINE_AA)
                out2.write(frm2)
                fi += 1
            cap2.release()
            out2.release()
            import shutil as _sh2
            _sh2.move(_tmp_lr, str(out_path))
            log.info(f"[VIDEO] Lajtner Resonance overlay added: {lr_str}")
    except Exception as _e:
        log.warning(f"[VIDEO] LR overlay failed: {_e}")
        try: out_vid.release()
        except: pass
    else:
        out_vid.release()

    # Re-encode to H.264 for Android/Chrome compatibility using imageio
    try:
        import imageio
        from pathlib import Path as _Path
        _op = _Path(out_path)
        _tmp = _op.with_suffix(".tmp.mp4")
        # Read all frames from OpenCV output
        reader = imageio.get_reader(str(_op))
        _meta = reader.get_meta_data()
        _fps_out = _meta.get('fps', fps)
        writer = imageio.get_writer(
            str(_tmp),
            fps=_fps_out,
            codec='libx264',
            quality=7,
            macro_block_size=16,
            ffmpeg_params=['-movflags', '+faststart', '-pix_fmt', 'yuv420p']
        )
        for frame in reader:
            writer.append_data(frame)
        reader.close()
        writer.close()
        if _tmp.exists() and _tmp.stat().st_size > 1000:
            _tmp.replace(_op)
            log.info(f"[VIDEO] Re-encoded to H.264 via imageio: {_op}")
        else:
            if _tmp.exists(): _tmp.unlink()
    except Exception as _e:
        log.warning(f"[VIDEO] imageio re-encode failed: {_e}")

    # Sort by timestamp to fix out-of-order frames
    all_samples.sort(key=lambda s: s["timestamp_sec"])
    rem = len(all_samples) % 20
    if rem: persist_samples(job_id, all_samples[-rem:])
    log.info(f"[VIDEO] done — {len(all_samples)} samples → {out_path}")
    return all_samples

# ── Upload pipeline ────────────────────────────────────────────────────────
def _clear_samples(job_id: str):
    """Delete all existing samples for a job (CSV + Supabase) before reprocessing."""
    from app.database import CSV_DIR, TABLE_SAMPLES
    csv_path = CSV_DIR / f"{job_id}.csv"
    if csv_path.exists():
        csv_path.unlink()
        log.info(f"[JOB] cleared CSV samples: {job_id}")
    try:
        from app.database import _sb
        sb = _sb()
        if sb:
            sb.table(TABLE_SAMPLES).delete().eq("job_id", job_id).execute()
            log.info(f"[JOB] cleared Supabase samples: {job_id}")
    except Exception as e:
        log.warning(f"[JOB] clear samples failed: {e}")

def _run_job(job_id, raw_path, direction, medium, hand_visible,
             info_level, user_email, version, lang):
    try:
        jobs[job_id]["status"]   = "preprocessing"
        jobs[job_id]["progress"] = {"pct":0,"frame":0,"total":0}
        # Remove old samples CSV to avoid duplicates from stream pre-detection
        old_csv = get_csv_path(job_id)
        if old_csv.exists():
            old_csv.unlink()
            log.info(f"[JOB] cleared old samples CSV: {old_csv}")
        # Clear old samples from stream phase before reprocessing
        _clear_samples(job_id)
        upload_dt = datetime.datetime.utcnow().strftime("%Y.%m.%d.%H.%M")
        if PREPROCESS_ENABLED:
            prep = INPUTS_DIR / f"{job_id}_prep.mp4"
            preprocess_video(raw_path, prep)
        else:
            prep = raw_path
        jobs[job_id]["status"] = "processing"
        out = OUTPUTS_DIR / f"{job_id}_tracked.mp4"
        def on_progress(data):
            jobs[job_id]["progress"] = data
        samples = _process_video_seg(
            str(prep), str(out), job_id=job_id,
            direction=direction, medium=medium,
            progress_cb=on_progress,
            watermark=WATERMARK_TEXT, upload_dt=upload_dt,
        )
        jobs[job_id]["status"] = "calculating"
        physics = _run_physics(samples or [], medium, direction, user_email, job_id, version, lang)
        # Add Lajtner Resonance overlay to video after physics
        try:
            _planck = physics.get("result",{}).get("air",{}).get("planck_freq", 0) or                       physics.get("result",{}).get("ideal",{}).get("planck_freq", 0)
            if _planck and _planck > 0:
                add_lr_overlay(str(out), _planck)
        except Exception as _e:
            log.warning(f"[VIDEO] LR overlay call failed: {_e}")
        finish_job(job_id, len(samples) if samples else 0,
                   samples[-1]["timestamp_sec"] if samples else 0)
        jobs[job_id] = {
            "status":"done", "filename":out.name,
            "sample_count":len(samples) if samples else 0,
            "url":f"/download/{job_id}", "csv_url":f"/csv/{job_id}",
            "results_url":f"/results/{job_id}", "physics_url":f"/physics/{job_id}",
            "message":physics.get("message",{}), "physics":physics.get("result",{}),
            "phases":physics.get("phases",{}), "progress":{"pct":100},
        }
        log.info(f"[{job_id}] done — {len(samples) if samples else 0} samples")
    except Exception as exc:
        log.error(f"[{job_id}] failed: {exc}", exc_info=True)
        jobs[job_id] = {"status":"error","detail":str(exc)}

# ── Auth ──────────────────────────────────────────────────────────────────
# SQL: CREATE TABLE IF NOT EXISTS wt_users (
#   email TEXT PRIMARY KEY, password_hash TEXT, created_at TEXT
# );

def _hash_pw(pw: str) -> str:
    return hashlib.sha256(pw.encode()).hexdigest()

def _generate_security_code():
    """12-char alphanumeric code: XXXX-XXXX-XXXX"""
    alphabet = _string.ascii_uppercase + _string.digits
    raw = ''.join(secrets.choice(alphabet) for _ in range(12))
    return f"{raw[:4]}-{raw[4:8]}-{raw[8:12]}"

def _get_user(email: str):
    try:
        from app.database import _sb
        sb = _sb()
        if not sb: return None
        r = sb.table("wt_users").select("*").eq("email", email).limit(1).execute()
        return r.data[0] if r.data else None
    except: return None



# ── Stripe payment integration ─────────────────────────────────────────────
STRIPE_SECRET_KEY     = os.environ.get("STRIPE_SECRET_KEY", "")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
STRIPE_PRICE_ID       = os.environ.get("STRIPE_PRICE_ID", "")  # monthly Pro price

# Subscription prices (editable in laj_config: sub_pro_month/year, sub_ult_month/year,
# sub_currency). Fallbacks match the current price cards.
_SUB_PRICE_FALLBACK = {
    ("pro", "month"): 19.90, ("pro", "year"): 149.90,
    ("ultimate", "month"): 49.00, ("ultimate", "year"): 499.90,
}
def _sub_price(sb, plan, billing):
    key = f"sub_{'ult' if plan == 'ultimate' else 'pro'}_{'year' if billing == 'year' else 'month'}"
    try:
        v = _cfg(sb, key, None)
        amt = float(v) if v not in (None, "") else _SUB_PRICE_FALLBACK[(plan, billing)]
    except Exception:
        amt = _SUB_PRICE_FALLBACK[(plan, billing)]
    currency = (_cfg(sb, "sub_currency", "eur") or "eur").lower()
    return amt, currency

@app.post("/stripe/create-checkout")
async def stripe_create_checkout(request: Request):
    """Create a Stripe subscription checkout for the Pro OR Ultimate plan.
    The chosen plan + billing cycle are carried in metadata (on both the session
    and the subscription) so the webhook / check-session set the correct plan."""
    if not STRIPE_SECRET_KEY:
        raise HTTPException(503, "Stripe not configured")
    body = await request.json()
    email   = (body.get("email") or "").strip().lower()
    plan    = (body.get("plan") or "pro").strip().lower()
    billing = (body.get("billing") or "month").strip().lower()
    if plan not in ("pro", "ultimate"):   plan = "pro"
    if billing not in ("month", "year"):  billing = "month"
    if not email:
        raise HTTPException(400, "Email required")
    try:
        from app.database import _sb
        sb = _sb()
        amount, currency = _sub_price(sb, plan, billing)
        meta = {"user_email": email, "plan": plan, "billing": billing}
        import stripe
        stripe.api_key = STRIPE_SECRET_KEY
        session = stripe.checkout.Session.create(
            payment_method_types=["card"],
            mode="subscription",
            customer_email=email,
            line_items=[{"price_data": {
                "currency": currency,
                "product_data": {"name": f"Lajtner Code {plan.capitalize()} ({billing}ly)"},
                "unit_amount": int(round(amount * 100)),
                "recurring": {"interval": billing},
            }, "quantity": 1}],
            success_url=body.get("success_url", "https://enyem.com/subscription?success=1&session_id={CHECKOUT_SESSION_ID}"),
            cancel_url=body.get("cancel_url",  "https://enyem.com/subscription?cancelled=1"),
            metadata=meta,
            subscription_data={"metadata": meta},
        )
        return {"url": session.url, "session_id": session.id}
    except Exception as e:
        log.error(f"[STRIPE] checkout error: {e}")
        raise HTTPException(500, str(e))

@app.get("/stripe/check-session")
async def stripe_check_session(session_id: str = "", email: str = ""):
    """After successful payment - verify session and update plan."""
    if not STRIPE_SECRET_KEY or not session_id:
        raise HTTPException(400, "Missing params")
    try:
        import stripe
        stripe.api_key = STRIPE_SECRET_KEY
        session = stripe.checkout.Session.retrieve(session_id)
        pay_status = getattr(session, "payment_status", "")
        sub_status = getattr(session, "status", "")
        meta = getattr(session, "metadata", {}) or {}
        plan = (meta.get("plan") if isinstance(meta, dict) else getattr(meta, "plan", None)) or "pro"
        if plan not in ("pro", "ultimate"): plan = "pro"
        if pay_status == "paid" or sub_status == "complete":
            cust_email = getattr(session, "customer_email", "") or email
            if cust_email:
                from app.database import _sb
                sb = _sb()
                # Directly paid subscription → no time-limited free period; clear the
                # sweep timers so the user keeps the plan until they cancel.
                upd = {"plan": plan, "pro_until": None}
                if plan == "ultimate": upd["ultimate_until"] = None
                sb.table("wt_users").update(upd).eq("email", cust_email.lower()).execute()
                log.info(f"[STRIPE] plan={plan} via check-session for {cust_email}")
            return {"ok": True, "plan": plan, "status": sub_status}
        return {"ok": False, "status": sub_status}
    except Exception as e:
        raise HTTPException(500, str(e))

@app.get("/stripe/webhook")
async def stripe_webhook_get():
    return {"ok": True}

@app.post("/stripe/webhook")
async def stripe_webhook(request: Request):
    """Handle Stripe webhook events."""
    if not STRIPE_SECRET_KEY:
        raise HTTPException(503, "Stripe not configured")
    payload    = await request.body()  # raw bytes — must not be parsed before
    sig_header = request.headers.get("stripe-signature", "")
    log.info(f"[STRIPE] webhook sig={sig_header[:40]}... secret_set={bool(STRIPE_WEBHOOK_SECRET)}")
    if not STRIPE_WEBHOOK_SECRET:
        # No webhook secret — parse event directly (dev mode only)
        import json as _json
        event = _json.loads(payload)
        log.warning("[STRIPE] webhook secret not set — skipping signature verification")
    else:
        try:
            import stripe
            stripe.api_key = STRIPE_SECRET_KEY
            event = stripe.Webhook.construct_event(
                payload, sig_header, STRIPE_WEBHOOK_SECRET
            )
        except Exception as e:
            log.warning(f"[STRIPE] webhook verify failed: {e}")
            raise HTTPException(400, str(e))

    evt = event["type"]
    log.info(f"[STRIPE] event: {evt}")

    # Universal getter — the event object is a Stripe object (verified path) or a
    # plain dict (dev path with no webhook secret).
    def _oget(o, k, d=None):
        if isinstance(o, dict): return o.get(k, d)
        return getattr(o, k, d)

    import stripe as _stripe
    _stripe.api_key = STRIPE_SECRET_KEY

    if evt in ("checkout.session.completed", "customer.subscription.created",
               "invoice.paid"):
        obj  = event["data"]["object"]
        meta = _oget(obj, "metadata", {}) or {}
        mget = (lambda k: meta.get(k) if isinstance(meta, dict) else getattr(meta, k, None))

        # Numbered-unit purchase (Pioneer/Founder/Spectrum) → finalize allocation
        if mget("kind") == "unit":
            try:
                _finalize_unit(mget("series") or "pioneer",
                               int(mget("number") or 0),
                               (mget("email") or "").lower(),
                               mget("name") or "")
            except Exception as e:
                log.error(f"[STRIPE] unit finalize failed: {e}")
            return {"ok": True}

        # Core purchase (unlimited, no number) → grant benefits + notify
        if mget("kind") == "core":
            try:
                _finalize_core((mget("email") or "").lower(),
                               mget("name") or "", mget("shipping") or "")
            except Exception as e:
                log.error(f"[STRIPE] core finalize failed: {e}")
            return {"ok": True}

        # Subscription purchase/renewal → set the user's plan from metadata.
        email = (_oget(obj, "customer_email", None) or mget("user_email") or "")
        plan  = (mget("plan") or "").lower()
        # invoice.paid: the metadata lives on the subscription, not the invoice.
        if (not plan) or (not email):
            try:
                sub_id = _oget(obj, "subscription", None)
                if sub_id:
                    sub   = _stripe.Subscription.retrieve(sub_id)
                    smeta = getattr(sub, "metadata", {}) or {}
                    sget  = (lambda k: smeta.get(k) if isinstance(smeta, dict) else getattr(smeta, k, None))
                    plan  = plan or (sget("plan") or "")
                    if not email:
                        cust  = _stripe.Customer.retrieve(getattr(sub, "customer", None))
                        email = getattr(cust, "email", "") or ""
            except Exception as e:
                log.warning(f"[STRIPE] subscription metadata lookup failed: {e}")
        if not email:
            try:
                cust_id = _oget(obj, "customer", None)
                if cust_id:
                    email = getattr(_stripe.Customer.retrieve(cust_id), "email", "") or ""
            except Exception:
                pass
        plan = plan.lower()
        if plan not in ("pro", "ultimate"):
            plan = "pro"
        if email:
            try:
                from app.database import _sb
                sb = _sb()
                # Directly paid subscription → no time-limited free period; clear the
                # sweep timers so the plan stays until the user cancels.
                upd = {"plan": plan, "pro_until": None}
                if plan == "ultimate": upd["ultimate_until"] = None
                sb.table("wt_users").update(upd).eq("email", email.lower()).execute()
                log.info(f"[STRIPE] {email} → plan={plan}")
            except Exception as e:
                log.error(f"[STRIPE] db update failed: {e}")

    elif evt in ("customer.subscription.deleted", "customer.subscription.paused"):
        obj = event["data"]["object"]
        email = _oget(obj, "customer_email", None) or ""
        if not email:
            try:
                cust_id = _oget(obj, "customer", None)
                if cust_id:
                    email = getattr(_stripe.Customer.retrieve(cust_id), "email", "") or ""
            except Exception:
                email = ""
        if email:
            try:
                from app.database import _sb
                sb = _sb()
                sb.table("wt_users").update({"plan": "basic", "pro_until": None,
                                             "ultimate_until": None}).eq("email", email.lower()).execute()
                log.info(f"[STRIPE] downgraded {email} to free")
            except Exception as e:
                log.error(f"[STRIPE] db update failed: {e}")

    return {"ok": True}

@app.post("/stripe/cancel")
async def stripe_cancel(request: Request):
    """Cancel subscription."""
    if not STRIPE_SECRET_KEY:
        raise HTTPException(503, "Stripe not configured")
    body = await request.json()
    email = (body.get("email") or "").strip().lower()
    try:
        import stripe
        stripe.api_key = STRIPE_SECRET_KEY
        customers = stripe.Customer.list(email=email, limit=1)
        if not customers.data:
            raise HTTPException(404, "No Stripe customer found")
        cust_id = customers.data[0].id
        subs = stripe.Subscription.list(customer=cust_id, status="active", limit=1)
        if not subs.data:
            raise HTTPException(404, "No active subscription found")
        stripe.Subscription.cancel(subs.data[0].id)
        from app.database import _sb
        sb = _sb()
        sb.table("wt_users").update({"plan": "basic"}).eq("email", email).execute()
        return {"ok": True, "message": "Subscription cancelled"}
    except HTTPException: raise
    except Exception as e:
        raise HTTPException(500, str(e))

# ── Password reset ─────────────────────────────────────────────────────────
import random

_reset_codes: dict = {}  # email -> {code, expires}

@app.post("/auth/reset-request")
async def reset_request(request: Request):
    body = await request.json()
    email = (body.get("email") or "").strip().lower()
    if not email:
        raise HTTPException(400, "Email required")
    user = _get_user(email)
    if not user:
        # Don't reveal if email exists
        return {"ok": True}
    code = str(random.randint(100000, 999999))
    import datetime as _dt
    _reset_codes[email] = {
        "code": code,
        "expires": _dt.datetime.utcnow().timestamp() + 900  # 15 min
    }
    log.info(f"[RESET] code for {email}: {code}")
    # Send email via Gmail SMTP
    import smtplib
    from email.mime.text import MIMEText
    from email.mime.multipart import MIMEMultipart
    GMAIL_USER = os.environ.get("GMAIL_USER", "")   # your@gmail.com
    GMAIL_PASS = os.environ.get("GMAIL_PASS", "")   # Gmail App Password (not account password)
    if GMAIL_USER and GMAIL_PASS:
        try:
            msg = MIMEMultipart("alternative")
            msg["Subject"] = "Wheel Tracker — Password Reset Code"
            msg["From"]    = f"Wheel Tracker <{GMAIL_USER}>"
            msg["To"]      = email
            body_text = f"Your password reset code: {code}\n\nValid for 15 minutes.\n\nIf you did not request this, ignore this email."
            body_html = f"""<div style="font-family:sans-serif;max-width:480px;margin:40px auto;background:#0d1117;color:#e2e8f0;border-radius:12px;padding:32px;border:1px solid #1e2a38">
  <h2 style="color:#00ff88;margin-bottom:8px">Wheel Tracker</h2>
  <p style="color:#64748b;margin-bottom:24px">Password reset request</p>
  <div style="background:#141a22;border-radius:10px;padding:24px;text-align:center;margin-bottom:24px">
    <div style="font-size:2.5rem;font-weight:700;letter-spacing:.4em;color:#00ff88;font-family:monospace">{code}</div>
    <div style="color:#64748b;font-size:.85rem;margin-top:8px">Valid for 15 minutes</div>
  </div>
  <p style="color:#64748b;font-size:.82rem">If you did not request this, ignore this email.</p>
</div>"""
            msg.attach(MIMEText(body_text, "plain"))
            msg.attach(MIMEText(body_html, "html"))
            with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
                s.login(GMAIL_USER, GMAIL_PASS)
                s.sendmail(GMAIL_USER, email, msg.as_string())
            log.info(f"[RESET] email sent to {email}")
        except Exception as e:
            log.error(f"[RESET] email send failed: {e}")
            raise HTTPException(500, f"Failed to send email: {e}")
    else:
        log.warning("[RESET] GMAIL_USER/GMAIL_PASS not set — code logged only")
    return {"ok": True}

@app.post("/auth/reset-confirm")
async def reset_confirm(request: Request):
    body = await request.json()
    email    = (body.get("email") or "").strip().lower()
    code     = (body.get("code") or "").strip()
    password = body.get("password") or ""
    if not email or not code or not password:
        raise HTTPException(400, "Email, code and password required")
    import datetime as _dt
    entry = _reset_codes.get(email)
    if not entry:
        raise HTTPException(400, "No reset requested for this email")
    if _dt.datetime.utcnow().timestamp() > entry["expires"]:
        del _reset_codes[email]
        raise HTTPException(400, "Code expired — request a new one")
    if entry["code"] != code:
        raise HTTPException(400, "Invalid code")
    # Update password
    try:
        from app.database import _sb
        sb = _sb()
        sb.table("wt_users").update({"password_hash": _hash_pw(password)}).eq("email", email).execute()
        del _reset_codes[email]
        return {"ok": True}
    except Exception as e:
        raise HTTPException(500, str(e))

@app.post("/auth/register")
async def auth_register(request: Request):
    body = await request.json()
    email = (body.get("email") or "").strip().lower()
    password = body.get("password") or ""
    recaptcha_token = body.get("recaptcha_token") or ""
    age_confirmed = body.get("age_confirmed")  # None esli frontend ne posylal
    if not email or not password:
        raise HTTPException(400, "Email and password required")
    # Proverka tol'ko esli frontend prislal pole (= novyy frontend s checkbox)
    if age_confirmed is not None and not age_confirmed:
        raise HTTPException(400, "You must confirm that you are an adult where you live.")
    is_mobile = body.get("platform") == "mobile"
    if not is_mobile and not await _verify_recaptcha(recaptcha_token):
        raise HTTPException(400, "reCAPTCHA verification failed. Please try again.")
    if _get_user(email):
        raise HTTPException(409, "Email already registered")
    try:
        from app.database import _sb
        sb = _sb()
        sb.table("wt_users").insert({
            "email": email,
            "password_hash": _hash_pw(password),
            "plan": "basic",
            "created_at": datetime.datetime.utcnow().isoformat(),
            "age_confirmed": bool(age_confirmed),
        }).execute()
        return {"ok": True}
    except Exception as e:
        raise HTTPException(500, str(e))

@app.post("/auth/plan")
async def auth_update_plan(request: Request):
    body = await request.json()
    email = (body.get("email") or "").strip().lower()
    plan  = (body.get("plan") or "basic").strip().lower()
    if plan not in ("basic", "pro"):
        raise HTTPException(400, "Invalid plan")
    if not email:
        raise HTTPException(400, "Email required")
    try:
        from app.database import _sb
        sb = _sb()
        if not sb:
            raise HTTPException(500, "DB unavailable")
        sb.table("wt_users").update({"plan": plan}).eq("email", email).execute()
        return {"ok": True, "plan": plan}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, str(e))

@app.post("/auth/login")
async def auth_login(request: Request):
    body = await request.json()
    email = (body.get("email") or "").strip().lower()
    password = body.get("password") or ""
    recaptcha_token = body.get("recaptcha_token") or ""
    is_mobile = body.get("platform") == "mobile"
    if not is_mobile and not await _verify_recaptcha(recaptcha_token):
        raise HTTPException(400, "reCAPTCHA verification failed. Please try again.")
    user = _get_user(email)
    if not user or user.get("password_hash") != _hash_pw(password):
        raise HTTPException(401, "Invalid email or password")
    if user.get("blocked"):
        raise HTTPException(403, "This account has been suspended.")
    token = secrets.token_hex(32)

    # --- Personal Security Code ---
    security_code = user.get("security_code")
    show_security_code = False
    if not security_code:
        from app.database import _sb
        sb = _sb()
        security_code = _generate_security_code()
        sb.table("wt_users").update({
            "security_code": security_code,
            "security_code_shown": False
        }).eq("email", email).execute()
        show_security_code = True
    elif not user.get("security_code_shown"):
        show_security_code = True

    result = {"token": token, "email": email, "plan": user.get("plan", "basic")}

    if show_security_code:
        result["security_code"] = security_code
        result["security_code_first_show"] = True
        from app.database import _sb
        sb = _sb()
        sb.table("wt_users").update({"security_code_shown": True}).eq("email", email).execute()

    return result


@app.post("/auth/delete-by-security-code")
async def auth_delete_by_security_code(request: Request):
    """Delete all user data using Personal Security Code (no chip needed)."""
    from app.database import _sb
    body = await request.json()
    email = (body.get("email") or "").strip().lower()
    code  = (body.get("security_code") or "").strip().upper()
    if not email or not code:
        raise HTTPException(400, "Email and security code required")
    user = _get_user(email)
    if not user:
        raise HTTPException(404, "User not found")
    if (user.get("security_code") or "").upper() != code:
        raise HTTPException(403, "Invalid security code")
    sb = _sb()
    sb.table("physics_results").delete().eq("user_email", email).execute()
    sb.table("focus_questionnaire").delete().eq("user_email", email).execute()
    sb.table("forum_posts").delete().eq("user_email", email).execute()
    sb.table("forum_comments").delete().eq("user_email", email).execute()
    sb.table("wt_users").update({
        "plan": "basic",
        "security_code": None,
        "security_code_shown": False,
        "focus_consent": False,
        "focus_consent_withdrawn": True,
    }).eq("email", email).execute()
    return {"ok": True, "message": "All your data has been deleted. You can re-register with a new Lajtner Scope."}


@app.get("/auth/export-my-data")
async def export_my_data(email: str = ""):
    """GDPR: Export all personal data."""
    if not email:
        raise HTTPException(400, "email required")
    user = _get_user(email)
    if not user:
        raise HTTPException(404, "User not found")
    try:
        from app.database import _sb
        sb = _sb()
        if not sb:
            raise HTTPException(500, "Database unavailable")
        user_safe = {
            "email": user.get("email"),
            "plan": user.get("plan"),
            "created_at": user.get("created_at"),
            "age_confirmed": user.get("age_confirmed"),
        }
        measurements = []
        try:
            phys_resp = sb.table("physics_results").select("*") \
                .eq("user_email", email).order("created_at", desc=True).execute()
            for r in (phys_resp.data or []):
                w_total = r.get("W_total_air") or r.get("W_total_water") or 0
                measurements.append({
                    "date": r.get("created_at"),
                    "job_id": r.get("job_id"),
                    "medium": r.get("medium"),
                    "direction": r.get("direction"),
                    "duration_sec": r.get("duration_sec"),
                    "cumulative_deg": r.get("cumulative_deg"),
                    "rotational_speed_max": r.get("omega_max"),
                    "force_max_N": r.get("F_max_air") or r.get("F_max_water"),
                    "energy_joules": w_total,
                    "energy_eV": w_total / 1.602176634e-19 if w_total else 0,
                    "power_peak_W": r.get("P_peak_air") or r.get("P_peak_water"),
                    "lajtner_resonance": r.get("planck_freq"),
                    "lajtner_time": r.get("lajtner_time"),
                    "lajtner_point": r.get("lajtner_point"),
                    "lajtner_jerk": r.get("a_lajtner"),
                })
        except Exception:
            pass  # measurements stay empty if table query fails

        focus_answers = []
        try:
            fq_resp = sb.table("focus_questionnaire").select("*") \
                .eq("user_email", email).order("created_at", desc=True).execute()
            for r in (fq_resp.data or []):
                focus_answers.append({
                    "date": r.get("created_at"),
                    "q1_illness": r.get("q1_illness"),
                    "q2_loneliness": r.get("q2_loneliness"),
                    "q3_sleep": r.get("q3_sleep"),
                    "q4_homeostasis": r.get("q4_homeostasis"),
                    "q5_stimulants": r.get("q5_stimulants"),
                    "q6_digital": r.get("q6_digital"),
                    "q7_breathing": r.get("q7_breathing"),
                    "q8_emotional": r.get("q8_emotional"),
                })
        except Exception:
            pass  # focus answers stay empty if table query fails

        return {
            "export_date": datetime.datetime.utcnow().isoformat(),
            "account": user_safe,
            "measurements": measurements,
            "focus_test_answers": focus_answers,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Export failed: {str(e)}")


def add_lr_overlay(video_path: str, planck_freq: float):
    """Add Lajtner Resonance text to last 3 seconds of video."""
    import math as _math
    try:
        exp = int(_math.floor(_math.log10(abs(planck_freq))))
        mant = planck_freq / (10 ** exp)
        lr_str = f"Lajtner Resonance: {mant:.2f}L {exp:+d}R"
        _tmp = video_path + ".lr.mp4"
        cap = cv2.VideoCapture(video_path)
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        fps2 = cap.get(cv2.CAP_PROP_FPS) or 25.0
        W = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        H = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        last_n = int(fps2 * 3)
        fourcc = cv2.VideoWriter_fourcc(*"mp4v")
        out = cv2.VideoWriter(_tmp, fourcc, fps2, (W, H))
        fi = 0
        while True:
            ret, frm = cap.read()
            if not ret: break
            if fi >= total - last_n:
                overlay = frm.copy()
                cv2.rectangle(overlay, (0, H//2-65), (W, H//2+65), (0,0,0), -1)
                cv2.addWeighted(overlay, 0.65, frm, 0.35, 0, frm)
                scale = max(0.65, W/900)
                thick = max(2, int(W/450))
                (tw, th), _ = cv2.getTextSize(lr_str, cv2.FONT_HERSHEY_SIMPLEX, scale, thick)
                tx, ty = (W-tw)//2, H//2 + th//2
                cv2.putText(frm, lr_str, (tx, ty), cv2.FONT_HERSHEY_SIMPLEX, scale, (0,0,0), thick+2, cv2.LINE_AA)
                cv2.putText(frm, lr_str, (tx, ty), cv2.FONT_HERSHEY_SIMPLEX, scale, (255,165,0), thick, cv2.LINE_AA)
                sub = "based on Planck constant"
                (sw, _), _ = cv2.getTextSize(sub, cv2.FONT_HERSHEY_SIMPLEX, scale*0.5, 1)
                cv2.putText(frm, sub, ((W-sw)//2, ty+th+14), cv2.FONT_HERSHEY_SIMPLEX, scale*0.5, (200,200,200), 1, cv2.LINE_AA)
            out.write(frm)
            fi += 1
        cap.release(); out.release()
        import shutil as _sh; _sh.move(_tmp, video_path)
        log.info(f"[VIDEO] LR overlay: {lr_str}")
    except Exception as e:
        log.warning(f"[VIDEO] LR overlay failed: {e}")


@app.post("/upload")
async def upload(
    file:         UploadFile = File(...),
    user_email:   str  = Form(default=""),
    direction:    str  = Form(default=DEFAULT_DIRECTION),
    medium:       str  = Form(default=DEFAULT_MEDIUM),
    hand_visible: bool = Form(default=DEFAULT_HAND),
    info_level:   str  = Form(default=DEFAULT_INFO_LEVEL),
    version:      str  = Form(default=DEFAULT_VERSION),
    lang:         str  = Form(default=DEFAULT_LANG),
):
    suffix = Path(file.filename).suffix.lower()
    if suffix not in (".mp4",".avi",".mov",".mkv",".webm"):
        raise HTTPException(400, f"Unsupported: {suffix}")
    job_id   = str(uuid.uuid4())
    raw_path = INPUTS_DIR / f"{job_id}{suffix}"
    with open(raw_path,"wb") as f:
        shutil.copyfileobj(file.file, f)
    info = get_video_info(raw_path)
    # Master always gets Pro features regardless of plan
    if _is_master(user_email):
        version = "pro"
    create_job(job_id, user_email, "upload", direction, medium, hand_visible, info_level)
    jobs[job_id] = {"status":"queued","progress":{"pct":0},
                    "user_email": user_email,
                    "source_type": "upload",
                    "created_at": datetime.datetime.utcnow().isoformat()}
    asyncio.get_event_loop().run_in_executor(
        executor, _run_job, job_id, raw_path,
        direction, medium, hand_visible, info_level, user_email, version, lang)
    return {"job_id":job_id,"status":"queued",
            "status_url":f"/status/{job_id}","video_info":info}

@app.get("/status/{job_id}")
def status(job_id: str):
    info = jobs.get(job_id)
    if not info: raise HTTPException(404,"Not found")
    return {k:v for k,v in info.items() if k!="progress"}

@app.get("/progress/{job_id}")
def progress(job_id: str):
    info = jobs.get(job_id)
    if not info: raise HTTPException(404,"Not found")
    return {"status":info.get("status"),"progress":info.get("progress",{})}

@app.get("/frames/{job_id}")
async def frames_sse(job_id: str):
    async def gen():
        last_frame = -1
        while True:
            info = jobs.get(job_id)
            if not info:
                yield f"data: {json.dumps({'error':'not found'})}\n\n"; break
            p  = info.get("progress", {})
            fi = p.get("frame", -1)
            if fi != last_frame and fi >= 0:
                last_frame = fi
                yield f"data: {json.dumps(p)}\n\n"
            st = info.get("status")
            if st in ("done","error"):
                yield f"data: {json.dumps({'status':st,'done':True})}\n\n"; break
            await asyncio.sleep(0.05)
    return StreamingResponse(gen(), media_type="text/event-stream",
        headers={"Cache-Control":"no-cache","X-Accel-Buffering":"no",
                 "Access-Control-Allow-Origin":"*"})

def _plan_of(email: str) -> str:
    """Current plan for an email. Master accounts count as 'ultimate'."""
    if not email:
        return "basic"
    if _is_master(email):
        return "ultimate"
    try:
        from app.database import _sb
        sb = _sb()
        if sb:
            r = sb.table("wt_users").select("plan").eq("email", email.lower()).limit(1).execute()
            if r.data:
                return (r.data[0].get("plan") or "basic").lower()
    except Exception:
        pass
    return "basic"

@app.get("/download/{job_id}")
def download(job_id: str):
    info = jobs.get(job_id, {})
    # Video download is an Ultimate (and master) benefit. Pro/Basic can replay &
    # watch but not download the file. Gate on the JOB OWNER's plan so it can't be
    # bypassed by hitting the URL directly.
    owner = (info or {}).get("user_email") or ""
    if not owner:
        try:
            from app.database import _sb
            sb = _sb()
            if sb:
                jr = sb.table("jobs").select("*").eq("job_id", job_id).limit(1).execute()
                if jr.data:
                    owner = jr.data[0].get("user_email") or jr.data[0].get("email") or ""
        except Exception:
            pass
    if _plan_of(owner) != "ultimate":
        raise HTTPException(403, "Video download is available on the Ultimate plan.")
    # Try memory filename first
    if info.get("filename"):
        p = OUTPUTS_DIR / info["filename"]
        if p.exists():
            return FileResponse(str(p), media_type="video/mp4", filename=p.name)
    # Search outputs dir for tracked or stream file
    for suffix in ("_tracked.mp4", "_stream.mp4"):
        p = OUTPUTS_DIR / f"{job_id}{suffix}"
        if p.exists():
            return FileResponse(str(p), media_type="video/mp4", filename=p.name)
    raise HTTPException(404, "Video not found")

@app.get("/results/{job_id}")
def results(job_id: str): return read_samples(job_id)

@app.get("/physics/{job_id}")
def physics_results(job_id: str):
    # 1. Try memory first (fast, available right after processing)
    info = jobs.get(job_id, {})
    if info.get("physics") or info.get("message"):
        return {"message": info.get("message", {}),
                "result":  info.get("physics",  {}),
                "phases":  info.get("phases",   {}),
                "physics_url": f"/physics/{job_id}"}
    # 2. Always fallback to Supabase (persists across restarts)
    try:
        from app.database import _sb
        sb = _sb()
        if sb:
            resp = sb.table("physics_results").select(
                "physics_json, t_lajtner, a_lajtner"
            ).eq("job_id", job_id).limit(1).execute()
            if resp.data:
                row  = resp.data[0]
                phys = json.loads(row.get("physics_json") or "{}")
                # Rebuild message from physics_json
                from app.physics import build_user_message as build_message
                try:
                    # Get job info for email/direction/medium
                    job_resp = sb.table("wt_jobs").select(
                        "user_email,direction,medium,plan"
                    ).eq("id", job_id).limit(1).execute()
                    job_info = job_resp.data[0] if job_resp.data else {}
                    msg = build_message(
                        result=phys,
                        medium=job_info.get("medium","air"),
                        version=job_info.get("plan","basic"),
                        lang="en"
                    )
                except Exception as _me:
                    log.warning(f"[PHYSICS] rebuild msg failed: {_me}")
                    msg = {"moved": True}
                return {"message": msg, "result": phys,
                        "phases": {}, "physics_url": f"/physics/{job_id}"}
    except Exception as e:
        log.warning(f"[PHYSICS] DB read failed: {e}")
    raise HTTPException(404, "Physics not found — may need to reprocess")

@app.get("/csv/{job_id}")
def csv_download(job_id: str):
    p = get_csv_path(job_id)
    if not p.exists(): raise HTTPException(404,"CSV not found")
    return FileResponse(str(p),media_type="text/csv",filename=p.name)

@app.get("/jobs")
def list_jobs():
    return {"jobs":{k:{kk:vv for kk,vv in v.items() if kk!="progress"}
                    for k,v in jobs.items()}}

# Secret token for internal API endpoints
_API_TOKEN = os.environ.get("API_TOKEN", "")

def _check_token(token: str = ""):
    if _API_TOKEN and token != _API_TOKEN:
        raise HTTPException(401, "Unauthorized")

@app.get("/api/jobs")
def api_jobs(email: str = "", limit: int = 200, token: str = ""):
    """Return jobs from Supabase DB for history page."""
    _check_token(token)
    rows = get_all_jobs(email_filter=email, limit=limit)
    for row in rows:
        mem = jobs.get(row["id"], {})
        if mem.get("physics"):
            row["physics"] = mem["physics"]
        if mem.get("message"):
            row["message"] = mem["message"]
    return {"jobs": rows}

# ── WebSocket stream ───────────────────────────────────────────────────────
@app.websocket("/stream")
async def stream_ws(ws: WebSocket):
    await ws.accept()
    params  = dict(ws.query_params)
    email   = params.get("email",   "")
    job_id  = str(uuid.uuid4())

    _req_version = params.get("version", DEFAULT_VERSION)
    # Master always gets Pro features regardless of plan
    if _is_master(email):
        _req_version = "pro"
    _sp = {
        "direction": params.get("direction", DEFAULT_DIRECTION),
        "medium":    params.get("medium",    DEFAULT_MEDIUM),
        "email":     email,
        "version":   _req_version,
        "lang":      params.get("lang",       DEFAULT_LANG),
    }
    create_job(job_id, email, "stream", _sp["direction"], _sp["medium"], False, "basic")
    jobs[job_id] = {"status":"streaming", "user_email": email,
                    "source_type": "stream",
                    "created_at": datetime.datetime.utcnow().isoformat(),
                    "progress": {"pct":0}}
    log.info(f"[WS] {ws.client}  job={job_id}")
    await ws.send_text(json.dumps({"type":"init","job_id":job_id}))

    import time as _time
    frame_times  = []
    frame_buffer = []
    fps_assumed  = 5.0
    out_path     = OUTPUTS_DIR / f"{job_id}_stream.mp4"
    frame_idx    = 0

    try:
        while True:
            data  = await ws.receive_bytes()
            frame = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
            if frame is None:
                await ws.send_text(json.dumps({"error":"bad frame"}))
                continue

            # Track real FPS
            frame_times.append(_time.monotonic())
            if len(frame_times) > 20: frame_times.pop(0)
            if len(frame_times) >= 2:
                elapsed = frame_times[-1] - frame_times[0]
                if elapsed > 0:
                    fps_assumed = max(1.0, (len(frame_times)-1) / elapsed)

            frame_buffer.append(frame.copy())
            await ws.send_text(json.dumps({"type":"ack","frame":frame_idx}))
            frame_idx += 1

    except WebSocketDisconnect:
        log.info(f"[WS] disconnected after {frame_idx} frames")
    except Exception as exc:
        log.error(f"[WS] error: {exc}", exc_info=True)
        try: await ws.send_text(json.dumps({"error":str(exc)}))
        except: pass
    finally:
        # Write buffered frames with real FPS
        if frame_buffer:
            if len(frame_times) >= 2:
                elapsed = frame_times[-1] - frame_times[0]
                real_fps = max(1.0, (len(frame_times)-1) / elapsed)
            else:
                real_fps = fps_assumed
            log.info(f"[WS] writing {len(frame_buffer)} frames at {real_fps:.1f} fps")
            fourcc = cv2.VideoWriter_fourcc(*"mp4v")
            _w = frame_buffer[0].shape[1]
            _h = frame_buffer[0].shape[0]
            writer = cv2.VideoWriter(str(out_path), fourcc, real_fps, (_w, _h))
            for f in frame_buffer:
                writer.write(f)
            writer.release()
            log.info(f"[WS] video saved: {out_path}")
        frame_buffer.clear()
        finish_job(job_id, frame_idx, 0)
        # Process recorded video in background — same as upload pipeline
        if out_path.exists():
            jobs[job_id] = {"status":"queued","progress":{"pct":0},
                            "user_email": _sp["email"],
                            "source_type": "stream"}
            asyncio.get_event_loop().run_in_executor(
                executor, _run_job, job_id, out_path,
                _sp["direction"], _sp["medium"],
                False, "basic",
                _sp["email"], _sp["version"], _sp["lang"],
            )
            log.info(f"[WS] queued _run_job {job_id} email={_sp['email']}")

# ── Master user endpoints ─────────────────────────────────────────────────
MASTER_TOKEN = os.environ.get("MASTER_TOKEN", "wt_master_2026")
_MASTER_EMAILS = ["azatkb22@gmail.com", "lajtnert@gmail.com"]

def _master_ok(email="", token=""):
    return (email or "").lower() in _MASTER_EMAILS or token == MASTER_TOKEN

# ── Configurable catalog / hardware value system (admin-editable) ────────────
# Everything (prices, included items, discounts, config) lives in the DB and is
# edited from the admin panel, so pricing/legal changes need NO redeploy.

@app.get("/catalog")
def catalog_list():
    """Public: active catalog items (videos, PDF, pin) with retail prices."""
    from app.database import _sb
    sb = _sb()
    if not sb: return {"items": []}
    r = sb.table("laj_catalog").select("*").eq("active", True).order("sort_order").execute()
    return {"items": r.data or []}

@app.get("/catalog/value-summary")
def catalog_value_summary():
    """Public: per-series hardware price + benefits (A included, B discounts) +
    totals + value-vs-price ratio. Computed live from the editable tables."""
    from app.database import _sb
    sb = _sb()
    if not sb: return {"series": []}
    series = (sb.table("laj_series").select("*").order("sort_order").execute().data) or []
    bens   = (sb.table("laj_series_benefit").select("*").execute().data) or []
    cat    = {f"item{c['n']}": c for c in ((sb.table("laj_catalog").select("*").execute().data) or [])}
    out = []
    for s in series:
        sid = s["id"]
        rows = [b for b in bens if b["series_id"] == sid]
        incl, disc = [], []
        A = B = 0.0
        for b in rows:
            inc = float(b.get("included") or 0); dis = float(b.get("discount") or 0)
            label = cat.get(b["item_key"], {}).get("title") or {
                "sw_ultimate": "Software: Ultimate plan (free period)",
                "sw_pro": "Software: Pro plan (rest of first year)",
                "one_more_unit": "Discount on one more numbered unit",
            }.get(b["item_key"], b["item_key"])
            if inc: incl.append({"label": label, "value": inc}); A += inc
            if dis: disc.append({"label": label, "value": dis}); B += dis
        price = float(s.get("price") or 0)
        out.append({
            "id": sid, "name": s["name"], "price": price,
            "units": s.get("units"), "build": s.get("build"), "numbering": s.get("numbering"),
            "included": incl, "discounts": disc,
            "subtotal_included": round(A, 2), "subtotal_discounts": round(B, 2),
            "total_benefits": round(A + B, 2),
            "included_pct": round(A / price, 4) if price else None,
            "total_pct": round((A + B) / price, 4) if price else None,
        })
    return {"series": out}

@app.get("/admin/catalog/all")
def admin_catalog_all(email: str = "", token: str = ""):
    if not _master_ok(email, token): raise HTTPException(401, "Unauthorized")
    from app.database import _sb
    sb = _sb()
    if not sb: return {}
    return {
        "catalog":  (sb.table("laj_catalog").select("*").order("sort_order").execute().data) or [],
        "series":   (sb.table("laj_series").select("*").order("sort_order").execute().data) or [],
        "benefits": (sb.table("laj_series_benefit").select("*").execute().data) or [],
        "config":   (sb.table("laj_config").select("*").execute().data) or [],
    }

@app.post("/admin/catalog/item")
async def admin_catalog_item(request: Request):
    body = await request.json()
    if not _master_ok(body.get("admin_email",""), body.get("token","")): raise HTTPException(401,"Unauthorized")
    from app.database import _sb
    sb = _sb()
    row = {k: body[k] for k in ("id","n","title","description","type","retail_price","active","sort_order") if k in body}
    if sb: sb.table("laj_catalog").upsert(row).execute()
    return {"ok": True}

@app.post("/admin/catalog/series")
async def admin_catalog_series(request: Request):
    body = await request.json()
    if not _master_ok(body.get("admin_email",""), body.get("token","")): raise HTTPException(401,"Unauthorized")
    from app.database import _sb
    sb = _sb()
    row = {k: body[k] for k in ("id","name","price","units","build","numbering","sort_order") if k in body}
    if sb: sb.table("laj_series").upsert(row).execute()
    return {"ok": True}

@app.post("/admin/catalog/benefit")
async def admin_catalog_benefit(request: Request):
    body = await request.json()
    if not _master_ok(body.get("admin_email",""), body.get("token","")): raise HTTPException(401,"Unauthorized")
    from app.database import _sb
    sb = _sb()
    row = {"series_id": body["series_id"], "item_key": body["item_key"],
           "included": float(body.get("included") or 0), "discount": float(body.get("discount") or 0)}
    if sb: sb.table("laj_series_benefit").upsert(row, on_conflict="series_id,item_key").execute()
    return {"ok": True}

@app.post("/admin/catalog/config")
async def admin_catalog_config(request: Request):
    body = await request.json()
    if not _master_ok(body.get("admin_email",""), body.get("token","")): raise HTTPException(401,"Unauthorized")
    from app.database import _sb
    sb = _sb()
    if sb: sb.table("laj_config").upsert({"key": body["key"], "value": str(body.get("value","")),
                                          "note": body.get("note","")}).execute()
    return {"ok": True}

# ── Subscription-timing engine (free Ultimate period → auto Pro → expiry) ───
# Runs inside the app (background task started on startup), so no external cron
# is needed. All durations/discounts are config-editable in laj_config.
def _cfg(sb, key, default=None):
    try:
        r = sb.table("laj_config").select("value").eq("key", key).execute()
        if r.data: return r.data[0]["value"]
    except Exception: pass
    return default

# ── Shipping — editable per-region flat rates (laj_config) ───────────────────
# Client sets ship_eu / ship_usa / ship_asia / ship_africa / ship_oceania /
# ship_other (USD) in the admin panel (Config tab). Origin is Hungary.
# Country→region is resolved here; the fee is added to checkout ONLY when the
# region's rate is > 0, so a region left at 0 charges nothing until it is set.
_SHIP_EU = {"AT","BE","BG","HR","CY","CZ","DK","EE","FI","FR","DE","GR","HU","IE",
            "IT","LV","LT","LU","MT","NL","PL","PT","RO","SK","SI","ES","SE",
            "GB","CH","NO","IS"}   # EU + UK + EFTA (client quoted EU and UK both at 32)
_SHIP_OCEANIA = {"AU","NZ","FJ","PG","NC","PF","WS","TO","VU","SB"}
_SHIP_AFRICA  = {"ZA","NG","EG","KE","MA","GH","TZ","ET","DZ","TN","UG","AO","CI",
                 "CM","SN","ZW","ZM","RW","BW","NA","MU","MZ","MG","LY","SD"}
_SHIP_ASIA = {"CN","JP","KR","IN","ID","TH","VN","PH","MY","SG","HK","TW","KZ",
              "KG","UZ","AE","SA","IL","PK","BD","LK","MN","GE","AM","AZ","TR"}
def _ship_region(country):
    c = (country or "").strip().upper()
    if c in ("US","USA"):   return "usa"
    if c in _SHIP_EU:       return "eu"
    if c in _SHIP_OCEANIA:  return "oceania"
    if c in _SHIP_AFRICA:   return "africa"
    if c in _SHIP_ASIA:     return "asia"
    return "other"
def _ship_cost(sb, country):
    """Flat shipping fee (USD) for a destination country, from editable config."""
    try:
        return max(0.0, float(_cfg(sb, f"ship_{_ship_region(country)}", 0) or 0))
    except Exception:
        return 0.0

def _grant_hw_subscription(email, series):
    """When a hardware unit is paid: give the free Ultimate period for its series,
    then Pro for the rest of the first year (config-driven)."""
    from app.database import _sb
    sb = _sb()
    if not sb or not email: return
    try:
        months = int(float(_cfg(sb, f"free_ultimate_months_{series}", 0) or 0))
    except Exception:
        months = 0
    now = datetime.datetime.utcnow()
    if months > 0:
        ult_until = (now + datetime.timedelta(days=30*months)).isoformat()
        plan = "ultimate"
    else:
        ult_until = None
        plan = "basic" if series == "core" else "pro"
    pro_until = None if series == "core" else (now + datetime.timedelta(days=365)).isoformat()
    try:
        sb.table("wt_users").update({
            "plan": plan, "sub_series": series, "sub_started": now.isoformat(),
            "ultimate_until": ult_until, "pro_until": pro_until,
        }).eq("email", email.lower()).execute()
        log.info(f"[SUB] granted {series} → {email}: plan={plan} ult_until={ult_until} pro_until={pro_until}")
    except Exception as e:
        log.error(f"[SUB] grant failed: {e}")

def _subscription_sweep():
    """Move expired free-Ultimate users to Pro; expire Pro after the first year."""
    from app.database import _sb
    sb = _sb()
    if not sb: return
    now_iso = datetime.datetime.utcnow().isoformat()
    try:
        for u in (sb.table("wt_users").select("email,ultimate_until,pro_until").eq("plan","ultimate").execute().data or []):
            uu = u.get("ultimate_until")
            if uu and uu < now_iso:
                po = u.get("pro_until")
                new_plan = "pro" if (po and po > now_iso) else "basic"
                sb.table("wt_users").update({"plan": new_plan, "ultimate_until": None}).eq("email", u["email"]).execute()
                log.info(f"[SUB] {u['email']} Ultimate period ended → {new_plan}")
        for u in (sb.table("wt_users").select("email,pro_until").eq("plan","pro").execute().data or []):
            po = u.get("pro_until")
            if po and po < now_iso:
                sb.table("wt_users").update({"plan": "basic", "pro_until": None}).eq("email", u["email"]).execute()
                log.info(f"[SUB] {u['email']} Pro first-year ended → basic")
    except Exception as e:
        log.error(f"[SUB] sweep failed: {e}")

async def _subscription_loop():
    while True:
        _subscription_sweep()
        await asyncio.sleep(6 * 3600)   # re-check every 6 hours

@app.on_event("startup")
async def _start_subscription_engine():
    try:
        asyncio.create_task(_subscription_loop())
        log.info("[SUB] subscription-timing engine started")
    except Exception as e:
        log.error(f"[SUB] engine start failed: {e}")

@app.post("/admin/grant-subscription")
async def admin_grant_subscription(request: Request):
    body = await request.json()
    if not _master_ok(body.get("admin_email",""), body.get("token","")): raise HTTPException(401,"Unauthorized")
    _grant_hw_subscription((body.get("email") or "").strip().lower(), (body.get("series") or "").strip().lower())
    return {"ok": True}

@app.get("/subscription/status")
def subscription_status(email: str = ""):
    from app.database import _sb
    sb = _sb()
    if not sb: return {}
    r = sb.table("wt_users").select("plan,sub_series,ultimate_until,pro_until,sub_started") \
          .eq("email", (email or "").strip().lower()).execute()
    return r.data[0] if r.data else {}

# ── M3: owner discounts + Pioneer Program (review → guide/PDF unlock) ────────
def _owner_series(sb, email):
    try:
        r = sb.table("wt_users").select("sub_series").eq("email", (email or "").lower()).execute()
        if r.data: return r.data[0].get("sub_series")
    except Exception: pass
    return None

@app.get("/catalog/owner-price")
def catalog_owner_price(email: str = "", item_key: str = ""):
    """Owner price for a catalog item: retail minus the editable per-series discount.
    item_key like 'item7' (catalog) or 'one_more_unit' (another numbered unit)."""
    from app.database import _sb
    sb = _sb()
    if not sb: return {"retail": None, "discount": 0, "final": None}
    series = _owner_series(sb, email)
    # retail price
    retail = None
    if item_key.startswith("item"):
        try:
            n = int(item_key[4:])
            r = sb.table("laj_catalog").select("retail_price").eq("n", n).execute()
            if r.data: retail = float(r.data[0]["retail_price"])
        except Exception: pass
    # discount for this owner's series
    disc = 0.0
    if series:
        try:
            b = sb.table("laj_series_benefit").select("discount").eq("series_id", series).eq("item_key", item_key).execute()
            if b.data: disc = float(b.data[0].get("discount") or 0)
        except Exception: pass
    # already unlocked free?
    unlocked = False
    try:
        e = sb.table("laj_entitlements").select("item_key").eq("email", (email or "").lower()).eq("item_key", item_key).execute()
        unlocked = bool(e.data)
    except Exception: pass
    final = 0.0 if unlocked else (max(0.0, retail - disc) if retail is not None else None)
    return {"retail": retail, "discount": disc, "final": final, "series": series, "unlocked": unlocked}

@app.get("/entitlements")
def entitlements_list(email: str = ""):
    from app.database import _sb
    sb = _sb()
    if not sb: return {"items": []}
    r = sb.table("laj_entitlements").select("item_key,source,granted_at").eq("email", (email or "").lower()).execute()
    return {"items": r.data or []}

# --- Pioneer Program ---
@app.post("/pioneer/review")
async def pioneer_review(request: Request):
    """Pioneer owner submits one honest experience-report link (within 30 days)."""
    body = await request.json()
    email = (body.get("email") or "").strip().lower()
    link  = (body.get("link") or "").strip()
    platform = (body.get("platform") or "").strip()
    if not email or not link:
        raise HTTPException(400, "email and link required")
    from app.database import _sb
    sb = _sb()
    if sb:
        sb.table("laj_reviews").insert({
            "email": email, "link": link, "platform": platform, "status": "pending",
        }).execute()
    return {"ok": True, "status": "pending"}

@app.get("/pioneer/status")
def pioneer_status(email: str = ""):
    from app.database import _sb
    sb = _sb()
    if not sb: return {"reviews": [], "reward_unlocked": False}
    email = (email or "").strip().lower()
    revs = (sb.table("laj_reviews").select("link,platform,status,submitted_at").eq("email", email).execute().data) or []
    ent  = (sb.table("laj_entitlements").select("item_key").eq("email", email).eq("item_key", "item9").execute().data) or []
    return {"reviews": revs, "reward_unlocked": bool(ent)}

@app.get("/admin/pioneer/reviews")
def admin_pioneer_reviews(email: str = "", token: str = ""):
    if not _master_ok(email, token): raise HTTPException(401, "Unauthorized")
    from app.database import _sb
    sb = _sb()
    if not sb: return {"reviews": []}
    r = sb.table("laj_reviews").select("*").order("submitted_at", desc=True).execute()
    return {"reviews": r.data or []}

@app.post("/admin/pioneer/decide")
async def admin_pioneer_decide(request: Request):
    """Master approves/rejects a review. Approve → unlock the guide (item9,
    'Why Thought Moves Matter') free."""
    body = await request.json()
    if not _master_ok(body.get("admin_email",""), body.get("token","")): raise HTTPException(401,"Unauthorized")
    rid = body.get("id"); decision = (body.get("decision") or "").lower()
    from app.database import _sb
    sb = _sb()
    if not sb: raise HTTPException(503, "storage unavailable")
    row = sb.table("laj_reviews").select("email").eq("id", rid).execute()
    if not row.data: raise HTTPException(404, "review not found")
    email = row.data[0]["email"]
    sb.table("laj_reviews").update({"status": "approved" if decision=="approve" else "rejected",
                                    "decided_at": datetime.datetime.utcnow().isoformat()}).eq("id", rid).execute()
    if decision == "approve":
        sb.table("laj_entitlements").upsert({"email": email, "item_key": "item9",
                                             "source": "pioneer_program"}, on_conflict="email,item_key").execute()
        try: _send_reward_email(email)
        except Exception as e: log.warning(f"[PIONEER] reward email failed: {e}")
    return {"ok": True}

def _send_reward_email(email):
    GMAIL_USER = os.environ.get("GMAIL_USER",""); GMAIL_PASS = os.environ.get("GMAIL_PASS","")
    if not (GMAIL_USER and GMAIL_PASS): return
    import smtplib
    from email.mime.text import MIMEText
    body = ("Thank you for sharing your honest Pioneer experience!\n\n"
            "As promised, the guide \"Why Thought Moves Matter: Theory, Field Physics & "
            "Practical Exercises\" is now unlocked free of charge in your account.\n\n"
            "Warm regards,\nDr. Tamás Lajtner\nLajtner Resonance")
    msg = MIMEText(body, "plain")
    msg["Subject"] = "Your Pioneer reward is unlocked — thank you for sharing"
    msg["From"] = f"Lajtner Resonance <{GMAIL_USER}>"; msg["To"] = email
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(GMAIL_USER, GMAIL_PASS); s.sendmail(GMAIL_USER, email, msg.as_string())

# ── Total measurement count (used by Focus Test to warn if < 50 results) ─────
@app.get("/api/measurement-count")
def measurement_count():
    """Public: how many physics results are stored (for the 'need 50' notice)."""
    n = 0
    from app.database import _sb
    sb = _sb()
    if sb:
        try:
            r = sb.table("physics_results").select("id", count="exact").execute()
            n = r.count if r.count is not None else len(r.data or [])
        except Exception as e:
            log.warning(f"[COUNT] failed: {e}")
    return {"count": n}

# ── Pioneer / Founder / Spectrum unit allocation ───────────────────────────────
_SERIES_TOTALS = {"pioneer": 50, "founder": 50, "spectrum": 500}

# Unit prices live in the editable laj_series table so the client can change them
# in the admin panel with no redeploy. The dict below is only a safety fallback if
# the DB is unreachable.
_SERIES_PRICE_FALLBACK = {"pioneer": 249, "founder": 4999, "spectrum": 499, "core": 299}
def _series_price(sb, series):
    try:
        if sb:
            r = sb.table("laj_series").select("price").eq("id", series).execute()
            if r.data and r.data[0].get("price") is not None:
                return float(r.data[0]["price"])
    except Exception as e:
        log.warning(f"[ALLOC] series-price read failed: {e}")
    return float(_SERIES_PRICE_FALLBACK.get(series, 0))

def _unit_serial(series, number):
    """Serial as printed on the unit.
    Pioneer:  'PIONEER #01 of 50'   (# before number, not before total)
    Founder:  'FOUNDER No. 01 of 50'
    Spectrum: 'SPECTRUM No. 001 of 500'
    Core:     'Core Series'         (unlimited, no numbering)
    """
    if series == "core":
        return "Core Series"
    total = _SERIES_TOTALS.get(series, 50)
    pad = 3 if series == "spectrum" else 2
    num = str(number).zfill(pad)
    prefix = series.upper()
    return (f"{prefix} #{num} of {total}" if series == "pioneer"
            else f"{prefix} No. {num} of {total}")

@app.get("/allocation/{series}")
def allocation_list(series: str):
    """Public: list all units of a series with status available/allocated.
    series ∈ pioneer(50) | founder(50) | spectrum(500)."""
    series = series.lower()
    totals = {"pioneer": 50, "founder": 50, "spectrum": 500}
    if series not in totals:
        raise HTTPException(404, "Unknown series")
    total = totals[series]
    taken = {}
    from app.database import _sb
    sb = _sb()
    if sb:
        try:
            r = sb.table("unit_allocations").select("number, status, notes, created_at").eq("series", series).execute()
            now = datetime.datetime.utcnow()
            for row in (r.data or []):
                st = row.get("status", "allocated")
                # a 'pending' (unpaid) hold older than 30 min is released back to available
                if st == "pending":
                    try:
                        ca = row.get("created_at") or ""
                        ct = datetime.datetime.fromisoformat(ca.replace("Z", "").split("+")[0])
                        if (now - ct).total_seconds() > 1800:
                            continue  # treat as available
                    except Exception:
                        pass
                taken[int(row["number"])] = {"status": st, "notes": row.get("notes") or ""}
        except Exception as e:
            log.warning(f"[ALLOC] read failed: {e}")
    prefix = {"pioneer": "PIONEER", "founder": "FOUNDER", "spectrum": "SPECTRUM"}[series]
    pad = 3 if series == "spectrum" else 2
    units = []
    for n in range(1, total + 1):
        t = taken.get(n)
        status = t["status"] if t else "available"
        notes  = t["notes"] if t else ("Ready to Claim" if status == "available" else "")
        units.append({
            "number": n,
            "serial": _unit_serial(series, n),
            "status": status,
            "notes": notes or ("Ready to Claim" if status == "available" else "Reserved"),
        })
    allocated = sum(1 for u in units if u["status"] != "available")
    return {"series": series, "total": total, "allocated": allocated,
            "price": _series_price(sb, series), "units": units}


@app.post("/allocation/checkout")
async def allocation_checkout(request: Request):
    """Create a Stripe checkout for one numbered unit. Marks it 'pending' so it
    can't be double-sold; the webhook flips it to 'allocated' once paid."""
    body = await request.json()
    series = (body.get("series") or "pioneer").lower()
    number = int(body.get("number") or 0)
    email  = (body.get("email") or "").strip().lower()
    name   = (body.get("name") or "").strip()
    ship   = body.get("shipping") or {}
    if not email or not name or not number:
        raise HTTPException(400, "Name, email and number are required")
    if series not in ("pioneer", "founder", "spectrum"):
        raise HTTPException(400, "This series is not open for sale yet")

    from app.database import _sb
    sb = _sb()
    price = _series_price(sb, series)        # editable unit price (laj_series)
    if not price:
        raise HTTPException(400, "This series is not open for sale yet")
    price = int(round(price))                # Stripe unit_amount uses whole-dollar cents below

    # Pioneer trade-in credit: a buyer who owns a paid Pioneer gets a discount on
    # a Founder/Spectrum unit. Amount differs per series (latest client numbers).
    PIONEER_CREDIT = {"founder": 150, "spectrum": 119}
    credit_applied = 0
    if series in PIONEER_CREDIT and sb:
        try:
            pio = sb.table("unit_allocations").select("number").eq("series", "pioneer") \
                    .eq("buyer_email", email).eq("status", "allocated").execute()
            if pio.data:
                credit_applied = PIONEER_CREDIT[series]
                price = max(1, price - credit_applied)   # never below $1 for Stripe
        except Exception as e:
            log.warning(f"[REFUND] pioneer-credit check failed: {e}")

    if sb:
        # reject only if allocated (paid) or a FRESH pending hold exists
        ex = sb.table("unit_allocations").select("status, created_at").eq("series", series).eq("number", number).execute()
        if ex.data:
            st = ex.data[0].get("status")
            if st == "allocated":
                raise HTTPException(409, f"#{number:02d} is no longer available")
            if st == "pending":
                try:
                    ca = ex.data[0].get("created_at") or ""
                    ct = datetime.datetime.fromisoformat(ca.replace("Z", "").split("+")[0])
                    if (datetime.datetime.utcnow() - ct).total_seconds() < 1800:
                        raise HTTPException(409, f"#{number:02d} is being reserved by someone else — try again in a few minutes")
                except HTTPException:
                    raise
                except Exception:
                    pass  # unparseable timestamp → allow overwrite
        sb.table("unit_allocations").upsert({
            "series": series, "number": number, "status": "pending",
            "buyer_email": email, "buyer_name": name,
            "shipping": json.dumps(ship), "created_at": datetime.datetime.utcnow().isoformat(),
        }, on_conflict="series,number").execute()

    if not STRIPE_SECRET_KEY:
        raise HTTPException(503, "Stripe not configured")
    import stripe
    stripe.api_key = STRIPE_SECRET_KEY
    ser = _unit_serial(series, number)
    import urllib.parse
    prod_name = f"Lajtner {ser}"
    if credit_applied:
        prod_name += f" (−${credit_applied} Pioneer credit)"

    # Shipping: editable per-region flat rate (see _ship_cost). Added as a Stripe
    # shipping option only when the client has set a rate > 0 for that region.
    ship_cost = _ship_cost(sb, ship.get("country")) if sb else 0.0
    ship_opts = None
    if ship_cost > 0:
        ship_opts = [{"shipping_rate_data": {
            "type": "fixed_amount",
            "fixed_amount": {"amount": int(round(ship_cost * 100)), "currency": "usd"},
            "display_name": "Shipping",
        }}]

    session = stripe.checkout.Session.create(
        payment_method_types=["card"], mode="payment", customer_email=email,
        line_items=[{"price_data": {"currency": "usd",
            "product_data": {"name": prod_name},
            "unit_amount": price * 100}, "quantity": 1}],
        shipping_address_collection={"allowed_countries": ["US","GB","DE","HU","FR","AT","CA","AU"]},
        **({"shipping_options": ship_opts} if ship_opts else {}),
        success_url=body.get("success_url",
            f"https://mindpw.com/thankyou.html?serial={urllib.parse.quote(ser)}"),
        cancel_url=body.get("cancel_url", f"https://mindpw.com/{series}.html"),
        metadata={"kind": "unit", "series": series, "number": str(number),
                  "email": email, "name": name, "credit": str(credit_applied),
                  "shipping_usd": str(ship_cost)},
    )
    return {"url": session.url, "session_id": session.id,
            "credit_applied": credit_applied, "final_price": price,
            "shipping_usd": ship_cost}


@app.post("/core/checkout")
async def core_checkout(request: Request):
    """Buy a Core unit — unlimited, no numbering. Payment + shipping; the Core
    subscription benefits are granted on the webhook. Price is the editable
    laj_series 'core' price; shipping is the editable per-region flat rate."""
    body = await request.json()
    email = (body.get("email") or "").strip().lower()
    name  = (body.get("name") or "").strip()
    ship  = body.get("shipping") or {}
    if not email or not name:
        raise HTTPException(400, "Name and email are required")
    from app.database import _sb
    sb = _sb()
    price = _series_price(sb, "core")
    if not price:
        raise HTTPException(400, "Core is not available for sale yet")
    price = int(round(price))
    if not STRIPE_SECRET_KEY:
        raise HTTPException(503, "Stripe not configured")
    import stripe, urllib.parse
    stripe.api_key = STRIPE_SECRET_KEY
    ship_cost = _ship_cost(sb, ship.get("country")) if sb else 0.0
    ship_opts = None
    if ship_cost > 0:
        ship_opts = [{"shipping_rate_data": {
            "type": "fixed_amount",
            "fixed_amount": {"amount": int(round(ship_cost * 100)), "currency": "usd"},
            "display_name": "Shipping",
        }}]
    session = stripe.checkout.Session.create(
        payment_method_types=["card"], mode="payment", customer_email=email,
        line_items=[{"price_data": {"currency": "usd",
            "product_data": {"name": "Lajtner Scope — Core Series"},
            "unit_amount": price * 100}, "quantity": 1}],
        shipping_address_collection={"allowed_countries": ["US","GB","DE","HU","FR","AT","CA","AU"]},
        **({"shipping_options": ship_opts} if ship_opts else {}),
        success_url=body.get("success_url", "https://mindpw.com/thankyou.html?serial=Core%20Series"),
        cancel_url=body.get("cancel_url", "https://mindpw.com/core.html"),
        metadata={"kind": "core", "series": "core", "email": email, "name": name,
                  "shipping": json.dumps(ship), "shipping_usd": str(ship_cost)},
    )
    return {"url": session.url, "session_id": session.id,
            "final_price": price, "shipping_usd": ship_cost}


def _finalize_core(email, name, shipping=""):
    """Core purchase paid → grant benefits + notify admin. No allocation row
    (Core is unlimited / unnumbered)."""
    _grant_hw_subscription(email, "core")
    try:
        _send_pioneer_email(email, name, "core", 0)
    except Exception as e:
        log.warning(f"[CORE] confirmation email failed: {e}")
    _notify_admin_order("core", 0, email, name, shipping)


def _finalize_unit(series, number, email, name):
    """Mark a unit allocated + send confirmation email. Called from the webhook."""
    from app.database import _sb
    sb = _sb()
    shipping = ""
    if sb:
        try:
            # grab shipping saved at checkout so we can include it in the admin email
            ex = sb.table("unit_allocations").select("shipping").eq("series", series).eq("number", number).execute()
            if ex.data:
                shipping = ex.data[0].get("shipping") or ""
            sb.table("unit_allocations").upsert({
                "series": series, "number": number, "status": "allocated",
                "buyer_email": email, "buyer_name": name,
                "paid_at": datetime.datetime.utcnow().isoformat(),
            }, on_conflict="series,number").execute()
        except Exception as e:
            log.error(f"[ALLOC] finalize failed: {e}")
    _grant_hw_subscription(email, series)   # free Ultimate period + Pro for the first year
    _send_pioneer_email(email, name, series, number)
    _notify_admin_order(series, number, email, name, shipping)


def _notify_admin_order(series, number, email, name, shipping):
    """Send the admin (lajtnert@) an email whenever a new order is paid."""
    GMAIL_USER = os.environ.get("GMAIL_USER", "")
    GMAIL_PASS = os.environ.get("GMAIL_PASS", "")
    ADMIN_EMAIL = os.environ.get("ORDER_NOTIFY_EMAIL", "lajtnert@gmail.com")
    if not (GMAIL_USER and GMAIL_PASS):
        return
    try:
        import smtplib
        from email.mime.text import MIMEText
        ser = _unit_serial(series, number)
        ship_txt = shipping
        try:
            s = json.loads(shipping) if shipping else {}
            if s:
                ship_txt = f"{s.get('address','')}, {s.get('city','')}, {s.get('country','')} {s.get('zip','')}"
        except Exception:
            pass
        body = (f"New order paid!\n\n"
                f"Unit: Lajtner {ser}\n"
                f"Name: {name}\n"
                f"Email: {email}\n"
                f"Shipping: {ship_txt or '(see Stripe)'}\n\n"
                f"Full payment details are in your Stripe dashboard.")
        msg = MIMEText(body, "plain")
        msg["Subject"] = f"🎉 New Pioneer order — Lajtner {ser}"
        msg["From"] = f"Lajtner Orders <{GMAIL_USER}>"
        msg["To"] = ADMIN_EMAIL
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as srv:
            srv.login(GMAIL_USER, GMAIL_PASS)
            srv.sendmail(GMAIL_USER, ADMIN_EMAIL, msg.as_string())
        log.info(f"[ALLOC] admin notified of order {ser}")
    except Exception as e:
        log.error(f"[ALLOC] admin notify failed: {e}")


def _send_pioneer_email(email, name, series, number):
    GMAIL_USER = os.environ.get("GMAIL_USER", "")
    GMAIL_PASS = os.environ.get("GMAIL_PASS", "")
    if not (GMAIL_USER and GMAIL_PASS):
        log.warning("[ALLOC] GMAIL not set — confirmation email skipped")
        return
    try:
        import smtplib
        from email.mime.text import MIMEText
        from email.mime.multipart import MIMEMultipart
        label = _unit_serial(series, number)
        msg = MIMEMultipart("alternative")
        msg["Subject"] = f"Confirmation of Your Pioneer Order – Lajtner Resonance {label}"
        msg["From"] = f"Lajtner Resonance <{GMAIL_USER}>"
        msg["To"] = email
        text = (f"Dear {name},\n\n"
                f"Thank you very much for your order, and congratulations on securing your place "
                f"in the Pioneer program!\n\n"
                f"We are pleased to confirm that {label} has been successfully reserved for you. "
                f"We deeply appreciate your trust and support in joining us at the very beginning of "
                f"this journey.\n\n"
                f"As your device is being crafted to order, we will keep you updated on its progress "
                f"and send you a notification with full shipping details as soon as it is ready to be "
                f"dispatched.\n\n"
                f"Thank you once again for your partnership in shaping the future of Lajtner Resonance. "
                f"If you have any questions in the meantime, please do not hesitate to reach out directly.\n\n"
                f"Warm regards,\n\nDr. Tamás Lajtner\nLajtner Resonance")
        msg.attach(MIMEText(text, "plain"))
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
            s.login(GMAIL_USER, GMAIL_PASS)
            s.sendmail(GMAIL_USER, email, msg.as_string())
        log.info(f"[ALLOC] confirmation email sent to {email} for {label}")
    except Exception as e:
        log.error(f"[ALLOC] email failed: {e}")


# ── Chip serial ↔ owner email (device registry) ─────────────────────────────
@app.post("/admin/set-chip-serial")
async def set_chip_serial(request: Request):
    """Master: store the unit serial (e.g. 'PIONEER #05 of 50') next to a chip UID
    and, optionally, the owner's email. Used when programming/registering a device."""
    body = await request.json()
    if not _master_ok(body.get("admin_email", ""), body.get("token", "")):
        raise HTTPException(401, "Unauthorized")
    uid = (body.get("uid") or "").strip().upper()
    serial = (body.get("serial") or "").strip()
    email = (body.get("account_email") or "").strip().lower() or None
    if not uid:
        raise HTTPException(400, "uid required")
    from app.database import _sb
    sb = _sb()
    if sb:
        row = {"uid": uid, "serial": serial}
        if email:
            row["account_email"] = email
        sb.table("tags").upsert(row, on_conflict="uid").execute()
    return {"ok": True, "uid": uid, "serial": serial, "account_email": email}


@app.get("/allocation/credit-check")
def allocation_credit_check(email: str = "", series: str = ""):
    """Does this email own a paid Pioneer? Returns the credit for the given series
    (Founder -$150, Spectrum -$119). If no series is passed, returns Founder's amount."""
    email = (email or "").strip().lower()
    amounts = {"founder": 150, "spectrum": 119}
    amt = amounts.get((series or "").lower(), 150)
    if not email:
        return {"has_credit": False, "credit": 0}
    from app.database import _sb
    sb = _sb()
    if sb:
        try:
            pio = sb.table("unit_allocations").select("number").eq("series", "pioneer") \
                    .eq("buyer_email", email).eq("status", "allocated").execute()
            if pio.data:
                return {"has_credit": True, "credit": amt}
        except Exception as e:
            log.warning(f"[REFUND] credit-check failed: {e}")
    return {"has_credit": False, "credit": 0}


@app.post("/admin/set-unit-notes")
async def set_unit_notes(request: Request):
    """Master: set the Notes text (and optionally status) of a numbered unit,
    for the admin Notes mini-panel (In Production / Delivered / etc.)."""
    body = await request.json()
    if not _master_ok(body.get("admin_email", ""), body.get("token", "")):
        raise HTTPException(401, "Unauthorized")
    series = (body.get("series") or "").lower()
    number = int(body.get("number") or 0)
    notes  = (body.get("notes") or "").strip()
    status = body.get("status")  # optional override
    if series not in _SERIES_TOTALS or not number:
        raise HTTPException(400, "series and number required")
    from app.database import _sb
    sb = _sb()
    if sb:
        row = {"series": series, "number": number, "notes": notes}
        if status:
            row["status"] = status
        # upsert so a free unit can get a note even before purchase
        sb.table("unit_allocations").upsert(row, on_conflict="series,number").execute()
    return {"ok": True, "series": series, "number": number, "notes": notes}


@app.get("/master/chips")
def master_chips(email: str = "", token: str = ""):
    """Master: list all chips with their serial and bound owner email."""
    if not _master_ok(email, token):
        raise HTTPException(401, "Unauthorized")
    from app.database import _sb
    sb = _sb()
    chips = []
    if sb:
        try:
            r = sb.table("tags").select("uid, serial, account_email, last_counter, activated_at").execute()
            chips = r.data or []
        except Exception as e:
            log.warning(f"[CHIPS] read failed: {e}")
    return {"chips": chips}


# ── Laptop authorization via QR (phone taps chip, then authorizes laptop) ────
# Flow:
#   1. Laptop calls /pair/new  → gets pair_id, shows QR of /pair?pid=<pair_id>
#   2. Phone (already chip-authorized) scans QR, opens the URL, taps "Authorize
#      this laptop" → POST /pair/authorize {pair_id, email}
#   3. Laptop polls /pair/status?pid=<pair_id> → {authorized, token, email}
#   4. Only ONE laptop per account: authorizing a new laptop clears the old one.
import time as _time
PAIR_TTL = 300  # QR valid 5 min

def _pair_table():
    from app.database import _sb
    return _sb()

@app.post("/pair/new")
async def pair_new():
    """Laptop: create a pairing session, returns pair_id to encode in the QR."""
    pair_id = secrets.token_urlsafe(12)
    sb = _pair_table()
    if sb:
        sb.table("laptop_pairings").upsert({
            "pair_id": pair_id, "authorized": False, "token": None,
            "account_email": None, "created_at": int(_time.time()),
        }, on_conflict="pair_id").execute()
    return {"pair_id": pair_id, "expires_in": PAIR_TTL}

@app.post("/pair/authorize")
async def pair_authorize(request: Request):
    """Phone: authorize the laptop identified by pair_id (after chip auth)."""
    body = await request.json()
    pair_id = (body.get("pair_id") or "").strip()
    email   = (body.get("email") or "").strip().lower()
    if not pair_id or not email:
        raise HTTPException(400, "pair_id and email required")
    sb = _pair_table()
    if not sb:
        raise HTTPException(503, "storage unavailable")
    row = sb.table("laptop_pairings").select("created_at").eq("pair_id", pair_id).execute()
    if not row.data:
        raise HTTPException(404, "Pairing not found — regenerate the QR on your laptop")
    if int(_time.time()) - int(row.data[0].get("created_at") or 0) > PAIR_TTL:
        raise HTTPException(410, "QR expired — regenerate it on your laptop")
    # ONE laptop per account: drop any previous authorized pairings for this email
    try:
        sb.table("laptop_pairings").delete().eq("account_email", email).eq("authorized", True).execute()
    except Exception as e:
        log.warning(f"[PAIR] clear old failed: {e}")
    token = secrets.token_hex(24)
    sb.table("laptop_pairings").update({
        "authorized": True, "token": token, "account_email": email,
    }).eq("pair_id", pair_id).execute()
    return {"ok": True}

@app.get("/pair/status")
def pair_status(pid: str = ""):
    """Laptop: poll until the phone authorizes. Returns token when ready."""
    if not pid:
        raise HTTPException(400, "pid required")
    sb = _pair_table()
    if not sb:
        return {"authorized": False}
    r = sb.table("laptop_pairings").select("authorized, token, account_email, created_at").eq("pair_id", pid).execute()
    if not r.data:
        return {"authorized": False, "expired": True}
    row = r.data[0]
    if int(_time.time()) - int(row.get("created_at") or 0) > PAIR_TTL and not row.get("authorized"):
        return {"authorized": False, "expired": True}
    return {"authorized": bool(row.get("authorized")),
            "token": row.get("token"), "email": row.get("account_email")}

@app.get("/pair/check")
def pair_check(token: str = ""):
    """Laptop app: is this stored laptop-token still the active one for its account?
    Returns false if a newer laptop was authorized (one-laptop rule)."""
    if not token:
        return {"valid": False}
    sb = _pair_table()
    if not sb:
        return {"valid": False}
    r = sb.table("laptop_pairings").select("authorized").eq("token", token).eq("authorized", True).execute()
    return {"valid": bool(r.data)}


# ── Chip verification state (phone tap → email chip-verified for 30 min) ─────
# The phone marks itself chip-verified right after a genuine chip tap
# (useDeviceAuth → /chip/confirm); the laptop-pairing page reads /chip/status to
# decide whether to show "Authorize this laptop". Backed by the chip_auth table.
CHIP_AUTH_TTL = 1800  # 30 minutes

@app.post("/chip/confirm")
async def chip_confirm(request: Request):
    """Phone: after a genuine chip tap, mark this logged-in email as chip-verified.
    Also stores the chip UID (looked up from the device-session token) so we can
    show chip info on the 'My Chip' page without another tap."""
    body = await request.json()
    email = (body.get("email") or "").strip().lower()
    token = (body.get("token") or "").strip()
    if not email or not token:
        raise HTTPException(400, "email and token required")
    from app.database import _sb
    sb = _sb()
    uid = ""
    if sb:
        # look up UID from the device_sessions table using the token
        try:
            sr = sb.table("device_sessions").select("uid").eq("token", token).limit(1).execute()
            if sr.data:
                uid = sr.data[0].get("uid") or ""
        except Exception as e:
            log.warning(f"[CHIP] uid lookup from session failed: {e}")
        try:
            row = {"email": email, "verified_at": int(_time.time())}
            if uid:
                row["uid"] = uid
            sb.table("chip_auth").upsert(row, on_conflict="email").execute()
        except Exception as e:
            log.warning(f"[CHIP] confirm failed: {e}")
    return {"ok": True, "uid": uid}

@app.get("/chip/info")
def chip_info(uid: str = "", email: str = ""):
    """Public: look up chip details by UID or by the owner's email.
    Returns serial, series, owner email, activation date, last counter."""
    uid = (uid or "").strip().upper()
    email = (email or "").strip().lower()
    if not uid and not email:
        raise HTTPException(400, "uid or email required")
    from app.database import _sb
    sb = _sb()
    if not sb:
        raise HTTPException(500, "DB unavailable")
    try:
        if uid:
            r = sb.table("tags").select("uid, serial, account_email, last_counter, activated_at").eq("uid", uid).execute()
        else:
            r = sb.table("tags").select("uid, serial, account_email, last_counter, activated_at").eq("account_email", email).execute()
        if not r.data:
            return {"found": False}
        chips = []
        for row in r.data:
            serial = row.get("serial") or ""
            # Derive series from serial text
            s = serial.lower()
            series = "unknown"
            if "pioneer" in s: series = "pioneer"
            elif "spectrum" in s: series = "spectrum"
            elif "founder" in s: series = "founder"
            elif "core" in s: series = "core"
            chips.append({
                "uid": row.get("uid"),
                "serial": serial,
                "series": series,
                "owner": row.get("account_email") or None,
                "last_counter": row.get("last_counter"),
                "activated_at": row.get("activated_at"),
            })
        return {"found": True, "chips": chips}
    except Exception as e:
        log.warning(f"[CHIP] info failed: {e}")
        raise HTTPException(500, "lookup failed")


@app.get("/chip/status")
def chip_status(email: str = ""):
    """Is this email currently chip-verified (tapped a chip in the last 30 min)?
    Also returns the UID of the last tapped chip (stored by /chip/confirm)."""
    email = (email or "").strip().lower()
    if not email:
        return {"chip_verified": False, "uid": None}
    from app.database import _sb
    sb = _sb()
    if not sb:
        return {"chip_verified": False, "uid": None}
    try:
        r = sb.table("chip_auth").select("verified_at, uid").eq("email", email).execute()
        if not r.data:
            return {"chip_verified": False, "uid": None}
        row = r.data[0]
        ok = int(_time.time()) - int(row.get("verified_at") or 0) < CHIP_AUTH_TTL
        return {"chip_verified": ok, "uid": row.get("uid") or None}
    except Exception as e:
        log.warning(f"[CHIP] status failed: {e}")
        return {"chip_verified": False, "uid": None}


# ── Block / unblock users (admin) ───────────────────────────────────────────
@app.post("/admin/block-user")
async def admin_block_user(request: Request):
    body = await request.json()
    if not _master_ok(body.get("admin_email", ""), body.get("token", "")):
        raise HTTPException(401, "Unauthorized")
    target = (body.get("email") or "").strip().lower()
    blocked = bool(body.get("blocked", True))
    if not target:
        raise HTTPException(400, "email required")
    from app.database import _sb
    sb = _sb()
    if sb:
        sb.table("wt_users").update({"blocked": blocked}).eq("email", target).execute()
    log.info(f"[ADMIN] {'blocked' if blocked else 'unblocked'} {target}")
    return {"ok": True, "email": target, "blocked": blocked}


@app.get("/master/all")
def master_all(email: str = "", token: str = "", limit: int = 1000):
    """Master: read all physics results from all users."""
    MASTER_EMAILS = ["azatkb22@gmail.com", "lajtnert@gmail.com"]
    if email not in MASTER_EMAILS and token != MASTER_TOKEN:
        raise HTTPException(401, "Unauthorized")
    rows = get_master_data(limit=limit)
    return {"count": len(rows), "rows": rows}

@app.get("/master/export-csv")
def master_export_csv(email: str = "", token: str = ""):
    """Master: export all data to CSV for Excel."""
    MASTER_EMAILS = ["azatkb22@gmail.com", "lajtnert@gmail.com"]
    if email not in MASTER_EMAILS and token != MASTER_TOKEN:
        raise HTTPException(401, "Unauthorized")
    from app.config import OUTPUTS_DIR
    out = OUTPUTS_DIR / "master_export.csv"
    n = export_to_master_csv(str(out))
    if n == 0:
        raise HTTPException(404, "No data")
    return FileResponse(str(out), media_type="text/csv",
                        filename="wheel_tracker_all_data.csv")

@app.post("/admin/set-plan")
def admin_set_plan(email: str, plan: str, admin: str = ""):
    """Master: manually set user plan to free or paid."""
    MASTER_EMAILS = ["azatkb22@gmail.com"]
    if admin not in MASTER_EMAILS:
        raise HTTPException(401, "Unauthorized")
    if plan not in ("basic", "pro"):
        raise HTTPException(400, "plan must be 'basic' or 'pro'")
    try:
        from app.database import _sb
        sb = _sb()
        if sb is None:
            raise HTTPException(500, "DB unavailable")
        sb.table("wt_users").update({"plan": plan}).eq("email", email).execute()
        log.info(f"[ADMIN] set-plan: {email} → {plan}")
        return {"ok": True, "email": email, "plan": plan}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, str(e))


@app.get("/master/users")
def master_users(email: str = "", token: str = ""):
    """Master: list all users (from wt_users) with measurement counts + blocked flag."""
    if not _master_ok(email, token):
        raise HTTPException(401, "Unauthorized")
    rows = get_master_data(limit=10000)
    from collections import defaultdict
    counts = defaultdict(int)
    for r in rows:
        counts[(r.get("email") or "?").lower()] += 1
    # pull the full user list (so users with 0 measurements also appear) + blocked flag
    users = {}
    from app.database import _sb
    sb = _sb()
    if sb:
        try:
            ur = sb.table("wt_users").select("email, plan, blocked").execute()
            for u in (ur.data or []):
                em = (u.get("email") or "").lower()
                if em:
                    users[em] = {"email": em, "plan": u.get("plan", "basic"),
                                 "blocked": bool(u.get("blocked")), "count": counts.get(em, 0)}
        except Exception as e:
            log.warning(f"[MASTER-USERS] read failed: {e}")
    # include any measurement emails not in wt_users
    for em, c in counts.items():
        if em not in users:
            users[em] = {"email": em, "plan": "basic", "blocked": False, "count": c}
    return {"users": sorted(users.values(), key=lambda x: (-x["count"], x["email"]))}

@app.get("/bar-data/{email}")
def bar_data(email: str, token: str = ""):
    """Return bar chart data: last2 + user_avg + group_avg."""
    data = get_user_bar_data(email)
    return data

@app.post("/admin/rerun-physics/{job_id}")
async def rerun_physics(job_id: str, medium: str = "air", version: str = "basic",
                        lang: str = "en", direction: str = "auto", email: str = ""):
    """Re-run physics calculation for a job using saved samples."""
    samples = read_samples(job_id)
    if not samples:
        raise HTTPException(404, "No samples found for this job")
    physics = _run_physics(samples, medium, direction, email, job_id, version, lang)
    if job_id in jobs:
        jobs[job_id]["message"] = physics.get("message", {})
        jobs[job_id]["physics"] = physics.get("result", {})
        jobs[job_id]["phases"]  = physics.get("phases", {})
    return {"ok": True, "samples": len(samples),
            "message": physics.get("message", {}).get("message", "")}


# ─────────────────────────────────────────────
# QUESTIONNAIRE — 8 Primary Factors of Mental Focus
# ─────────────────────────────────────────────

Q_FIELDS = ["q1_illness","q2_loneliness","q3_sleep","q4_homeostasis",
            "q5_stimulants","q6_digital","q7_breathing","q8_emotional"]

@app.post("/questionnaire")
async def questionnaire_save(req: Request):
    """Save a questionnaire response. Requires GDPR consent. Unanswered = 0."""
    from app.database import _sb
    body = await req.json()
    sb = _sb()
    if not sb: raise HTTPException(500, "DB unavailable")
    email = (body.get("user_email") or "").strip().lower()
    if not email: raise HTTPException(400, "email required")

    # GDPR consent check
    user = _get_user(email)
    if not user:
        raise HTTPException(404, "User not found")
    if not user.get("focus_consent"):
        raise HTTPException(403, "Focus Test requires your explicit consent before storing data. Please give consent first.")
    if user.get("focus_consent_withdrawn"):
        raise HTTPException(403, "You have withdrawn your Focus Test consent. This function is no longer available.")

    data = {"user_email": email, "is_measurement": bool(body.get("is_measurement", True))}
    answered = 0
    for f in Q_FIELDS:
        v = int(body.get(f, 0) or 0)
        data[f] = v
        if v > 0: answered += 1
    data["answered_count"] = answered
    if body.get("job_id"): data["job_id"] = body["job_id"]
    try:
        resp = sb.table("focus_questionnaire").insert(data).execute()
        return {"ok": True, "id": resp.data[0]["id"] if resp.data else None}
    except Exception as e:
        log.error(f"[QUESTIONNAIRE] save error: {e}")
        raise HTTPException(500, str(e))


@app.get("/questionnaire/my")
def questionnaire_my(email: str = ""):
    """Get a user's own questionnaire responses + whether they have a complete one."""
    from app.database import _sb
    if not email: raise HTTPException(400, "email required")
    sb = _sb()
    resp = sb.table("focus_questionnaire").select("*") \
        .eq("user_email", email).order("created_at", desc=True).execute()
    rows = resp.data or []
    # Check if any submission has all 8 answered
    completed = any(r.get("answered_count", 0) >= 8 for r in rows)
    return {"responses": rows, "completed": completed}


@app.post("/questionnaire/consent")
async def questionnaire_consent(req: Request):
    """GDPR: Give or withdraw consent for Focus Test data storage."""
    from app.database import _sb
    body = await req.json()
    email = (body.get("email") or "").strip().lower()
    consent = body.get("consent", False)
    if not email:
        raise HTTPException(400, "email required")
    sb = _sb()
    if consent:
        sb.table("wt_users").update({
            "focus_consent": True,
            "focus_consent_at": datetime.datetime.utcnow().isoformat(),
            "focus_consent_withdrawn": False,
        }).eq("email", email).execute()
        return {"ok": True, "consent": True}
    else:
        sb.table("focus_questionnaire").delete().eq("user_email", email).execute()
        sb.table("wt_users").update({
            "focus_consent": False,
            "focus_consent_withdrawn": True,
        }).eq("email", email).execute()
        return {"ok": True, "consent": False, "message": "Consent withdrawn. Your Focus Test data has been deleted."}


@app.get("/questionnaire/consent-status")
def questionnaire_consent_status(email: str = ""):
    """Check user's Focus Test consent status."""
    if not email: raise HTTPException(400, "email required")
    user = _get_user(email)
    if not user: raise HTTPException(404, "User not found")
    return {
        "consent": bool(user.get("focus_consent")),
        "withdrawn": bool(user.get("focus_consent_withdrawn")),
        "consent_at": user.get("focus_consent_at"),
    }


@app.put("/questionnaire/update")
async def questionnaire_update(req: Request):
    """Update user's latest Focus Test answers (e.g. stopped smoking)."""
    from app.database import _sb
    body = await req.json()
    email = (body.get("email") or "").strip().lower()
    if not email: raise HTTPException(400, "email required")
    user = _get_user(email)
    if not user:
        raise HTTPException(404, "User not found")
    if not user.get("focus_consent"):
        raise HTTPException(403, "Focus Test consent required")
    if user.get("focus_consent_withdrawn"):
        raise HTTPException(403, "You have withdrawn your Focus Test consent.")
    sb = _sb()
    if not sb: raise HTTPException(500, "DB unavailable")
    try:
        resp = sb.table("focus_questionnaire").select("*") \
            .eq("user_email", email).order("created_at", desc=True).limit(1).execute()
        if not resp.data:
            raise HTTPException(404, "No questionnaire found to update")
        latest = resp.data[0]
        update_data = {}
        answered = 0
        for f in Q_FIELDS:
            v = body.get(f)
            if v is not None:
                update_data[f] = int(v)
            if (update_data.get(f) or latest.get(f, 0)) > 0:
                answered += 1
        update_data["answered_count"] = answered
        sb.table("focus_questionnaire").update(update_data) \
            .eq("id", latest["id"]).execute()
        return {"ok": True, "updated_id": latest["id"]}
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"[QUESTIONNAIRE-UPDATE] error: {e}")
        raise HTTPException(500, str(e))

@app.get("/questionnaire/count")
def questionnaire_count():
    """Public: how many complete questionnaires (answered_count=8) exist."""
    from app.database import _sb
    sb = _sb()
    if not sb: return {"count": 0}
    try:
        resp = sb.table("focus_questionnaire").select("id", count="exact") \
            .gte("answered_count", 8).execute()
        return {"count": resp.count if resp.count is not None else len(resp.data or [])}
    except Exception as e:
        log.warning(f"[Q-COUNT] {e}")
        return {"count": 0}


@app.get("/questionnaire/results")
def questionnaire_results(email: str = ""):
    """User-facing: correlations between focus factors and performance.
    Requires the user to have completed the questionnaire (all 8)."""
    from app.database import _sb, get_group_averages
    if not email: raise HTTPException(400, "email required")
    sb = _sb()
    if not sb: raise HTTPException(500, "DB unavailable")

    # Check user completed questionnaire
    my = sb.table("focus_questionnaire").select("*") \
        .eq("user_email", email).order("created_at", desc=True).limit(1).execute()
    my_rows = my.data or []
    if not my_rows or my_rows[0].get("answered_count", 0) < 8:
        raise HTTPException(403, "Questionnaire not completed")

    my_latest = my_rows[0]

    # Total complete questionnaires
    cnt = sb.table("focus_questionnaire").select("id", count="exact") \
        .gte("answered_count", 8).execute()
    total_q = cnt.count if cnt.count is not None else len(cnt.data or [])

    # Average power across all users
    grp = get_group_averages()
    avg_power = grp.get("P_peak_air", 0) or 0

    # Per-user latest power
    pr = sb.table("physics_results").select("email,p_peak_air").execute()
    power_by_email = {}
    for r in (pr.data or []):
        e = r.get("email"); p = r.get("p_peak_air")
        if e and p is not None:
            power_by_email[e] = float(p)

    if avg_power <= 0 and power_by_email:
        avg_power = sum(power_by_email.values()) / len(power_by_email)

    # All complete questionnaire answers
    all_q = sb.table("focus_questionnaire").select("*") \
        .gte("answered_count", 8).execute()

    # Build factor analysis for each of 8 factors
    factors = []
    q_labels = {
        "q1_illness": ("Illness and Immune Status", ["Yes", "No"]),
        "q2_loneliness": ("Loneliness and Social Isolation", ["Lonely", "Company"]),
        "q3_sleep": ("Sleep Biology and Circadian Rhythm", ["Good", "Bad"]),
        "q4_homeostasis": ("Basic Homeostasis", ["Good", "Bad"]),
        "q5_stimulants": ("Stimulants, Medications & Smoking", ["Regularly", "Occasionally"]),
        "q6_digital": ("Digital Fragmentation", ["Yes", "No"]),
        "q7_breathing": ("Breathing Technique and Oxygenation", ["Okay", "Not okay"]),
        "q8_emotional": ("Emotional Background Noise and Anxiety", ["Problem", "No problem"]),
    }
    for f in Q_FIELDS:
        A = B = C = D = 0
        for r in (all_q.data or []):
            e = r.get("user_email")
            ans = r.get(f, 0)
            if not ans or e not in power_by_email:
                continue
            is_high = power_by_email[e] >= avg_power
            if ans == 1 and is_high:  A += 1
            elif ans == 1:            B += 1
            elif is_high:             C += 1
            else:                     D += 1
        total = A + B + C + D
        label, opts = q_labels.get(f, (f, ["Opt1", "Opt2"]))
        entry = {"factor": f, "title": label, "options": opts,
                 "n": total, "my_answer": my_latest.get(f, 0)}
        if total >= 4:
            try:
                entry.update(_odds_ratio(A, B, C, D))
            except Exception:
                entry["error"] = "Calculation error"
        else:
            entry["error"] = "Not enough data yet"
        factors.append(entry)

    return {
        "total_questionnaires": total_q,
        "total_users_with_power": len(power_by_email),
        "avg_power": round(avg_power, 6) if avg_power else 0,
        "my_answers": my_latest,
        "factors": factors,
        "reliable": total_q >= 30,
    }


@app.get("/questionnaire/all")
def questionnaire_all(admin_email: str = "", limit: int = 1000):
    """All questionnaire responses (master only)."""
    from app.database import _sb
    if not _is_master(admin_email): raise HTTPException(403, "Master only")
    sb = _sb()
    resp = sb.table("focus_questionnaire").select("*")        .order("created_at", desc=True).limit(limit).execute()
    return {"responses": resp.data or [], "count": len(resp.data or [])}


@app.get("/questionnaire/export-csv")
def questionnaire_export_csv(admin_email: str = ""):
    """Export all questionnaire data as CSV (master only)."""
    from app.database import _sb
    from fastapi.responses import PlainTextResponse
    if not _is_master(admin_email): raise HTTPException(403, "Master only")
    sb = _sb()
    resp = sb.table("focus_questionnaire").select("*")        .order("created_at").execute()
    rows = resp.data or []
    header = ["id","user_email","created_at","is_measurement","answered_count"] + Q_FIELDS + ["job_id"]
    lines = [",".join(header)]
    for r in rows:
        line = [
            str(r.get("id","")), r.get("user_email",""), r.get("created_at",""),
            "measurement" if r.get("is_measurement") else "non-measurement",
            str(r.get("answered_count",0)),
        ] + [str(r.get(f,0)) for f in Q_FIELDS] + [str(r.get("job_id",""))]
        lines.append(",".join(line))
    csv_text = "\n".join(lines)
    return PlainTextResponse(csv_text, headers={
        "Content-Disposition": "attachment; filename=focus_questionnaire.csv"
    })


# ─────────────────────────────────────────────
# STATISTICS — Odds Ratio (pure math, no scipy)
# ─────────────────────────────────────────────

def _odds_ratio(A, B, C, D):
    """Odds Ratio + 95% CI + Chi-square p-value using scipy.stats (as specified)."""
    import math, numpy as np
    import scipy.stats as stats
    data = np.array([[int(A), int(B)], [int(C), int(D)]], dtype=int)
    res_or = stats.contingency.odds_ratio(data)
    odds_ratio = float(res_or.statistic)
    ci_lower, ci_upper = res_or.confidence_interval(confidence_level=0.95)
    chi2_stat, p_value, dof, expected = stats.chi2_contingency(data, correction=False)
    N = A + B + C + D

    def safe(v):
        v = float(v)
        return None if (math.isinf(v) or math.isnan(v)) else round(v, 4)

    return {
        "N": int(N), "A": int(A), "B": int(B), "C": int(C), "D": int(D),
        "odds_ratio": safe(odds_ratio),
        "ci_lower": safe(ci_lower),
        "ci_upper": safe(ci_upper),
        "chi2": safe(chi2_stat),
        "p_value": safe(p_value),
        "significant": bool(p_value < 0.05),
    }

@app.post("/stats/odds-ratio")
async def stats_odds_ratio(req: Request):
    """
    Compute Odds Ratio from a 2x2 table.
    Body: {A, B, C, D}  (raw counts)
       or: {group1_label, group2_label} for nice formatting
    """
    body = await req.json()
    try:
        A = float(body.get("A", 0))
        B = float(body.get("B", 0))
        C = float(body.get("C", 0))
        D = float(body.get("D", 0))
    except (TypeError, ValueError):
        raise HTTPException(400, "A, B, C, D must be numbers")
    if A < 0 or B < 0 or C < 0 or D < 0:
        raise HTTPException(400, "Counts must be non-negative")
    result = _odds_ratio(A, B, C, D)
    # Build a plain-English summary line (the "troll-proof" footnote)
    g1 = body.get("group1_label", "Group 1")
    g2 = body.get("group2_label", "Group 2")
    OR = result["odds_ratio"]
    if OR >= 1:
        result["summary"] = f"{g1} have {OR:.2f}x higher odds of high result than {g2}"
    else:
        result["summary"] = f"{g1} have {OR:.2f}x the odds ({1/OR:.2f}x lower) vs {g2}"
    result["footnote"] = f"(OR = {OR}; 95% CI: {result['ci_lower']}-{result['ci_upper']}; p {'<' if result['p_value']<0.05 else '='} {max(result['p_value'],0.001):.3f})"
    return result


@app.get("/stats/factor-analysis")
def stats_factor_analysis(factor: str = "q1_illness", admin_email: str = ""):
    """
    Odds Ratio for one focus factor vs power (high/low by average power).
    factor: one of q1_illness ... q8_emotional
    Joins focus_questionnaire with physics_results by email.
    """
    from app.database import _sb, get_group_averages
    import numpy as np, scipy.stats as stats
    if not _is_master(admin_email):
        raise HTTPException(403, "Master only")
    if factor not in Q_FIELDS:
        raise HTTPException(400, f"factor must be one of {Q_FIELDS}")
    sb = _sb()
    if not sb: raise HTTPException(500, "DB unavailable")

    # Average power of all users
    grp = get_group_averages()
    avg_power = grp.get("P_peak_air", 0) or 0

    # Per-user latest power
    pr = sb.table("physics_results").select("email,p_peak_air").execute()
    power_by_email = {}
    for r in (pr.data or []):
        e = r.get("email"); p = r.get("p_peak_air")
        if e and p is not None:
            power_by_email[e] = float(p)   # latest wins

    if avg_power <= 0 and power_by_email:
        avg_power = sum(power_by_email.values()) / len(power_by_email)

    # Questionnaire answers
    q = sb.table("focus_questionnaire").select(f"user_email,{factor}").execute()

    # Build 2x2: rows = answer (1=opt1 / 2=opt2), cols = high/low power
    A=B=C=D=0
    for r in (q.data or []):
        email = r.get("user_email")
        ans = r.get(factor, 0)
        if not ans or email not in power_by_email:
            continue
        is_high = power_by_email[email] >= avg_power
        is_opt1 = (ans == 1)
        if is_opt1 and is_high:   A+=1
        elif is_opt1:             B+=1
        elif is_high:             C+=1
        else:                     D+=1

    total = A+B+C+D
    if total < 4:
        return {"factor": factor, "n": total,
                "error": "Not enough paired data (need 4+ users with both power and answer)"}

    result = _odds_ratio(A, B, C, D)
    result["factor"] = factor
    result["avg_power"] = round(avg_power, 6)
    return result


@app.get("/stats/odds-ratio-auto")
def stats_odds_ratio_auto(admin_email: str = "", threshold: float = 0, metric: str = "lr"):
    """
    Auto-build 2x2 from physics_results split by median LR.
    Splits all measurements into High/Low by threshold (or median),
    grouped by paid vs free users as the binary trait (demo).
    """
    from app.database import _sb
    import math as _m, statistics as _stats
    if not _is_master(admin_email):
        raise HTTPException(403, "Master only")
    sb = _sb()
    resp = sb.table("physics_results").select("email,w_total_air,omega_max").execute()
    rows = resp.data or []
    if len(rows) < 4:
        raise HTTPException(400, "Need at least 4 measurements")

    # Compute metric value per row
    def metric_val(r):
        if metric == "lr":
            e = r.get("w_total_air") or 0
            return e / 6.626e-34 if e > 0 else 0
        else:
            return (r.get("omega_max") or 0) * 180 / _m.pi

    vals = [metric_val(r) for r in rows]
    med = threshold if threshold > 0 else _stats.median([v for v in vals if v > 0])

    # Binary trait: paid vs free (placeholder until real traits collected)
    paid_emails = set()
    users_resp = sb.table("wt_users").select("email,plan").execute()
    for u in (users_resp.data or []):
        if u.get("plan") in ("pro", "ultimate"):
            paid_emails.add(u["email"])

    A = B = C = D = 0
    for r, v in zip(rows, vals):
        is_paid = r.get("email") in paid_emails
        is_high = v >= med
        if is_paid and is_high:   A += 1
        elif is_paid:             B += 1
        elif is_high:             C += 1
        else:                     D += 1

    result = _odds_ratio(A, B, C, D)
    result["threshold_used"] = round(med, 2)
    result["metric"] = metric
    return result


# ─────────────────────────────────────────────
# reCAPTCHA verification
# ─────────────────────────────────────────────

async def _verify_recaptcha(token: str) -> bool:
    """Verify Google reCAPTCHA v2 token."""
    import os as _os, httpx as _hx
    secret = _os.environ.get("RECAPTCHA_SECRET_KEY", "")
    if not secret:
        log.warning("[RECAPTCHA] No secret key set — skipping verification")
        return True  # Skip if not configured
    # Test key always passes
    if secret == "6LeIxAcTAAAAAGG-vFI1TnRWxMZNFuojJ4WifJWe":
        return True
    try:
        r = await _hx.AsyncClient().post(
            "https://www.google.com/recaptcha/api/siteverify",
            data={"secret": secret, "response": token},
            timeout=5
        )
        result = r.json()
        return result.get("success", False)
    except Exception as e:
        log.warning(f"[RECAPTCHA] verify failed: {e}")
        return False


# ─────────────────────────────────────────────
# FORUM endpoints
# ─────────────────────────────────────────────

@app.get("/forum/leaderboard")
def forum_leaderboard(type: str = "lr", limit: int = 20):
    """Anonymous leaderboard by Lajtner Resonance or velocity."""
    from app.database import _sb
    import json as _json, math as _math
    sb = _sb()
    if not sb: raise HTTPException(500, "DB unavailable")
    try:
        resp = sb.table("physics_results")            .select("w_total_air,omega_max,cumulative_deg,created_at")            .execute()
        rows = resp.data or []
        entries = []
        for i, row in enumerate(rows):
            if type == "lr":
                energy = row.get("w_total_air") or 0
                if energy <= 0: continue
                freq = energy / 6.626e-34
                exp = int(_math.floor(_math.log10(abs(freq))))
                mant = freq / (10 ** exp)
                val = f"{mant:.2f}L{exp:+d}R"
                sort_key = freq
            else:  # velocity
                omega = row.get("omega_max") or 0
                if omega <= 0: continue
                deg_s = omega * 180 / _math.pi
                val = f"{deg_s:.3f} °/s"
                sort_key = deg_s
            entries.append({"sort_key": sort_key, "value": val})
        entries.sort(key=lambda x: x["sort_key"], reverse=True)
        # Return top N with anonymous rank_id
        result = [{"rank_id": i+1, "value": e["value"]}
                  for i, e in enumerate(entries[:limit])]
        return {"entries": result}
    except Exception as e:
        log.error(f"[FORUM] leaderboard error: {e}")
        raise HTTPException(500, str(e))


@app.get("/forum/posts")
def forum_get_posts(limit: int = 10, offset: int = 0, category: str = ""):
    """Get forum posts with pagination and category filter."""
    from app.database import _sb
    sb = _sb()
    if not sb: raise HTTPException(500, "DB unavailable")
    try:
        q_count = sb.table("forum_posts").select("id", count="exact")
        q_page  = sb.table("forum_posts").select("*")
        if category and category != "all":
            q_count = q_count.eq("category", category)
            q_page  = q_page.eq("category", category)
        total = (q_count.execute().count or 0)
        resp  = q_page            .order("pinned", desc=True)            .order("created_at", desc=True)            .range(offset, offset + limit - 1)            .execute()
        return {"posts": resp.data or [], "total": total, "count": len(resp.data or [])}
    except Exception as e:
        log.error(f"[FORUM] get_posts error: {e}")
        raise HTTPException(500, f"DB error: {e}")


@app.post("/forum/posts")
async def forum_create_post(req: Request):
    """Create a new forum post."""
    body = await req.json()
    from app.database import _sb
    sb = _sb()
    if not sb: raise HTTPException(500, "DB unavailable")
    user_email = body.get("user_email","").strip()
    title = body.get("title","").strip()
    text  = body.get("body","").strip()
    if not user_email or not title or not text:
        raise HTTPException(400, "user_email, title and body are required")
    data = {
        "user_email":   user_email,
        "title":        title[:200],
        "body":         text[:2000],
        "job_id":       body.get("job_id"),
        "lr_value":     body.get("lr_value"),
        "rotation_deg": body.get("rotation_deg"),
        "medium":       body.get("medium","air"),
        "category":     body.get("category","general"),
    }
    resp = sb.table("forum_posts").insert(data).execute()
    return {"ok": True, "post": resp.data[0] if resp.data else {}}


@app.delete("/forum/posts/{post_id}")
def forum_delete_post(post_id: str, email: str = ""):
    """Delete a post (own post or master)."""
    MASTER_EMAILS = ["azatkb22@gmail.com", "lajtnert@gmail.com"]
    from app.database import _sb
    sb = _sb()
    if not sb: raise HTTPException(500, "DB unavailable")
    resp = sb.table("forum_posts").select("user_email").eq("id", post_id).execute()
    if not resp.data: raise HTTPException(404, "Post not found")
    if email != resp.data[0]["user_email"] and email not in MASTER_EMAILS:
        raise HTTPException(403, "Forbidden")
    sb.table("forum_posts").delete().eq("id", post_id).execute()
    return {"ok": True}


@app.get("/forum/posts/{post_id}/comments")
def forum_get_comments(post_id: str):
    """Get comments for a post."""
    from app.database import _sb
    sb = _sb()
    if not sb: raise HTTPException(500, "DB unavailable")
    resp = sb.table("forum_comments")        .select("*")        .eq("post_id", post_id)        .order("created_at")        .execute()
    return {"comments": resp.data or []}


@app.post("/forum/posts/{post_id}/comments")
async def forum_add_comment(post_id: str, req: Request):
    """Add a comment to a post."""
    body = await req.json()
    from app.database import _sb
    sb = _sb()
    if not sb: raise HTTPException(500, "DB unavailable")
    user_email = body.get("user_email","").strip()
    text = body.get("body","").strip()
    if not user_email or not text:
        raise HTTPException(400, "user_email and body required")
    data = {
        "post_id":    post_id,
        "user_email": user_email,
        "body":       text[:1000],
    }
    resp = sb.table("forum_comments").insert(data).execute()
    # Notify post author
    try:
        post_resp = sb.table("forum_posts").select("user_email").eq("id", post_id).execute()
        if post_resp.data:
            post_author = post_resp.data[0]["user_email"]
            if post_author != user_email:
                notif_data = {
                    "user_email": post_author,
                    "from_email": user_email,
                    "post_id": post_id,
                    "comment_id": resp.data[0]["id"] if resp.data else None,
                    "type": "comment",
                }
                sb.table("forum_notifications").insert(notif_data).execute()
    except Exception as _ne:
        log.warning(f"[FORUM] notification failed: {_ne}")
    return {"ok": True, "comment": resp.data[0] if resp.data else {}}


@app.post("/forum/like")
async def forum_like(req: Request):
    """Toggle like on post or comment."""
    body = await req.json()
    from app.database import _sb
    sb = _sb()
    if not sb: raise HTTPException(500, "DB unavailable")
    user_email  = body.get("user_email","")
    target_id   = body.get("target_id","")
    target_type = body.get("target_type","post")  # 'post' or 'comment'
    tbl = "forum_posts" if target_type == "post" else "forum_comments"
    # Check if already liked
    existing = sb.table("forum_likes")        .select("id")        .eq("user_email", user_email)        .eq("target_id", target_id)        .execute()
    if existing.data:
        # Unlike
        sb.table("forum_likes").delete().eq("id", existing.data[0]["id"]).execute()
        cur_resp = sb.table(tbl).select("likes").eq("id", target_id).execute()
        cur = (cur_resp.data[0]["likes"] or 0) if cur_resp.data else 0
        sb.table(tbl).update({"likes": max(0, cur - 1)}).eq("id", target_id).execute()
        return {"liked": False}
    else:
        # Like
        sb.table("forum_likes").insert({
            "user_email": user_email,
            "target_id": target_id,
            "target_type": target_type
        }).execute()
        cur_resp = sb.table(tbl).select("likes").eq("id", target_id).execute()
        cur = (cur_resp.data[0]["likes"] or 0) if cur_resp.data else 0
        sb.table(tbl).update({"likes": cur + 1}).eq("id", target_id).execute()
        # Notify post/comment author
        try:
            author_resp = sb.table(tbl).select("user_email").eq("id", target_id).execute()
            if author_resp.data:
                author = author_resp.data[0]["user_email"]
                if author != user_email:
                    sb.table("forum_notifications").insert({
                        "user_email": author,
                        "from_email": user_email,
                        "post_id": target_id if target_type == "post" else None,
                        "type": "like",
                    }).execute()
        except Exception as _ne:
            log.warning(f"[FORUM] like notification failed: {_ne}")
        return {"liked": True}


# ── Forum notifications ─────────────────────────────────────────────────

@app.get("/forum/notifications")
def forum_get_notifications(email: str = ""):
    """Get unread notifications for a user."""
    from app.database import _sb
    sb = _sb()
    if not sb or not email: raise HTTPException(400, "email required")
    resp = sb.table("forum_notifications")        .select("*")        .eq("user_email", email)        .order("created_at", desc=True)        .limit(30)        .execute()
    return {"notifications": resp.data or []}


@app.post("/forum/notifications/seen")
async def forum_mark_seen(req: Request):
    """Mark all notifications as seen."""
    from app.database import _sb
    body = await req.json()
    sb = _sb()
    if not sb: raise HTTPException(500, "DB unavailable")
    email = body.get("email","")
    sb.table("forum_notifications")        .update({"seen": True})        .eq("user_email", email)        .eq("seen", False)        .execute()
    return {"ok": True}


@app.delete("/forum/comments/{comment_id}")
def forum_delete_comment(comment_id: str, email: str = ""):
    """Delete a comment (own or master)."""
    MASTER_EMAILS = ["azatkb22@gmail.com", "lajtnert@gmail.com"]
    from app.database import _sb
    sb = _sb()
    if not sb: raise HTTPException(500, "DB unavailable")
    resp = sb.table("forum_comments").select("user_email").eq("id", comment_id).execute()
    if not resp.data: raise HTTPException(404, "Comment not found")
    if email != resp.data[0]["user_email"] and email not in MASTER_EMAILS:
        raise HTTPException(403, "Forbidden")
    sb.table("forum_comments").delete().eq("id", comment_id).execute()
    return {"ok": True}


@app.post("/forum/pin/{post_id}")
def forum_pin_post(post_id: str, email: str = ""):
    """Pin/unpin a post (master only)."""
    MASTER_EMAILS = ["azatkb22@gmail.com", "lajtnert@gmail.com"]
    if email not in MASTER_EMAILS:
        raise HTTPException(403, "Master only")
    from app.database import _sb
    sb = _sb()
    if not sb: raise HTTPException(500, "DB unavailable")
    resp = sb.table("forum_posts").select("pinned").eq("id", post_id).execute()
    if not resp.data: raise HTTPException(404, "Not found")
    new_val = not resp.data[0]["pinned"]
    sb.table("forum_posts").update({"pinned": new_val}).eq("id", post_id).execute()
    return {"ok": True, "pinned": new_val}



# ═══════════════════════════════════════════════════════════════
# STORE endpoints
# ═══════════════════════════════════════════════════════════════

MASTER_STORE = ["azatkb22@gmail.com", "lajtnert@gmail.com"]
DHL_ORIGIN = {"country": "HU", "city": "Budapest", "postalCode": "1000"}

def _is_master(email: str) -> bool:
    return (email or "").lower() in [m.lower() for m in MASTER_STORE]


# ── Products ─────────────────────────────────────────────────────

@app.post("/store/upload-image")
async def store_upload_image(
    file: UploadFile = File(...),
    admin_email: str = Form(default="")
):
    """Upload product image to server."""
    if not _is_master(admin_email):
        raise HTTPException(403, "Master only")
    import shutil as _sh
    from app.config import OUTPUTS_DIR
    # Save to store/images/
    img_dir = OUTPUTS_DIR / "store" / "images"
    img_dir.mkdir(parents=True, exist_ok=True)
    suffix = Path(file.filename).suffix.lower()
    if suffix not in ('.jpg','.jpeg','.png','.webp','.gif'):
        raise HTTPException(400, "Image must be jpg/png/webp/gif")
    fname = f"{uuid.uuid4()}{suffix}"
    fpath = img_dir / fname
    with open(fpath, "wb") as f:
        _sh.copyfileobj(file.file, f)
    # Return public URL
    url = f"/store/images/{fname}"
    log.info(f"[STORE] Image uploaded: {fname}")
    return {"ok": True, "url": url, "filename": fname}


@app.get("/store/images/{filename}")
def store_get_image(filename: str):
    """Serve product image."""
    from fastapi.responses import FileResponse
    from app.config import OUTPUTS_DIR
    fpath = OUTPUTS_DIR / "store" / "images" / filename
    if not fpath.exists():
        raise HTTPException(404, "Image not found")
    return FileResponse(str(fpath))


@app.post("/store/upload-file")
async def store_upload_file(
    file: UploadFile = File(...),
    admin_email: str = Form(default=""),
    file_type: str = Form(default="video")  # video | pdf
):
    """Upload digital product file (video or pdf)."""
    if not _is_master(admin_email):
        raise HTTPException(403, "Master only")
    import shutil as _sh
    from app.config import OUTPUTS_DIR
    folder = "videos" if file_type == "video" else "pdfs"
    file_dir = OUTPUTS_DIR / "store" / folder
    file_dir.mkdir(parents=True, exist_ok=True)
    suffix = Path(file.filename).suffix.lower()
    fname = f"{uuid.uuid4()}{suffix}"
    fpath = file_dir / fname
    with open(fpath, "wb") as f:
        _sh.copyfileobj(file.file, f)
    url = f"/store/files/{folder}/{fname}"
    log.info(f"[STORE] File uploaded: {fname}")
    return {"ok": True, "url": url, "filename": fname}


@app.get("/store/files/{folder}/{filename}")
def store_get_file(folder: str, filename: str, email: str = "", order_id: str = ""):
    """Serve digital product file (only for paid orders)."""
    from fastapi.responses import FileResponse
    from app.database import _sb
    import json as _json
    from app.config import OUTPUTS_DIR
    # Verify purchase
    if not _is_master(email):
        sb = _sb()
        if sb and order_id:
            resp = sb.table("store_orders").select("user_email,status,items")                .eq("id", order_id).execute()
            if not resp.data or resp.data[0]["user_email"] != email:
                raise HTTPException(403, "Forbidden")
            if resp.data[0]["status"] not in ("paid","fulfilled"):
                raise HTTPException(403, "Order not paid")
        elif not order_id:
            raise HTTPException(403, "order_id required")
    fpath = OUTPUTS_DIR / "store" / folder / filename
    if not fpath.exists():
        raise HTTPException(404, "File not found")
    return FileResponse(str(fpath))


@app.get("/store/products")
def store_get_products(include_inactive: bool = False, admin_email: str = ""):
    from app.database import _sb
    sb = _sb()
    if not sb: raise HTTPException(500, "DB unavailable")
    q = sb.table("store_products").select("*")
    if not include_inactive or not _is_master(admin_email):
        q = q.eq("active", True)
    resp = q.order("created_at").execute()
    return {"products": resp.data or []}


@app.post("/store/products")
async def store_add_product(req: Request):
    from app.database import _sb
    body = await req.json()
    if not _is_master(body.get("admin_email","")):
        raise HTTPException(403, "Master only")
    sb = _sb()
    if not sb: raise HTTPException(500, "DB unavailable")
    data = {
        "name":         body["name"],
        "description":  body.get("description",""),
        "type":         body["type"],
        "price_usd":    float(body["price_usd"]),
        "price_annual": body.get("price_annual"),
        "file_url":     body.get("file_url"),
        "image_url":    body.get("image_url"),
        "stock":        body.get("stock"),
        "active":       body.get("active", True),
        "metadata":     body.get("metadata", {}),
    }
    resp = sb.table("store_products").insert(data).execute()
    return {"ok": True, "product": resp.data[0] if resp.data else {}}


@app.put("/store/products/{pid}")
async def store_update_product(pid: str, req: Request):
    from app.database import _sb
    body = await req.json()
    if not _is_master(body.get("admin_email","")):
        raise HTTPException(403, "Master only")
    sb = _sb()
    allowed = ["name","description","price_usd","price_annual","file_url",
               "image_url","stock","active","metadata","type"]
    data = {k: body[k] for k in allowed if k in body}
    sb.table("store_products").update(data).eq("id", pid).execute()
    return {"ok": True}


@app.delete("/store/products/{pid}")
def store_delete_product(pid: str, admin_email: str = ""):
    from app.database import _sb
    if not _is_master(admin_email): raise HTTPException(403, "Master only")
    sb = _sb()
    sb.table("store_products").update({"active": False}).eq("id", pid).execute()
    return {"ok": True}


# ── Coupons ──────────────────────────────────────────────────────

@app.post("/store/coupons")
async def store_create_coupon(req: Request):
    from app.database import _sb
    body = await req.json()
    if not _is_master(body.get("admin_email","")):
        raise HTTPException(403, "Master only")
    sb = _sb()
    data = {
        "code":        body["code"].upper().strip(),
        "type":        body["type"],        # percent|fixed|free
        "value":       float(body.get("value", 0)),
        "global":      body.get("global", False),
        "user_email":  body.get("user_email"),
        "max_uses":    body.get("max_uses"),
        "valid_until": body.get("valid_until"),
        "active":      True,
        "product_ids": body.get("product_ids"),
    }
    try:
        resp = sb.table("store_coupons").insert(data).execute()
        return {"ok": True, "coupon": resp.data[0] if resp.data else {}}
    except Exception as e:
        raise HTTPException(400, f"Coupon error: {e}")


@app.get("/store/coupons")
def store_list_coupons(admin_email: str = ""):
    from app.database import _sb
    if not _is_master(admin_email): raise HTTPException(403, "Master only")
    sb = _sb()
    resp = sb.table("store_coupons").select("*").order("created_at", desc=True).execute()
    return {"coupons": resp.data or []}


@app.post("/store/validate-coupon")
async def store_validate_coupon(req: Request):
    from app.database import _sb
    import datetime as _dt
    body = await req.json()
    code = body.get("code","").upper().strip()
    user_email = body.get("user_email","")
    sb = _sb()
    resp = sb.table("store_coupons").select("*").eq("code", code).eq("active", True).execute()
    if not resp.data: raise HTTPException(404, "Coupon not found")
    c = resp.data[0]
    # Check user restriction
    if not c["global"] and c.get("user_email") and c["user_email"] != user_email:
        raise HTTPException(403, "This coupon is not valid for your account")
    # Check expiry
    if c.get("valid_until"):
        exp = _dt.datetime.fromisoformat(c["valid_until"].replace("Z","+00:00"))
        if exp < _dt.datetime.now(_dt.timezone.utc):
            raise HTTPException(400, "Coupon has expired")
    # Check max uses
    if c.get("max_uses") and (c.get("used_count",0) or 0) >= c["max_uses"]:
        raise HTTPException(400, "Coupon usage limit reached")
    return {"ok": True, "coupon": c}


# ── Shipping (hardware restricted to USA/Norway/Switzerland/UK) ───

ALLOWED_SHIPPING = {
    "US": ["CA", "NY"],       # California, New York
    "NO": None,               # Norway — whole country
    "CH": None,               # Switzerland — whole country
    "GB": ["LONDON"],         # UK — London only
}

def _check_shipping_allowed(country: str, state_or_city: str = ""):
    """Check if we ship hardware to this location."""
    country = (country or "").upper().strip()
    if country not in ALLOWED_SHIPPING:
        return False, f"We currently ship hardware only to: USA (California, NYC), Norway, Switzerland, UK (London). We do not ship to {country}."
    allowed = ALLOWED_SHIPPING[country]
    if allowed is None:
        return True, ""
    loc = (state_or_city or "").strip().upper()
    if not loc:
        return True, ""
    for a in allowed:
        if a in loc:
            return True, ""
    return False, f"In {country}, we ship to {', '.join(allowed)} only."


# ── Import fees — customs duty & tax rates by destination ──────────────────
# EU-origin goods (Hungary). Rates are estimates; admin can override in laj_config.
# duty_pct  = US customs duty for HTS Chapter 90 (scientific/measuring instruments)
#             from EU member states: 10 % effective rate (9903.05.39 floor).
# tax_pct   = destination sales/use tax applied on (product value + duty).
# brokerage = flat customs-clearance fee charged by carrier (DHL Express: included
#             for most shipments; shown separately so the buyer knows).
_IMPORT_FEES = {
    "US": {"duty_pct": 10.0, "tax_pct": 8.5, "brokerage": 0.0,
           "duty_note": "US Customs duty 10 % (HTS Ch. 90, EU origin)",
           "tax_note":  "California use tax ~8.5 % (varies by county, 7.25–10.25 %)"},
    "NO": {"duty_pct": 0.0, "tax_pct": 25.0, "brokerage": 12.0,
           "duty_note": "Norway: EU-origin scientific instruments duty-free under EEA",
           "tax_note":  "Norwegian MVA (VAT) 25 %"},
    "CH": {"duty_pct": 0.0, "tax_pct": 8.1, "brokerage": 15.0,
           "duty_note": "Switzerland: most EU scientific instruments duty-free under FTA",
           "tax_note":  "Swiss VAT 8.1 %"},
    "GB": {"duty_pct": 0.0, "tax_pct": 20.0, "brokerage": 12.0,
           "duty_note": "UK: scientific instruments 0 % duty (UK Global Tariff)",
           "tax_note":  "UK VAT 20 %"},
}

@app.get("/store/shipping-estimate")
def store_shipping_estimate(country: str = "", postal_code: str = "",
                            city: str = "", state: str = "",
                            weight_kg: float = 0.3, has_hardware: bool = False,
                            declared_value: float = 0.0):
    """Estimate shipping cost + import fees (customs duty, taxes, brokerage).
    declared_value is the product price in USD used to compute duty & tax."""
    if has_hardware:
        allowed, msg = _check_shipping_allowed(country, state or city)
        if not allowed:
            raise HTTPException(400, msg)

    cc = country.upper()

    # ── 1. Shipping cost ──────────────────────────────────────────
    import os
    dhl_key = os.environ.get("DHL_API_KEY","")
    ship_cost = None
    ship_source = "flat_rate"

    if dhl_key:
        try:
            import httpx as _hx
            headers = {"DHL-API-Key": dhl_key, "Content-Type": "application/json"}
            payload = {
                "plannedShippingDateAndTime": "2026-01-01T12:00:00GMT+01:00",
                "unitOfMeasurement": "metric",
                "isCustomsDeclarable": True,
                "monetaryAmount": [{"typeCode":"declaredValue","value": max(50, declared_value),"currency":"USD"}],
                "requestedPackages": [{"weight": weight_kg, "dimensions":{"length":15,"width":15,"height":5}}],
                "accounts": [{"typeCode":"shipper","number": os.environ.get("DHL_ACCOUNT_NUMBER","")}],
                "customerDetails": {
                    "shipperDetails": {"postalCode": DHL_ORIGIN["postalCode"],
                                       "cityName": DHL_ORIGIN["city"],
                                       "countryCode": DHL_ORIGIN["country"]},
                    "receiverDetails": {"postalCode": postal_code,
                                        "cityName": "", "countryCode": cc}
                }
            }
            r = _hx.post("https://api.dhl.com/rates", json=payload, headers=headers, timeout=8)
            if r.status_code == 200:
                products = r.json().get("products",[])
                if products:
                    ship_cost = round(float(products[0].get("totalPrice",[{}])[0].get("price", 0)), 2)
                    ship_source = "dhl"
        except Exception as _e:
            log.warning(f"[DHL] estimate failed: {_e}")

    if ship_cost is None:
        # Flat-rate fallback (admin-editable via laj_config ship_* keys)
        from app.database import _sb
        sb = _sb()
        if sb:
            ship_cost = _ship_cost(sb, cc)
        if not ship_cost:
            rates = {"US": 42.0, "NO": 38.0, "CH": 35.0, "GB": 28.0}
            ship_cost = rates.get(cc, 45.0)
        if weight_kg > 1.0:
            ship_cost += (weight_kg - 1.0) * 8
        ship_cost = round(ship_cost, 2)

    # ── 2. Import fees (customs duty + destination tax + brokerage) ─
    fees = _IMPORT_FEES.get(cc, {"duty_pct": 5.0, "tax_pct": 0.0, "brokerage": 0.0,
                                  "duty_note": "Estimated import duty",
                                  "tax_note":  ""})
    # Admin can override rates in laj_config: import_duty_US, import_tax_US, etc.
    from app.database import _sb
    sb = _sb()
    if sb:
        override_duty = _cfg(sb, f"import_duty_{cc}")
        override_tax  = _cfg(sb, f"import_tax_{cc}")
        override_brok = _cfg(sb, f"import_brokerage_{cc}")
        if override_duty is not None:
            try: fees["duty_pct"] = float(override_duty)
            except: pass
        if override_tax is not None:
            try: fees["tax_pct"] = float(override_tax)
            except: pass
        if override_brok is not None:
            try: fees["brokerage"] = float(override_brok)
            except: pass

    duty_amt = round(declared_value * fees["duty_pct"] / 100, 2) if declared_value else 0
    # Tax is applied on (product value + duty) in most jurisdictions
    taxable = declared_value + duty_amt
    tax_amt  = round(taxable * fees["tax_pct"] / 100, 2) if declared_value else 0
    brokerage = fees["brokerage"]
    total_import = round(duty_amt + tax_amt + brokerage, 2)
    total_landed = round(declared_value + ship_cost + total_import, 2)

    return {
        "cost_usd": ship_cost,
        "source": ship_source,
        "allowed_regions": list(ALLOWED_SHIPPING.keys()),
        "note": "Ships from Hungary via DHL Express (1–3 business days to USA).",
        # Import fees breakdown
        "import_fees": {
            "customs_duty_pct": fees["duty_pct"],
            "customs_duty_usd": duty_amt,
            "duty_note": fees["duty_note"],
            "sales_tax_pct": fees["tax_pct"],
            "sales_tax_usd": tax_amt,
            "tax_note": fees["tax_note"],
            "brokerage_usd": brokerage,
            "total_import_fees": total_import,
        },
        "declared_value": declared_value,
        "total_landed_cost": total_landed,
    }


# ── Checkout ─────────────────────────────────────────────────────

@app.post("/store/checkout")
async def store_checkout(req: Request):
    """Create Stripe checkout session for store items."""
    from app.database import _sb
    import stripe as _stripe, json as _json, os as _os
    body = await req.json()
    user_email    = body.get("user_email","")
    items         = body.get("items", [])          # [{product_id, qty, billing:'monthly'|'annual'}]
    coupon_code   = body.get("coupon_code","")
    shipping_info = body.get("shipping", {})        # {name, addr, city, country, zip}
    shipping_cost = float(body.get("shipping_cost", 0))

    if not items: raise HTTPException(400, "No items")
    sb = _sb()
    if not sb: raise HTTPException(500, "DB unavailable")

    # Load products
    product_ids = [i["product_id"] for i in items]
    prods_resp = sb.table("store_products").select("*").in_("id", product_ids).execute()
    prods = {p["id"]: p for p in (prods_resp.data or [])}

    # Check hardware shipping restriction
    has_hw = any(prods.get(i["product_id"], {}).get("type") == "physical" for i in items)
    if has_hw and shipping_info:
        ship_country = shipping_info.get("country", "")
        ship_state = shipping_info.get("state", "")
        ship_city = shipping_info.get("city", "")
        ok, msg = _check_shipping_allowed(ship_country, ship_state or ship_city)
        if not ok:
            raise HTTPException(400, msg)

    # Calculate total
    subtotal = 0.0
    line_items_data = []
    order_items = []
    for item in items:
        p = prods.get(item["product_id"])
        if not p: continue
        billing = item.get("billing","monthly")
        price = p["price_annual"] if billing == "annual" and p.get("price_annual") else p["price_usd"]
        qty = int(item.get("qty", 1))
        subtotal += price * qty
        order_items.append({"product_id": p["id"], "name": p["name"],
                            "qty": qty, "price": price, "type": p["type"],
                            "billing": billing, "file_url": p.get("file_url")})

    # Apply coupon
    discount = 0.0
    if coupon_code:
        try:
            c_resp = sb.table("store_coupons").select("*")                .eq("code", coupon_code.upper()).eq("active", True).execute()
            if c_resp.data:
                c = c_resp.data[0]
                if c["type"] == "percent":
                    discount = round(subtotal * c["value"] / 100, 2)
                elif c["type"] == "fixed":
                    discount = min(c["value"], subtotal)
                elif c["type"] == "free":
                    discount = subtotal
                # Increment usage
                sb.table("store_coupons").update({"used_count": (c.get("used_count") or 0) + 1})                    .eq("id", c["id"]).execute()
        except Exception as _ce:
            log.warning(f"[STORE] coupon apply failed: {_ce}")

    total = max(0.0, subtotal - discount + shipping_cost)

    # Create order record
    order_resp = sb.table("store_orders").insert({
        "user_email":   user_email,
        "status":       "pending",
        "total_usd":    round(total, 2),
        "discount_usd": round(discount, 2),
        "coupon_code":  coupon_code or None,
        "items":        _json.dumps(order_items),
        "shipping_name":    shipping_info.get("name"),
        "shipping_addr":    shipping_info.get("addr"),
        "shipping_city":    shipping_info.get("city"),
        "shipping_country": shipping_info.get("country"),
        "shipping_zip":     shipping_info.get("zip"),
        "shipping_cost":    shipping_cost,
    }).execute()
    order_id = order_resp.data[0]["id"] if order_resp.data else "unknown"

    # If total is 0 (100% coupon), fulfill immediately
    if total <= 0:
        _fulfill_order(sb, order_id, order_items, user_email)
        return {"ok": True, "free": True, "order_id": order_id}

    # Create Stripe session
    _stripe.api_key = _os.environ.get("STRIPE_SECRET_KEY","")
    FRONTEND_URL = "https://mindpw.com/kinetic"
    session = _stripe.checkout.Session.create(
        payment_method_types=["card"],
        customer_email=user_email,
        line_items=[{
            "price_data": {
                "currency": "usd",
                "product_data": {"name": f"LAJTNER Store Order #{order_id[:8]}"},
                "unit_amount": int(total * 100),
            },
            "quantity": 1,
        }],
        mode="payment",
        success_url=f"{FRONTEND_URL}/store?success=1&order={order_id}",
        cancel_url=f"{FRONTEND_URL}/store?cancel=1",
        metadata={"order_id": order_id, "user_email": user_email},
    )
    # Save stripe session
    sb.table("store_orders").update({"stripe_session": session.id})        .eq("id", order_id).execute()
    return {"ok": True, "checkout_url": session.url, "order_id": order_id}


def _fulfill_order(sb, order_id: str, items: list, user_email: str):
    """Fulfill order: activate subscriptions, grant digital files."""
    import datetime as _dt, json as _json
    try:
        for item in items:
            itype = item.get("type","")
            billing = item.get("billing","monthly")
            # Subscription activation
            if itype in ("subscription_pro", "subscription_ultimate"):
                plan = "pro" if itype == "subscription_pro" else "ultimate"
                months = 12 if billing == "annual" else 1
                expires = _dt.datetime.utcnow() + _dt.timedelta(days=30*months)
                sb.table("wt_users").update({
                    "plan": plan,
                }).eq("email", user_email).execute()
                sb.table("store_orders").update({
                    "subscription_granted": True,
                    "subscription_expires": expires.isoformat(),
                }).eq("id", order_id).execute()
            # Bundle grants
            product_id = item.get("product_id")
            if product_id:
                bundle_resp = sb.table("store_bundle_grants")                    .select("*").eq("product_id", product_id).execute()
                if bundle_resp.data:
                    grants = bundle_resp.data[0].get("grants", [])
                    if isinstance(grants, str):
                        grants = _json.loads(grants)
                    for g in grants:
                        if g.get("type") in ("subscription_pro", "subscription_ultimate"):
                            g_plan = "ultimate" if g.get("type") == "subscription_ultimate" else "pro"
                            months = g.get("months", 1)
                            expires = _dt.datetime.utcnow() + _dt.timedelta(days=30*months)
                            sb.table("wt_users").update({"plan": g_plan}).eq("email", user_email).execute()
        # Mark fulfilled
        sb.table("store_orders").update({"status": "fulfilled"})            .eq("id", order_id).execute()
        log.info(f"[STORE] Order {order_id} fulfilled for {user_email}")
    except Exception as e:
        log.error(f"[STORE] fulfill error: {e}")


# ── Stripe webhook for store ─────────────────────────────────────

@app.post("/stripe/store-webhook")
async def stripe_store_webhook(req: Request):
    import stripe as _stripe, os as _os, json as _json
    from app.database import _sb
    payload = await req.body()
    sig = req.headers.get("stripe-signature","")
    webhook_secret = _os.environ.get("STRIPE_STORE_WEBHOOK_SECRET",
                     _os.environ.get("STRIPE_WEBHOOK_SECRET",""))
    try:
        event = _stripe.Webhook.construct_event(payload, sig, webhook_secret)
    except Exception as e:
        raise HTTPException(400, str(e))

    if event["type"] == "checkout.session.completed":
        session = event["data"]["object"]
        order_id   = session.get("metadata",{}).get("order_id","")
        user_email = session.get("metadata",{}).get("user_email","") or session.get("customer_email","")
        sb = _sb()
        if sb and order_id:
            order_resp = sb.table("store_orders").select("items")                .eq("id", order_id).execute()
            if order_resp.data:
                items = _json.loads(order_resp.data[0].get("items","[]"))
                sb.table("store_orders").update({
                    "status": "paid",
                    "stripe_payment": session.get("payment_intent","")
                }).eq("id", order_id).execute()
                _fulfill_order(sb, order_id, items, user_email)
    return {"ok": True}


# ── Orders ───────────────────────────────────────────────────────

@app.get("/store/orders")
def store_list_orders(admin_email: str = "", limit: int = 100):
    from app.database import _sb
    if not _is_master(admin_email): raise HTTPException(403, "Master only")
    sb = _sb()
    resp = sb.table("store_orders").select("*")        .order("created_at", desc=True).limit(limit).execute()
    return {"orders": resp.data or []}


@app.get("/store/orders/my")
def store_my_orders(email: str = ""):
    from app.database import _sb
    if not email: raise HTTPException(400, "email required")
    sb = _sb()
    resp = sb.table("store_orders").select("*")        .eq("user_email", email).order("created_at", desc=True).execute()
    return {"orders": resp.data or []}


@app.get("/store/download/{order_id}")
def store_download(order_id: str, email: str = "", product_id: str = ""):
    """Generate download link for digital product."""
    from app.database import _sb
    import json as _json
    sb = _sb()
    resp = sb.table("store_orders").select("*")        .eq("id", order_id).eq("status", "fulfilled").execute()
    if not resp.data: raise HTTPException(404, "Order not found or not fulfilled")
    order = resp.data[0]
    if order["user_email"] != email and not _is_master(email):
        raise HTTPException(403, "Forbidden")
    items = _json.loads(order.get("items","[]"))
    for item in items:
        if (not product_id or item.get("product_id") == product_id) and item.get("file_url"):
            from fastapi.responses import RedirectResponse
            return RedirectResponse(item["file_url"])
    raise HTTPException(404, "No downloadable file in this order")


# ── Bundles ──────────────────────────────────────────────────────

@app.post("/store/bundles")
async def store_set_bundle(req: Request):
    from app.database import _sb
    import json as _json
    body = await req.json()
    if not _is_master(body.get("admin_email","")): raise HTTPException(403, "Master only")
    sb = _sb()
    data = {
        "product_id": body["product_id"],
        "grants":     _json.dumps(body.get("grants",[])),
    }
    # Upsert
    existing = sb.table("store_bundle_grants")        .select("id").eq("product_id", body["product_id"]).execute()
    if existing.data:
        sb.table("store_bundle_grants").update(data)            .eq("product_id", body["product_id"]).execute()
    else:
        sb.table("store_bundle_grants").insert(data).execute()
    return {"ok": True}


# ── Mailing List ──────────────────────────────────────────────────────────────
# Simple newsletter system: subscribe, verify, unsubscribe, admin send.
# Table: wt_mailing_list (email, name, confirmed, unsub_token, subscribed_at, unsubscribed_at)
# Admin sends plain-text or simple HTML newsletters to all confirmed subscribers.
# Every email includes a one-click unsubscribe link.

import secrets as _secrets
import hashlib as _hashlib

def _unsub_token(email: str) -> str:
    """Deterministic unsubscribe token so the same email always gets the same link."""
    salt = os.environ.get("UNSUB_SALT", "lajtner-unsub-2026")
    return _hashlib.sha256(f"{salt}:{email.lower().strip()}".encode()).hexdigest()[:24]

@app.post("/mailing/subscribe")
async def mailing_subscribe(req: Request):
    """Public: add email to mailing list. Auto-confirmed (no double opt-in for now)."""
    body = await req.json()
    email = (body.get("email") or "").strip().lower()
    name  = (body.get("name") or "").strip()
    if not email or "@" not in email:
        raise HTTPException(400, "Valid email required")
    from app.database import _sb
    sb = _sb()
    if not sb: raise HTTPException(500, "DB unavailable")
    # Check if already subscribed
    existing = sb.table("wt_mailing_list").select("email,unsubscribed_at").eq("email", email).execute()
    if existing.data:
        row = existing.data[0]
        if row.get("unsubscribed_at"):
            # Re-subscribe
            sb.table("wt_mailing_list").update({
                "confirmed": True, "unsubscribed_at": None,
                "subscribed_at": datetime.datetime.utcnow().isoformat(),
                "name": name or row.get("name","")
            }).eq("email", email).execute()
            return {"ok": True, "message": "Welcome back! You've been re-subscribed."}
        return {"ok": True, "message": "You're already subscribed."}
    sb.table("wt_mailing_list").insert({
        "email": email, "name": name, "confirmed": True,
        "unsub_token": _unsub_token(email),
        "subscribed_at": datetime.datetime.utcnow().isoformat(),
    }).execute()
    return {"ok": True, "message": "Successfully subscribed! You'll receive our updates."}

@app.get("/mailing/unsubscribe")
def mailing_unsubscribe(email: str = "", token: str = ""):
    """One-click unsubscribe via link in emails."""
    email = email.strip().lower()
    expected = _unsub_token(email)
    if token != expected:
        raise HTTPException(400, "Invalid unsubscribe link.")
    from app.database import _sb
    sb = _sb()
    if not sb: raise HTTPException(500, "DB unavailable")
    sb.table("wt_mailing_list").update({
        "unsubscribed_at": datetime.datetime.utcnow().isoformat()
    }).eq("email", email).execute()
    # Return simple HTML confirmation page
    from fastapi.responses import HTMLResponse
    return HTMLResponse(f"""<!doctype html>
    <html><head><meta charset="utf-8"><title>Unsubscribed</title>
    <style>body{{background:#0d0d1a;color:#e0e0e0;font-family:system-ui;
    display:flex;align-items:center;justify-content:center;min-height:100vh;
    margin:0;text-align:center;}}
    .box{{background:#16162a;border:1px solid #2a2a4a;border-radius:16px;
    padding:2rem;max-width:400px;}}
    a{{color:#4a90d9;text-decoration:none;}}</style></head>
    <body><div class="box">
    <div style="font-size:2rem;margin-bottom:.5rem;">📧</div>
    <h2 style="color:#fff;">Unsubscribed</h2>
    <p>You ({email}) have been removed from our mailing list.</p>
    <p>Changed your mind? <a href="https://mindpw.com/kinetic">Visit Lajtner Code</a> to re-subscribe.</p>
    </div></body></html>""")

@app.get("/mailing/subscribers")
def mailing_subscribers(email: str = "", token: str = ""):
    """Admin: list all subscribers."""
    if not _master_ok(email, token): raise HTTPException(401, "Unauthorized")
    from app.database import _sb
    sb = _sb()
    if not sb: return {"subscribers": []}
    r = sb.table("wt_mailing_list").select("*").is_("unsubscribed_at", "null").eq("confirmed", True).order("subscribed_at", desc=True).execute()
    return {"subscribers": r.data or [], "count": len(r.data or [])}

@app.post("/mailing/send")
async def mailing_send(req: Request):
    """Admin: send newsletter to selected (or all) confirmed subscribers.
    Uses Resend API (free tier: 100 emails/day) or SMTP fallback.
    Optional body field 'recipients': list of emails to send to.
    If omitted, sends to all active subscribers."""
    body = await req.json()
    if not _master_ok(body.get("admin_email",""), body.get("token","")): raise HTTPException(401,"Unauthorized")
    subject = body.get("subject","")
    content = body.get("content","")  # HTML or plain text
    if not subject or not content:
        raise HTTPException(400, "Subject and content required")
    from app.database import _sb
    sb = _sb()
    if not sb: raise HTTPException(500, "DB unavailable")
    subs = sb.table("wt_mailing_list").select("email,name").is_("unsubscribed_at", "null").eq("confirmed", True).execute()
    all_subs = subs.data or []
    # Filter to selected recipients if provided
    selected_emails = body.get("recipients")
    if selected_emails and isinstance(selected_emails, list):
        selected_set = {e.strip().lower() for e in selected_emails}
        recipients = [s for s in all_subs if s["email"].lower() in selected_set]
    else:
        recipients = all_subs
    if not recipients:
        return {"ok": False, "message": "No subscribers selected"}

    sent = 0; errors = []
    app_url = os.environ.get("APP_URL", "https://wheelttt.xyz")

    for sub in recipients:
        to_email = sub["email"]
        to_name = sub.get("name","")
        unsub_link = f"{app_url}/mailing/unsubscribe?email={to_email}&token={_unsub_token(to_email)}"
        # Append unsubscribe footer to content
        full_html = f"""{content}
        <div style="margin-top:2rem;padding-top:1rem;border-top:1px solid #333;
          font-size:12px;color:#888;text-align:center;">
          You are receiving this because you subscribed to Lajtner Code updates.<br>
          <a href="{unsub_link}" style="color:#4a90d9;">Unsubscribe</a> at any time.
        </div>"""
        try:
            ok = await _send_newsletter_email(to_email, to_name, subject, full_html)
            if ok: sent += 1
            else: errors.append(to_email)
        except Exception as e:
            errors.append(f"{to_email}: {e}")

    # Log the send
    sb.table("wt_newsletter_log").insert({
        "subject": subject, "sent_count": sent,
        "total_recipients": len(recipients),
        "sent_at": datetime.datetime.utcnow().isoformat(),
        "admin_email": body.get("admin_email","")
    }).execute()

    return {"ok": True, "sent": sent, "total": len(recipients),
            "errors": errors if errors else None}

async def _send_newsletter_email(to_email, to_name, subject, html_body):
    """Send one newsletter email via Resend API or SMTP fallback."""
    import os
    resend_key = os.environ.get("RESEND_API_KEY","")
    from_email = os.environ.get("NEWSLETTER_FROM", "Lajtner Code <news@lajtner.com>")

    if resend_key:
        import httpx as _hx
        r = await _hx.AsyncClient().post("https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json"},
            json={"from": from_email, "to": [to_email], "subject": subject,
                  "html": html_body,
                  "headers": {"List-Unsubscribe": f"<mailto:unsubscribe@lajtner.com?subject=unsubscribe>"}},
            timeout=10)
        return r.status_code in (200, 201)

    # SMTP fallback — supports SMTP_* or GMAIL_* env vars
    smtp_host = os.environ.get("SMTP_HOST","")
    smtp_user = os.environ.get("SMTP_USER","")
    smtp_pass = os.environ.get("SMTP_PASS","")
    # Fallback to GMAIL_USER/GMAIL_PASS if SMTP_* not set
    if not smtp_user:
        smtp_user = os.environ.get("GMAIL_USER","")
        smtp_pass = os.environ.get("GMAIL_PASS","")
    if not smtp_host and smtp_user and "@gmail" in smtp_user:
        smtp_host = "smtp.gmail.com"
    if smtp_host and smtp_user and smtp_pass:
        import smtplib
        from email.mime.text import MIMEText
        from email.mime.multipart import MIMEMultipart
        if not from_email or from_email == "Lajtner Code <news@lajtner.com>":
            from_email = f"Lajtner Code <{smtp_user}>"
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = from_email
        msg["To"] = to_email
        msg["List-Unsubscribe"] = f"<mailto:{smtp_user}?subject=unsubscribe>"
        msg.attach(MIMEText(html_body, "html"))
        with smtplib.SMTP_SSL(smtp_host, int(os.environ.get("SMTP_PORT","465"))) as s:
            s.login(smtp_user, smtp_pass)
            s.send_message(msg)
        return True

    log.warning(f"[Newsletter] No email provider configured. Skipping {to_email}")
    return False


@app.get("/health")
def health():
    return {"status":"ok","jobs":len(jobs),
            "samples_per_sec":SAMPLES_PER_SECOND,
            "sample_interval_ms":SAMPLE_INTERVAL_MS,
            "watermark":WATERMARK_TEXT,
            "supabase":SUPABASE_URL[:35]+"..."}


# REPLACE the entire stripe_create_payment_sheet function in main.py with this:

@app.post("/stripe/create-payment-sheet")
async def stripe_create_payment_sheet(request: Request):
    """Create PaymentIntent + EphemeralKey for React Native PaymentSheet."""
    import json as _json
    import stripe
    from app.database import _sb

    body = await request.json()

    user_email = body.get("user_email", "") or body.get("email", "")
    items = body.get("items", [])
    coupon_code = body.get("coupon_code", "")
    shipping_cost = body.get("shipping_cost", 0)
    shipping_info = body.get("shipping", {}) or {}

    if not user_email:
        raise HTTPException(400, "email required")

    sb = _sb()

    # ── Calculate total (same logic as /store/checkout) ──
    subtotal = 0.0
    order_items = []

    for item in items:
        pid = item.get("product_id")
        qty = item.get("qty", 1)
        billing = item.get("billing", "monthly")
        prod_resp = sb.table("store_products").select("*").eq("id", pid).execute()
        if not prod_resp.data:
            continue
        prod = prod_resp.data[0]
        price = prod.get("price_annual") if billing == "annual" and prod.get("price_annual") else prod.get("price_usd", 0)
        subtotal += float(price) * qty
        order_items.append({
            "product_id": pid,
            "name": prod.get("name", "Item"),
            "type": prod.get("type", ""),
            "qty": qty,
            "price": float(price),
            "billing": billing,
        })

    # ── Apply coupon ──
    discount = 0.0
    if coupon_code:
        try:
            coup_resp = sb.table("store_coupons").select("*").eq("code", coupon_code.upper()).execute()
            if coup_resp.data:
                c = coup_resp.data[0]
                if c.get("type") == "percent":
                    discount = subtotal * c.get("value", 0) / 100
                elif c.get("type") == "fixed":
                    discount = min(float(c.get("value", 0)), subtotal)
                elif c.get("type") == "free":
                    discount = subtotal
                # Increment used_count
                sb.table("store_coupons").update({"used_count": (c.get("used_count") or 0) + 1}) \
                    .eq("id", c["id"]).execute()
        except Exception:
            pass

    total = max(0.0, subtotal - discount + float(shipping_cost))

    # ── Create order record ──
    order_resp = sb.table("store_orders").insert({
        "user_email":       user_email,
        "status":           "pending",
        "total_usd":        round(total, 2),
        "discount_usd":     round(discount, 2),
        "coupon_code":      coupon_code or None,
        "items":            _json.dumps(order_items),
        "shipping_name":    shipping_info.get("name"),
        "shipping_addr":    shipping_info.get("addr"),
        "shipping_city":    shipping_info.get("city"),
        "shipping_country": shipping_info.get("country"),
        "shipping_zip":     shipping_info.get("zip"),
        "shipping_cost":    float(shipping_cost),
    }).execute()
    order_id = order_resp.data[0]["id"] if order_resp.data else "unknown"

    # If total is 0 (100% coupon), fulfill immediately
    if total <= 0:
        _fulfill_order(sb, order_id, order_items, user_email)
        return {"ok": True, "free": True, "order_id": order_id}

    # ── Stripe ──
    stripe.api_key = STRIPE_SECRET_KEY

    # Find or create Stripe customer
    customers = stripe.Customer.list(email=user_email, limit=1)
    if customers.data:
        customer = customers.data[0]
    else:
        customer = stripe.Customer.create(email=user_email)

    # Ephemeral key
    ephemeral_key = stripe.EphemeralKey.create(
        customer=customer.id,
        stripe_version="2024-04-10",
    )

    # PaymentIntent
    payment_intent = stripe.PaymentIntent.create(
        amount=int(total * 100),
        currency="usd",
        customer=customer.id,
        metadata={
            "order_id": order_id,
            "user_email": user_email,
            "source": "mobile_payment_sheet",
        },
        automatic_payment_methods={"enabled": True},
    )

    # Save stripe payment intent to order
    sb.table("store_orders").update({"stripe_session": payment_intent.id}) \
        .eq("id", order_id).execute()

    return {
        "paymentIntent": payment_intent.client_secret,
        "ephemeralKey": ephemeral_key.secret,
        "customer": customer.id,
        "order_id": order_id,
    }

# Backend endpoint to fulfill store order after PaymentSheet success
# Add this to main.py after other /stripe/ endpoints

@app.post("/stripe/fulfill-store-order")
async def stripe_fulfill_store_order(request: Request):
    """Verify PaymentIntent is paid, then fulfill the order (bundles, subscriptions, etc.)."""
    import stripe
    import json as _json
    from app.database import _sb

    stripe.api_key = STRIPE_SECRET_KEY
    body = await request.json()

    order_id = body.get("order_id", "")
    user_email = (body.get("user_email") or body.get("email") or "").strip().lower()

    if not order_id or not user_email:
        raise HTTPException(400, "order_id and email required")

    sb = _sb()

    # Look up order
    order_resp = sb.table("store_orders").select("*").eq("id", order_id).execute()
    if not order_resp.data:
        raise HTTPException(404, "Order not found")
    order = order_resp.data[0]

    # Verify email matches
    if order["user_email"].lower() != user_email:
        raise HTTPException(403, "Email mismatch")

    # Already fulfilled?
    if order["status"] == "fulfilled":
        return {"ok": True, "already": True}

    # Verify payment in Stripe (if order has a stripe_session / payment_intent)
    pi_id = order.get("stripe_session") or ""
    if pi_id:
        try:
            pi = stripe.PaymentIntent.retrieve(pi_id)
            if pi.status != "succeeded":
                raise HTTPException(400, f"Payment not completed: {pi.status}")
        except stripe.error.StripeError as e:
            raise HTTPException(400, str(e))

    # Update order status to paid
    sb.table("store_orders").update({
        "status": "paid",
        "stripe_payment": pi_id,
    }).eq("id", order_id).execute()

    # Fulfill (activate subscriptions, bundle grants, mark fulfilled)
    items = _json.loads(order.get("items", "[]"))
    _fulfill_order(sb, order_id, items, user_email)

    # Check what plan the user has now (bundle may have granted subscription)
    user_resp = sb.table("wt_users").select("plan").eq("email", user_email).execute()
    granted_plan = user_resp.data[0]["plan"] if user_resp.data else None

    return {"ok": True, "fulfilled": True, "granted_plan": granted_plan}

# Backend endpoint for Plan SUBSCRIPTION via React Native PaymentSheet
# Add this to main.py after other /stripe/ endpoints
#
# Creates a Stripe Subscription with payment_behavior='default_incomplete'
# so the first invoice's PaymentIntent can be used with PaymentSheet.
# After invoice.paid webhook fires, activate the user's plan.

@app.post("/stripe/create-plan-payment-sheet")
async def stripe_create_plan_payment_sheet(request: Request):
    """Create a Subscription + EphemeralKey for Plan via PaymentSheet (recurring)."""
    import stripe
    from app.database import _sb

    stripe.api_key = STRIPE_SECRET_KEY
    body = await request.json()

    email   = (body.get("email") or "").strip().lower()
    plan    = (body.get("plan") or "pro").strip().lower()
    billing = (body.get("billing") or "month").strip().lower()

    if not email:
        raise HTTPException(400, "email required")
    if plan not in ("pro", "ultimate"):
        raise HTTPException(400, "Invalid plan")
    if billing not in ("month", "year"):
        billing = "month"

    sb = _sb()
    amount, currency = _sub_price(sb, plan, billing)
    amount_cents = int(round(amount * 100))

    # ── Find or create Stripe customer ──
    customers = stripe.Customer.list(email=email, limit=1)
    if customers.data:
        customer = customers.data[0]
    else:
        customer = stripe.Customer.create(email=email)

    # ── Ephemeral key ──
    ephemeral_key = stripe.EphemeralKey.create(
        customer=customer.id,
        stripe_version="2024-04-10",
    )

    # ── Create a Subscription (incomplete until PaymentSheet confirms) ──
    meta = {"user_email": email, "plan": plan, "billing": billing, "source": "mobile_plan_payment_sheet"}

    # ── Create or reuse a Stripe Price (Subscription API needs a Price, not price_data) ──
    product_name = f"Lajtner Code {plan.capitalize()} ({billing}ly)"
    # Find existing product or create
    products = stripe.Product.list(limit=10)
    product = None
    for p in products.auto_paging_iter():
        if p.name == product_name and p.active:
            product = p
            break
    if not product:
        product = stripe.Product.create(name=product_name)

    # Create a recurring price on this product
    price_obj = stripe.Price.create(
        product=product.id,
        unit_amount=amount_cents,
        currency=currency,
        recurring={"interval": "month" if billing == "month" else "year"},
    )

    subscription = stripe.Subscription.create(
        customer=customer.id,
        items=[{"price": price_obj.id}],
        payment_behavior="default_incomplete",
        payment_settings={"save_default_payment_method": "on_subscription"},
        expand=["latest_invoice.payment_intent"],
        metadata=meta,
    )

    pi = subscription.latest_invoice.payment_intent

    return {
        "paymentIntent": pi.client_secret,
        "ephemeralKey": ephemeral_key.secret,
        "customer": customer.id,
        "subscriptionId": subscription.id,
    }


# ── WEBHOOK handling ──
# Your existing webhook at /stripe/webhook should already handle
# invoice.paid events. The subscription metadata contains:
#   plan, billing, user_email, source="mobile_plan_payment_sheet"
#
# When invoice.paid fires for this subscription, activate the plan:
#
#   if event["type"] == "invoice.paid":
#       invoice = event["data"]["object"]
#       sub_id = invoice.get("subscription")
#       if sub_id:
#           sub = stripe.Subscription.retrieve(sub_id)
#           meta = sub.get("metadata", {})
#           if meta.get("source") == "mobile_plan_payment_sheet":
#               email = meta["user_email"]
#               plan = meta["plan"]
#               upd = {"plan": plan, "pro_until": None}
#               if plan == "ultimate": upd["ultimate_until"] = None
#               sb.table("wt_users").update(upd).eq("email", email).execute()

# Backend endpoint to activate plan after PaymentSheet success
# Add this to main.py after other /stripe/ endpoints

@app.post("/stripe/activate-plan")
async def stripe_activate_plan(request: Request):
    """Verify subscription is active and update user's plan in DB."""
    import stripe
    from app.database import _sb

    stripe.api_key = STRIPE_SECRET_KEY
    body = await request.json()

    email = (body.get("email") or "").strip().lower()
    plan = (body.get("plan") or "").strip().lower()
    subscription_id = body.get("subscription_id", "")

    if not email or not plan:
        raise HTTPException(400, "email and plan required")
    if plan not in ("pro", "ultimate"):
        raise HTTPException(400, "Invalid plan")

    # Verify the subscription is actually active/paid in Stripe
    if subscription_id:
        try:
            sub = stripe.Subscription.retrieve(subscription_id)
            if sub.status not in ("active", "trialing"):
                raise HTTPException(400, f"Subscription not active: {sub.status}")
            # Verify email matches
            cust = stripe.Customer.retrieve(sub.customer)
            if cust.email and cust.email.lower() != email:
                raise HTTPException(403, "Email mismatch")
        except stripe.error.StripeError as e:
            raise HTTPException(400, str(e))

    # Update user plan in DB
    sb = _sb()
    upd = {"plan": plan, "pro_until": None}
    if plan == "ultimate":
        upd["ultimate_until"] = None
    sb.table("wt_users").update(upd).eq("email", email).execute()

    return {"ok": True, "plan": plan}


# ── PUT /store/orders/{order_id}/status ──────────────────────────────────
# Add this endpoint to main.py (backend)
# Allows admin to change order status from StoreAdmin panel

from pydantic import BaseModel

class OrderStatusUpdate(BaseModel):
    status: str
    admin_email: str

MASTER_EMAILS = ['azatkb22@gmail.com', 'lajtnert@gmail.com']
VALID_STATUSES = ['pending', 'paid', 'processing', 'shipped', 'fulfilled', 'cancelled']

@app.put("/store/orders/{order_id}/status")
async def update_order_status(order_id: str, body: OrderStatusUpdate):
    if body.admin_email.lower() not in MASTER_EMAILS:
        raise HTTPException(status_code=403, detail="Admin only")
    if body.status not in VALID_STATUSES:
        raise HTTPException(status_code=400, detail=f"Invalid status. Must be one of: {', '.join(VALID_STATUSES)}")

    from app.database import _sb
    sb = _sb()

    r = sb.table("store_orders").update({"status": body.status}).eq("id", order_id).execute()

    if not r.data:
        raise HTTPException(status_code=404, detail="Order not found")

    return {"ok": True, "status": body.status}

# ── LR-LT-LJ-LY listing endpoint ─────────────────────────────────────
# Add this to main.py (paste before the @app.get("/health") line)

@app.get("/api/lr-lt-lj")
async def lr_lt_lj_list(email: str = ""):
    """Return LR / LT / LJ / LY values for every measurement.
    - mine:  rows belonging to `email`
    - all:   every user (emails masked for non-master)
    - avg:   averages for mine / all
    """
    from app.database import _sb
    import json as _json
    sb = _sb()
    if not sb:
        raise HTTPException(503, "Database unavailable")

    MASTER_EMAILS = ["azatkb22@gmail.com", "lajtnert@gmail.com"]
    is_master = email.lower() in MASTER_EMAILS if email else False

    # Only select columns that actually exist in physics_results table
    resp = sb.table("physics_results").select(
        "job_id, email, created_at, t_lajtner, a_lajtner, physics_json"
    ).order("created_at", desc=True).execute()

    # Get hand/nickname/duration from wt_jobs (separate table)
    job_ids = list({r.get("job_id") for r in (resp.data or []) if r.get("job_id")})
    jobs_map = {}
    if job_ids:
        # Fetch in batches of 50
        for i in range(0, len(job_ids), 50):
            batch = job_ids[i:i+50]
            jr = sb.table("wt_jobs").select(
                "id, duration_sec, nickname, hand_visible, direction"
            ).in_("id", batch).execute()
            for j in (jr.data or []):
                jobs_map[j["id"]] = j

    rows_all = []
    for r in (resp.data or []):
        # LR (planck_freq) and LY from physics_json
        lr = None
        ly = None
        hand = None
        pj = r.get("physics_json")
        if pj:
            try:
                p = _json.loads(pj) if isinstance(pj, str) else pj
                lr = p.get("planck_freq")
                ly = p.get("lajtner_yank_ns")
                hand = p.get("hand")
            except Exception:
                pass

        # LT and LJ from dedicated columns
        lt = r.get("t_lajtner")
        lj = r.get("a_lajtner")

        # Job info (duration, nickname)
        job = jobs_map.get(r.get("job_id"), {})
        dur = job.get("duration_sec")
        nickname = job.get("nickname")

        # If hand not in physics_json, derive from job direction
        if not hand:
            d = job.get("direction")
            if d:
                hand = d  # "left" / "right"

        own = email and r.get("email","").lower() == email.lower()

        rows_all.append({
            "job_id":     r.get("job_id") if (is_master or own) else None,
            "email":      r.get("email") if (is_master or own)
                          else (r.get("email","")[:3] + "***"),
            "date":       (r.get("created_at") or "")[:10],
            "duration_s": dur,
            "hand":       hand,
            "nickname":   nickname if (is_master or own) else None,
            "LR":         lr,
            "LT":         lt,
            "LJ":         lj,
            "LY":         ly,
        })

    rows_mine = [r for r in rows_all if email and r.get("email","").lower() == email.lower()] if email else []

    def _avg(rows):
        lrs = [r["LR"] for r in rows if r.get("LR")]
        lts = [r["LT"] for r in rows if r.get("LT")]
        ljs = [r["LJ"] for r in rows if r.get("LJ")]
        lys = [r["LY"] for r in rows if r.get("LY")]
        return {
            "LR":    sum(lrs)/len(lrs) if lrs else None,
            "LT":    sum(lts)/len(lts) if lts else None,
            "LJ":    sum(ljs)/len(ljs) if ljs else None,
            "LY":    sum(lys)/len(lys) if lys else None,
            "count": len(rows),
        }

    return {
        "mine":      rows_mine,
        "all":       rows_all,
        "avg":       { "mine": _avg(rows_mine), "all": _avg(rows_all) },
        "is_master": is_master,
    }