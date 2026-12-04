"""User-authorized responder selection for CyberSAM's own private conversation."""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import TYPE_CHECKING

from fastapi import HTTPException

from .project_memory import verified_owner

if TYPE_CHECKING:
    from .desktop_agents import DesktopAgent


def private_entry(config, msg):
    return msg.is_direct and msg.platform in {"desktop", "feishu"} and verified_owner(config, msg)


@dataclass(frozen=True)
class Assignment:
    item: DesktopAgent
    prompt: str
    scope: str = ""  # turn, task, clear, or clarify


# Preserve offsets so removing the user's instruction never rewrites quoted content.
QUOTES = re.compile(r'```[\s\S]*?(?:```|$)|`[^`\n]*(?:`|$)|「[^」]*(?:」|$)|『[^』]*(?:』|$)|“[^”]*(?:”|$)|'
                    r'‘[^’]*(?:’|$)|"[^"\n]*(?:"|$)|\'[^\'\n]*(?:\'|$)|(?m:^[ \t]*>[^\n]*)')
CLAUSE = r"(?:^|[，,。；;！!\n])[ \t]*"
TASK = r"(?:这个任务|这项任务|该任务|本任务|这件事)(?:后续|以后|之后|接下来|接着)?(?:都|全部|一直)?"
HANDOFF = r"(?:交给|转给|派给|委托给|委托|指派给|交由|由|让|使用|用)"
ACTIONS = r"(?:处理|分析|解释|解答|回答|回复|检查|核对|生成|整理|撰写|写|审核|负责|执行|完成|做|看)"
NO_TARGET = re.compile(r"^(?:请|帮我|请帮我)?(?:找|选|换)(?:个|一个)(?:模型|助手|智能体|Agent)(?:来|去)?(?:做|回答|处理|执行).*", re.I)
QUESTION_FRAME = re.compile(r"(?:请问|我想知道|我想了解|你觉得|请解释|哪种情况|能否说明|例如|比如|假设|如果)[^。！？!?\n]*$")
META_QUESTION = re.compile(r"^(?:什么(?:比较好|更好|合适|好)|的|得)|"
                           r"(?:是(?:什么|怎样的)体验|有什么(?:好处|优势|区别|特点|风险)|"
                           r"(?:会不会|是否)(?:更好|合适)|[好行]不好|合适吗|怎么样|有什么用|如何评价)")
RETRACT = re.compile(r"(?:^|[，,。；;！!\n])\s*(?:(?:哦?不|算了|等等)[，, ]*)?"
                     r"(?:算了|不用了|取消(?:指派|派单|委托)?|(?:请)?(?:先别|不要|不用|别|不必)(?:再)?"
                     r"(?:让|叫|交给|转给|派给|委托|使用|用|派单|转交|指派|分发|委托)|别(?:做|发))")
SEPARATE_QUESTION = re.compile(r"什么是|为什么|是什么|有什么区别|有何不同|如何理解|怎么理解|[？?]\s*$")
RETURN = re.compile(r"^(?:请)?(?:把(?:这个任务|任务|这件事))?(?:交回|还给|换回|切回)\s*(?:内置\s*)?(?:CyberSAM|SAM)\s*[。！!]?\s*$", re.I)


def private_assignment(settings, text):
    from .desktop_agents import choose_agent, normalized

    builtin = next(agent for agent in settings.agents if agent.kind == "loop")
    body = text.strip()
    masked = QUOTES.sub(lambda m: " " * len(m[0]), body)
    if RETURN.fullmatch(masked.strip()):
        return Assignment(builtin, "", "clear")
    agents = {normalized(s): a for a in settings.agents for s in (a.name, a.alias)}
    names = "|".join(map(re.escape, sorted(agents, key=len, reverse=True)))
    # Match only imperative clauses. Asking about the agent, quoting an assignment,
    # and negating it leave the choice with SAM.
    prefix = re.match(r"^(?:[@＠]|/agent\s+)", body)
    directive = re.compile(
        CLAUSE + rf"(?:(?P<task>{TASK})|(?:这条|本条|这次|这轮|本轮))?\s*"
        rf"(?:请|麻烦)?\s*(?P<verb>{HANDOFF})?\s*[@＠]?(?P<name>{names})"
        rf"(?:\s*(?:来|去))?\s*(?P<action>{ACTIONS})?", re.I)
    matches = []
    for match in directive.finditer(masked):
        tail = masked[match.end():]
        clause_tail = re.split(r"[，,。；;！!\n：:]", tail, maxsplit=1)[0].strip()
        if QUESTION_FRAME.search(masked[:match.start()]):
            continue
        polite = bool(re.search(r"(?:请|麻烦|这条|本条|这次|这轮|本轮)", match[0]))
        if (not polite or match["action"] in {"回复", "回答"}) and META_QUESTION.search(clause_tail):
            continue
        if tail.lstrip().startswith(("吗", "么", "能否", "是否", "？", "?", "是什么", "是指", "的", "得")):
            continue
        if not match["action"] and (not match["verb"] or not re.match(r"^\s*(?:$|[，,。！!：:\n])", tail)):
            continue
        if not re.search(r"(?:请|麻烦|这条|本条|这次|这轮|本轮|这个任务|该任务|本任务|这项任务|这件事)", match[0]) and not match["verb"]:
            continue
        matches.append(match)
    if prefix:
        item, prompt, _ = choose_agent(settings, body)
        if matches:
            raise HTTPException(422, "一条消息只能明确指派一个 Agent。")
        return Assignment(item, prompt, "turn")
    if len(matches) > 1:
        raise HTTPException(422, "一条消息只能明确指派一个 Agent。")
    if matches:
        match = matches[0]
        item = agents[normalized(match["name"])]
        if RETRACT.search(masked[match.end():]):
            return Assignment(builtin, body, "turn")
        end = match.start("action") if match["action"] and match["action"] not in {"回复", "回答", "负责"} else match.end()
        prompt = (body[:match.start()] + " " + body[end:]).strip(" \t\n，,：:。；;！？!?")
        if match["task"]:
            return Assignment(item, prompt, "task")
        return Assignment(item, prompt, "turn")
    if re.match(CLAUSE + rf"(?:请)?(?:不要|不用|不必|不许|别|禁止|先别)\s*(?:再|把这条)?\s*(?:{HANDOFF})?\s*[@＠]?(?:{names})(?=\s*(?:{ACTIONS}|来|[，,。！!：:\n]|$))", masked, re.I):
        return Assignment(builtin, body, "turn")
    if NO_TARGET.match(masked.strip()):
        return Assignment(builtin, "希望交给哪位 Agent？请告诉我它的名称。", "clarify")
    # An explicitly requested but absent target should never become a SAM turn.
    unknown = re.search(CLAUSE + rf"(?:{TASK}|这条|本条)?\s*(?:请(?:交给|转给|让|指派给)?|交给|转给|让|指派给)\s*"
                 rf"[@＠]?(?P<name>[a-zA-Z][a-zA-Z0-9_.-]*|[\w-]{{1,30}}(?:助手|智能体))\s*(?:来)?(?:{ACTIONS}|$)", masked, re.I)
    if unknown and normalized(unknown["name"]) not in agents:
        raise HTTPException(422, "找不到指定 Agent，请检查设置中的名称或点名标识。")
    return Assignment(builtin, body)


class TaskDelegations:
    """Only an explicit private task instruction populates this table, never an observed responder."""
    def __init__(self, store):
        self.store = store
        with store.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS sam_private_task_delegations(
                task TEXT, visibility TEXT, agent TEXT NOT NULL, source TEXT NOT NULL,
                PRIMARY KEY(task, visibility))""")

    def for_task(self, selected):
        if not selected or not selected.title:
            return ""
        with self.store.connect() as db:
            row = db.execute("SELECT agent FROM sam_private_task_delegations WHERE task=? AND visibility=?",
                             (selected.task, selected.visibility)).fetchone()
        return row[0] if row else ""

    def set(self, selected, agent, source):
        if selected and selected.title:
            with self.store.connect() as db:
                if agent:
                    db.execute("INSERT OR REPLACE INTO sam_private_task_delegations VALUES(?,?,?,?)",
                               (selected.task, selected.visibility, agent, source))
                else:
                    db.execute("DELETE FROM sam_private_task_delegations WHERE task=? AND visibility=?",
                               (selected.task, selected.visibility))
