#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
خط سير المصنع — the factory line.

Seven stations, one clock per item, a 15-minute guard, and a blocked list that
never empties itself.

    intake -> triage -> dispatch -> execute -> check -> deliver
                            ^            |        |
                            |            +- rework +- (3 attempts) -> blocked
                            +--- waiting on an executor that is not wired yet

Every number a run prints is measured from its source: item counts from
state.json, commit count from git, the run id from the runner environment.
Nothing is typed by hand.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

STAGES = ["intake", "triage", "dispatch", "execute", "check", "rework", "deliver"]
STAGE_TIMEOUT_MIN = 15          # الحارس: بند قعد أكتر من كده في محطة يتحرّك
MAX_ATTEMPTS = 3                # بعد ٣ محاولات → موقوف
EXECUTOR_WAIT_LIMIT_MIN = 360   # خدمة من غير منفّذ: ٦ ساعات وبعدها موقوف
HISTORY_KEEP = 20

# فرز البند من عنوانه. أول قاعدة تطابق بتاخد البند.
KIND_RULES = [
    ("audit",     ["خط المصنع", "تدقيق", "audit", "فحص الخط"]),
    ("gate",      ["هوك", "commit-msg", "حارس", "بوابة", "gate", "hook"]),
    ("migration", ["ميجريشن", "migration", "سكيمة", "schema"]),
    ("test",      ["تست", "اختبار", "test"]),
    ("report",    ["ترويسة", "تقرير", "قايمة", "register", "header", "report"]),
    ("screen",    ["شاشة", "واجهة", "screen", "ui"]),
]


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(t: dt.datetime) -> str:
    return t.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def age_min(entered_at: str, now: dt.datetime) -> float:
    return (now - parse(entered_at)).total_seconds() / 60.0


def load(path: Path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def save(path: Path, data) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(
        json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )


# --------------------------------------------------------------------------
# stations
# --------------------------------------------------------------------------

def classify(title: str) -> str | None:
    low = title.lower()
    for kind, words in KIND_RULES:
        for w in words:
            if w in low:
                return kind
    return None


def route(item: dict, services: list[dict]) -> dict | None:
    """التوزيع بالاسم: كلمة البند بتغلب، وبعدها النوع."""
    title = item.get("title", "").lower()
    for svc in services:
        for w in svc.get("words", []):
            if w.lower() in title:
                return svc
    kind = item.get("kind", "")
    for svc in services:
        if kind in svc.get("kinds", []):
            return svc
    return None


class Line:
    def __init__(self, state, services, keys, evidence_dir: Path, run: dict):
        self.state = state
        self.services = services
        self.keys = keys
        self.evidence_dir = evidence_dir
        self.run = run
        self.now = utcnow()
        self.moved = 0
        self.caught = 0
        self.notes: list[str] = []

    # -- helpers ---------------------------------------------------------
    def move(self, item: dict, stage: str, why: str) -> None:
        item["history"].append(
            {"at": iso(self.now), "from": item["stage"], "to": stage, "why": why,
             "run": self.run["number"]}
        )
        item["history"] = item["history"][-HISTORY_KEEP:]
        item["stage"] = stage
        item["entered_at"] = iso(self.now)
        if stage not in ("blocked", "done"):
            item["reason"] = None
        self.moved += 1

    def block(self, item: dict, why: str) -> None:
        item["reason"] = why
        item["blocked_at"] = iso(self.now)
        self.move(item, "blocked", why)
        self.notes.append(f"موقوف: {item['id']} — {why}")

    def service_of(self, sid: str) -> dict | None:
        for svc in self.services:
            if svc["id"] == sid:
                return svc
        return None

    # -- one station step ------------------------------------------------
    def step(self, item: dict) -> bool:
        stage = item["stage"]

        if stage == "intake":
            self.move(item, "triage", "استلام")
            return True

        if stage == "triage":
            kind = item.get("kind") or classify(item["title"])
            if not kind:
                self.block(item, "الفرز: نوع البند مش معروف — محتاج تصنيف بالاسم")
                return False
            item["kind"] = kind
            self.move(item, "dispatch", f"فرز: {kind}")
            return True

        if stage == "dispatch":
            svc = self.service_of(item.get("service") or "")
            if svc is None:
                svc = route(item, self.services)
                if svc is None:
                    self.block(item, f"التوزيع: مفيش خدمة بتاخد النوع {item.get('kind')}")
                    return False
                item["service"] = svc["id"]
            if svc.get("executor") is None:
                waited = age_min(item["entered_at"], self.now)
                if waited > EXECUTOR_WAIT_LIMIT_MIN:
                    self.block(item, f"التوزيع: خدمة {svc['id']} من غير منفّذ بعد {int(waited)} دقيقة")
                else:
                    item["reason"] = f"مستني منفّذ الخدمة {svc['id']} (المرحلة ٢)"
                return False
            self.move(item, "execute", f"توزيع: {svc['id']}")
            return True

        if stage == "execute":
            svc = self.service_of(item.get("service") or "")
            if svc is None or svc.get("executor") is None:
                self.move(item, "dispatch", "الخدمة اتشالت أو منفّذها مش موصول")
                return True
            ok, ev = self.run_job(svc, item)
            if ok:
                item["evidence"] = ev
                self.move(item, "check", f"تنفيذ: {svc['id']}")
                return True
            item["attempts"] = int(item.get("attempts", 0)) + 1
            item["reason"] = ev.get("error", "التنفيذ فشل")
            if item["attempts"] >= MAX_ATTEMPTS:
                self.block(item, f"التنفيذ فشل {item['attempts']} مرات: {item['reason']}")
                return False
            self.move(item, "rework", f"إرجاع: {item['reason']}")
            return True

        if stage == "check":
            ok, why = self.check_evidence(item)
            if ok:
                self.move(item, "deliver", "الفحص أخضر")
                return True
            item["attempts"] = int(item.get("attempts", 0)) + 1
            item["reason"] = why
            if item["attempts"] >= MAX_ATTEMPTS:
                self.block(item, f"الفحص رفض {item['attempts']} مرات: {why}")
                return False
            self.move(item, "rework", f"إرجاع من الفحص: {why}")
            return True

        if stage == "rework":
            if int(item.get("attempts", 0)) >= MAX_ATTEMPTS:
                self.block(item, f"إرجاع {item['attempts']} مرات — محتاج قرار")
                return False
            self.move(item, "execute", "محاولة تانية")
            return True

        if stage == "deliver":
            item["delivered_at"] = iso(self.now)
            item["evidence"]["delivered_run"] = self.run["number"]
            self.move(item, "done", "تسليم")
            return True

        return False

    # -- the 15-minute guard --------------------------------------------
    def guard(self, item: dict) -> bool:
        """Returns True when the guard acted (and the item must not also step)."""
        if item["stage"] in ("blocked", "done"):
            return False
        waited = age_min(item["entered_at"], self.now)
        if waited <= STAGE_TIMEOUT_MIN:
            return False

        stage = item["stage"]

        if stage in ("intake", "triage"):
            return False  # المحطة نفسها بتقدّمه في نفس الرن

        if stage == "dispatch":
            svc = self.service_of(item.get("service") or "")
            if svc is not None and svc.get("executor") is None:
                if waited > EXECUTOR_WAIT_LIMIT_MIN:
                    self.block(item, f"التوزيع: خدمة {svc['id']} من غير منفّذ بعد {int(waited)} دقيقة")
                    return True
                return False  # الانتظار مكتوب بسبب ومسجّل في النبض
            return False

        if stage == "execute":
            svc = self.service_of(item.get("service") or "")
            if svc is None or svc.get("executor") is None:
                self.move(item, "dispatch", "الحارس: المنفّذ مش موصول")
                return True
            item["attempts"] = int(item.get("attempts", 0)) + 1
            item["reason"] = f"المحطة ماعملتش حاجة في {int(waited)} دقيقة"
            if item["attempts"] >= MAX_ATTEMPTS:
                self.block(item, f"التنفيذ ساكت {item['attempts']} مرات")
            else:
                self.move(item, "rework", item["reason"])
            return True

        if stage == "check":
            item["attempts"] = int(item.get("attempts", 0)) + 1
            item["reason"] = f"الفحص ماردّش في {int(waited)} دقيقة"
            if item["attempts"] >= MAX_ATTEMPTS:
                self.block(item, f"الفحص ساكت {item['attempts']} مرات")
            else:
                self.move(item, "rework", item["reason"])
            return True

        if stage == "rework":
            self.move(item, "execute", "الحارس: الإرجاع قعد كتير")
            return True

        if stage == "deliver":
            self.move(item, "done", "الحارس: التسليم قعد كتير — يتقفل")
            return True

        return False

    # -- jobs ------------------------------------------------------------
    def run_job(self, svc: dict, item: dict) -> tuple[bool, dict]:
        executor = svc.get("executor")
        if executor == "audit":
            return self.job_audit(item)
        return False, {"error": f"منفّذ غير معروف: {executor}"}

    def job_audit(self, item: dict) -> tuple[bool, dict]:
        """تدقيق خط المصنع نفسه: كل خدمة ليها شغلانة، ومفيش مفتاح مركون."""
        checks = []

        def check(name, ok, detail):
            checks.append({"check": name, "ok": bool(ok), "detail": detail})

        ids = [s.get("id") for s in self.services]
        check("services_have_ids", all(ids) and len(set(ids)) == len(ids),
              f"{len(ids)} خدمة، {len(set(ids))} معرّف فريد")
        check("services_have_jobs", all(s.get("job") for s in self.services),
              f"{sum(1 for s in self.services if s.get('job'))} خدمة ليها شغلانة بالاسم")
        check("every_service_routed",
              all(s.get("kinds") or s.get("words") for s in self.services),
              f"{sum(1 for s in self.services if s.get('kinds') or s.get('words'))} خدمة ليها قاعدة توزيع بالاسم")
        active = {i.get("service") for i in self.state["items"] if i.get("service")}
        idle = [s["id"] for s in self.services if s["id"] not in active]
        check("idle_services_listed", len(idle) + len(active) == len(self.services),
              f"{len(active)} خدمة عليها شغل، {len(idle)} مركونة ومكتوبة بالاسم: {', '.join(idle) if idle else 'مفيش'}")
        unused_keys = [k["name"] for k in self.keys if not k.get("used_by")]
        check("no_unused_key", not unused_keys,
              f"{len(self.keys)} مفتاح، {len(unused_keys)} مش مستخدم")
        check("items_have_clock",
              all(i.get("stage") and i.get("entered_at") for i in self.state["items"]),
              f"{len(self.state['items'])} بند لكل واحد محطة وساعة")
        blocked_without_reason = [i["id"] for i in self.state["items"]
                                  if i["stage"] == "blocked" and not i.get("reason")]
        check("blocked_has_reason", not blocked_without_reason,
              f"{len(blocked_without_reason)} موقوف من غير سبب")

        ok = all(c["ok"] for c in checks)
        out = {
            "job": "audit.run",
            "ok": ok,
            "run": self.run,
            "at": iso(self.now),
            "item": item["id"],
            "checks": checks,
            "counts": {
                "services": len(self.services),
                "active_services": len(active),
                "idle_services": idle,
                "keys": len(self.keys),
                "items": len(self.state["items"]),
            },
        }
        self.evidence_dir.mkdir(parents=True, exist_ok=True)
        path = self.evidence_dir / f"audit-{self.run['number']}.json"
        path.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        return ok, {"path": str(path.relative_to(self.evidence_dir.parent.parent)),
                    "ok": ok, "checks": len(checks)}

    def check_evidence(self, item: dict) -> tuple[bool, str]:
        rel = (item.get("evidence") or {}).get("path")
        if not rel:
            return False, "مفيش ملف دليل"
        path = Path(rel)
        if not path.exists():
            return False, f"ملف الدليل مش موجود: {rel}"
        try:
            ev = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            return False, f"الدليل مش JSON صالح: {exc}"
        if not ev.get("ok"):
            return False, "الدليل نفسه بيقول إنه أحمر"
        if not ev.get("checks"):
            return False, "الدليل مفيهوش أي فحص"
        failed = [c for c in ev["checks"] if not c.get("ok")]
        if failed:
            return False, f"{len(failed)} فحص أحمر: {failed[0]['check']}"
        return True, "أخضر"


# --------------------------------------------------------------------------
# intake + counters
# --------------------------------------------------------------------------

def ingest_inbox(state: dict, inbox: Path, now: dt.datetime) -> int:
    added = 0
    if not inbox.exists():
        return 0
    known = {i["id"] for i in state["items"]}
    for f in sorted(inbox.glob("*.json")):
        try:
            raw = json.loads(f.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        iid = raw.get("id") or f.stem
        if iid in known:
            continue
        state["items"].append({
            "id": iid,
            "title": raw.get("title", iid),
            "kind": raw.get("kind"),
            "stage": "intake",
            "entered_at": iso(now),
            "attempts": 0,
            "service": raw.get("service"),
            "reason": None,
            "history": [],
            "evidence": {},
            "source": raw.get("source", "inbox"),
        })
        known.add(iid)
        added += 1
    return added


def git_commits() -> int | None:
    try:
        out = subprocess.run(["git", "rev-list", "--count", "HEAD"],
                             capture_output=True, text=True, timeout=20)
        return int(out.stdout.strip()) if out.returncode == 0 else None
    except Exception:  # noqa: BLE001
        return None


def counters(state: dict) -> dict:
    items = state["items"]
    by_stage: dict[str, int] = {}
    for i in items:
        by_stage[i["stage"]] = by_stage.get(i["stage"], 0) + 1
    oldest = 0
    now = utcnow()
    for i in items:
        if i["stage"] not in ("done", "blocked"):
            oldest = max(oldest, int(age_min(i["entered_at"], now)))
    return {
        "items": len(items),
        "by_stage": by_stage,
        "blocked": by_stage.get("blocked", 0),
        "done": by_stage.get("done", 0),
        "open": len([i for i in items if i["stage"] not in ("done", "blocked")]),
        "oldest_station_minutes": oldest,
        "repo_commits": git_commits(),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--state", default="factory/state.json")
    ap.add_argument("--services", default="factory/services.json")
    ap.add_argument("--keys", default="factory/keys.json")
    ap.add_argument("--inbox", default="factory/inbox")
    ap.add_argument("--evidence", default="factory/evidence")
    ap.add_argument("--run-number", default=os.environ.get("RUN_NUMBER", "0"))
    ap.add_argument("--run-id", default=os.environ.get("RUN_ID", "local"))
    ap.add_argument("--actor", default=os.environ.get("ACTOR", "local"))
    args = ap.parse_args()

    state = load(Path(args.state))
    services = load(Path(args.services))["services"]
    keys = load(Path(args.keys))["keys"]

    run = {"number": args.run_number, "id": args.run_id, "actor": args.actor}
    line = Line(state, services, keys, Path(args.evidence), run)

    added = ingest_inbox(state, Path(args.inbox), line.now)

    for item in state["items"]:
        if line.guard(item):
            line.caught += 1
            continue
        for _ in range(8):
            if not line.step(item):
                break

    state["run_count"] = int(state.get("run_count", 0)) + 1
    state["last_run"] = {"number": args.run_number, "id": args.run_id,
                         "at": iso(line.now), "actor": args.actor}
    c = counters(state)
    c["moved_this_run"] = line.moved
    c["caught_by_guard"] = line.caught
    c["added_from_inbox"] = added
    c["services"] = len(services)
    c["services_active"] = len({i.get("service") for i in state["items"] if i.get("service")})
    c["keys"] = len(keys)
    c["keys_unused"] = len([k for k in keys if not k.get("used_by")])
    c["state_sha256"] = hashlib.sha256(
        json.dumps(state["items"], ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:12]
    state["counters"] = c

    save(Path(args.state), state)

    blocked = [i for i in state["items"] if i["stage"] == "blocked"]
    pulse = (f"الخط: {c['items']} بند · {c['open']} شغال · {c['blocked']} موقوف · "
             f"{c['done']} خلص · أطول قعدة {c['oldest_station_minutes']}د · رن #{args.run_number}")

    print(pulse)
    print(json.dumps(c, ensure_ascii=False))
    if blocked:
        print("\nقايمة الموقوف:")
        for i in blocked:
            print(f"  - {i['id']}: {i['reason']} (محاولات {i['attempts']})")
    for n in line.notes:
        print("  " + n)

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(f"### {pulse}\n\n")
            fh.write("| counter | value |\n|---|---|\n")
            for k, v in c.items():
                fh.write(f"| {k} | {v} |\n")
            fh.write("\n**قايمة الموقوف**\n\n")
            if blocked:
                fh.write("| بند | السبب | محاولات |\n|---|---|---|\n")
                for i in blocked:
                    fh.write(f"| {i['id']} | {i['reason']} | {i['attempts']} |\n")
            else:
                fh.write("مفيش.\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
