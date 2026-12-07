import json
import os
import shutil
import time
from typing import Any, Dict, List, Optional


DEFAULT_DATA_DIR = os.getenv("DATA_DIR", "/tmp/sanskari_mcq_all_data")


class BotStorage:
    def __init__(self, data_dir: str = DEFAULT_DATA_DIR):
        self.data_dir = data_dir
        os.makedirs(self.data_dir, exist_ok=True)
        self.state_file = os.path.join(self.data_dir, "bot_state.json")
        self.state: Dict[str, Any] = self._load_initial_state()
        self.cleanup_temp_files(max_age_seconds=0)

    def _default_state(self) -> Dict[str, Any]:
        env_owner = os.getenv("OWNER_ID", "").strip()
        owners: List[int] = []
        if env_owner.isdigit():
            owners.append(int(env_owner))

        env_admins = os.getenv("ADMIN_IDS", "").strip()
        admins: List[int] = list(owners)
        for token in env_admins.split(","):
            t = token.strip()
            if t.isdigit() and int(t) not in admins:
                admins.append(int(t))

        return {
            "owners": owners,
            "admins": admins,
            "known_chats": [],
            "default_delay": 3.0,
            "quiz_delay": 3.0,
            "livequiz_delay": 3.0,
            "test_delay": 2.0,
            "timer_seconds": 15,
            "shuffle": False,
            "neg_marking": 0.0,
            "target_chats": {},
            "save_channels": {},
            "saved_folders": {},
            "welcome_msgs": {},
            "chat_members": {},
            "schedules": [],
            "result_times": {},
            "leaderboard": {},
            "user_scores": {},
            "wrong_questions": {},
            "points_per_correct": 10.0,
            "speed_bonus_max": 5.0,
            "auto_result": True,
            "bookmarks": {},
            "user_streaks": {},
            "chat_stats": {},
        }

    def _load_initial_state(self) -> Dict[str, Any]:
        base = self._default_state()
        if os.path.exists(self.state_file):
            try:
                with open(self.state_file, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    for k, v in loaded.items():
                        base[k] = v
                    for oid in self._default_state().get("owners", []):
                        if oid not in base["owners"]:
                            base["owners"].append(oid)
                    for aid in self._default_state().get("admins", []):
                        if aid not in base["admins"]:
                            base["admins"].append(aid)
            except Exception:
                pass
        return base

    def _trim_state_for_free_tier(self) -> None:
        lb = self.state.get("leaderboard", {})
        if isinstance(lb, dict) and len(lb) > 200:
            ranked = sorted(
                lb.items(),
                key=lambda kv: float(kv[1].get("score", 0)),
                reverse=True,
            )[:200]
            self.state["leaderboard"] = dict(ranked)

        us = self.state.get("user_scores", {})
        if isinstance(us, dict) and len(us) > 200:
            keys = list(us.keys())[-200:]
            self.state["user_scores"] = {k: us[k] for k in keys}

        wq = self.state.get("wrong_questions", {})
        if isinstance(wq, dict):
            for k in list(wq.keys()):
                if isinstance(wq[k], list) and len(wq[k]) > 80:
                    wq[k] = wq[k][-80:]
            if len(wq) > 200:
                for k_drop in list(wq.keys())[:-200]:
                    wq.pop(k_drop, None)

        scheds = self.state.get("schedules", [])
        if isinstance(scheds, list) and len(scheds) > 80:
            self.state["schedules"] = scheds[-80:]

        k_chats = self.state.get("known_chats", [])
        if isinstance(k_chats, list) and len(k_chats) > 300:
            self.state["known_chats"] = k_chats[-300:]

    def save(self) -> None:
        try:
            self._trim_state_for_free_tier()
            os.makedirs(self.data_dir, exist_ok=True)
            tmp_path = f"{self.state_file}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(self.state, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp_path, self.state_file)
        except Exception:
            pass

    def cleanup_temp_files(self, max_age_seconds: int = 60) -> int:
        removed = 0
        now = time.time()
        try:
            os.makedirs(self.data_dir, exist_ok=True)
            for name in os.listdir(self.data_dir):
                if name == "bot_state.json" or name.endswith(".tmp"):
                    continue
                full_path = os.path.join(self.data_dir, name)
                try:
                    age = now - os.path.getmtime(full_path)
                    if age >= max_age_seconds:
                        if os.path.isdir(full_path):
                            shutil.rmtree(full_path, ignore_errors=True)
                        else:
                            os.remove(full_path)
                        removed += 1
                except Exception:
                    pass
        except Exception:
            pass
        return removed

    def track_chat(self, chat_id: int) -> None:
        if not chat_id:
            return
        k_chats = self.state.setdefault("known_chats", [])
        cid = int(chat_id)
        if cid not in k_chats:
            k_chats.append(cid)
            if len(k_chats) > 300:
                self.state["known_chats"] = k_chats[-300:]
            self.save()

    def get_known_chats(self) -> List[int]:
        out: List[int] = []
        for x in self.state.get("known_chats", []):
            try:
                out.append(int(x))
            except Exception:
                pass
        for oid in self.state.get("owners", []):
            if int(oid) not in out:
                out.append(int(oid))
        for aid in self.state.get("admins", []):
            if int(aid) not in out:
                out.append(int(aid))
        for _, cid in (self.state.get("target_chats") or {}).items():
            try:
                if int(cid) not in out:
                    out.append(int(cid))
            except Exception:
                pass
        return out

    def track_member(
        self, chat_id: int, user_id: int, full_name: str, username: Optional[str] = None
    ) -> None:
        if not chat_id or not user_id or int(user_id) <= 0:
            return
        c_key = str(chat_id)
        u_key = str(user_id)
        members_map = self.state.setdefault("chat_members", {}).setdefault(c_key, {})
        prev = members_map.get(u_key, {})
        new_name = (full_name or prev.get("name") or f"User {user_id}").strip()[:80]
        new_uname = username.lstrip("@") if username else prev.get("username")
        if prev.get("name") != new_name or prev.get("username") != new_uname:
            members_map[u_key] = {
                "id": int(user_id),
                "name": new_name,
                "username": new_uname,
            }
            if len(members_map) > 200:
                keys = list(members_map.keys())
                for k_drop in keys[:-200]:
                    members_map.pop(k_drop, None)
            self.save()

    def get_chat_members(self, chat_id: int) -> List[Dict[str, Any]]:
        c_key = str(chat_id)
        members_map = self.state.get("chat_members", {}).get(c_key, {})
        return list(members_map.values())

    def is_owner(self, user_id: Optional[int]) -> bool:
        if not user_id:
            return False
        return int(user_id) in self.state.get("owners", [])

    def is_admin(self, user_id: Optional[int]) -> bool:
        if not user_id:
            return False
        uid = int(user_id)
        return uid in self.state.get("owners", []) or uid in self.state.get("admins", [])

    def add_admin(self, user_id: int) -> None:
        admins = self.state.setdefault("admins", [])
        if int(user_id) not in admins:
            admins.append(int(user_id))
            self.save()

    def remove_admin(self, user_id: int) -> bool:
        admins = self.state.setdefault("admins", [])
        if int(user_id) in admins:
            admins.remove(int(user_id))
            self.save()
            return True
        return False

    def record_answer(
        self,
        user_id: int,
        user_name: str,
        question_item: Dict[str, Any],
        is_correct: bool,
        neg_marking: float = 0.0,
    ) -> None:
        uid_str = str(user_id)
        us = self.state.setdefault("user_scores", {}).setdefault(
            uid_str,
            {
                "name": user_name or f"User {user_id}",
                "score": 0.0,
                "correct": 0,
                "wrong": 0,
                "total": 0,
            },
        )
        us["name"] = user_name or us.get("name") or f"User {user_id}"
        us["total"] = int(us.get("total", 0)) + 1
        if is_correct:
            us["correct"] = int(us.get("correct", 0)) + 1
            us["score"] = round(float(us.get("score", 0.0)) + 1.0, 2)
        else:
            us["wrong"] = int(us.get("wrong", 0)) + 1
            us["score"] = round(float(us.get("score", 0.0)) - float(neg_marking or 0.0), 2)
            wq_list = self.state.setdefault("wrong_questions", {}).setdefault(uid_str, [])
            wq_list.append(question_item)
            if len(wq_list) > 80:
                self.state["wrong_questions"][uid_str] = wq_list[-80:]

        lb = self.state.setdefault("leaderboard", {})
        lb[uid_str] = {
            "name": us["name"],
            "score": us["score"],
            "correct": us["correct"],
            "wrong": us["wrong"],
        }
        self.save()
