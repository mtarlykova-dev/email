#!/usr/bin/env python3
"""Забирает из amoCRM смены этапов сделок для вкладок «цепочка → воронка» (config.json → crm_tabs).

Берём события «этап сделки изменён» (lead_status_changed) в воронке каждой вкладки на её целевые
этапы и на этапы SQL («Offer consideration» и всё после него по порядку этапов в воронке) — и email контактов этих сделок.
Ещё для каждого, кто кликнул в письмах цепочки на сайт/ЛК или на Telegram (data/touch.json), ищем контакт
по email и его сделки в воронке вкладки с текущим этапом — для MQL (сделка на этапе до SQL).
Сопоставление с кликами Sendsay делает build.py; в отчёт попадают только агрегаты.
data/amo.json содержит адреса — он в .gitignore и в репозиторий не попадает.

Переменные окружения:
  AMO_TOKEN — долгосрочный токен закрытой интеграции amoCRM (секрет GitHub)
Запуск:  python scripts/fetch_amo.py [--debug]
"""
import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(__file__))
from common import ROOT, load_config  # noqa: E402

AMO_FILE = ROOT / "data" / "amo.json"
MSK = dt.timezone(dt.timedelta(hours=3))


class AmoError(RuntimeError):
    pass


def get(base, token, path, params=None, debug=False):
    url = f"{base}{path}" + ("?" + urllib.parse.urlencode(params, doseq=True) if params else "")
    for attempt in range(5):
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                time.sleep(0.2)  # лимит amo — 7 запросов в секунду
                if resp.status == 204:
                    return {}
                data = json.loads(resp.read().decode("utf-8") or "{}")
                if debug:
                    print(f"[debug] {path} -> {json.dumps(data, ensure_ascii=False)[:800]}", file=sys.stderr)
                return data
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise AmoError("amo отклонил токен (401). Проверьте секрет AMO_TOKEN: токен мог истечь или интеграцию отключили.")
            if e.code in (429, 500, 502, 503, 504) and attempt < 4:
                time.sleep(3 * (attempt + 1))
                continue
            raise AmoError(f"HTTP {e.code} на {path}: {e.read()[:300]!r}")
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt < 4:
                time.sleep(10 * (attempt + 1))
                continue
            raise AmoError(f"Нет связи с amo: {e}")
    raise AmoError("amo не ответил")


def chunks(xs, n):
    for i in range(0, len(xs), n):
        yield xs[i:i + n]


def main():
    debug = "--debug" in sys.argv
    token = os.environ.get("AMO_TOKEN", "").strip()
    if not token:
        sys.exit("Нет AMO_TOKEN — вкладка «Welcome CardsPro → CRP» будет без данных amo.")
    cfg = load_config()
    base = f"https://{cfg['amo']['subdomain']}.amocrm.ru"
    tabs = {k: v for k, v in cfg.get("crm_tabs", {}).items() if not k.startswith("_")}
    days = int(cfg.get("conversions", {}).get("days", 90)) + 2
    since = dt.datetime.now(MSK) - dt.timedelta(days=days)

    sql_match = [m.lower() for m in cfg.get("sql_stage_match", ["offer consideration"])]
    events, pipelines = [], {}
    for key, tab in tabs.items():
        pid = int(tab["pipeline_id"])
        targets = {int(k): v for k, v in tab["statuses"].items()}
        # Проверяем, что этапы с такими ID есть в воронке и называются так же.
        pipe = get(base, token, f"/api/v4/leads/pipelines/{pid}", debug=debug)
        sts = pipe.get("_embedded", {}).get("statuses", [])
        real = {st["id"]: st["name"] for st in sts}
        # Граница SQL: этап из config (sql_from_status) или первый по порядку, чьё название содержит sql_stage_match.
        order = sorted(sts, key=lambda st: (st.get("sort", 0), st["id"]))
        sql_from = int(tab["sql_from_status"]) if str(tab.get("sql_from_status", "")).isdigit() else next(
            (st["id"] for st in order if any(m in (st.get("name") or "").lower() for m in sql_match)), None)
        print(f"Воронка {tab.get('pipeline_name', pid)}, этапы: " + " → ".join(f"{st['name']} ({st['id']})" for st in order))
        sql_ids = []
        if sql_from is None or sql_from not in real:
            print(f"::warning::В воронке {tab.get('pipeline_name', pid)} не нашла этап начала SQL (sql_stage_match: {sql_match}) — MQL/SQL не посчитаются. "
                  f"Укажите ID этапа в config.json → crm_tabs.{key}.sql_from_status")
        else:
            srt = next(st.get("sort", 0) for st in sts if st["id"] == sql_from)
            sql_ids = [st["id"] for st in order if st.get("sort", 0) >= srt and st["id"] != 143]
            print(f"SQL с этапа «{real[sql_from]}»: " + ", ".join(real[i] for i in sql_ids))
        pipelines[str(pid)] = {"statuses": [[st["id"], st["name"]] for st in order], "sql_from": sql_from if sql_ids else None,
                               "sql": sql_ids}
        watch = list(dict.fromkeys(list(targets) + sql_ids))
        for sid, name in targets.items():
            if sid not in real:
                print(f"::warning::В воронке {pid} нет этапа {sid} ({name}) — проверьте config.json → crm_tabs.{key}.statuses")
            elif real[sid].strip().lower() != name.strip().lower():
                print(f"Воронка {pid}, этап {sid}: в config «{name}», в amo «{real[sid]}»")
        params = {"filter[type]": "lead_status_changed", "filter[created_at][from]": int(since.timestamp()), "limit": 100}
        for i, sid in enumerate(watch):
            params[f"filter[value_after][leads_statuses][{i}][pipeline_id]"] = pid
            params[f"filter[value_after][leads_statuses][{i}][status_id]"] = sid
        page, n0 = 1, len(events)
        while True:
            data = get(base, token, "/api/v4/events", dict(params, page=page), debug)
            batch = data.get("_embedded", {}).get("events", [])
            for e in batch:
                after = (e.get("value_after") or [{}])[0].get("lead_status") or {}
                if int(after.get("pipeline_id") or 0) == pid and int(after.get("id") or 0) in watch:
                    events.append((int(e["entity_id"]), int(e["created_at"]), int(after["id"]), pid))
            if not batch or not data.get("_links", {}).get("next"):
                break
            page += 1
        print(f"amo, воронка {tab.get('pipeline_name', pid)}: смен этапа на целевые и SQL с {since.date()}: {len(events) - n0}")

    # Кликнувшие в письмах цепочек вкладок: контакт по email -> сделки в воронках вкладок с текущим этапом.
    touch_path = ROOT / "data" / "touch.json"
    touch = json.load(open(touch_path, encoding="utf-8")) if touch_path.exists() else {}
    merges = {s: str(c["merge_into"]) for s, c in cfg.get("scenarios", {}).items() if c.get("merge_into")}
    seqs = {str(t.get("scenario")) for t in tabs.values()}
    issues = {iid for iid, v in (touch.get("issues") or {}).items() if merges.get(str(v[0]), str(v[0])) in seqs}
    who = sorted({c[0] for c in touch.get("click", []) if c[1] in issues and len(c) > 3 and c[3] in ("site", "tg")})
    pids = {int(t["pipeline_id"]) for t in tabs.values()}
    people, cl_leads = {}, {}
    for email in who:
        data = get(base, token, "/api/v4/contacts", {"query": email, "with": "leads", "limit": 50}, debug)
        for c in data.get("_embedded", {}).get("contacts", []):
            if email in {"".join(str(v.get("value") or "").split()).lower() for f in c.get("custom_fields_values") or []
                         if f.get("field_code") == "EMAIL" for v in f.get("values") or []}:
                cl_leads.setdefault(email, set()).update(int(x["id"]) for x in c.get("_embedded", {}).get("leads", []))
    lead_state = {}
    for ch in chunks(sorted({x for v in cl_leads.values() for x in v}), 250):
        data = get(base, token, "/api/v4/leads", {"filter[id][]": ch, "limit": 250}, debug)
        for ld in data.get("_embedded", {}).get("leads", []):
            if int(ld["pipeline_id"]) in pids:
                lead_state[int(ld["id"])] = [int(ld["id"]), int(ld["pipeline_id"]), int(ld["status_id"])]
    for email in who:
        people[email] = [lead_state[x] for x in sorted(cl_leads.get(email, ())) if x in lead_state]
    print(f"Кликнувших в цепочках вкладок: {len(who)}, нашлись в amo: {len(cl_leads)}, со сделкой в воронках: {sum(1 for v in people.values() if v)}")

    lead_ids = sorted({e[0] for e in events})
    lead_contacts = {}
    for ch in chunks(lead_ids, 250):
        data = get(base, token, "/api/v4/leads", {"filter[id][]": ch, "with": "contacts", "limit": 250}, debug)
        for ld in data.get("_embedded", {}).get("leads", []):
            lead_contacts[ld["id"]] = [c["id"] for c in ld.get("_embedded", {}).get("contacts", [])]
    contact_ids = sorted({c for cs in lead_contacts.values() for c in cs})
    emails = {}
    for ch in chunks(contact_ids, 250):
        data = get(base, token, "/api/v4/contacts", {"filter[id][]": ch, "limit": 250}, debug)
        for c in data.get("_embedded", {}).get("contacts", []):
            vals = []
            for f in c.get("custom_fields_values") or []:
                if f.get("field_code") == "EMAIL":
                    vals += [str(v.get("value") or "").strip().lower() for v in f.get("values") or []]
            emails[c["id"]] = [v for v in vals if "@" in v]

    out, no_email = [], 0
    for lead, ts, sid, pid in sorted(events, key=lambda x: x[1]):
        addrs = sorted({a for c in lead_contacts.get(lead, []) for a in emails.get(c, [])})
        if not addrs:
            no_email += 1
        t = dt.datetime.fromtimestamp(ts, MSK).strftime("%Y-%m-%d %H:%M")
        for a in addrs:
            out.append([a, t, sid, lead, pid])
    AMO_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(AMO_FILE, "w", encoding="utf-8") as f:
        json.dump({"generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                   "since": since.date().isoformat(), "events": out,
                   "pipelines": pipelines, "people": people}, f, ensure_ascii=False, separators=(",", ":"))
    print(f"amo всего: смен этапа {len(events)}, сделок {len(lead_ids)}, без email у контакта: {no_email}")


if __name__ == "__main__":
    try:
        main()
    except AmoError as e:
        sys.exit(f"Ошибка amo: {e}")
