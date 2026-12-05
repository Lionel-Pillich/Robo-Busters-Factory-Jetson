#!/usr/bin/env python3
"""Clef Decision-Model Robot Controller fuer die Robo-Busters 3-Arm-Zelle.

Nutzt Cloudflare Workers AI (@cf/cloudflare/clef oder @cf/cloudflare/clef-flash)
als schnelles, multimodales Decision Model (Vision + JSON-State -> typisierte Entscheidungen
mit kalibrierten Wahrscheinlichkeiten) statt freier LLM-Textgenerierung.

Verbindung zur Zelle laeuft ueber `client/rbf_client.py` (automatisch USB-C Fast Connection
192.168.55.1:8889 oder Tailscale 100.124.91.56:8889) mit exklusivem Kontroll-Slot.

Beispiele:
  # 1. Gefahrloser Test mit Mock-Szene (ohne Jetson/Arme):
  python3 apps/clef_controller.py --mock-scene --task "Staple den roten Wuerfel in die Mitte"

  # 2. Dry-Run gegen den echten Jetson (liest echte Kameras & Objekte, bewegt NICHTS):
  RBF_PASSWORD=... python3 apps/clef_controller.py --task "Nimm den roten Wuerfel und lege ihn nach links"

  # 3. Echte Ausfuehrung (nur nach Dry-Run-Pruefung!):
  RBF_PASSWORD=... python3 apps/clef_controller.py --execute --task "Nimm den roten Wuerfel und lege ihn in die Mitte"

  # 4. Lokales Web-Dashboard (Standard beim Start ueber /cell/ Apps):
  python3 apps/clef_controller.py --web 8050
"""
import argparse
import base64
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "client"))
from rbf_client import CellClient, CellError

ZONES = {
    "center_stack": {"pos": [0.00, 0.00, 0.00], "desc": "Mitte des Tisches (Stapel-Zone, Marker-Board)"},
    "left_zone":    {"pos": [-0.18, -0.05, 0.00], "desc": "Linke Ablagezone (bei orange ElRobot)"},
    "right_zone":   {"pos": [0.18, -0.05, 0.00], "desc": "Rechte Ablagezone (bei black ElRobot)"},
    "front_zone":   {"pos": [0.00, 0.14, 0.00], "desc": "Vordere Zone (bei SO-101)"},
}


def load_clef_env():
    """Laedt CLOUDFLARE_ACCOUNT_ID und CLOUDFLARE_API_TOKEN aus Env oder apps/.clef.env."""
    env_file = Path(__file__).resolve().parent / ".clef.env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())
    acc = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
    tok = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
    return acc, tok


def _ssl_context():
    ctx = ssl.create_default_context()
    # macOS Python.org 3.12 braucht oft explizit den System-Trust-Store
    for ca in ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt"):
        if os.path.exists(ca):
            try:
                ctx.load_verify_locations(cafile=ca)
                break
            except Exception:
                pass
    return ctx


class ClefClient:
    """Minimaler Client fuer Cloudflare Workers AI Decision Models (@cf/cloudflare/clef & clef-flash)."""

    def __init__(self, account_id=None, api_token=None, model="clef"):
        env_acc, env_tok = load_clef_env()
        self.account_id = account_id or env_acc
        self.api_token = api_token or env_tok
        self.model = model.strip()
        if not self.account_id or not self.api_token:
            raise RuntimeError(
                "CLOUDFLARE_ACCOUNT_ID oder CLOUDFLARE_API_TOKEN fehlt. "
                "Bitte in apps/.clef.env oder Umgebungsvariablen setzen."
            )

    def decide(self, state, questions, images_jpeg=None, timeout=30):
        model_id = "@cf/cloudflare/clef-flash" if self.model == "clef-flash" else "@cf/cloudflare/clef"
        url = f"https://api.cloudflare.com/client/v4/accounts/{self.account_id}/ai/run/{model_id}"
        payload = {
            "model": self.model,
            "state": state,
            "questions": questions,
        }
        if images_jpeg:
            # Bis zu 4 Base64-JPEGs als Data-URIs (Clef Vision-Erweiterung)
            payload["images"] = [
                "data:image/jpeg;base64," + base64.b64encode(b).decode("ascii")
                for b in images_jpeg[:4] if b
            ]
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            raise RuntimeError(f"Cloudflare Clef HTTP {e.code}: {body}") from e
        dt_ms = int((time.time() - t0) * 1000)
        if not data.get("success"):
            raise RuntimeError(f"Cloudflare Clef Fehler: {data.get('errors')}")
        res = data["result"]
        res["latency_ms"] = dt_ms
        return res


def build_questions(objects, arms):
    """Erstellt das typisierte Clef-Frageschema dynamisch aus den aktuellen Objekten & Armen."""
    arm_criteria = {
        "orange": "Orange ElRobot (linker Arm auf dem Tisch)",
        "black":  "Black ElRobot (rechter Arm auf dem Tisch)",
        "so101":  "SO-101 Arm (vorderer Arm)",
    }
    arm_criteria = {k: v for k, v in arm_criteria.items() if k in arms} or arm_criteria

    questions = {
        "safe_to_move": {
            "type": "noul",
            "instructions": "Is the workspace clear of human hands/people and safe for the robot to execute the next step?",
        },
        "next_action": {
            "type": "choice",
            "instructions": "Choose the single best next primitive action to advance the user's task.",
            "criteria": {
                "pick": "Pick up an object on the table with an empty arm",
                "place": "Place the currently held object onto a target zone or stack",
                "handover": "Place/pass a held object to a handover point for another arm",
                "reperceive": "Re-scan the table cameras because objects are unclear or missing",
                "home": "Move arms back to their safe ready pose",
                "done": "The user's task is completely fulfilled",
                "ask_human": "Task is ambiguous, impossible, or unsafe — ask the human",
            },
        },
        "target_arm": {
            "type": "choice",
            "instructions": "Which robot arm should perform the next action?",
            "criteria": arm_criteria,
        },
        "target_zone": {
            "type": "choice",
            "instructions": "If placing an object, which table zone is the destination?",
            "criteria": {k: v["desc"] for k, v in ZONES.items()},
        },
        "task_progress": {
            "type": "score",
            "instructions": "How close is the user's task to completion?",
            "criteria": ["Not started", "Early", "Halfway", "Almost done", "Complete"],
        },
    }

    if len(objects) >= 2:
        questions["target_object"] = {
            "type": "choice",
            "instructions": "Which object from state.objects is the target of the next action?",
            "criteria": {
                o["id"]: f"{o.get('label', 'object')} at {o.get('pos', o.get('center'))} (reachable: {o.get('reachable_by', [])})"
                for o in objects[:20]
            },
        }
    return questions


def gather_state(cell, task, history, mock_scene=False):
    if mock_scene:
        arms = ["orange", "black", "so101"]
        objects = [
            {"id": "obj_1", "label": "red cube", "pos": [-0.15, -0.10, 0.02], "reachable_by": ["orange"]},
            {"id": "obj_2", "label": "blue cube", "pos": [0.14, -0.09, 0.02], "reachable_by": ["black"]},
            {"id": "obj_3", "label": "green cube", "pos": [0.00, 0.12, 0.02], "reachable_by": ["so101"]},
        ]
        held = {"orange": None, "black": None, "so101": None}
        return {
            "task": task,
            "held": held,
            "objects": objects,
            "zones": {k: v["pos"] for k, v in ZONES.items()},
            "recent_steps": history[-5:],
        }, arms, objects, []

    desc = cell.describe()
    arms = sorted(desc.keys())
    held = {a: desc[a].get("held") for a in arms}
    raw_objects = cell.objects() or []
    objects = []
    for o in raw_objects:
        oid = o.get("id", "unknown")
        try:
            reach = cell.who_reaches(oid)
        except Exception:
            reach = []
        objects.append({
            "id": oid,
            "label": o.get("label", "object"),
            "color": o.get("color"),
            "pos": o.get("center") or o.get("pos"),
            "size": o.get("size"),
            "state": o.get("state"),
            "reachable_by": reach,
        })

    images = []
    for arm in ("orange", "so101"):
        if arm in arms:
            try:
                images.append(cell.image_jpeg(arm, cam="scene", annotate=True, quality=75))
            except Exception:
                pass

    state = {
        "task": task,
        "held": held,
        "objects": objects,
        "zones": {k: v["pos"] for k, v in ZONES.items()},
        "recent_steps": history[-5:],
    }
    return state, arms, objects, images


def execute_decision(cell, answers, objects, dry_run=True, safety_min=0.80, prob_min=0.55, speed=0.15):
    safety = float(answers.get("safe_to_move", {}).get("noul", 0.0))
    act_ans = answers.get("next_action", {})
    action = act_ans.get("choice", "ask_human")
    act_prob = float((act_ans.get("probabilities") or {}).get(action, 0.0))
    act_conf = float(act_ans.get("confidence", 0.0))
    arm = answers.get("target_arm", {}).get("choice", "orange")
    zone = answers.get("target_zone", {}).get("choice", "center_stack")
    obj_id = answers.get("target_object", {}).get("choice")
    if not obj_id and len(objects) == 1:
        obj_id = objects[0]["id"]

    summary = {
        "safety": safety,
        "action": action,
        "action_probability": act_prob,
        "action_confidence": act_conf,
        "arm": arm,
        "object": obj_id,
        "zone": zone,
        "dry_run": dry_run,
    }

    if safety < safety_min:
        return False, {**summary, "status": "blocked_safety", "message": f"Sicherheits-Gate ({safety:.2f} < {safety_min:.2f}) -> Stopp!"}
    if action in ("done", "ask_human"):
        return True, {**summary, "status": action, "message": f"Aktion: {action}"}
    if act_prob < prob_min:
        return False, {**summary, "status": "low_confidence", "message": f"Wahrscheinlichkeit zu niedrig ({act_prob:.2f} < {prob_min:.2f}) -> keine Bewegung."}
    if dry_run:
        return True, {**summary, "status": "dry_run_ok", "message": f"[DRY-RUN] Wuerde ausfuehren: {arm}.{action}(obj={obj_id}, zone={zone})"}

    # Echte Ausfuehrung ueber RUA-Primitives (MoveIt 2 kollisionsgeprueft)
    if action == "reperceive":
        cell.call(f"{arm}.reperceive")
        return True, {**summary, "status": "executed", "message": f"{arm}.reperceive() ausgefuehrt"}

    if action == "home":
        plan = cell.call(f"{arm}.plan_named", "ready", speed=speed)
        cell.call(f"{arm}.execute", plan["id"])
        return True, {**summary, "status": "executed", "message": f"{arm} in ready-Pose gefahren"}

    if action == "pick":
        if not obj_id:
            return False, {**summary, "status": "error", "message": "Kein Zielobjekt fuer pick gewaehlt"}
        g_res = cell.call(f"{arm}.grasps", obj_id)
        g = g_res.get("best")
        if not g:
            return False, {**summary, "status": "error", "message": f"Kein Greifpunkt fuer {obj_id}: {g_res.get('message')}"}
        p1 = cell.call(f"{arm}.plan_pose", g["hover"], quat=g["quat"], speed=speed)
        cell.call(f"{arm}.execute", p1["id"])
        cell.call(f"{arm}.gripper", g["open"])
        cell.call(f"{arm}.allow_touch", obj_id, True)
        p2 = cell.call(f"{arm}.plan_line", g["pos"], quat=g["quat"], speed=speed)
        cell.call(f"{arm}.execute", p2["id"])
        gr = cell.call(f"{arm}.gripper", "close")
        if not gr.get("stalled"):
            cell.call(f"{arm}.gripper", "open")
            p3 = cell.call(f"{arm}.plan_line", g["hover"], quat=g["quat"], speed=speed)
            cell.call(f"{arm}.execute", p3["id"])
            return False, {**summary, "status": "missed_grasp", "message": "Greifer hat nichts gegriffen"}
        cell.call(f"{arm}.attach", obj_id)
        p3 = cell.call(f"{arm}.plan_line", g["hover"], quat=g["quat"], speed=speed)
        cell.call(f"{arm}.execute", p3["id"])
        return True, {**summary, "status": "executed", "message": f"{arm} haelt jetzt {obj_id}"}

    if action == "place":
        pos = ZONES.get(zone, ZONES["center_stack"])["pos"]
        obs = cell.call(f"{arm}.observe")
        held = obs.get("held")
        if not held:
            return False, {**summary, "status": "error", "message": f"{arm} haelt kein Objekt zum Ablegen"}
        hover_pos = [pos[0], pos[1], pos[2] + 0.08]
        place_pos = [pos[0], pos[1], pos[2] + 0.03]
        p1 = cell.call(f"{arm}.plan_pose", hover_pos, pitch_deg=90.0, speed=speed)
        cell.call(f"{arm}.execute", p1["id"])
        p2 = cell.call(f"{arm}.plan_line", place_pos, pitch_deg=90.0, speed=speed)
        cell.call(f"{arm}.execute", p2["id"])
        cell.call(f"{arm}.gripper", "open")
        cell.call(f"{arm}.detach")
        p3 = cell.call(f"{arm}.plan_line", hover_pos, pitch_deg=90.0, speed=speed)
        cell.call(f"{arm}.execute", p3["id"])
        return True, {**summary, "status": "executed", "message": f"{arm} hat Objekt in {zone} abgelegt"}

    if action == "handover":
        others = [a for a in ("orange", "black", "so101") if a != arm]
        pt = cell.handover(arm, others[0])["pos"]
        hover_pos = [pt[0], pt[1], pt[2] + 0.08]
        place_pos = [pt[0], pt[1], pt[2] + 0.03]
        p1 = cell.call(f"{arm}.plan_pose", hover_pos, pitch_deg=90.0, speed=speed)
        cell.call(f"{arm}.execute", p1["id"])
        p2 = cell.call(f"{arm}.plan_line", place_pos, pitch_deg=90.0, speed=speed)
        cell.call(f"{arm}.execute", p2["id"])
        cell.call(f"{arm}.gripper", "open")
        cell.call(f"{arm}.detach")
        p3 = cell.call(f"{arm}.plan_line", hover_pos, pitch_deg=90.0, speed=speed)
        cell.call(f"{arm}.execute", p3["id"])
        return True, {**summary, "status": "executed", "message": f"{arm} hat Objekt am Handover-Punkt abgelegt"}

    return False, {**summary, "status": "unsupported", "message": f"Unbekannte Aktion: {action}"}


def run_step(clef, cell, task, history, mock_scene=False, dry_run=True, safety_min=0.80, prob_min=0.55, speed=0.15):
    state, arms, objects, images = gather_state(cell, task, history, mock_scene=mock_scene)
    questions = build_questions(objects, arms)
    decision = clef.decide(state, questions, images_jpeg=images)
    ok, exec_res = execute_decision(
        cell, decision["answers"], objects,
        dry_run=dry_run, safety_min=safety_min, prob_min=prob_min, speed=speed,
    )
    record = {
        "ok": ok,
        "latency_ms": decision.get("latency_ms"),
        "usage": decision.get("usage"),
        "answers": decision["answers"],
        "execution": exec_res,
        "images_sent": len(images),
    }
    history.append({"action": exec_res["action"], "arm": exec_res["arm"], "object": exec_res["object"], "status": exec_res["status"]})
    return record


# ----------------------------------------------------------------- Web UI ----

WEB_HTML = """<!doctype html>
<html lang="de"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Clef Decision-Model Controller</title>
<style>
:root{--bg:#0f1318;--card:#171c23;--text:#e7eaee;--muted:#9aa4af;--line:#2a313b;--accent:#16a34a;--blue:#2563eb;--err:#dc2626}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.45 system-ui,-apple-system,sans-serif}
main{max-width:960px;margin:0 auto;padding:20px 16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px;margin-bottom:14px}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
input,select{font:inherit;padding:8px 10px;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--text)}
button{font:inherit;font-weight:600;padding:9px 14px;border:0;border-radius:8px;cursor:pointer;background:var(--blue);color:#fff}
button.go{background:var(--accent)}button.stop{background:var(--err)}
.bar-wrap{margin:6px 0}.bar-bg{height:10px;background:#222a35;border-radius:6px;overflow:hidden}
.bar-fill{height:100%;background:var(--accent)}
.sub{color:var(--muted);font-size:13px}pre{background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:10px;overflow:auto;font-size:12px}
</style></head><body><main>
<div class="row" style="justify-content:space-between;margin-bottom:14px">
  <div><h1 style="margin:0;font-size:20px">Clef Decision-Model Controller</h1>
  <div class="sub">Cloudflare Workers AI (@cf/cloudflare/clef) → Robo Busters 3-Arm-Zelle</div></div>
  <button class="stop" onclick="stopAll()">NOT-AUS</button>
</div>
<div class="card">
  <div class="row" style="margin-bottom:10px">
    <input id="task" style="flex:1;min-width:240px" value="Pick up the red cube and place it in the center stack zone.">
  </div>
  <div class="row">
    <select id="model"><option value="clef">@cf/cloudflare/clef (27B)</option><option value="clef-flash">@cf/cloudflare/clef-flash (9B)</option></select>
    <label class="sub"><input type="checkbox" id="dry" checked> Dry-Run (keine Bewegung)</label>
    <label class="sub"><input type="checkbox" id="mock"> Mock-Szene (ohne Jetson)</label>
    <button class="go" onclick="runStep()">1 Entscheidungsschritt ausfuehren</button>
  </div>
</div>
<div class="card" id="out-card" style="display:none">
  <div class="row" style="justify-content:space-between"><h2 style="margin:0;font-size:16px">Ergebnis</h2><span class="sub" id="meta"></span></div>
  <div id="exec-msg" style="margin:8px 0 12px;font-weight:600"></div>
  <div id="bars"></div>
  <details style="margin-top:10px"><summary class="sub">Roh-JSON</summary><pre id="raw"></pre></details>
</div>
</main><script>
const $ = id => document.getElementById(id);
async function runStep(){
  $("out-card").style.display="block"; $("exec-msg").textContent="Befrage Clef Decision Model …"; $("bars").innerHTML="";
  const r = await fetch("/api/step", {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({
    task: $("task").value, model: $("model").value, dry_run: $("dry").checked, mock_scene: $("mock").checked
  })});
  const d = await r.json();
  $("raw").textContent = JSON.stringify(d, null, 2);
  if (d.error) { $("exec-msg").textContent = "Fehler: " + d.error; return; }
  $("meta").textContent = `${d.latency_ms} ms · ${d.usage.input_tokens} in / ${d.usage.output_tokens} out Tokens · ${d.images_sent} Bilder`;
  $("exec-msg").textContent = d.execution.message;
  let html = "";
  for (const [q, a] of Object.entries(d.answers)) {
    if (a.type === "noul") {
      const p = Math.round(a.noul * 100);
      html += `<div class="bar-wrap"><div class="row" style="justify-content:space-between"><b>${q}</b><span>${p}%</span></div><div class="bar-bg"><div class="bar-fill" style="width:${p}%"></div></div></div>`;
    } else if (a.type === "choice") {
      const top = Object.entries(a.probabilities).sort((x,y)=>y[1]-x[1]).slice(0,4);
      html += `<div style="margin:10px 0 4px"><b>${q}</b> → <code>${a.choice}</code> <span class="sub">(conf ${Math.round(a.confidence*100)}%)</span></div>`;
      for (const [k, v] of top) {
        const p = Math.round(v*100);
        html += `<div class="bar-wrap"><div class="row" style="justify-content:space-between"><span class="sub">${k}</span><span class="sub">${p}%</span></div><div class="bar-bg"><div class="bar-fill" style="width:${p}%"></div></div></div>`;
      }
    }
  }
  $("bars").innerHTML = html;
}
async function stopAll(){ await fetch("/api/stop", {method:"POST"}); alert("NOT-AUS gesendet"); }
</script></body></html>"""


def serve_web(port):
    history = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, code, body, ctype="application/json; charset=utf-8"):
            if isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                return self._send(200, WEB_HTML, "text/html; charset=utf-8")
            self._send(404, '{"error":"not found"}')

        def do_POST(self):
            ln = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(ln).decode("utf-8") or "{}") if ln else {}
            if self.path == "/api/stop":
                try:
                    CellClient(app="clef-stop").stop()
                except Exception:
                    pass
                return self._send(200, '{"ok":true}')
            if self.path == "/api/step":
                try:
                    clef = ClefClient(model=req.get("model", "clef"))
                    mock = bool(req.get("mock_scene"))
                    dry = bool(req.get("dry_run", True))
                    if mock:
                        res = run_step(clef, None, req.get("task", ""), history, mock_scene=True, dry_run=True)
                    else:
                        cell = CellClient(app="clef-controller")
                        if dry:
                            res = run_step(clef, cell, req.get("task", ""), history, mock_scene=False, dry_run=True)
                        else:
                            with cell:
                                res = run_step(clef, cell, req.get("task", ""), history, mock_scene=False, dry_run=False)
                    return self._send(200, json.dumps(res, ensure_ascii=False))
                except Exception as e:
                    return self._send(500, json.dumps({"error": str(e)}, ensure_ascii=False))
            self._send(404, '{"error":"not found"}')

    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"Clef Controller Web-UI laeuft auf http://127.0.0.1:{port}", flush=True)
    srv.serve_forever()


def main():
    ap = argparse.ArgumentParser(description="Cloudflare Clef Decision-Model Controller")
    ap.add_argument("--task", help="Aufgabe fuer einen oder mehrere Schritte")
    ap.add_argument("--model", default="clef", choices=["clef", "clef-flash"])
    ap.add_argument("--steps", type=int, default=1, help="Anzahl Entscheidungsschritte (Standard: 1)")
    ap.add_argument("--execute", action="store_true", help="Echte Armbewegungen ausfuehren (sonst Dry-Run)")
    ap.add_argument("--mock-scene", action="store_true", help="Lokale Test-Szene ohne Jetson-Verbindung")
    ap.add_argument("--web", type=int, help="Startet das Web-Dashboard auf diesem Port (z. B. 8050)")
    args = ap.parse_args()

    if args.web:
        return serve_web(args.web)
    if not args.task:
        ap.error("Bitte --task '...' oder --web 8050 angeben.")

    clef = ClefClient(model=args.model)
    history = []
    dry_run = not args.execute

    if args.mock_scene:
        for i in range(args.steps):
            res = run_step(clef, None, args.task, history, mock_scene=True, dry_run=True)
            print(f"=== Schritt {i+1} ({res['latency_ms']} ms) ===")
            print(json.dumps(res, indent=2, ensure_ascii=False))
        return

    cell = CellClient(app="clef-controller")
    print(f"Verbunden: {cell.connection_mode} ({cell.url}) · Modus: {'LIVE' if args.execute else 'DRY-RUN'}", flush=True)
    ctx = cell if args.execute else None
    if ctx:
        ctx.claim(wait=True)
    try:
        for i in range(args.steps):
            res = run_step(clef, cell, args.task, history, mock_scene=False, dry_run=dry_run)
            print(f"=== Schritt {i+1} ({res['latency_ms']} ms) ===", flush=True)
            print(json.dumps(res, indent=2, ensure_ascii=False), flush=True)
            if res["execution"]["status"] in ("done", "ask_human", "blocked_safety"):
                break
    finally:
        if ctx:
            ctx.release()


if __name__ == "__main__":
    main()
