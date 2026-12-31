import glob, json, math, os, random, threading
from flask import Flask, render_template, request
from flask_socketio import SocketIO, emit

app = Flask(__name__)
socketio = SocketIO(app, async_mode="threading")

W, H, CW, CH, R = 800, 600, 40, 20, 6
SPEED, BAR_SPEED, LIMIT, MAX_BALLS = 320, 700, 180, 60
COLORS = {"attack": ["#ff5a5f", "#4cd964", "#ffd60a"], "defense": ["#3da5ff", "#c77dff"]}
STAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stage.json")

lock = threading.RLock()
players = {}  # sid -> player
game = {"id": 0, "on": False, "blocks": {}, "balls": []}

select_mode = False

def lobby(to=None):
    socketio.emit("lobby", {"names": [p["name"] for p in players.values()],
                            "select": select_mode}, to=to)

def stages():
    """stage.json と stages フォルダ内の全ステージ {表示名: パス}"""
    base = os.path.dirname(STAGE)
    paths = [STAGE] + sorted(glob.glob(os.path.join(base, "stages", "*.json")))
    return {os.path.splitext(os.path.basename(p))[0]: p for p in paths if os.path.exists(p)}

def prepare():
    """5人そろったら呼ぶ。選択モードなら抽選した1人にステージを選ばせる"""
    if not select_mode:
        return start(STAGE)
    chooser = random.choice(list(players))
    game.update(id=game["id"] + 1, on=True, chooser=chooser, picked=None, balls=[])
    names = list(stages())
    for sid in players:
        socketio.emit("choose", {"name": players[chooser]["name"],
                                 "stages": names if sid == chooser else []}, to=sid)
    socketio.start_background_task(timeout, game["id"])

def timeout(gid):
    socketio.sleep(60)  # 60秒で自動開始(表示中のステージ、未選択ならランダム)
    with lock:
        if game["on"] and game["id"] == gid:
            all_stages = stages()
            start(all_stages.get(game["picked"]) or random.choice(list(all_stages.values())))

def clamp(v, a, b):
    return max(a, min(b, v))

def start(path):
    with open(path, encoding="utf-8") as f:
        stage = json.load(f)
    sids = list(players)
    random.shuffle(sids)
    roles = [("defense", i) for i in range(2)] + [("attack", i) for i in range(3)]
    for sid, (role, i) in zip(sids, roles):
        b = stage[role][i]
        players[sid].update(role=role, color=COLORS[role][i], x=b["x"], y=b["y"],
                            w=b["w"], h=b["h"], tx=b["x"], held=role == "attack", wait=0, hits=0, boost=0)
        socketio.emit("role", {"id": players[sid]["pid"], "role": role}, to=sid)
    game.update(id=game["id"] + 1, on=True, balls=[], count=3.0, time=LIMIT,
                blocks={(c, r): t for c, r, t in stage["blocks"]})
    socketio.start_background_task(loop, game["id"])

def bounce(b, x, y, w, h):
    """円と矩形の当たり判定。当たれば反射して True"""
    dx, dy = b["x"] - x, b["y"] - y
    ox, oy = w / 2 + R - abs(dx), h / 2 + R - abs(dy)
    if ox <= 0 or oy <= 0:
        return False
    if ox < oy:
        s = 1 if dx >= 0 else -1
        b["x"] += s * ox
        b["vx"] = s * abs(b["vx"])
    else:
        s = 1 if dy >= 0 else -1
        b["y"] += s * oy
        b["vy"] = s * abs(b["vy"])
    return True

def step(dt):
    for p in players.values():
        # 防衛バーの一時拡大が終わったら元の幅に戻す
        if game["count"] <= 0 and p["boost"] > 0:
            p["boost"] -= dt
            if p["boost"] <= 0:
                p["w"] = p["base_w"]
        d = clamp(p["tx"] - p["x"], -BAR_SPEED * dt, BAR_SPEED * dt)
        p["x"] = clamp(p["x"] + d, p["w"] / 2, W - p["w"] / 2)
    if game["count"] > 0:
        game["count"] -= dt
        return
    game["time"] -= dt
    born = []
    for b in game["balls"]:
        b["x"] += b["vx"] * dt
        b["y"] += b["vy"] * dt
        if b["x"] < R or b["x"] > W - R:
            b["x"] = clamp(b["x"], R, W - R)
            b["vx"] *= -1
        if b["y"] < R:
            b["y"] = R
            b["vy"] = abs(b["vy"])
        for p in players.values():
            if not bounce(b, p["x"], p["y"], p["w"], p["h"]):
                continue
            if abs(b["y"] - p["y"]) >= p["h"] / 2:
                # バーの当たった位置で角度を変える
                v = b.get("speed", SPEED)
                ang = clamp((b["x"] - p["x"]) / (p["w"] / 2), -1, 1) * 1.05
                b["vx"] = v * math.sin(ang)
                b["vy"] = math.copysign(v * math.cos(ang), b["y"] - p["y"])
            # 防衛バーは12回弾くと3秒間1.5倍(拡大中は数えない)
            if p["role"] == "defense" and p["boost"] <= 0:
                p["hits"] += 1
                if p["hits"] >= 12:
                    p.update(hits=0, boost=3.0, base_w=p["w"], w=p["w"] * 1.5)
        for c, r in list(game["blocks"]):
            if bounce(b, c * CW + CW / 2, r * CH + CH / 2, CW, CH):
                kind = game["blocks"].pop((c, r))
                if kind == 2:  # この球が4個になる(元の1個+3個)
                    base = math.atan2(b["vy"], b["vx"])
                    for off in (-0.5, 0.3, 0.6):
                        born.append(dict(b, vx=b.get("speed", SPEED) * math.cos(base + off),
                                         vy=b.get("speed", SPEED) * math.sin(base + off)))
                elif kind == 3:
                    owner = players.get(b["owner"])
                    if owner:
                        owner["w"] = min(owner["w"] * 1.5, W / 2)
                elif kind == 4 and b.get("speed", SPEED) == SPEED:  # 速さ2倍(重ねがけなし)
                    b.update(speed=SPEED * 2, vx=b["vx"] * 2, vy=b["vy"] * 2)
                break
    game["balls"] = [b for b in game["balls"] if b["y"] < H + R]
    game["balls"] += born[:max(0, MAX_BALLS - len(game["balls"]))]
    # 自分の球が全部落ちたら1.5秒後に再装填
    alive = {b["owner"] for b in game["balls"]}
    for sid, p in players.items():
        if p["role"] == "attack" and not p["held"] and sid not in alive:
            p["wait"] += dt
            if p["wait"] >= 1.5:
                p.update(held=True, wait=0)

def snapshot():
    color = {s: p["color"] for s, p in players.items()}
    return {
        "bars": [{k: p[k] for k in ("pid", "name", "role", "color", "x", "y", "w", "h", "held", "hits", "boost")}
                 for p in players.values()],
        "balls": [[round(b["x"]), round(b["y"]), color.get(b["owner"], "#fff")] for b in game["balls"]],
        "blocks": [[c, r, t] for (c, r), t in game["blocks"].items()],
        "count": math.ceil(game["count"]), "time": max(0, math.ceil(game["time"])),
    }

def loop(gid):
    while True:
        socketio.sleep(1 / 30)
        with lock:
            if game["id"] != gid or not game["on"]:
                return
            for _ in range(4):
                step(1 / 120)
            winner = "攻撃側" if not game["blocks"] else "防衛側" if game["time"] <= 0 else None
            socketio.emit("state", snapshot())
            if winner:
                game["on"] = False
                players.clear()
                socketio.emit("over", f"{winner}の勝ち！")
                return

@app.after_request
def no_cache(res):
    res.headers["Cache-Control"] = "no-store"
    return res

@app.route("/")
def index():
    return render_template("index.html")

@socketio.on("connect")
def on_connect(*_):
    lobby(to=request.sid)

@socketio.on("mode")
def on_mode(value):
    global select_mode
    with lock:
        if request.sid in players and not game["on"]:
            select_mode = bool(value)
        lobby()

def preview(path):
    """ステージ内容を、ゲーム画面と同じ形式にする"""
    with open(path, encoding="utf-8") as f:
        stage = json.load(f)
    bars = [dict(b, pid=f"{role}{i}", name=f"{label}{i + 1}", role=role, color=COLORS[role][i],
                 held=False, hits=0, boost=0)
            for role, label in (("attack", "攻撃"), ("defense", "防衛"))
            for i, b in enumerate(stage[role])]
    return {"blocks": stage["blocks"], "bars": bars, "balls": [], "count": 0, "time": LIMIT}

@socketio.on("pick")
def on_pick(name):
    with lock:
        path = stages().get(str(name))
        if path and game["on"] and request.sid == game.get("chooser"):
            game["picked"] = str(name)
            data = preview(path)
            for sid in players:
                socketio.emit("preview", {"name": game["picked"], "state": data}, to=sid)

@socketio.on("begin")
def on_begin():
    with lock:
        path = stages().get(game.get("picked"))
        if path and game["on"] and request.sid == game.get("chooser"):
            game["chooser"] = None  # 二重開始を防ぐ
            start(path)

@socketio.on("join")
def on_join(name):
    with lock:
        if request.sid in players:
            return
        if game["on"] or len(players) >= 5:
            return emit("notice", "満員、またはゲーム中です。終了後にもう一度参加してください。")
        players[request.sid] = {"pid": os.urandom(4).hex(),
                                "name": str(name).strip()[:8] or "名無し"}
        lobby()
        if len(players) == 5:
            prepare()

@socketio.on("move")
def on_move(x):
    p = players.get(request.sid)
    if p and game["on"] and isinstance(x, (int, float)) and math.isfinite(x):
        p["tx"] = clamp(x, 0, W)

@socketio.on("launch")
def on_launch():
    with lock:
        p = players.get(request.sid)
        if p and game["on"] and game["count"] <= 0 and p.get("held"):
            a = random.uniform(-0.6, 0.6)
            game["balls"].append({"owner": request.sid, "x": p["x"], "y": p["y"] - p["h"] / 2 - R,
                                  "vx": SPEED * math.sin(a), "vy": -SPEED * math.cos(a)})
            p["held"] = False

@socketio.on("disconnect")
def on_disconnect(*_):
    with lock:
        if players.pop(request.sid, None) is None:
            return
        if game["on"]:
            game["on"] = False
            players.clear()
            socketio.emit("over", "プレイヤーが切断したため中止しました。")
        else:
            lobby()

if __name__ == "__main__":
    socketio.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", 5000)),
                 allow_unsafe_werkzeug=True)
