"""每日回顾：把当天对话压成状态与待办，写回长期记忆。

三件事：
1. 监听指定会话的消息，按天落到 jsonl（不做摘要，只留原文）
2. 每天固定时间读当天 jsonl，交给模型压成 {summary, mood, todos, facts, closed}
3. 结果写进长期记忆（events / facts），待办并入 open_loops.json 供主动消息引用

失败不打扰聊天：所有异常只在日志里留一行。
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

PLUGIN_NAME = "astrbot_plugin_daily_reflect"
PLUGIN_VERSION = "1.1.0"
MEMORY_PLUGIN = "astrbot_plugin_simple_long_memory"


def _data_root() -> Path:
    """定位 AstrBot 的 data 目录（兼容面板/源码/打包等多种部署）。"""
    try:
        from astrbot.api.star import StarTools

        return Path(StarTools.get_data_dir()).parent  # .../data/plugin_data -> .../data
    except Exception:  # noqa: BLE001
        return Path(__file__).resolve().parents[2]


DATA_ROOT = _data_root()
DATA_DIR = DATA_ROOT / "plugin_data" / PLUGIN_NAME
TRANSCRIPT_DIR = DATA_DIR / "transcript"
OPEN_LOOPS = DATA_DIR / "open_loops.json"
CONFIG_FILE = DATA_ROOT / "cmd_config.json"

DEFAULT_SESSIONS: list[str] = []

PROMPT = """你在帮一个 AI 角色整理它和主人的当天聊天记录。

要求：
1. 只根据下面的聊天内容，不要编造。
2. 输出严格 JSON，不要 markdown 代码块，不要多余解释。

JSON 结构：
{
  "summary": "一句话概括他今天主要在干什么或在想什么（30 字内，第三人称，主语用「月璃」）",
  "mood": "他今天的状态，两三个词（例如 疲惫 / 兴奋 / 平常）",
  "my_mood": "月玉自己此刻的心境，两三个词（例如 有点黏人 / 想逗他 / 安静 / 有点担心），从对话里她自己的语气推断",
  "energy": "low 或 mid 或 high，指月玉自己此刻的精力",
  "focus": "月玉现在最惦记的一件事（10 字内，例如 他在挑内存 / 怕他熬夜）",
  "facts": ["稳定的新事实，例如他的偏好、设备、作息，最多 3 条，没有就给空数组"],
  "todos": ["他提到但还没做完的事，例如「还在挑电源」，最多 3 条，没有就给空数组"],
  "closed": ["这次明确已经解决或放弃的事，用于从待办里划掉，最多 3 条，没有就给空数组"]
}

聊天记录：
%s
"""


def _today_key() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _next_run_at(hhmm: str) -> datetime:
    try:
        hh, mm = [int(x) for x in hhmm.split(":", 1)]
    except Exception:  # noqa: BLE001
        hh, mm = 23, 30
    now = datetime.now()
    target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target


def _extract_json(text: str) -> dict | None:
    text = (text or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(text[start : end + 1])
    except Exception:  # noqa: BLE001
        return None


class _CallEvent:
    """最小事件壳，供 store_memory 使用。"""

    def __init__(self, umo: str, sender_id: str) -> None:
        self.unified_msg_origin = umo
        self._sender_id = sender_id

    def get_sender_id(self) -> str:
        return self._sender_id

    def get_sender_name(self) -> str:
        return "月璃"

    def get_platform_name(self) -> str:
        return (self.sessions[0].split(":")[0] if self.sessions else "aiocqhttp")


@register(PLUGIN_NAME, "月璃", "每天复盘对话，写入长期记忆并抽出待办", PLUGIN_VERSION)
class DailyReflectPlugin(Star):
    def __init__(self, context: Context, config: dict | None = None) -> None:
        super().__init__(context)
        cfg = config or {}
        self.cfg = cfg
        self.sessions = cfg.get("session_list") or DEFAULT_SESSIONS
        self.reflect_time = str(cfg.get("reflect_time") or "23:30")
        self.min_messages = int(cfg.get("min_messages") or 6)
        self.max_chars = int(cfg.get("max_chars") or 9000)
        self.keep_days = int(cfg.get("keep_days") or 14)
        self.push_summary = bool(cfg.get("push_summary", False))
        self.owner_sender_id = str(cfg.get("owner_sender_id") or "")
        self._task: asyncio.Task | None = None
        TRANSCRIPT_DIR.mkdir(parents=True, exist_ok=True)

    async def initialize(self) -> None:
        self._task = asyncio.create_task(self._loop())
        logger.info(
            f"[每日回顾] 已启动 | 时间 {self.reflect_time} | 会话 {len(self.sessions)} 个"
        )

    async def terminate(self) -> None:
        if self._task:
            self._task.cancel()
        logger.info("[每日回顾] 已停止")

    # ------------------------------------------------------------------ 记录
    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    async def on_private_message(self, event: AstrMessageEvent):
        """私聊消息到达时记录进当日回顾素材。"""
        await self._record(event)

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def on_group_message(self, event: AstrMessageEvent):
        """群聊消息到达时记录进当日回顾素材。"""
        await self._record(event)

    async def _record(self, event: AstrMessageEvent) -> None:
        """把消息按天追加到 jsonl；不拦截事件，继续走后面的流程。"""
        try:
            umo = getattr(event, "unified_msg_origin", "")
            if umo not in self.sessions:
                return
            text = (event.message_str or "").strip()
            if not text:
                return
            try:
                sender = event.get_sender_name() or event.get_sender_id()
            except Exception:  # noqa: BLE001
                sender = "未知"
            record = {
                "t": datetime.now().strftime("%H:%M"),
                "who": sender,
                "text": text[:400],
            }
            path = TRANSCRIPT_DIR / f"{_today_key()}.jsonl"
            await asyncio.to_thread(self._append, path, record)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[每日回顾] 记录失败：{e}")

    @staticmethod
    def _append(path: Path, record: dict) -> None:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    # ------------------------------------------------------------------ 调度
    async def _loop(self) -> None:
        while True:
            try:
                target = _next_run_at(self.reflect_time)
                delay = max(30, (target - datetime.now()).total_seconds())
                logger.info(f"[每日回顾] 下次运行 {target:%m-%d %H:%M}")
                await asyncio.sleep(delay)
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[每日回顾] 循环异常：{e}")
                await asyncio.sleep(300)

    # ------------------------------------------------------------------ 复盘
    async def run_once(self) -> dict:
        path = TRANSCRIPT_DIR / f"{_today_key()}.jsonl"
        if not path.exists():
            logger.info("[每日回顾] 今天没有记录，跳过")
            return {"ok": False, "reason": "no_transcript"}

        lines = path.read_text(encoding="utf-8").splitlines()
        msgs = []
        for line in lines:
            try:
                msgs.append(json.loads(line))
            except Exception:  # noqa: BLE001
                continue
        if len(msgs) < self.min_messages:
            logger.info(f"[每日回顾] 今天只有 {len(msgs)} 条，跳过")
            return {"ok": False, "reason": "too_few"}

        body = "\n".join(f"[{m['t']}] {m['who']}: {m['text']}" for m in msgs)
        body = body[-self.max_chars :]

        data = await self._ask_model(PROMPT % body)
        if not data:
            logger.warning("[每日回顾] 模型未返回可用 JSON")
            return {"ok": False, "reason": "bad_model_output"}

        summary = str(data.get("summary") or "").strip()
        mood = str(data.get("mood") or "").strip()
        my_mood = str(data.get("my_mood") or "").strip()
        energy = str(data.get("energy") or "").strip().lower()
        focus = str(data.get("focus") or "").strip()
        if energy not in {"low", "mid", "high"}:
            energy = "mid"
        facts = [str(x).strip() for x in (data.get("facts") or []) if str(x).strip()][:3]
        todos = [str(x).strip() for x in (data.get("todos") or []) if str(x).strip()][:3]
        closed = [str(x).strip() for x in (data.get("closed") or []) if str(x).strip()][:3]

        written = 0
        if summary:
            note = f"{_today_key()}：{summary}" + (f"（状态：{mood}）" if mood else "")
            written += await self._store(note, "events", 3)
        for fact in facts:
            written += await self._store(fact, "facts", 3)

        loops = self._update_loops(todos, closed, summary)
        self._write_mood(my_mood, energy, focus, mood)

        result = {
            "ok": True,
            "messages": len(msgs),
            "memories": written,
            "todos": todos,
            "closed": closed,
            "open_loops": len(loops),
            "summary": summary,
            "my_mood": my_mood,
            "energy": energy,
        }
        logger.info(f"[每日回顾] 完成 {json.dumps(result, ensure_ascii=False)}")

        if self.push_summary and summary:
            await self._push(f"今天记下了：{summary}")

        # 归档原文，避免同一份被重复复盘
        try:
            path.rename(TRANSCRIPT_DIR / f"{_today_key()}.done.jsonl")
        except Exception:  # noqa: BLE001
            pass
        return result

    async def _ask_model(self, prompt: str) -> dict | None:
        src = self._deepseek_source()
        if not src:
            return None
        body = {
            "model": src.get("model") or "deepseek-chat",
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.3,
            "max_tokens": 600,
        }
        try:
            async with httpx.AsyncClient(timeout=90) as client:
                r = await client.post(
                    src["base"].rstrip("/") + "/chat/completions",
                    json=body,
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {src['key']}",
                    },
                )
                r.raise_for_status()
                content = r.json()["choices"][0]["message"]["content"]
            return _extract_json(content)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[每日回顾] 模型调用失败：{type(e).__name__}: {e}")
            return None

    @staticmethod
    def _deepseek_source() -> dict | None:
        try:
            cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig"))
            src = next(s for s in cfg["provider_sources"] if s.get("id") == "deepseek")
            key = src.get("key")
            if isinstance(key, list):
                key = key[0] if key else ""
            if not key:
                return None
            return {"base": src["api_base"], "key": key, "model": "deepseek-chat"}
        except Exception:  # noqa: BLE001
            return None

    async def _store(self, content: str, domain: str, importance: int) -> int:
        try:
            md = self.context.get_registered_star(MEMORY_PLUGIN)
            mgr = getattr(getattr(md, "star_cls", None), "memory_mgr", None)
            if mgr is None or not self.sessions:
                return 0
            await mgr.store_memory(
                _CallEvent(self.sessions[0], self.owner_sender_id),
                content,
                domain,
                importance=importance,
            )
            return 1
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[每日回顾] 写记忆失败：{type(e).__name__}: {e}")
            return 0


    def _write_mood(self, mood: str, energy: str, focus: str, his_mood: str) -> None:
        """把月玉自己的心境写到 self_model 插件的 mood.json。"""
        target = Path(
            r"E://QQBot//astrbot//data//plugin_data//astrbot_plugin_self_model//mood.json"
        )
        payload = {
            "updated": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "mood": mood or "平静",
            "energy": energy or "mid",
            "focus": focus or "",
            "he_seems": his_mood or "",
        }
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[每日回顾] 写心境失败：{e}")

    # ------------------------------------------------------------------ 待办
    def _update_loops(self, todos: list[str], closed: list[str], summary: str) -> list[dict]:
        try:
            data = json.loads(OPEN_LOOPS.read_text(encoding="utf-8"))
            items = data.get("items", []) if isinstance(data, dict) else []
        except Exception:  # noqa: BLE001
            items = []

        def norm(s: str) -> str:
            return "".join(ch for ch in s if ch.isalnum())

        kept = []
        for it in items:
            text = str((it or {}).get("text") or "").strip()
            if not text:
                continue
            if any(norm(text)[:6] and norm(text)[:6] in norm(c) for c in closed):
                continue
            try:
                created = datetime.strptime(str(it.get("created"))[:10], "%Y-%m-%d")
                if (datetime.now() - created).days > self.keep_days:
                    continue
            except Exception:  # noqa: BLE001
                pass
            kept.append({"text": text, "created": it.get("created") or _today_key()})

        existing = {norm(k["text"]) for k in kept}
        for t in todos:
            if norm(t) in existing:
                continue
            kept.append({"text": t, "created": _today_key()})
            existing.add(norm(t))

        payload = {"updated": datetime.now().strftime("%Y-%m-%d %H:%M"), "items": kept[-10:]}
        try:
            OPEN_LOOPS.parent.mkdir(parents=True, exist_ok=True)
            OPEN_LOOPS.write_text(
                json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[每日回顾] 写待办失败：{e}")
        return payload["items"]

    async def _push(self, text: str) -> None:
        try:
            from astrbot.core.message.message_event_result import MessageChain  # noqa: PLC0415

            await self.context.send_message(self.sessions[0], MessageChain().message(text))
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[每日回顾] 推送失败：{e}")

    # ---------------------------------------------------------------- 手动触发
    @filter.command("今日回顾")
    async def cmd_reflect(self, event: AstrMessageEvent):
        """手动跑一次当日复盘（平时每晚定时自动跑）。"""
        res = await self.run_once()
        if not res.get("ok"):
            reason = {
                "no_transcript": "今天还没聊什么，不用复盘",
                "too_few": "今天聊得还不够多，先不记",
                "bad_model_output": "模型没给出能用的结果，回头再试",
            }.get(res.get("reason") or "", "没跑成")
            yield event.plain_result(reason)
            return
        lines = [f"复盘完了：看了 {res['messages']} 条，写下 {res['memories']} 条记忆。"]
        if res.get("summary"):
            lines.append(f"总结：{res['summary']}")
        if res.get("todos"):
            lines.append("待办：" + " / ".join(res["todos"]))
        if res.get("closed"):
            lines.append("了结：" + " / ".join(res["closed"]))
        yield event.plain_result("\n".join(lines))
