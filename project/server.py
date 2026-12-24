import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import threading
import time
from typing import Literal

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from mahjong_logic import SUIT_FILE_PREFIX, SUIT_LABELS, SUIT_SUFFIX, generate_question

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
ASSETS_DIR = BASE_DIR / "assets"

COUNTDOWN_DURATION = 3.0
PUBLIC_AUTO_START_COUNTDOWN = 5.0
QUESTION_DURATION = 30.0
CUTIN_DURATION = 0.70
ANSWER_DURATION = 10.0
RESULT_AUTO_ADVANCE_DURATION = 10.0
DEFAULT_TARGET_SCORE = 5
PLAYER_SLOTS = ("P1", "P2", "P3")
ROOM_ID_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

PRESENCE_TTL_SEC = 25.0
SITE_PRESENCE: dict[str, tuple[float, str]] = {}

# ソロ・ランキング設定
TIME_ATTACK_TOTAL_QUESTIONS = 5
TIME_ATTACK_MISTAKE_PENALTY_SEC = 5.0
SOLO_RUN_TTL_SEC = 60 * 30  # 30分放置されたセッションは破棄
RANKING_MAX_ENTRIES = 100
RANKING_FILE_PATH = Path(os.environ.get("RANKING_DATA_PATH", str(BASE_DIR / "solo_rankings.json")))
RANKING_LOCK = threading.Lock()
SOLO_RUNS: dict[str, "SoloRun"] = {}

app = FastAPI(title="Mahjong Wait Quiz")

# 牌画像
for prefix in SUIT_FILE_PREFIX.values():
    for i in range(1, 10):
        img_path = BASE_DIR / f"{prefix}{i}.png"
        if img_path.exists():
            @app.get(f"/tiles/{prefix}{i}.png")
            def _tile(path: Path = img_path):
                return FileResponse(path)

if ASSETS_DIR.exists():
    app.mount("/assets", StaticFiles(directory=ASSETS_DIR), name="assets")


class CheckRequest(BaseModel):
    waits: list[int]
    selected: list[int]


class CreatePrivateRoomRequest(BaseModel):
    target_score: int = DEFAULT_TARGET_SCORE


class PresenceHeartbeatRequest(BaseModel):
    client_id: str
    mode: Literal["lobby", "solo", "private", "public"] = "lobby"


class SoloRunStartRequest(BaseModel):
    mode: Literal["time_attack_5", "sudden_death"]
    name: str = "名無し雀士"
    char: Literal["P1", "P2", "P3"] = "P1"
    player_id: str = ""


class SoloRunAnswerRequest(BaseModel):
    run_id: str
    selected: list[int]


def _prune_and_count_presence(now: float | None = None) -> int:
    current = time.time() if now is None else now
    expired = [cid for cid, (exp, _) in SITE_PRESENCE.items() if exp <= current]
    for cid in expired:
        SITE_PRESENCE.pop(cid, None)
    return len(SITE_PRESENCE)


def _generate_room_id(existing: dict[str, "BattleRoom"], length: int = 6) -> str:
    while True:
        code = "".join(secrets.choice(ROOM_ID_ALPHABET) for _ in range(length))
        if code not in existing:
            return code


def build_question_payload(suit: str | None = None) -> dict:
    chosen_suit, hand, waits = generate_question(suit)
    return {
        "suit": chosen_suit,
        "suit_label": SUIT_LABELS[chosen_suit],
        "suffix": SUIT_SUFFIX[chosen_suit],
        "hand": hand,
        "waits": sorted(set(waits)),
    }


def _sanitize_player_name(raw: str) -> str:
    cleaned = " ".join((raw or "").strip().split())
    if not cleaned:
        return "名無し雀士"
    return cleaned[:16]


def _normalize_name_key(name: str) -> str:
    return " ".join((name or "").strip().split()).casefold()


def _is_better_entry(mode: str, candidate: dict, existing: dict) -> bool:
    if mode == "time_attack_5":
        cand_key = (float(candidate.get("time_sec", 999999)), int(candidate.get("mistakes", 0)))
        old_key = (float(existing.get("time_sec", 999999)), int(existing.get("mistakes", 0)))
        return cand_key < old_key
    cand_key = (-int(candidate.get("streak", 0)), float(candidate.get("time_sec", 999999)))
    old_key = (-int(existing.get("streak", 0)), float(existing.get("time_sec", 999999)))
    return cand_key < old_key


def _load_rankings_unlocked() -> dict[str, list[dict]]:
    default_data = {"time_attack_5": [], "sudden_death": []}
    if not RANKING_FILE_PATH.exists():
        return default_data
    try:
        data = json.loads(RANKING_FILE_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return default_data
        return {
            "time_attack_5": list(data.get("time_attack_5", [])),
            "sudden_death": list(data.get("sudden_death", [])),
        }
    except Exception:
        return default_data


def _save_rankings_unlocked(data: dict[str, list[dict]]) -> None:
    RANKING_FILE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = RANKING_FILE_PATH.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(RANKING_FILE_PATH)


def _get_registered_name(player_id: str) -> str | None:
    pid = (player_id or "").strip()
    if not pid:
        return None
    with RANKING_LOCK:
        data = _load_rankings_unlocked()
        for m in ("time_attack_5", "sudden_death"):
            for item in data.get(m, []):
                if (item.get("player_id") or "").strip() == pid:
                    name = (item.get("name") or "").strip()
                    if name:
                        return name
    return None


def _is_name_taken_by_other(name: str, player_id: str) -> bool:
    key = _normalize_name_key(name)
    if not key:
        return False
    with RANKING_LOCK:
        data = _load_rankings_unlocked()
        for m in ("time_attack_5", "sudden_death"):
            for item in data.get(m, []):
                existing_key = _normalize_name_key(item.get("name", ""))
                existing_pid = (item.get("player_id") or "").strip()
                if existing_key == key and existing_pid and existing_pid != player_id:
                    return True
    return False


def _get_player_rank(entries: list[dict], player_id: str) -> int | None:
    pid = (player_id or "").strip()
    if not pid:
        return None
    for idx, item in enumerate(entries, start=1):
        if (item.get("player_id") or "").strip() == pid:
            return idx
    return None


def _compute_unlock_status(player_id: str, data: dict[str, list[dict]] | None = None) -> dict:
    if data is None:
        with RANKING_LOCK:
            data = _load_rankings_unlocked()
    ta_entries = list(data.get("time_attack_5", []))
    sd_entries = list(data.get("sudden_death", []))
    ta_rank = _get_player_rank(ta_entries, player_id)
    sd_rank = _get_player_rank(sd_entries, player_id)
    played_ta = ta_rank is not None
    played_sd = sd_rank is not None
    ranks = [r for r in (ta_rank, sd_rank) if r is not None]
    best_rank = min(ranks) if ranks else None

    return {
        "played_time_attack": played_ta,
        "played_sudden_death": played_sd,
        "best_rank": best_rank,
        "unlocked": {
            "P1": True,
            "P2": played_ta and played_sd,
            "P3": best_rank is not None and best_rank <= 50,
        },
    }


def _record_ranking_entry(mode: str, entry: dict) -> tuple[int | None, bool, list[dict]]:
    with RANKING_LOCK:
        data = _load_rankings_unlocked()
        entries = list(data.get(mode, []))

        def _owner_key(item: dict) -> str:
            pid = (item.get("player_id") or "").strip()
            if pid:
                return f"pid:{pid}"
            return f"name:{_normalize_name_key(item.get('name', ''))}"

        best_by_owner: dict[str, dict] = {}
        for item in entries:
            okey = _owner_key(item)
            if okey not in best_by_owner or _is_better_entry(mode, item, best_by_owner[okey]):
                best_by_owner[okey] = item

        cand_okey = _owner_key(entry)
        prev = best_by_owner.get(cand_okey)
        if prev is not None and (prev.get("name") or "").strip():
            # 一度決めた名前は変更不可
            entry["name"] = prev["name"]

        is_new_best = prev is None or _is_better_entry(mode, entry, prev)
        if is_new_best:
            best_by_owner[cand_okey] = entry
        elif prev is not None:
            prev["char"] = entry["char"]

        merged = list(best_by_owner.values())
        if mode == "time_attack_5":
            merged.sort(key=lambda e: (float(e.get("time_sec", 999999)), int(e.get("mistakes", 0))))
        else:
            merged.sort(key=lambda e: (-int(e.get("streak", 0)), float(e.get("time_sec", 999999))))

        trimmed = merged[:RANKING_MAX_ENTRIES]
        target_id = entry.get("entry_id") if is_new_best else (prev.get("entry_id") if prev else None)
        rank = None
        for idx, item in enumerate(trimmed, start=1):
            if target_id and item.get("entry_id") == target_id:
                rank = idx
                break

        data[mode] = trimmed
        _save_rankings_unlocked(data)
        return rank, is_new_best, trimmed


def _get_rankings(mode: str) -> list[dict]:
    with RANKING_LOCK:
        data = _load_rankings_unlocked()
        return list(data.get(mode, []))


@dataclass
class SoloRun:
    run_id: str
    mode: Literal["time_attack_5", "sudden_death"]
    player_id: str
    name: str
    char: str
    started_monotonic: float
    created_at: float
    current_question: dict
    question_index: int = 1
    total_questions: int | None = None
    streak: int = 0
    mistakes: int = 0
    penalty_sec: float = 0.0
    finished: bool = False

    def public_question(self) -> dict:
        return {
            "suit": self.current_question["suit"],
            "suit_label": self.current_question["suit_label"],
            "suffix": self.current_question["suffix"],
            "hand": self.current_question["hand"],
        }

    def elapsed_sec(self) -> float:
        return max(0.0, time.monotonic() - self.started_monotonic)


def _prune_solo_runs():
    now = time.time()
    expired = [rid for rid, run in SOLO_RUNS.items() if (now - run.created_at) > SOLO_RUN_TTL_SEC]
    for rid in expired:
        SOLO_RUNS.pop(rid, None)


@dataclass
class BattleRoom:
    room_id: str
    mode: str = "private"
    target_score: int = DEFAULT_TARGET_SCORE
    created_at: float = field(default_factory=time.time)
    players: dict[str, WebSocket] = field(default_factory=dict)
    scores: dict[str, int] = field(default_factory=dict)
    failed: list[str] = field(default_factory=list)
    phase: str = "lobby"
    suit: str | None = None
    hand: list[int] = field(default_factory=list)
    waits: list[int] = field(default_factory=list)
    suit_label: str = ""
    suffix: str = ""
    buzzer: str | None = None
    preview_selected: list[int] = field(default_factory=list)
    pending_winner: str | None = None
    winner: str | None = None
    message: str = "参加者を待っています…"
    phase_duration: float = 0.0
    phase_deadline_ms: float = 0.0
    question_remaining_sec: float = QUESTION_DURATION
    round_token: int = 0
    timer_task: asyncio.Task | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def remaining_sec(self) -> float:
        if self.phase_deadline_ms <= 0:
            return 0.0
        now_ms = asyncio.get_running_loop().time() * 1000.0
        return max(0.0, (self.phase_deadline_ms - now_ms) / 1000.0)

    def snapshot(self) -> dict:
        active_pids = sorted(self.players.keys())
        return {
            "type": "state",
            "room_id": self.room_id,
            "mode": self.mode,
            "phase": self.phase,
            "players": active_pids,
            "scores": {pid: self.scores.get(pid, 0) for pid in active_pids},
            "target_score": self.target_score,
            "suit": self.suit,
            "suit_label": self.suit_label,
            "suffix": self.suffix,
            "hand": self.hand,
            "waits": self.waits if self.phase in ("result", "gameover") else [],
            "buzzer": self.buzzer,
            "preview_selected": list(self.preview_selected) if self.phase == "answering" else [],
            "failed": list(self.failed),
            "pending_winner": self.pending_winner,
            "winner": self.winner,
            "message": self.message,
            "phase_duration": self.phase_duration,
            "remaining": round(self.remaining_sec(), 2),
            "round_token": self.round_token,
        }

    async def broadcast(self):
        payload = self.snapshot()
        dead: list[str] = []
        for pid, ws in list(self.players.items()):
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(pid)
        for pid in dead:
            self.players.pop(pid, None)

    def _schedule_timer(self, duration: float, coro_factory):
        if self.timer_task and not self.timer_task.done():
            self.timer_task.cancel()
        self.round_token += 1
        token = self.round_token
        loop = asyncio.get_running_loop()
        self.phase_duration = duration
        self.phase_deadline_ms = loop.time() * 1000.0 + duration * 1000.0
        self.timer_task = asyncio.create_task(coro_factory(token, duration))

    async def start_countdown(self, msg: str, reroll_suit: bool = True, duration: float = COUNTDOWN_DURATION):
        if reroll_suit:
            self.suit = None
        self.phase = "countdown"
        self.hand = []
        self.waits = []
        self.buzzer = None
        self.preview_selected = []
        self.failed = []
        self.pending_winner = None
        self.winner = None
        self.question_remaining_sec = QUESTION_DURATION
        self.message = msg
        self._schedule_timer(duration, self._on_countdown_end)
        await self.broadcast()

    async def _on_countdown_end(self, token: int, duration: float):
        await asyncio.sleep(duration)
        async with self.lock:
            if token != self.round_token or self.phase != "countdown":
                return
            q = build_question_payload(self.suit)
            self.suit = q["suit"]
            self.suit_label = q["suit_label"]
            self.suffix = q["suffix"]
            self.hand = q["hand"]
            self.waits = q["waits"]
            self.failed = []
            self.buzzer = None
            self.preview_selected = []
            self.phase = "question"
            self.question_remaining_sec = QUESTION_DURATION
            self.message = f"【{self.suit_label}】早押しボタンを押して回答しよう！（30秒・4枚使いも待ちに含む）"
            self._schedule_timer(QUESTION_DURATION, self._on_question_timeout)
            await self.broadcast()

    async def _on_question_timeout(self, token: int, duration: float):
        await asyncio.sleep(duration)
        async with self.lock:
            if token != self.round_token or self.phase != "question":
                return
            self.question_remaining_sec = 0.0
            await self.finish_round("時間切れ！（30秒）")
            await self.broadcast()

    async def handle_buzz(self, pid: str):
        if self.phase != "question" or pid in self.failed or self.buzzer is not None:
            return
        self.question_remaining_sec = self.remaining_sec()
        self.phase = "cutin"
        self.buzzer = pid
        self.preview_selected = []
        self.message = f"{pid} が早押しカットイン！"
        self._schedule_timer(CUTIN_DURATION, self._on_cutin_end)
        await self.broadcast()

    async def _on_cutin_end(self, token: int, _duration: float):
        await asyncio.sleep(CUTIN_DURATION)
        async with self.lock:
            if token != self.round_token or self.phase != "cutin":
                return
            self.phase = "answering"
            self.preview_selected = []
            self.message = f"{self.buzzer} が回答中！（10秒）"
            self._schedule_timer(ANSWER_DURATION, self._on_answer_timeout)
            await self.broadcast()

    async def _on_answer_timeout(self, token: int, _duration: float):
        await asyncio.sleep(ANSWER_DURATION)
        async with self.lock:
            if token != self.round_token or self.phase != "answering":
                return
            pid = self.buzzer
            self.preview_selected = []
            if pid and pid not in self.failed:
                self.failed.append(pid)
            await self._after_failed(pid, reason="時間切れ")

    async def handle_preview(self, pid: str, selected: list):
        if self.phase != "answering" or self.buzzer != pid:
            return
        cleaned: list[int] = []
        for x in (selected or []):
            try:
                val = int(x)
            except (TypeError, ValueError):
                continue
            if 1 <= val <= 9 and val not in cleaned:
                cleaned.append(val)
        cleaned.sort()
        if cleaned == self.preview_selected:
            return
        self.preview_selected = cleaned
        await self.broadcast()

    async def handle_answer(self, pid: str, selected: list):
        if self.phase != "answering" or self.buzzer != pid:
            return
        parsed: set[int] = set()
        for x in (selected or []):
            try:
                parsed.add(int(x))
            except (TypeError, ValueError):
                continue
        actual = sorted(parsed)
        self.preview_selected = []
        if actual == self.waits:
            self.scores[pid] = self.scores.get(pid, 0) + 1
            if self.scores[pid] >= self.target_score:
                await self.finish_round(f"{pid} 正解！ +1点（規定点到達！）", pending_winner=pid)
            else:
                await self.finish_round(f"{pid} 正解！ +1点")
            await self.broadcast()
        else:
            if pid not in self.failed:
                self.failed.append(pid)
            await self._after_failed(pid, reason="不正解")

    async def _after_failed(self, pid: str | None, reason: str):
        alive = sorted(self.players.keys())
        self.preview_selected = []
        if alive and all(p in self.failed for p in alive):
            await self.finish_round("全員不正解！" if reason == "不正解" else f"{pid} 時間切れ！全員回答終了")
            await self.broadcast()
        elif self.question_remaining_sec <= 0.0:
            await self.finish_round(f"{pid} {reason}！時間切れ")
            await self.broadcast()
        else:
            rem = self.question_remaining_sec
            self.phase = "question"
            self.buzzer = None
            self.message = f"{pid} {reason}！ まだの人は早押しできるぞ！"
            self._schedule_timer(rem, self._on_question_timeout)
            await self.broadcast()

    async def _on_result_timeout(self, token: int, duration: float):
        await asyncio.sleep(duration)
        async with self.lock:
            if token != self.round_token or self.phase != "result" or self.mode != "public":
                return
            await self.advance_from_result()

    async def advance_from_result(self):
        if self.phase != "result":
            return
        if self.pending_winner:
            w = self.pending_winner
            self.pending_winner = None
            self.winner = w
            self.phase = "gameover"
            self.phase_deadline_ms = 0.0
            self.message = f"優勝は {w}！（{self.scores.get(w, 0)}点）"
            await self.broadcast()
        else:
            await self.start_countdown("次の問題まで…", reroll_suit=True, duration=COUNTDOWN_DURATION)

    async def finish_round(self, msg: str, pending_winner: str | None = None):
        if self.timer_task and not self.timer_task.done():
            self.timer_task.cancel()
        self.round_token += 1
        self.phase_deadline_ms = 0.0
        self.buzzer = None
        self.preview_selected = []
        self.pending_winner = pending_winner
        self.phase = "result"
        waits_str = ", ".join(f"{n}{self.suffix}" for n in self.waits)
        if self.mode == "public":
            guide = f"{int(RESULT_AUTO_ADVANCE_DURATION)}秒後に自動で進みます"
        else:
            guide = "ホストが「結果発表へ」を押すと優勝画面へ進みます" if pending_winner else "ホストが「次へ」を押すと進みます"
        self.message = f"{msg}  正解: [{waits_str}]（{guide}）"
        if self.mode == "public":
            self._schedule_timer(RESULT_AUTO_ADVANCE_DURATION, self._on_result_timeout)


# 物理的に分離した部屋管理
PUBLIC_ROOMS: dict[str, BattleRoom] = {}
PRIVATE_ROOMS: dict[str, BattleRoom] = {}


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/sitemap.xml")
def sitemap():
    return FileResponse(
        STATIC_DIR / "sitemap.xml",
        media_type="application/xml"
    )


@app.get("/robots.txt")
def robots():
    return FileResponse(
        STATIC_DIR / "robots.txt",
        media_type="text/plain"
    )


@app.post("/api/presence/heartbeat")
def presence_heartbeat(req: PresenceHeartbeatRequest):
    cid = req.client_id.strip()[:64]
    if not cid:
        return {"online": _prune_and_count_presence()}
    now = time.time()
    SITE_PRESENCE[cid] = (now + PRESENCE_TTL_SEC, req.mode)
    return {"online": _prune_and_count_presence(now)}


@app.post("/api/presence/leave")
def presence_leave(req: PresenceHeartbeatRequest):
    cid = req.client_id.strip()[:64]
    if cid:
        SITE_PRESENCE.pop(cid, None)
    return {"online": _prune_and_count_presence()}


@app.get("/api/presence")
def get_presence():
    return {"online": _prune_and_count_presence()}


@app.get("/api/assets")
def list_assets():
    if not ASSETS_DIR.exists():
        return {"files": []}
    exts = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
    files = sorted(
        p.name for p in ASSETS_DIR.iterdir()
        if p.is_file() and p.suffix.lower() in exts
    )
    return {"files": files}


@app.get("/api/question")
def api_question(suit: str | None = None):
    return build_question_payload(suit)


@app.post("/api/check")
def api_check(req: CheckRequest):
    expected = sorted(set(req.waits))
    actual = sorted(set(req.selected))
    return {"correct": actual == expected, "waits": expected}


# ===== ソロ タイムアタック & サドンデス API =====
@app.post("/api/solo/run/start")
def solo_run_start(req: SoloRunStartRequest):
    _prune_solo_runs()
    player_id = (req.player_id or "").strip()[:64] or secrets.token_hex(12)

    unlock_info = _compute_unlock_status(player_id)
    if not unlock_info["unlocked"].get(req.char, False):
        if req.char == "P3":
            msg = "パンダはいずれかのモードで50位以内で解放されます。"
        else:
            msg = "猫はタイムアタックとサドンデスの両方をプレイすると解放されます。"
        return JSONResponse({"error": msg}, status_code=403)

    registered_name = _get_registered_name(player_id)
    if registered_name:
        clean_name = registered_name
    else:
        clean_name = _sanitize_player_name(req.name)
        if _is_name_taken_by_other(clean_name, player_id):
            return {
                "error": f"「{clean_name}」はすでに別のプレイヤーが使用中です。別の名前にしてください。"
            }

    run_id = secrets.token_urlsafe(12)
    q = build_question_payload(None)  # ランキング公平性のためランダムスート固定
    total_q = TIME_ATTACK_TOTAL_QUESTIONS if req.mode == "time_attack_5" else None
    run = SoloRun(
        run_id=run_id,
        mode=req.mode,
        player_id=player_id,
        name=clean_name,
        char=req.char,
        started_monotonic=time.monotonic(),
        created_at=time.time(),
        current_question=q,
        question_index=1,
        total_questions=total_q,
    )
    SOLO_RUNS[run_id] = run
    return {
        "run_id": run.run_id,
        "mode": run.mode,
        "player_id": run.player_id,
        "name": run.name,
        "char": run.char,
        "question_index": run.question_index,
        "total_questions": run.total_questions,
        "penalty_sec": 0.0,
        "mistakes": 0,
        "streak": 0,
        "elapsed_sec": 0.0,
        "question": run.public_question(),
    }


@app.post("/api/solo/run/answer")
def solo_run_answer(req: SoloRunAnswerRequest):
    _prune_solo_runs()
    run = SOLO_RUNS.get(req.run_id)
    if run is None or run.finished:
        return {"error": "セッションが見つからないか、すでに終了しています。"}

    parsed: set[int] = set()
    for x in (req.selected or []):
        try:
            v = int(x)
            if 1 <= v <= 9:
                parsed.add(v)
        except (TypeError, ValueError):
            continue
    actual = sorted(parsed)
    expected = run.current_question["waits"]
    correct = actual == expected
    elapsed = run.elapsed_sec()

    # タイムアタック（5問完走・誤答時は+5秒ペナルティで再挑戦）
    if run.mode == "time_attack_5":
        if not correct:
            run.mistakes += 1
            run.penalty_sec += TIME_ATTACK_MISTAKE_PENALTY_SEC
            return {
                "correct": False,
                "finished": False,
                "mode": run.mode,
                "mistakes": run.mistakes,
                "penalty_sec": round(run.penalty_sec, 2),
                "added_penalty_sec": TIME_ATTACK_MISTAKE_PENALTY_SEC,
                "elapsed_sec": round(elapsed, 2),
                "total_time_sec": round(elapsed + run.penalty_sec, 2),
                "question_index": run.question_index,
                "total_questions": run.total_questions,
                "question": run.public_question(),
            }

        run.streak += 1
        if run.question_index >= TIME_ATTACK_TOTAL_QUESTIONS:
            run.finished = True
            total_time = round(elapsed + run.penalty_sec, 2)
            entry = {
                "entry_id": secrets.token_hex(6),
                "player_id": run.player_id,
                "name": run.name,
                "char": run.char,
                "time_sec": total_time,
                "mistakes": run.mistakes,
                "date": datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d"),
            }
            rank, updated, ranking = _record_ranking_entry("time_attack_5", entry)
            SOLO_RUNS.pop(run.run_id, None)
            return {
                "correct": True,
                "finished": True,
                "mode": run.mode,
                "waits": expected,
                "time_sec": total_time,
                "raw_time_sec": round(elapsed, 2),
                "penalty_sec": round(run.penalty_sec, 2),
                "mistakes": run.mistakes,
                "streak": run.streak,
                "rank": rank,
                "updated": updated,
                "ranking": ranking,
            }

        run.question_index += 1
        run.current_question = build_question_payload(None)
        return {
            "correct": True,
            "finished": False,
            "mode": run.mode,
            "prev_waits": expected,
            "question_index": run.question_index,
            "total_questions": run.total_questions,
            "streak": run.streak,
            "mistakes": run.mistakes,
            "penalty_sec": round(run.penalty_sec, 2),
            "elapsed_sec": round(elapsed, 2),
            "total_time_sec": round(elapsed + run.penalty_sec, 2),
            "question": run.public_question(),
        }

    # サドンデス（ライフ1・1回誤答で即終了）
    if correct:
        run.streak += 1
        run.question_index += 1
        run.current_question = build_question_payload(None)
        return {
            "correct": True,
            "finished": False,
            "mode": run.mode,
            "prev_waits": expected,
            "question_index": run.question_index,
            "total_questions": None,
            "streak": run.streak,
            "elapsed_sec": round(elapsed, 2),
            "question": run.public_question(),
        }

    run.finished = True
    total_time = round(elapsed, 2)
    entry = {
        "entry_id": secrets.token_hex(6),
        "player_id": run.player_id,
        "name": run.name,
        "char": run.char,
        "streak": run.streak,
        "time_sec": total_time,
        "date": datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d"),
    }
    rank, updated, ranking = _record_ranking_entry("sudden_death", entry)
    SOLO_RUNS.pop(run.run_id, None)
    return {
        "correct": False,
        "finished": True,
        "mode": run.mode,
        "waits": expected,
        "streak": run.streak,
        "time_sec": total_time,
        "rank": rank,
        "updated": updated,
        "ranking": ranking,
    }


@app.get("/api/solo/ranking")
def solo_ranking(
    mode: Literal["time_attack_5", "sudden_death"] = "time_attack_5",
    player_id: str = "",
):
    with RANKING_LOCK:
        data = _load_rankings_unlocked()
    entries = list(data.get(mode, []))
    payload = {"mode": mode, "entries": entries}
    pid = (player_id or "").strip()
    if pid:
        unlock_info = _compute_unlock_status(pid, data)
        payload["rank"] = _get_player_rank(entries, pid)
        payload.update(unlock_info)
    return payload


@app.post("/api/rooms/private")
def create_private_room(req: CreatePrivateRoomRequest):
    target_score = max(1, min(20, int(req.target_score)))
    room_id = _generate_room_id(PRIVATE_ROOMS, length=6)
    PRIVATE_ROOMS[room_id] = BattleRoom(
        room_id=room_id,
        mode="private",
        target_score=target_score,
    )
    return {"room_id": room_id, "mode": "private", "target_score": target_score}


@app.get("/api/rooms/public")
def list_public_rooms():
    rooms = []
    for rid, room in PUBLIC_ROOMS.items():
        if room.phase == "lobby" and len(room.players) < len(PLAYER_SLOTS):
            rooms.append({
                "room_id": rid,
                "players": len(room.players),
                "max_players": len(PLAYER_SLOTS),
                "target_score": room.target_score,
                "phase": room.phase,
            })
    return {"rooms": rooms}


@app.post("/api/rooms/public/join")
def join_or_create_public_room():
    for rid, room in PUBLIC_ROOMS.items():
        if room.phase == "lobby" and len(room.players) < len(PLAYER_SLOTS):
            return {"room_id": rid, "mode": "public", "created": False}
    room_id = _generate_room_id(PUBLIC_ROOMS, length=6)
    PUBLIC_ROOMS[room_id] = BattleRoom(
        room_id=room_id,
        mode="public",
        target_score=DEFAULT_TARGET_SCORE,
    )
    return {"room_id": room_id, "mode": "public", "created": True}


async def _remove_player_from_room(
    rooms: dict[str, BattleRoom],
    room: BattleRoom,
    room_id: str,
    pid: str,
    websocket: WebSocket,
    voluntary: bool,
):
    if room.players.get(pid) is not websocket:
        return

    room.players.pop(pid, None)
    room.scores.pop(pid, None)
    if pid in room.failed:
        room.failed.remove(pid)

    if not room.players:
        if room.timer_task and not room.timer_task.done():
            room.timer_task.cancel()
        room.round_token += 1
        rooms.pop(room_id, None)
        return

    reason = "退出しました" if voluntary else "切断しました"

    if room.phase == "countdown" and room.mode == "public" and len(room.players) < len(PLAYER_SLOTS):
        if room.timer_task and not room.timer_task.done():
            room.timer_task.cancel()
        room.round_token += 1
        room.phase_deadline_ms = 0.0
        room.phase = "lobby"
        room.buzzer = None
        room.preview_selected = []
        room.message = f"{pid} が{reason}。3人揃うのを待っています…"
        await room.broadcast()
        return

    if room.mode == "private" and room.phase not in ("lobby", "gameover"):
        if room.timer_task and not room.timer_task.done():
            room.timer_task.cancel()
        room.round_token += 1
        room.phase_deadline_ms = 0.0
        room.phase = "lobby"
        room.buzzer = None
        room.preview_selected = []
        room.message = f"{pid} が{reason}。再入室を待っています。"
        await room.broadcast()
        return

    if room.buzzer == pid:
        rem = room.question_remaining_sec
        room.buzzer = None
        room.preview_selected = []
        if room.phase in ("cutin", "answering"):
            room.phase = "question"
            room.message = f"{pid} が{reason}。早押しを再開します！"
            room._schedule_timer(rem, room._on_question_timeout)
        else:
            room.message = f"{pid} が{reason}。"
    elif room.pending_winner == pid:
        room.pending_winner = None
        room.message = f"{pid} が{reason}。"
    else:
        room.message = f"{pid} が{reason}。"

    await room.broadcast()


async def _run_room_ws(
    websocket: WebSocket,
    rooms: dict[str, BattleRoom],
    room_id: str,
    mode: str,
):
    room = rooms.get(room_id)
    if room is None:
        await websocket.accept()
        await websocket.send_json({
            "type": "error",
            "message": "部屋が存在しないか、すでに終了しています。",
        })
        await websocket.close()
        return

    await websocket.accept()

    async with room.lock:
        active = [pid for pid in PLAYER_SLOTS if pid in room.players]
        if len(active) >= len(PLAYER_SLOTS):
            await websocket.send_json({"type": "error", "message": "この部屋は満員です（3人まで）。"})
            await websocket.close()
            return
        pid = next(slot for slot in PLAYER_SLOTS if slot not in room.players)
        room.players[pid] = websocket
        room.scores.setdefault(pid, 0)
        is_host = pid == "P1"

    await websocket.send_json({
        "type": "welcome",
        "player": pid,
        "is_host": is_host,
        "room_id": room_id,
        "mode": mode,
    })

    async with room.lock:
        await room.broadcast()
        if mode == "public" and room.phase == "lobby" and len(room.players) == len(PLAYER_SLOTS):
            room.scores = {k: 0 for k in room.players}
            await room.start_countdown(
                f"3人揃いました！{int(PUBLIC_AUTO_START_COUNTDOWN)}秒後に自動スタートします！",
                reroll_suit=True,
                duration=PUBLIC_AUTO_START_COUNTDOWN,
            )

    left_voluntarily = False
    try:
        while True:
            data = await websocket.receive_json()
            action = data.get("type")

            async with room.lock:
                if action == "leave":
                    left_voluntarily = True
                    await _remove_player_from_room(rooms, room, room_id, pid, websocket, voluntary=True)
                    break
                if action == "start_game" and pid == "P1" and mode != "public":
                    if room.phase in ("lobby", "gameover"):
                        room.scores = {k: 0 for k in room.players}
                        msg = "ゲーム開始！" if room.phase == "lobby" else "再戦スタート！"
                        await room.start_countdown(msg, reroll_suit=room.phase == "gameover", duration=COUNTDOWN_DURATION)
                elif action == "next_round" and pid == "P1" and mode != "public":
                    if room.phase == "result":
                        if room.timer_task and not room.timer_task.done():
                            room.timer_task.cancel()
                        await room.advance_from_result()
                elif action == "buzz":
                    await room.handle_buzz(pid)
                elif action == "select_preview":
                    await room.handle_preview(pid, data.get("selected", []))
                elif action == "answer":
                    await room.handle_answer(pid, data.get("selected", []))
    except WebSocketDisconnect:
        if not left_voluntarily:
            async with room.lock:
                await _remove_player_from_room(rooms, room, room_id, pid, websocket, voluntary=False)
    finally:
        try:
            await websocket.close()
        except Exception:
            pass


@app.websocket("/ws/public/{room_id}")
async def ws_public(websocket: WebSocket, room_id: str):
    await _run_room_ws(websocket, PUBLIC_ROOMS, room_id.upper(), "public")


@app.websocket("/ws/private/{room_id}")
async def ws_private(websocket: WebSocket, room_id: str):
    await _run_room_ws(websocket, PRIVATE_ROOMS, room_id.upper(), "private")
