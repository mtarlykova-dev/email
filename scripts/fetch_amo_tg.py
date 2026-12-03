#!/usr/bin/env python3
"""Конверсии «клик на Telegram из письма → написал в Telegram Personal» из amoCRM (вкладка #tg).

Сценарий в amoCRM (ТЗ «конверсия из писем Sendsay в „написал в Telegram Personal“») при конверсии
ставит в сделке флаг «Email-конверсия» (config.json → tg_conv.flag_field_id) и заполняет поля
«Email-конверсия: ID письма / письмо и цепочка / ID выпуска / дата клика / дата сообщения».

Скрипт забирает:
  1) сделки с этим флагом — по событиям изменения поля за последние conversions.days дней,
     плюс флаги у сделок кликнувших (если событий нет, конверсия всё равно найдётся);
  2) для каждого, кто кликнул на Telegram в письме цепочки (data/touch.json), — есть ли контакт
     с этим email и в какой воронке его последняя сделка (CAP, CRP, техническая). Это знаменатель:
     сценарий amo тоже игнорирует клики без контакта или без сделки.

data/amo_tg.json содержит адреса — он в .gitignore; в отчёт build.py кладёт только агрегаты
и номера сделок.

Переменные окружения: AMO_TOKEN.
Запуск:  python scripts/fetch_amo_tg.py [--debug] [--touch data/touch.json]
"""
import datetime as dt
import json
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
from common import ROOT, load_config, skel  # noqa: E402
from fetch_amo import AmoError, chunks, get  # noqa: E402

OUT_FILE = ROOT / "data" / "amo_tg.json"
MSK = dt.timezone(dt.timedelta(hours=3))

# Поля сделки, которые заполняет сценарий (группа «Email Конверсии» в amo): ключ -> варианты названия.
# Сравниваются через skel(): регистр и русские/латинские буквы не важны. Из нескольких подходящих
# берётся поле с ID ближе всего к флагу (поля группы созданы вместе с ним).
FIELD_HINTS = {
    "letter_id": ["id письма"],
    "issue_id": ["id рассылки", "id выпуска"],
    "msg_at": ["дата email-конверс", "дата сообщения"],
    "click_at": ["дата клика"],
    "letter": ["письмо и цепочка"],
}
OPTIONAL = {"click_at", "letter"}  # в amo их нет — время клика берём из Sendsay


def ts_str(v):
    """Значение поля «дата и время» amo (unix) или строка -> «ГГГГ-ММ-ДД ЧЧ:ММ» по Москве."""
    if v in (None, ""):
        return ""
    try:
        return dt.datetime.fromtimestamp(int(float(v)), MSK).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        pass
    s = str(v).strip()
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M"):
        try:
            t = dt.datetime.strptime(s, fmt)
            if t.tzinfo:
                t = t.astimezone(MSK)
            return t.strftime("%Y-%m-%d %H:%M")
        except ValueError:
            continue
    return s[:16]


def field_vals(entity):
    out = {}
    for f in entity.get("custom_fields_values") or []:
        vals = [v.get("value") for v in f.get("values") or []]
        out[int(f["field_id"])] = vals[0] if len(vals) == 1 else vals
    return out


def emails_of(contact):
    res = []
    for f in contact.get("custom_fields_values") or []:
        if f.get("field_code") == "EMAIL":
            res += ["".join(str(v.get("value") or "").split()).lower() for v in f.get("values") or []]
    return [e for e in res if "@" in e]


def main():  # noqa: C901
    debug = "--debug" in sys.argv
    touch_path = ROOT / "data" / "touch.json"
    if "--touch" in sys.argv:
        touch_path = ROOT / sys.argv[sys.argv.index("--touch") + 1]
    token = os.environ.get("AMO_TOKEN", "").strip()
    if not token:
        sys.exit("Нет AMO_TOKEN — блок Telegram на вкладках CRP и CAP будет без данных amo.")
    cfg = load_config()
    tc = cfg.get("tg_conv") or {}
    base = f"https://{cfg['amo']['subdomain']}.amocrm.ru"
    flag_id = int(tc.get("flag_field_id", 1011137))
    days = int(cfg.get("conversions", {}).get("days", 90)) + 9  # + окно 7 дней и запас
    since = dt.datetime.now(MSK) - dt.timedelta(days=days)

    # --- Воронки: CAP, CRP из конфига + «техническая» по названию -------------------------------
    pipes = get(base, token, "/api/v4/leads/pipelines", debug=debug).get("_embedded", {}).get("pipelines", [])
    pipe_key, pipe_names, status_names = {}, {}, {}
    for key, p in (tc.get("pipelines") or {}).items():
        pipe_key[int(p["id"])] = key
    extra = [m.lower() for m in tc.get("extra_pipelines_match", ["техническ"])]
    for p in pipes:
        pid = int(p["id"])
        pipe_names[pid] = p.get("name", "")
        for st in p.get("_embedded", {}).get("statuses", []):
            status_names[f"{pid}:{st['id']}"] = st.get("name", "")
        if pid not in pipe_key and any(m in (p.get("name") or "").lower() for m in extra):
            pipe_key[pid] = "tech"
    for pid, key in pipe_key.items():
        if pid not in pipe_names:
            print(f"::warning::Воронки {pid} ({key}) нет в amo — проверьте config.json → tg_conv.pipelines")
    print("Воронки для поиска сделки: " + ", ".join(f"{pipe_names.get(p, p)} → {k}" for p, k in pipe_key.items()))

    # --- Поля сделки, которые заполняет сценарий --------------------------------------------------
    fields, page = {}, 1
    while True:
        data = get(base, token, "/api/v4/leads/custom_fields", {"page": page, "limit": 250}, debug)
        batch = data.get("_embedded", {}).get("custom_fields", [])
        for f in batch:
            fields[int(f["id"])] = f.get("name", "")
        if not batch or not data.get("_links", {}).get("next"):
            break
        page += 1
    near = {i: n for i, n in fields.items() if abs(i - flag_id) <= 30 or "email" in skel(n) or skel("конверс") in skel(n)}
    print("Похожие поля сделки: " + "; ".join(f"{i} «{n}»" for i, n in sorted(near.items())))
    if flag_id not in fields:
        print(f"::warning::Поля {flag_id} («Email-конверсия») нет в сделках amo")
    fid = {k: int(v) for k, v in (tc.get("fields") or {}).items() if str(v).isdigit()}
    for key, hints in FIELD_HINTS.items():
        if key in fid:
            continue
        hit = sorted((i for i, n in fields.items() if i != flag_id and any(skel(h) in skel(n) for h in hints)), key=lambda i: abs(i - flag_id))
        if hit:
            fid[key] = hit[0]
        elif key not in OPTIONAL:
            print(f"::warning::Не нашла поле сделки «{hints[0]}» — задайте ID в config.json → tg_conv.fields.{key}")
    print("Поля сделки: флаг " + str(flag_id) + "; " + ", ".join(f"{k}={v} «{fields.get(v, '?')}»" for k, v in fid.items()))

    # --- 1. Сделки, где флаг менялся (события поля) -----------------------------------------------
    flag_events = {}
    params = {"filter[type]": f"custom_field_{flag_id}_value_changed", "filter[entity][]": "lead",
              "filter[created_at][from]": int(since.timestamp()), "limit": 100}
    page = 1
    try:
        while True:
            data = get(base, token, "/api/v4/events", dict(params, page=page), debug)
            batch = data.get("_embedded", {}).get("events", [])
            for e in batch:
                lid = int(e["entity_id"])
                flag_events[lid] = min(flag_events.get(lid, e["created_at"]), e["created_at"])
            if not batch or not data.get("_links", {}).get("next"):
                break
            page += 1
    except AmoError as e:
        print(f"::warning::События поля {flag_id} не получены ({e}) — конверсии найдутся только у кликнувших из Sendsay")
    print(f"Сделок, где менялся флаг «Email-конверсия» с {since.date()}: {len(flag_events)}")

    # --- 2. Кликнувшие на Telegram: контакт и последняя сделка в CAP / CRP / технической ----------
    touch = {}
    if touch_path.exists():
        with open(touch_path, encoding="utf-8") as f:
            touch = json.load(f)
    tg_emails = sorted({c[0] for c in touch.get("click", []) if len(c) > 3 and c[3] == "tg"})
    limit = int(tc.get("lookup_max", 3000))
    if len(tg_emails) > limit:
        print(f"::warning::Кликнувших на Telegram {len(tg_emails)}, ищу в amo первых {limit} (tg_conv.lookup_max)")
        tg_emails = tg_emails[:limit]
    contact_leads, email_contacts = {}, {}
    for email in tg_emails:
        data = get(base, token, "/api/v4/contacts", {"query": email, "with": "leads", "limit": 50}, debug)
        for c in data.get("_embedded", {}).get("contacts", []):
            if email in emails_of(c):  # query ищет по подстроке — оставляем точное совпадение
                email_contacts.setdefault(email, []).append(c["id"])
                contact_leads[c["id"]] = [int(x["id"]) for x in c.get("_embedded", {}).get("leads", [])]

    lead_ids = sorted(set(flag_events) | {lid for ls in contact_leads.values() for lid in ls})
    leads = {}
    for ch in chunks(lead_ids, 250):
        data = get(base, token, "/api/v4/leads", {"filter[id][]": ch, "with": "contacts", "limit": 250}, debug)
        for ld in data.get("_embedded", {}).get("leads", []):
            leads[int(ld["id"])] = ld

    clickers = {}
    for email in tg_emails:
        cands = [leads[lid] for c in email_contacts.get(email, []) for lid in contact_leads.get(c, [])
                 if lid in leads and int(leads[lid]["pipeline_id"]) in pipe_key]
        if not email_contacts.get(email):
            clickers[email] = {"p": None, "why": "no_contact"}
        elif not cands:
            clickers[email] = {"p": None, "why": "no_deal"}
        else:
            ld = max(cands, key=lambda x: (x.get("created_at") or 0, x["id"]))  # «брать последнюю» — как в ТЗ
            clickers[email] = {"p": pipe_key[int(ld["pipeline_id"])], "lead": int(ld["id"])}

    # --- Конверсии: сделки с поставленным флагом ---------------------------------------------------
    flagged = [ld for ld in leads.values() if field_vals(ld).get(flag_id) in (True, 1, "1", "true")]
    contact_ids = sorted({c["id"] for ld in flagged for c in ld.get("_embedded", {}).get("contacts", [])})
    c_emails = {}
    for ch in chunks(contact_ids, 250):
        data = get(base, token, "/api/v4/contacts", {"filter[id][]": ch, "limit": 250}, debug)
        for c in data.get("_embedded", {}).get("contacts", []):
            c_emails[c["id"]] = emails_of(c)
    conv = []
    for ld in flagged:
        v = field_vals(ld)
        pid, sid = int(ld["pipeline_id"]), int(ld["status_id"])
        item = {
            "lead": int(ld["id"]), "p": pipe_key.get(pid, "other"), "pipeline": pipe_names.get(pid, str(pid)),
            "status": status_names.get(f"{pid}:{sid}", str(sid)),
            "letter_id": str(v.get(fid.get("letter_id"), "") or "").strip(),
            "letter": str(v.get(fid.get("letter"), "") or "").strip(),
            "issue_id": str(v.get(fid.get("issue_id"), "") or "").strip(),
            "click_at": ts_str(v.get(fid.get("click_at"))),
            "msg_at": ts_str(v.get(fid.get("msg_at"))),
            "flag_at": ts_str(flag_events.get(int(ld["id"]))),
            "emails": sorted({e for c in ld.get("_embedded", {}).get("contacts", []) for e in c_emails.get(c["id"], [])}),
        }
        conv.append(item)
    conv.sort(key=lambda x: x["msg_at"] or x["flag_at"])

    OUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(OUT_FILE, "w", encoding="utf-8") as f:
        json.dump({"generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                   "since": since.date().isoformat(), "pipelines": {k: pipe_names.get(p, k) for p, k in pipe_key.items()},
                   "conv": conv, "clickers": clickers}, f, ensure_ascii=False, separators=(",", ":"))
    by_p = {}
    for x in clickers.values():
        by_p[x["p"] or x["why"]] = by_p.get(x["p"] or x["why"], 0) + 1
    print(f"Кликнувших на Telegram: {len(clickers)} ({', '.join(f'{k}: {n}' for k, n in sorted(by_p.items()))}); "
          f"сделок с флагом «Email-конверсия»: {len(conv)}")


if __name__ == "__main__":
    try:
        main()
    except AmoError as e:
        sys.exit(f"Ошибка amo: {e}")
