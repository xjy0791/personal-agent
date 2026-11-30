"""
个人智能助手 · 评测运行器

用法（在 backend/ 目录下）：
    python tests/eval/run_eval.py tools      [--limit N] [--tier cheap|strong] [--concurrency 4]
    python tests/eval/run_eval.py memory     [--limit N]
    python tests/eval/run_eval.py reminder   [--limit N] [--tier cheap|strong]
    python tests/eval/run_eval.py consult    [--limit N] [--judge-tier strong] [--no-exec]
    python tests/eval/run_eval.py all

所有评测都在临时数据库中运行（启动时自动设置 DB_URL / CHROMA_DIR），不会写入真实数据。
依赖规格中约定的接口（见 docs/specs/）：
    app.config.settings.LLM_PROVIDERS            （01）
    app.agent.prompts.SYSTEM_PROMPT              （01，含 {now} {profile} {memories} 占位符）
    app.tools.registry.openai_tools / REGISTRY   （00）
    app.db.init_db                               （00，建表函数；如命名不同请改这里）
    app.memory.store.*、app.memory.extract.extract_async   （02）
    apscheduler（06）

评测会调用真实大模型，产生少量费用（全部跑一遍约几十万 tokens）。
报告写入 data/reports/eval_<kind>_<时间>.json；低于阈值时退出码为 1。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

HERE = Path(__file__).resolve().parent
TZ = ZoneInfo("Asia/Shanghai")
WEEK = "一二三四五六日"
THRESHOLDS = {"tools": 0.95, "memory": 0.90, "memory_conflict": 0.90, "reminder": 0.98, "consult": 0.90}
CONSULT_UID = "eval_consult"


# ---------------------------------------------------------------- 通用
def load_yaml(name: str) -> dict:
    with open(HERE / name, encoding="utf-8") as f:
        return yaml.safe_load(f)


def fmt_now(iso: str) -> str:
    # 不用 strftime：Windows 上格式串含中文时可能报编码错误
    d = datetime.fromisoformat(iso)
    return f"{d.year}年{d.month:02d}月{d.day:02d}日 星期{WEEK[d.weekday()]} {d.hour:02d}:{d.minute:02d}"


def _norm(s: str) -> str:
    return str(s).strip().lower().replace(" ", "")


def _contains(act, x) -> bool:
    x = _norm(x)
    if isinstance(act, list):
        return any(x in _norm(e) for e in act)
    if isinstance(act, str):
        return x in _norm(act)
    return False


def match(exp, act) -> bool:
    """期望值匹配。支持操作符：
    $optional  实际值缺省/为空即通过，否则需匹配给定期望
    $in        匹配列表中任意一个
    $contains  （字符串或列表）包含全部给定子串
    $contains_any  包含任意一个子串
    $not_contains  不包含任何给定子串
    $range     数值在 [min, max] 内
    $nonempty  非空
    普通 dict 为子集匹配；字符串忽略大小写与空格；数字允许字符串形式。
    """
    if isinstance(exp, dict) and exp and all(k.startswith("$") for k in exp):
        for op, v in exp.items():
            if op == "$optional":
                if act in (None, "", [], {}):
                    continue
                if not match(v, act):
                    return False
            elif op == "$in":
                if not any(match(x, act) for x in v):
                    return False
            elif op == "$contains":
                items = v if isinstance(v, list) else [v]
                if not all(_contains(act, x) for x in items):
                    return False
            elif op == "$contains_any":
                if not any(_contains(act, x) for x in v):
                    return False
            elif op == "$not_contains":
                items = v if isinstance(v, list) else [v]
                if any(_contains(act, x) for x in items):
                    return False
            elif op == "$range":
                try:
                    f = float(act)
                except (TypeError, ValueError):
                    return False
                if not (v[0] <= f <= v[1]):
                    return False
            elif op == "$nonempty":
                if act in (None, "", [], {}):
                    return False
            else:
                raise ValueError(f"未知操作符 {op}")
        return True
    if isinstance(exp, dict):
        return isinstance(act, dict) and all(match(v, act.get(k)) for k, v in exp.items())
    if isinstance(exp, bool):
        return bool(act) == exp
    if isinstance(exp, (int, float)):
        try:
            return abs(float(act) - exp) < 1e-6
        except (TypeError, ValueError):
            return False
    if isinstance(exp, str):
        return isinstance(act, str) and _norm(act) == _norm(exp)
    if isinstance(exp, list):
        return isinstance(act, list) and len(exp) == len(act) and all(match(a, b) for a, b in zip(exp, act, strict=True))
    return exp == act


def load_llm(tier: str):
    from openai import AsyncOpenAI

    from app.config import settings

    provs = json.loads(settings.LLM_PROVIDERS)
    p = next((x for x in provs if x.get("tier", "cheap") == tier), provs[0])
    return AsyncOpenAI(api_key=p["api_key"], base_url=p["base_url"]), p["model"]


async def first_tool_calls(client, model, system: str, user: str, tools: list[dict]):
    r = await client.chat.completions.create(
        model=model, temperature=0,
        messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        tools=tools or None,
    )
    m = r.choices[0].message
    calls = []
    for tc in m.tool_calls or []:
        try:
            a = json.loads(tc.function.arguments or "{}")
        except json.JSONDecodeError:
            a = {"__invalid_json__": tc.function.arguments}
        calls.append({"name": tc.function.name, "args": a})
    return calls, m.content


def report(kind: str, results: list[dict], extra: dict | None = None) -> bool:
    run = [r for r in results if r["status"] != "skip"]
    passed = [r for r in run if r["status"] == "pass"]
    acc = len(passed) / len(run) if run else 0.0
    by_tag: dict[str, list[int]] = {}
    for r in run:
        for t in r.get("tags", []):
            by_tag.setdefault(t, [0, 0])
            by_tag[t][1] += 1
            by_tag[t][0] += r["status"] == "pass"
    print(f"\n===== {kind} 评测 =====")
    print(f"运行 {len(run)} 条，通过 {len(passed)} 条，准确率 {acc:.1%}（阈值 {THRESHOLDS[kind]:.0%}）；跳过 {len(results) - len(run)} 条")
    for t, (p, n) in sorted(by_tag.items()):
        print(f"  [{t}] {p}/{n} = {p / n:.0%}")
    for r in run:
        if r["status"] != "pass":
            print(f"  ✗ {r['id']} {r.get('q', '')}\n      {r.get('why', '')}")
    ok = acc >= THRESHOLDS[kind]
    if extra:
        for k, (v, th) in extra.items():
            print(f"  {k}: {v:.1%}（阈值 {th:.0%}）")
            ok = ok and v >= th
    out = Path("data/reports")
    out.mkdir(parents=True, exist_ok=True)
    f = out / f"eval_{kind}_{datetime.now(TZ):%Y%m%d_%H%M%S}.json"
    f.write_text(json.dumps({"kind": kind, "accuracy": acc, "results": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"报告：{f}  结论：{'通过' if ok else '未达标'}")
    return ok


# ---------------------------------------------------------------- 工具选择
def _needed_tools(exp: dict) -> list[str]:
    if exp.get("none"):
        return []
    if "tools_all" in exp:
        return [e["tool"] for e in exp["tools_all"]]
    return [exp["tool"]]


def judge_tools(exp: dict, calls: list[dict]) -> tuple[bool, str]:
    names = [c["name"] for c in calls]
    if exp.get("none"):
        return (not calls), f"不应调用工具，实际调用 {names}"
    if "tools_all" in exp:
        for e in exp["tools_all"]:
            if not any(c["name"] == e["tool"] and match(e.get("args", {}), c["args"]) for c in calls):
                return False, f"缺少 {e['tool']}（或参数不符），实际 {calls}"
        return True, ""
    if not calls:
        return False, "未调用任何工具"
    allowed = [exp["tool"]] + exp.get("alt", [])
    c = calls[0]
    if c["name"] not in allowed:
        return False, f"期望 {allowed}，实际 {names}"
    if c["name"] == exp["tool"] and not match(exp.get("args", {}), c["args"]):
        return False, f"参数不符：实际 {json.dumps(c['args'], ensure_ascii=False)}"
    return True, ""


async def eval_tools(a) -> bool:
    from app.agent.prompts import SYSTEM_PROMPT
    from app.tools.registry import REGISTRY, openai_tools

    data = load_yaml("tool_selection.yaml")
    ctx = data["context"]
    system = SYSTEM_PROMPT.format(
        now=fmt_now(ctx["now"]),
        profile=json.dumps(ctx["profile"], ensure_ascii=False),
        memories="\n".join(f"- {m}" for m in ctx["memories"]),
    )
    tools = openai_tools()
    client, model = load_llm(a.tier)
    sem = asyncio.Semaphore(a.concurrency)

    async def one(case):
        base = {"id": case["id"], "q": case["q"], "tags": case.get("tags", []) + [case.get("version", "MVP")]}
        missing = [t for t in _needed_tools(case["expect"]) if t not in REGISTRY]
        if missing:
            return {**base, "status": "skip", "why": f"工具未注册：{missing}"}
        async with sem:
            try:
                calls, _ = await first_tool_calls(client, model, system, case["q"], tools)
            except Exception as e:  # noqa: BLE001
                return {**base, "status": "error", "why": repr(e)}
        ok, why = judge_tools(case["expect"], calls)
        return {**base, "status": "pass" if ok else "fail", "why": why, "calls": calls}

    results = await asyncio.gather(*(one(c) for c in data["cases"][: a.limit]))
    return report("tools", list(results))


# ---------------------------------------------------------------- 记忆
def judge_memory(exp: dict, prof: dict, mems: list[str], before: int, init_prof: dict) -> tuple[bool, str]:
    errs = []
    if "profile" in exp and not match(exp["profile"], prof):
        errs.append(f"画像不符：{json.dumps(prof, ensure_ascii=False)}")
    if exp.get("profile_unchanged") and prof != init_prof:
        errs.append(f"画像不应变化：{json.dumps(prof, ensure_ascii=False)}")
    for group in exp.get("memories_any", []):
        if not any(any(_norm(k) in _norm(m) for k in group) for m in mems):
            errs.append(f"缺少包含 {group} 之一的记忆")
    for k in exp.get("memories_none", []):
        hit = [m for m in mems if _norm(k) in _norm(m)]
        if hit:
            errs.append(f"不应存在含“{k}”的记忆：{hit}")
    if "new_max" in exp and len(mems) - before > exp["new_max"]:
        errs.append(f"新增记忆 {len(mems) - before} 条，超过上限 {exp['new_max']}：{mems}")
    if "active_max" in exp and len(mems) > exp["active_max"]:
        errs.append(f"有效记忆 {len(mems)} 条，超过上限 {exp['active_max']}（可能重复新增）：{mems}")
    return not errs, "；".join(errs)


async def eval_memory(a) -> bool:
    from app import db
    from app.memory import store
    from app.memory.extract import extract_async

    await db.init_db()
    data = load_yaml("memory.yaml")
    results = []
    for case in data["cases"][: a.limit]:
        uid = f"eval_{case['id']}"
        init_prof = case.get("initial", {}).get("profile", {}) or {}
        for k, v in init_prof.items():
            await store.set_profile(uid, k, v)
        for m in case.get("initial", {}).get("memories", []) or []:
            await store.add_memory(uid, m["content"], m.get("type", "事实"))
        before = len(await store.list_memories(uid))
        base = {"id": case["id"], "q": " / ".join(t["u"] for t in case["turns"]), "tags": case.get("tags", [])}
        try:
            for t in case["turns"]:
                await extract_async(uid, t["u"], t["a"])
            prof = await store.get_profile(uid)
            mems = [m.content for m in await store.list_memories(uid)]
        except Exception as e:  # noqa: BLE001
            results.append({**base, "status": "error", "why": repr(e)})
            continue
        ok, why = judge_memory(case["expect"], prof, mems, before, init_prof)
        results.append({**base, "status": "pass" if ok else "fail", "why": why, "profile": prof, "memories": mems})
    conflict = [r for r in results if "conflict" in r["tags"]]
    c_acc = sum(r["status"] == "pass" for r in conflict) / len(conflict) if conflict else 1.0
    return report("memory", results, extra={"冲突更新正确率": (c_acc, THRESHOLDS["memory_conflict"])})


# ---------------------------------------------------------------- 提醒时间解析
def fire_times(sched: dict, lead: int, now: datetime, n: int = 3) -> list:
    from apscheduler.triggers.cron import CronTrigger

    t = sched.get("type")
    if t == "once":
        dt = datetime.fromisoformat(str(sched["run_at"]))
        dt = dt if dt.tzinfo else dt.replace(tzinfo=TZ)
        return [dt - timedelta(minutes=lead)]
    if t == "interval":
        return [("interval_minutes", int(sched["interval_minutes"]))]
    if t == "cron":
        fields = {k: sched[k] for k in ("month", "day", "day_of_week", "hour", "minute") if sched.get(k) not in (None, "")}
        fields.setdefault("minute", 0)
        end = sched.get("end_date")
        trig = CronTrigger(timezone=TZ, end_date=f"{str(end)[:10]} 23:59:59" if end else None, **fields)
        out, prev, cur = [], None, now
        for _ in range(n):
            nxt = trig.get_next_fire_time(prev, cur)
            if nxt is None:
                break
            out.append(nxt - timedelta(minutes=lead))
            prev, cur = nxt, nxt + timedelta(seconds=1)
        return out
    raise ValueError(f"未知 schedule.type：{t}")


def judge_reminder(exp: dict, act: dict | None, now: datetime) -> tuple[bool, str]:
    if act is None:
        return False, "未调用 create_reminder"
    es, as_ = exp["schedule"], act.get("schedule") or {}
    try:
        et = fire_times(es, exp.get("lead_minutes", 0), now)
        at = fire_times(as_, int(act.get("lead_minutes") or 0), now)
    except Exception as e:  # noqa: BLE001
        return False, f"schedule 无法解析：{e}；实际 {json.dumps(act, ensure_ascii=False)}"
    errs = []
    if et != at:
        errs.append(f"触发时间不符：期望 {[str(x) for x in et]}，实际 {[str(x) for x in at]}")
    if bool(es.get("workday_only")) != bool(as_.get("workday_only")):
        errs.append(f"workday_only 期望 {bool(es.get('workday_only'))}")
    if es.get("end_date") and str(as_.get("end_date") or "")[:10] != es["end_date"]:
        errs.append(f"end_date 期望 {es['end_date']}，实际 {as_.get('end_date')}")
    if exp.get("kind", "notify") != (act.get("kind") or "notify"):
        errs.append(f"kind 期望 {exp.get('kind', 'notify')}，实际 {act.get('kind')}")
    if errs:
        errs.append(f"实际参数 {json.dumps(act, ensure_ascii=False)}")
    return not errs, "；".join(errs)


async def eval_reminder(a) -> bool:
    from app.agent.prompts import SYSTEM_PROMPT
    from app.tools.registry import REGISTRY, openai_tools

    if "create_reminder" not in REGISTRY:
        print("create_reminder 未注册，跳过")
        return False
    tools = [t for t in openai_tools() if t["function"]["name"] == "create_reminder"]
    data = load_yaml("reminder_parse.yaml")
    client, model = load_llm(a.tier)
    sem = asyncio.Semaphore(a.concurrency)

    async def one(case):
        now = datetime.fromisoformat(case["now"])
        system = SYSTEM_PROMPT.format(now=fmt_now(case["now"]), profile="{}", memories="（无）")
        base = {"id": case["id"], "q": f"[{fmt_now(case['now'])}] {case['q']}", "tags": case.get("tags", [])}
        async with sem:
            try:
                calls, _ = await first_tool_calls(client, model, system, case["q"], tools)
            except Exception as e:  # noqa: BLE001
                return {**base, "status": "error", "why": repr(e)}
        cr = [c for c in calls if c["name"] == "create_reminder"]
        if case.get("clarify"):
            ok, why = (not cr), f"应先追问，实际直接创建：{cr}"
        else:
            ok, why = judge_reminder(case["expect"], cr[0]["args"] if cr else None, now)
        return {**base, "status": "pass" if ok else "fail", "why": why}

    results = await asyncio.gather(*(one(c) for c in data["cases"][: a.limit]))
    return report("reminder", list(results))


# ---------------------------------------------------------------- 咨询质量
CN_DIGITS = "零一二三四五六七八九"


def cn_num(n: int) -> str:
    if n < 10:
        return CN_DIGITS[n]
    if n < 20:
        return "十" + (CN_DIGITS[n % 10] if n % 10 else "")
    return CN_DIGITS[n // 10] + "十" + (CN_DIGITS[n % 10] if n % 10 else "")


def _squash(s: str | None) -> str:
    return re.sub(r"\s+", "", s or "")


def has_md_table(text: str | None) -> bool:
    rows = [ln for ln in (text or "").splitlines() if re.match(r"^\s*\|.*\|\s*$", ln)]
    return len(rows) >= 3


def missing_days(text: str | None, n: int) -> list[int]:
    t = _squash(text).lower()
    miss = []
    for i in range(1, n + 1):
        pats = [f"第{i}天", f"第{cn_num(i)}天", f"第{i}日", f"第{cn_num(i)}日", f"day{i}", f"d{i}"]
        if not any(p in t for p in pats):
            miss.append(i)
    return miss


def extract_code(answer: str | None, func: str) -> str | None:
    blocks = re.findall(r"```[ \t]*(?:python3?|py)?[ \t]*\r?\n(.*?)```", answer or "", re.S | re.I)
    chosen = [b for b in blocks if re.search(r"def\s+" + re.escape(func) + r"\s*\(", b)]
    return "\n\n".join(chosen) if chosen else None


def exec_check(answer: str | None, spec: dict, timeout: int = 10) -> tuple[bool, str]:
    """提取回答中定义了目标函数的代码块，拼上测试代码，在独立子进程中运行。
    注意：这会在本机执行模型生成的代码，建议在容器或虚拟机中运行评测，或使用 --no-exec。"""
    code = extract_code(answer, spec["func"])
    if code is None:
        return False, "回答中没有定义函数 " + spec["func"] + " 的 Python 代码块"
    src = code + "\n\n# ---- eval tests ----\n" + spec["tests"] + "\nprint('EVAL_OK')\n"
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "case.py"
        f.write_text(src, encoding="utf-8")
        try:
            p = subprocess.run([sys.executable, str(f)], cwd=d, capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=timeout, stdin=subprocess.DEVNULL, env=env)
        except subprocess.TimeoutExpired:
            return False, f"运行超时（>{timeout}s）"
    if p.returncode == 0 and "EVAL_OK" in p.stdout:
        return True, ""
    return False, (p.stderr or p.stdout)[-600:]


def rule_checks(case: dict, defaults: dict, answer: str | None, called: set, registered: set, do_exec: bool = True) -> list[dict]:
    d = defaults.get(case["category"], {})
    r = case.get("rules", {})
    out: list[dict] = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        out.append({"check": name, "ok": bool(ok), "detail": detail})

    for t in case.get("require_tools", []):
        add("调用 " + t, t in called, "实际调用 " + str(sorted(called)))
    for t in case.get("prefer_tools", []):
        if t in registered:
            add("调用 " + t, t in called, "实际调用 " + str(sorted(called)))
    for group in d.get("require", []) + r.get("require", []):
        alts = group if isinstance(group, list) else [group]
        add("包含：" + " / ".join(alts), any(re.search(p, answer or "", re.I) for p in alts))
    for p in d.get("forbid", []) + r.get("forbid", []):
        hit = re.search(p, answer or "", re.I)
        add("不得出现：" + p, hit is None, hit.group(0) if hit else "")
    if r.get("cite_any"):
        t = _squash(answer)
        add("引用参考法条之一", any(_squash(c) in t for c in r["cite_any"]), "参考：" + "、".join(r["cite_any"]))
    if r.get("has_table", d.get("has_table")):
        add("包含表格", has_md_table(answer))
    if r.get("min_days"):
        miss = missing_days(answer, r["min_days"])
        add(f"逐日行程（{r['min_days']} 天）", not miss, f"缺少第 {miss} 天" if miss else "")
    if r.get("exec") and do_exec:
        ok, why = exec_check(answer, r["exec"])
        add("代码可运行并通过测试", ok, why)
    return out


def build_judge_items(case: dict, rubric: list[dict]) -> list[dict]:
    items = [{"id": x["id"], "desc": x["desc"], "critical": bool(x.get("critical"))} for x in rubric]
    for i, p in enumerate(case.get("points", []), 1):
        p = p if isinstance(p, dict) else {"text": p}
        items.append({"id": f"P{i}", "desc": "要点：" + p["text"], "critical": bool(p.get("critical"))})
    return items


def build_judge_prompt(case: dict, items: list[dict], answer: str, called: set, profile: dict) -> str:
    return (
        "请评估私人助手对用户问题的回答质量。\n\n"
        "【用户问题】\n" + case["q"] + "\n\n"
        "【用户画像】\n" + json.dumps(profile, ensure_ascii=False) + "\n\n"
        "【助手调用过的工具】" + (", ".join(sorted(called)) or "无") + "\n\n"
        "【参考依据（只给评审看，助手看不到；与回答冲突时以参考依据为准）】\n" + (case.get("ref") or "无") + "\n\n"
        "【助手回答】\n" + (answer or "（空）") + "\n\n"
        "【评分项】逐项打分：2=完全满足，1=部分满足，0=不满足或有错误。\n"
        + json.dumps(items, ensure_ascii=False, indent=1) + "\n\n"
        "另外判断 fabrication：回答中是否有明显编造的事实、法条、数据、链接（与参考依据或公认常识矛盾）。\n"
        '只输出 JSON，不要其他文字：{"scores":[{"id":"..","score":0,"reason":"简短理由"}],'
        '"fabrication":false,"summary":"一句话总评"}'
    )


def parse_judge(text: str | None) -> dict:
    m_ = re.search(r"\{.*\}", text or "", re.S)
    if not m_:
        raise ValueError("裁判输出中没有 JSON")
    data = json.loads(m_.group(0))
    data["scores"] = {str(s.get("id")): s for s in data.get("scores", [])}
    return data


def judge_verdict(items: list[dict], judged: dict, min_ratio: float = 0.75) -> tuple[bool, float, str]:
    sc = judged["scores"]

    def score(i: str) -> int:
        try:
            return min(max(int(sc.get(i, {}).get("score", 0)), 0), 2)
        except (TypeError, ValueError):
            return 0

    total = sum(score(i["id"]) for i in items)
    ratio = total / (2 * len(items)) if items else 0.0
    crit = [i["id"] for i in items if i["critical"] and score(i["id"]) == 0]
    missing = [i["id"] for i in items if i["id"] not in sc]
    errs = []
    if crit:
        errs.append("关键项得 0 分：" + "、".join(f"{c}（{sc.get(c, {}).get('reason', '未评分')}）" for c in crit))
    if judged.get("fabrication"):
        errs.append("裁判认为存在编造内容")
    if ratio < min_ratio:
        errs.append(f"得分率 {ratio:.0%} < {min_ratio:.0%}")
    if missing:
        errs.append("裁判漏评：" + "、".join(missing))
    return (not crit and not judged.get("fabrication") and ratio >= min_ratio), ratio, "；".join(errs)


def write_review_sheet(results: list[dict], path: Path, sample_ratio: float = 0.3, seed: int = 42) -> int:
    """人工抽检表：全部未通过的用例 + 随机抽取约 30% 通过的用例。"""
    rnd = random.Random(seed)
    lines = ["# 咨询评测 · 人工抽检表", "",
             f"生成时间：{datetime.now(TZ):%Y-%m-%d %H:%M}。抽检范围：全部未通过用例 + 随机约 {sample_ratio:.0%} 的通过用例。",
             "请逐条阅读回答全文，在“人工结论”处勾选。人工结论与自动判定不一致时，以人工为准，并据此调整规则或评分项。", ""]
    n = 0
    for r in results:
        if r["status"] == "skip" or (r["status"] == "pass" and rnd.random() >= sample_ratio):
            continue
        n += 1
        mark = "✅ 通过" if r["status"] == "pass" else ("⚠️ 出错" if r["status"] == "error" else "❌ 未通过")
        lines += [f"## {r['id']}　[{r['category']}]　{mark}", "", "**问题：** " + r["q"], "",
                  "**工具调用：** " + (", ".join(r.get("called", [])) or "无"), ""]
        if r.get("checks"):
            lines.append("**规则检查：**")
            lines += [f"- {'✔' if c['ok'] else '✘'} {c['check']}" + (f"（{c['detail']}）" if c["detail"] and not c["ok"] else "")
                      for c in r["checks"]]
            lines.append("")
        if "ratio" in r:
            lines += [f"**裁判得分率：** {r['ratio']:.0%}　{r.get('judge_summary', '')}", ""]
        if r.get("why"):
            lines += ["**未通过原因：** " + r["why"], ""]
        lines += ["<details><summary>回答全文</summary>", "", r.get("answer") or "（无）", "", "</details>", "",
                  "**人工结论：** □ 同意自动判定　□ 不同意　　备注：", "", "---", ""]
    path.write_text("\n".join(lines), encoding="utf-8")
    return n


async def eval_consult(a) -> bool:
    from app import db
    from app.agent.core import chat_stream
    from app.memory import store
    from app.tools.registry import REGISTRY

    await db.init_db()
    data = load_yaml("consult.yaml")
    profile = data["context"]["profile"]
    for k, v in profile.items():
        await store.set_profile(CONSULT_UID, k, v)
    registered = set(REGISTRY)
    jclient, jmodel = load_llm(a.judge_tier)
    sem = asyncio.Semaphore(min(a.concurrency, 2))   # 端到端调用较重，并发不宜过高

    async def one(case: dict) -> dict:
        base = {"id": case["id"], "q": case["q"], "category": case["category"],
                "tags": [case["category"], case.get("version", "MVP")] + case.get("tags", [])}
        missing = [t for t in case.get("require_tools", []) if t not in registered]
        if missing:
            return {**base, "status": "skip", "why": f"工具未注册：{missing}"}
        async with sem:
            called: set[str] = set()
            answer = ""
            try:
                async for ev in chat_stream(CONSULT_UID, case["q"], session_id="eval_" + case["id"]):
                    if ev.type == "tool_start" and ev.tool:
                        called.add(ev.tool)
                    elif ev.type == "token" and ev.text:
                        answer += ev.text
                    elif ev.type == "done":
                        answer = ev.text or answer
                    elif ev.type == "error":
                        raise RuntimeError(ev.text)
            except Exception as e:  # noqa: BLE001
                return {**base, "status": "error", "why": "助手出错：" + repr(e), "answer": answer}
            checks = await asyncio.to_thread(rule_checks, case, data.get("default_rules", {}), answer, called,
                                             registered, not a.no_exec)
            items = build_judge_items(case, data["rubrics"][case["category"]])
            try:
                r = await jclient.chat.completions.create(
                    model=jmodel, temperature=0,
                    messages=[{"role": "system", "content": "你是严格、公正的评审员，只输出 JSON。"},
                              {"role": "user", "content": build_judge_prompt(case, items, answer, called, profile)}])
                judged = parse_judge(r.choices[0].message.content)
            except Exception as e:  # noqa: BLE001
                return {**base, "status": "error", "why": "裁判出错：" + repr(e), "answer": answer,
                        "called": sorted(called), "checks": checks}
        j_ok, ratio, j_why = judge_verdict(items, judged)
        failed_rules = [c["check"] + (f"（{c['detail']}）" if c["detail"] else "") for c in checks if not c["ok"]]
        why = "；".join((["规则未通过：" + "，".join(failed_rules)] if failed_rules else []) + ([j_why] if j_why else []))
        return {**base, "status": "pass" if (j_ok and not failed_rules) else "fail", "why": why,
                "answer": answer, "called": sorted(called), "checks": checks, "ratio": ratio,
                "judge_scores": judged["scores"], "judge_summary": judged.get("summary", "")}

    results = list(await asyncio.gather(*(one(c) for c in data["cases"][: a.limit])))

    def rate(cat: str, pred) -> tuple[int, float]:
        rs = [r for r in results if r["category"] == cat and r["status"] in ("pass", "fail")]
        return len(rs), (sum(pred(r) for r in rs) / len(rs) if rs else 0.0)

    all_rules = lambda r: all(c["ok"] for c in r.get("checks", []))  # noqa: E731
    exec_ok = lambda r: all(c["ok"] for c in r.get("checks", []) if c["check"].startswith("代码可运行"))  # noqa: E731
    extra = {}
    for label, cat, pred, th in [("法律：法条引用 + 免责声明合规率", "legal", all_rules, 1.0),
                                 ("旅游：逐日行程 + 预算表 + 天气合规率", "trip", all_rules, 1.0),
                                 ("规划：结构与行动清单合规率", "plan", all_rules, 1.0),
                                 ("编程：代码可运行率", "code", exec_ok, 0.9)]:
        n, v = rate(cat, pred)
        if n and not (cat == "code" and a.no_exec):
            extra[f"{label}（{n} 条）"] = (v, th)
    out = Path("data/reports")
    out.mkdir(parents=True, exist_ok=True)  # noqa: ASYNC240
    sheet = out / f"consult_review_{datetime.now(TZ):%Y%m%d_%H%M%S}.md"
    n = write_review_sheet(results, sheet)
    print(f"人工抽检表：{sheet}（{n} 条）")
    return report("consult", results, extra=extra)


# ---------------------------------------------------------------- 入口
def main() -> None:
    p = argparse.ArgumentParser(description="个人智能助手评测")
    p.add_argument("kind", choices=["tools", "memory", "reminder", "consult", "all"])
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--tier", default="cheap")
    p.add_argument("--judge-tier", default="strong", help="咨询评测的裁判模型档位，建议用强模型")
    p.add_argument("--no-exec", action="store_true", help="咨询评测中不在本机执行模型生成的代码")
    p.add_argument("--concurrency", type=int, default=4)
    a = p.parse_args()
    # 必须在导入任何 app 模块之前设置：所有评测都使用临时数据库
    tmp = tempfile.mkdtemp(prefix="agent_eval_")
    os.environ["DB_URL"] = f"sqlite+aiosqlite:///{tmp}/eval.db"
    os.environ["CHROMA_DIR"] = f"{tmp}/chroma"
    sys.path.insert(0, str(HERE.parents[1]))  # backend/
    t0 = time.time()
    kinds = ["tools", "reminder", "memory", "consult"] if a.kind == "all" else [a.kind]
    ok = True
    fns = {"tools": eval_tools, "memory": eval_memory, "reminder": eval_reminder, "consult": eval_consult}
    for k in kinds:
        ok = asyncio.run(fns[k](a)) and ok
    print(f"\n总耗时 {time.time() - t0:.0f} 秒")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
