#!/usr/bin/env python3
"""Собирает сайт в _site/: страница + данные + алерты.

Алерты считаются здесь (а не в браузере), чтобы их можно было вывести
в сводку GitHub Actions и увидеть в истории коммитов.

Запуск:  python scripts/build.py [--data путь/к/daily.json]
"""
import datetime as dt
import json
import os
import re
import shutil
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(__file__))
from common import ALERTS_FILE, CAMPAIGNS_FILE, DATA_FILE, METRICS, ROOT, detect_lang, load_config  # noqa: E402

ENC_ITER = 200_000
MSK = dt.timezone(dt.timedelta(hours=3))


def scenario_meta(cfg, seqs):
    meta = {}
    for s in seqs:
        c = cfg.get("scenarios", {}).get(s, {})
        meta[s] = {
            "name": c.get("name") or f"Сценарий #{s}",
            "product": c.get("product") or "Другое",
            "lang": c.get("lang", "auto"),
            "configured": s in cfg.get("scenarios", {}),
        }
    return meta


def row_lang(row, meta):
    lang = meta[row["seq"]]["lang"]
    return lang if lang in ("ru", "en") else detect_lang(row["subject"], row["name"])


NUM_PREFIX = re.compile(r"^\s*\(?(\d+)[.)]")


def assign_letters(rows, cfg):
    """Определяет номер письма в цепочке (step) для каждой строки.

    1) Порядок из config.json: scenarios.<ID>.letters.<язык> — список фрагментов
       темы или названия письма по порядку. Так одно письмо склеивается, даже если
       его переименовали в Sendsay.
    2) Номер в начале названия: «1. …», «(2) …».
    3) Иначе — по дате первой отправки, после известных писем (step_guess = True).
    """
    groups = defaultdict(list)
    for r in rows:
        groups[(r["seq"], r["lang"])].append(r)
    for (seq, lang), grs in groups.items():
        spec = cfg.get("scenarios", {}).get(seq, {}).get("letters", {}).get(lang, [])
        spec = [[m] if isinstance(m, str) else m for m in spec]
        variants = {}
        for r in grs:
            k = (r["name"], r["subject"])
            if k not in variants:
                variants[k] = {"first": r["d"], "last": r["d"], "subject": r["subject"] or r["name"]}
            v = variants[k]
            if r["d"] < v["first"]:
                v["first"] = r["d"]
            if r["d"] >= v["last"]:
                v["last"], v["subject"] = r["d"], r["subject"] or r["name"]
        steps = {}
        for (name, subj), v in variants.items():
            hay = f"{name} {subj}".lower()
            step = next((i + 1 for i, ms in enumerate(spec) if any(m.lower() in hay for m in ms)), None)
            if step is None:
                m = NUM_PREFIX.match(name or "")
                step = int(m.group(1)) if m else None
            steps[(name, subj)] = step
        known = [st for st in steps.values() if st]
        nxt = max(known or [0]) + 1
        guessed = set()
        for k, v in sorted(variants.items(), key=lambda kv: kv[1]["first"]):
            if steps[k] is None:
                steps[k] = nxt
                guessed.add(k)
                nxt += 1
        for r in grs:
            k = (r["name"], r["subject"])
            r["step"] = steps[k]
            r["step_guess"] = k in guessed
            r["letter"] = f"{lang}:{steps[k]}"


def letter_labels(rows):
    """Подпись письма: «Письмо 2 (en) «последняя тема»»."""
    last = {}
    for r in rows:
        key = (r["seq"], r["letter"])
        if key not in last or r["d"] >= last[key]["d"]:
            last[key] = r
    return {k: f"Письмо {r['step']}{'?' if r['step_guess'] else ''} ({r['lang']}) «{r['subject'] or r['name']}»"
            for k, r in last.items()}


def window(rows, start, end):
    return [r for r in rows if start <= r["d"] <= end]


def total(rows):
    t = {m: 0 for m in METRICS}
    for r in rows:
        for m in METRICS:
            t[m] += r[m]
    return t


def plural(n, one, few, many):
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def pct(x):
    return f"{x * 100:.1f}%".replace(".", ",")


def compute_alerts(rows, meta, cfg, today):
    a = cfg["alerts"]
    labels = letter_labels(rows)
    D = lambda n: (today - dt.timedelta(days=n)).isoformat()  # noqa: E731
    last_full = D(1)
    alerts = []

    by_seq = defaultdict(list)
    for r in rows:
        by_seq[r["seq"]].append(r)

    for seq, srows in by_seq.items():
        name = meta[seq]["name"]
        # 1. Триггер замолчал: последние N полных дней без отправок, а до этого письма шли.
        # В заголовке — реальный срок тишины от последней отправки, а не порог.
        n = a["silence_days"]
        sent_days = [r["d"] for r in srows if r["sent"] > 0 and r["d"] <= last_full]
        if sent_days:
            last_sent = dt.date.fromisoformat(max(sent_days))
            quiet = (today - dt.timedelta(days=1) - last_sent).days  # полных дней без отправок
            before = total(window(srows, (last_sent - dt.timedelta(days=27)).isoformat(), last_sent.isoformat()))["sent"]
            if quiet >= n and before >= a["silence_min_prev_sends"]:
                alerts.append({
                    "level": "high", "seq": seq, "letter": None, "kind": "silence",
                    "title": f"{name}: нет отправок {quiet} {plural(quiet, 'день', 'дня', 'дней')} "
                             f"(последняя — {last_sent.strftime('%d.%m')})",
                    "detail": f"За 4 недели до последней отправки ушло {before} {plural(before, 'письмо', 'письма', 'писем')}, "
                              f"с {(last_sent + dt.timedelta(days=1)).strftime('%d.%m')} — ни одного. "
                              f"Проверьте, что в сценарий приходит вход (событие/триггер).",
                    "last_sent": last_sent.isoformat(), "quiet_days": quiet,
                })
                continue

        # 2. Резкое падение объёма: последняя неделя против средней за 4 недели до неё.
        week = total(window(srows, D(7), last_full))["sent"]
        base = total(window(srows, D(35), D(8)))["sent"] / 4
        if base >= a["volume_min_weekly"] and week < base * a["volume_drop_ratio"]:
            alerts.append({
                "level": "medium", "seq": seq, "letter": None, "kind": "volume",
                "title": f"{name}: объём упал до {week} писем/нед",
                "detail": f"Обычно ~{base:.0f} в неделю (среднее за 4 недели до этого).",
            })

        by_letter = defaultdict(list)
        for r in srows:
            by_letter[r["letter"]].append(r)

        # 3–4. Ошибки доставки и отписки — один алерт на сценарий со списком писем,
        # чтобы 10 одинаковых строк не заслоняли срочное.
        # Окно длиннее недели и минимум событий: на малых объёмах одна отписка даёт ложный процент.
        nwin = a.get("rate_window_days", 14)
        min_cnt = a.get("min_events", 3)
        bad_bounce, bad_unsub, active = [], [], 0
        order_key = lambda kv: (kv[1][0]["lang"], kv[1][0]["step"])  # noqa: E731
        for key, lrows in sorted(by_letter.items(), key=order_key):
            short = f"письмо {lrows[0]['step']} ({lrows[0]['lang']})"
            w = total(window(lrows, D(nwin), last_full))
            if w["sent"]:
                active += 1
            if (w["sent"] >= a["bounce_min_sent"] and w["bounced"] >= min_cnt
                    and w["bounced"] / w["sent"] > a["bounce_rate_max"]):
                bad_bounce.append((short, w["bounced"], w["sent"]))
            if (w["delivered"] >= a["unsub_min_delivered"] and w["unsubs"] >= min_cnt
                    and w["unsubs"] / w["delivered"] > a["unsub_rate_max"]):
                bad_unsub.append((short, w["unsubs"], w["delivered"]))
        for kind, bad, word, base, thr, hint in [
            ("bounce", bad_bounce, "ошибки доставки", "отправленных", a["bounce_rate_max"],
             "Проверьте исключение hard bounce и качество базы."),
            ("unsub", bad_unsub, "отписки", "доставленных", a["unsub_rate_max"],
             "Проверьте частоту писем и соответствие темы содержанию."),
        ]:
            if not bad:
                continue
            many = f"во всех {len(bad)} письмах" if len(bad) == active and len(bad) > 1 else \
                f"в {len(bad)} {plural(len(bad), 'письме', 'письмах', 'письмах')} из {active}"
            worst = max(x[1] / x[2] for x in bad)
            alerts.append({
                "level": "medium", "seq": seq, "letter": None, "kind": kind,
                "title": f"{name}: {word} выше {pct(thr)} {many} (до {pct(worst)})",
                "detail": f"За {nwin} дней: " + "; ".join(f"{s} — {pct(c / b)} ({c} из {b} {base})" for s, c, b in bad)
                          + f". {hint}",
                "letters": [s for s, _, _ in bad],
            })

        for key, lrows in by_letter.items():
            letter = labels[(seq, key)]
            # 5. Просадка открываемости: 14 дней (без последних 2, открытия ещё копятся) против 8 недель до этого.
            cur = total(window(lrows, D(16), D(3)))
            prev = total(window(lrows, D(72), D(17)))
            if cur["delivered"] >= a["or_min_delivered"] and prev["delivered"] >= a["or_min_delivered"] and prev["u_opens"]:
                cur_or = cur["u_opens"] / cur["delivered"]
                prev_or = prev["u_opens"] / prev["delivered"]
                if cur_or < prev_or * a["or_drop_ratio"]:
                    alerts.append({
                        "level": "low", "seq": seq, "letter": letter, "kind": "open_rate",
                        "title": f"{name} · {letter}: OR упал до {pct(cur_or)}",
                        "detail": f"Было {pct(prev_or)} за 8 недель до этого. Проверьте тему, отправителя и попадание во «Входящие».",
                    })

    order = {"high": 0, "medium": 1, "low": 2}
    alerts.sort(key=lambda x: (order[x["level"]], x["title"]))
    return alerts


MSK_EPOCH = dt.datetime(2026, 1, 1, tzinfo=MSK)


def to_min(s):
    """«2026-11-10 14:32» (время Sendsay, МСК) -> минуты от 01.01.2026 МСК."""
    t = dt.datetime.strptime(s[:16], "%Y-%m-%d %H:%M").replace(tzinfo=MSK)
    return int((t - MSK_EPOCH).total_seconds() // 60)


def match_key(password):
    import hashlib
    return hashlib.sha256(("conv-match-v1:" + password).encode("utf-8")).digest()


def hkey(key, kind, value):
    """Хэш идентификатора для сопоставления с выгрузкой бэк-офиса. Страница считает тот же
    HMAC-SHA256 в браузере (ключ — из пароля отчёта), поэтому адресов в данных нет."""
    import hashlib
    import hmac
    value = (value or "").strip().lower()
    if not value:
        return ""
    return hmac.new(key, f"{kind}:{value}".encode("utf-8"), hashlib.sha256).hexdigest()[:16]


def build_conversions(cfg, rows, meta, merges, touch, password):
    """Данные для блока «Конверсии»: цели цепочек + контакты по людям (только хэши)."""
    conv = cfg.get("conversions", {})
    goals = {}
    for seq, g in conv.get("goals", {}).items():
        if seq in meta:
            goals[seq] = dict(g, name=meta[seq]["name"], product=meta[seq]["product"])
    out = {"goals": goals, "events": conv.get("events", {}), "days": conv.get("days", 90),
           "epoch": MSK_EPOCH.isoformat(), "hash": "hmac-sha256/16 v1", "has_touch": bool(touch)}
    if not touch:
        return out

    # Письма: тот же номер в цепочке, что и в карточках (assign_letters по названию и теме).
    labels = letter_labels(rows)
    by_name = {}
    for r in rows:
        by_name[(r["seq"], r["name"], r["subject"])] = (r["letter"], r["lang"], r["step"])
    letters, letter_idx, issue_letter = [], {}, {}
    for iid, (seq, name, subj) in touch["issues"].items():
        seq = merges.get(seq, seq)
        hit = by_name.get((seq, name, subj))
        if hit is None:  # выпуск не попал в агрегаты — ищем письмо по названию
            hit = next((v for (s, n, _), v in by_name.items() if s == seq and n == name), None)
        if hit is None:
            hit = (f"?:{name or subj}", detect_lang(subj, name), 0)
        key = (seq, hit[0])
        if key not in letter_idx:
            label = labels.get(key) or f"Письмо ? «{subj or name}»"
            letter_idx[key] = len(letters)
            letters.append([seq, hit[0], label, hit[2], hit[1]])
        issue_letter[iid] = letter_idx[key]

    key = match_key(password)
    people, pidx = [], {}
    for email, (login, bo) in touch["people"].items():
        pidx[email] = len(people)
        people.append([hkey(key, "email", email), hkey(key, "login", login), hkey(key, "bo", bo)])

    def conv_rows(src, extra=False):
        res = []
        for r in src:
            if r[0] in pidx and r[1] in issue_letter:
                row = [pidx[r[0]], issue_letter[r[1]], to_min(r[2])]
                if extra:
                    row.append({"tg": 1, "site": 0}.get(r[3], 2))
                res.append(row)
        res.sort(key=lambda x: x[2])
        return res

    out.update({
        "since": touch["since"], "touch_at": touch["generated_at"], "letters": letters, "people": people,
        "d": conv_rows(touch["deliv"]), "o": conv_rows(touch["read"]), "c": conv_rows(touch["click"], True),
    })
    return out


def build_crm_tabs(cfg, rows, merges, touch, amo, tg_conv=None):
    tabs = {k: v for k, v in (cfg.get("crm_tabs") or {}).items() if not k.startswith("_")}
    return {k: dict(build_crm(cfg, k, t, rows, merges, touch, amo, tg_conv), title=t.get("title", k)) for k, t in tabs.items()}


def build_crm(cfg, tab_key, crm, rows, merges, touch, amo, tg_conv=None):  # noqa: C901
    """Вкладка «цепочка → воронка amo».

    Сайт / ЛК: после перехода по ссылке на сайт или ЛК из любого письма цепочки в течение window_days
    сделка человека в воронке дошла до SQL — этапа «Offer consideration» или любого после него (если этап
    не найден — до целевых этапов statuses, как раньше). Засчитывается первому такому событию,
    письмо — последнее, по которому был переход до него.
    MQL — кликнувшие на сайт, у кого сделка в воронке есть, но сейчас она на этапе до SQL.
    Telegram: клик на Telegram в письме цепочки -> флаг «Email-конверсия» в сделке этой воронки
    (его ставит сценарий amoCRM, данные — build_tg).
    В отчёт идут только агрегаты и номера сделок.
    """
    pid = int(crm.get("pipeline_id") or 0)
    seq0 = str(crm.get("scenario", "3"))
    win = int(crm.get("window_days", 30))
    dests = set(crm.get("click_dest", ["site"]))
    statuses = [[str(k), v] for k, v in (crm.get("statuses") or {}).items()]
    pinfo = ((amo or {}).get("pipelines") or {}).get(str(pid)) or {}
    sql_ids = {str(x) for x in pinfo.get("sql") or []}
    stage_name = {str(i): n for i, n in pinfo.get("statuses") or []}
    out = {"scenario": seq0, "window_days": win, "statuses": statuses, "has_touch": bool(touch), "has_amo": bool(amo),
           "pipeline": crm.get("pipeline_name", ""), "scenario_name": ((cfg.get("scenarios") or {}).get(seq0) or {}).get("name", ""),
           "sql_from": stage_name.get(str(pinfo.get("sql_from")), "") if sql_ids else "",
           "stages": [n for _i, n in pinfo.get("statuses") or []], "has_people": "people" in (amo or {}),
           "tg_window": int((cfg.get("tg_conv") or {}).get("window_days", 7))}
    if not touch:
        return out
    by_name = {(r["seq"], r["name"], r["subject"]): (r["letter"], r["lang"], r["step"]) for r in rows}
    labels = letter_labels(rows)
    letter_of, letters = {}, {}
    for iid, (seq, name, subj) in touch["issues"].items():
        seq = merges.get(seq, seq)
        if seq != seq0:
            continue
        hit = by_name.get((seq, name, subj)) or next((v for (s_, n, _), v in by_name.items() if s_ == seq and n == name), None) \
            or (f"?:{name or subj}", detect_lang(subj, name), 0)
        letter_of[iid] = hit[0]
        letters.setdefault(hit[0], {"key": hit[0], "label": labels.get((seq, hit[0]), f"Письмо «{subj or name}»"),
                                    "lang": hit[1], "step": hit[2], "recipients": set(), "openers": set(), "clickers": set(),
                                    "tg_clickers": set(), "conv": 0, "mql": 0, "tg_conv": 0, "tg_sql": 0, "by_status": {}})
    first_deliv, clicks, tg_clicks, openers = {}, {}, {}, set()
    for email, iid, t in touch["deliv"]:
        if iid in letter_of:
            letters[letter_of[iid]]["recipients"].add(email)
            first_deliv[email] = min(first_deliv.get(email, t), t)
    for email, iid, _t in touch.get("read", []):
        if iid in letter_of:
            letters[letter_of[iid]]["openers"].add(email)
            openers.add(email)
    for email, iid, t, dest in touch["click"]:
        if iid not in letter_of:
            continue
        if dest in dests:
            letters[letter_of[iid]]["clickers"].add(email)
            clicks.setdefault(email, []).append((t, letter_of[iid]))
        elif dest == "tg":
            letters[letter_of[iid]]["tg_clickers"].add(email)
            tg_clicks.setdefault(email, []).append((t, letter_of[iid]))
    for v in clicks.values():
        v.sort()

    def dt_(s):
        return dt.datetime.strptime(s[:16], "%Y-%m-%d %H:%M")

    now = dt.datetime.now(MSK).replace(tzinfo=None)
    ev = {}
    for e in (amo or {}).get("events", []):
        email, t, sid, lead = e[:4]
        if len(e) > 4 and int(e[4]) != pid:
            continue  # событие из другой воронки
        ev.setdefault(email, []).append((t, str(sid), lead))
    for v in ev.values():
        v.sort()
    targets = {k for k, _ in statuses}
    is_conv = (lambda sid: sid in sql_ids) if sql_ids else (lambda sid: sid in targets)
    # Текущие сделки кликнувших в этой воронке: email -> [этап, …]
    cur = {e: [str(x[2]) for x in v if int(x[1]) == pid] for e, v in ((amo or {}).get("people") or {}).items()}

    by_status = {k: 0 for k, _ in statuses}
    lags, weeks, conv_total, deals, converted = [], {}, 0, [], set()
    for email, cl in clicks.items():
        first = dt_(cl[0][0])
        wk = (first - dt.timedelta(days=first.weekday())).date().isoformat()
        w = weeks.setdefault(wk, {"week": wk, "clickers": 0, "mql": 0, "conv": 0, "open": 0})
        w["clickers"] += 1
        if now < first + dt.timedelta(days=win):
            w["open"] += 1  # окно ещё не закрылось
        hit, reached = None, set()
        for t, sid, lead in ev.get(email, []):
            te = dt_(t)
            before = [c for c in cl if dt_(c[0]) < te <= dt_(c[0]) + dt.timedelta(days=win)]
            if not before:
                continue
            if is_conv(sid) and hit is None:
                hit = (t, sid, lead, before[-1])
            if sid in targets:
                reached.add(sid)
        if hit:
            t, sid, lead, c = hit
            te = dt_(t)
            converted.add(email)
            conv_total += 1
            letters[c[1]]["conv"] += 1
            for x in reached:
                letters[c[1]]["by_status"][x] = letters[c[1]]["by_status"].get(x, 0) + 1
                by_status[x] = by_status.get(x, 0) + 1
            lags.append((te - dt_(c[0])).total_seconds() / 86400)
            w["conv"] += 1
            # Номер сделки — чтобы открыть её в amo; адресов в отчёте нет.
            deals.append({"lead": lead, "letter": letters[c[1]]["label"], "click": c[0], "status": stage_name.get(sid) or dict(statuses).get(sid, sid),
                          "reached": [dict(statuses)[x] for x in by_status if x in reached], "at": t})

    # MQL: кликнули на сайт, сделка в воронке есть, сейчас на этапе до SQL, до SQL после клика не дошли.
    mql, sql_before, no_deal = set(), set(), 0
    if sql_ids and out["has_people"]:
        for email in clicks:
            if email in converted:
                continue
            st = cur.get(email) or []
            if not st:
                no_deal += 1
            elif any(x in sql_ids for x in st):
                sql_before.add(email)
            elif any(x != "143" for x in st):
                mql.add(email)
        for l in letters.values():
            l["mql"] = len(l["clickers"] & mql)
        for email in mql:
            first = dt_(clicks[email][0][0])
            weeks[(first - dt.timedelta(days=first.weekday())).date().isoformat()]["mql"] += 1

    # Для сравнения: получили письма, но на сайт не переходили — сколько дошли до этапа за то же окно от первого письма.
    nc_people = nc_conv = 0
    for email, t0 in first_deliv.items():
        if email in clicks:
            continue
        nc_people += 1
        a = dt_(t0)
        if any(a < dt_(t) <= a + dt.timedelta(days=win) and is_conv(s_) for t, s_, _l in ev.get(email, [])):
            nc_conv += 1

    # Telegram -> SQL считается только у сделок с флагом «Email-конверсия» (написали из рассылки):
    # после клика на Telegram за window_days эта сделка дошла до SQL.
    ev_lead = {}
    for e in (amo or {}).get("events", []):
        if len(e) <= 4 or int(e[4]) == pid:
            ev_lead.setdefault(int(e[3]), set()).add((e[1], str(e[2])))
    tg_sql, tg_sql_lags = {}, []

    # Telegram: конверсии (флаг «Email-конверсия») по письмам этой цепочки в сделках этой воронки.
    tg_deals, tg_lags, tg_other = [], [], 0
    for c in tg_conv or []:
        seq, _, lk = (c.get("letter_key") or "").partition("|")
        if seq != seq0 or lk not in letters:
            continue
        if c["p"] != tab_key:
            tg_other += 1  # написал, но сделка в другой воронке
            continue
        letters[lk]["tg_conv"] += 1
        if c.get("lag_h") is not None:
            tg_lags.append(c["lag_h"])
        sq = None
        start = c.get("click") or c.get("at") or ""
        if start:
            t0 = dt_(start)
            hits = sorted((t, sid) for t, sid in ev_lead.get(int(c["lead"]), ()) if is_conv(sid) and t0 < dt_(t) <= t0 + dt.timedelta(days=win))
            if hits:
                t, sid = hits[0]
                sq = {"lead": c["lead"], "status": stage_name.get(sid) or dict(statuses).get(sid, sid), "at": t,
                      "click": start, "letter": letters[lk]["label"]}
                tg_sql[c["lead"]] = sq
                letters[lk]["tg_sql"] += 1
                tg_sql_lags.append((dt_(t) - t0).total_seconds() / 86400)
        tg_deals.append({"lead": c["lead"], "status": c.get("status", ""), "letter": letters[lk]["label"],
                         "click": c.get("click", ""), "at": c.get("at", ""), "lag_h": c.get("lag_h"),
                         "sql": sq["status"] if sq else "", "sql_at": sq["at"] if sq else ""})
    tg_open = sum(1 for e, cl in tg_clicks.items() if now < dt_(max(cl)[0]) + dt.timedelta(days=out["tg_window"]))
    lags.sort()
    tg_lags.sort()
    out.update({
        "since": touch["since"], "touch_at": touch["generated_at"], "amo_at": (amo or {}).get("generated_at"),
        "recipients": len(first_deliv), "openers": len(openers & set(first_deliv)), "clickers": len(clicks), "conv": conv_total,
        "mql": len(mql), "sql_before": len(sql_before), "no_deal": no_deal,
        "lag_median": round(lags[len(lags) // 2], 1) if lags else None,
        "by_status": by_status, "no_click": {"people": nc_people, "conv": nc_conv},
        "amo_matched": sum(1 for e in ev if e in first_deliv),
        "tg": {"clickers": len(tg_clicks), "conv": len(tg_deals), "other_pipe": tg_other, "open": tg_open,
               "lag_median_h": tg_lags[len(tg_lags) // 2] if tg_lags else None,
               "deals": sorted(tg_deals, key=lambda d: d["at"], reverse=True),
               "sql": len(tg_sql),
               "sql_lag_median": round(sorted(tg_sql_lags)[len(tg_sql_lags) // 2], 1) if tg_sql_lags else None,
               "sql_deals": sorted(tg_sql.values(), key=lambda d: d["at"], reverse=True)},
        "letters": sorted([dict({k: v for k, v in l.items() if k not in ("recipients", "openers", "clickers", "tg_clickers")},
                                recipients=len(l["recipients"]), openers=len(l["openers"]), clickers=len(l["clickers"]),
                                tg_clickers=len(l["tg_clickers"])) for l in letters.values()],
                          key=lambda x: (x["lang"], x["step"])),
        "weeks": sorted(weeks.values(), key=lambda x: x["week"]),
        "deals": sorted(deals, key=lambda d: d["at"], reverse=True),
        "amo_url": f"https://{(cfg.get('amo') or {}).get('subdomain', '')}.amocrm.ru/leads/detail/",
    })
    return out


def build_tg(cfg, rows, meta, merges, touch, tg):
    """Telegram на вкладках CRP и CAP: клик по ссылке на Telegram Personal в письме -> входящее в TG в сделке.

    Конверсии ставит сценарий amoCRM (флаг «Email-конверсия» + поля письма), здесь мы их только считаем.
    Знаменатель — люди, кликнувшие на Telegram в письмах цепочек (Sendsay), у которых в amo нашёлся контакт
    по email и сделка в воронке: клики без контакта или сделки сценарий amo игнорирует, они показаны отдельно.
    В отчёт идут агрегаты и номера сделок, без адресов.
    """
    tc = cfg.get("tg_conv") or {}
    win = int(tc.get("window_days", 7))
    pipes = [[k, (p or {}).get("name", k.upper())] for k, p in (tc.get("pipelines") or {}).items() if not k.startswith("_")]
    out = {"window_days": win, "pipelines": pipes, "has_touch": bool(touch), "has_amo": bool(tg),
           "flag_field_id": tc.get("flag_field_id", 1011137)}
    if not touch:
        return out
    tg = tg or {}

    def dt_(s):
        return dt.datetime.strptime(s[:16], "%Y-%m-%d %H:%M")

    # Письма: подпись как в карточках цепочек + название сценария.
    by_name = {(r["seq"], r["name"], r["subject"]): (r["letter"], r["lang"], r["step"]) for r in rows}
    labels = letter_labels(rows)
    issue_letter, letters = {}, {}
    for iid, (seq, name, subj) in touch["issues"].items():
        seq = merges.get(seq, seq)
        hit = by_name.get((seq, name, subj)) or next((v for (s_, n, _), v in by_name.items() if s_ == seq and n == name), None) \
            or (f"?:{name or subj}", detect_lang(subj, name), 0)
        key = f"{seq}|{hit[0]}"
        issue_letter[iid] = key
        letters.setdefault(key, {"key": key, "seq": seq, "scenario": (meta.get(seq) or {}).get("name", f"Сценарий #{seq}"),
                                 "label": labels.get((seq, hit[0]), f"Письмо «{subj or name}»"), "lang": hit[1], "step": hit[2]})

    clicks = {}  # email -> [(время, письмо)]
    for email, iid, t, dest in touch["click"]:
        if dest == "tg" and iid in issue_letter:
            clicks.setdefault(email, []).append((t, issue_letter[iid]))
    for v in clicks.values():
        v.sort()
    found = tg.get("clickers") or {}
    since = touch["since"]
    now = dt.datetime.now(MSK).replace(tzinfo=None)

    # Конверсии из amo -> письмо цепочки: по ID выпуска, иначе по последнему TG-клику человека до сообщения.
    convs = []
    for c in tg.get("conv", []):
        when = c.get("msg_at") or c.get("flag_at") or ""
        ref = c.get("click_at") or when
        if ref and ref[:10] < since:
            continue  # клик раньше, чем есть данные Sendsay
        key = None
        for fld in ("issue_id", "letter_id"):  # «ID рассылки» / «ID письма» -> выпуск Sendsay
            iss = re.match(r"\d+", c.get(fld) or "")
            if iss and iss.group(0) in issue_letter:
                key = issue_letter[iss.group(0)]
                break
        click = c.get("click_at") or ""
        # Время клика: из поля сделки, иначе последний клик человека на Telegram до сообщения (Sendsay).
        cand = [(t, k) for e in c.get("emails", []) for t, k in clicks.get(e, []) if not when or t <= when]
        if cand:
            same = [x for x in cand if x[1] == key] if key else cand
            t, k = max(same or cand)
            key = key or k
            click = click or t
        if click and click[:10] < since:
            continue
        lag = None
        if click and when:
            lag = (dt_(when) - dt_(click)).total_seconds() / 3600
        convs.append({"lead": c["lead"], "p": c.get("p") or "other", "pipeline": c.get("pipeline", ""), "status": c.get("status", ""),
                      "letter_key": key, "letter": letters[key]["label"] if key else (c.get("letter") or f"письмо {c.get('letter_id') or '?'}"),
                      "scenario": letters[key]["scenario"] if key else "", "chain": key is not None,
                      "click": click, "at": when, "lag_h": round(lag, 1) if lag is not None else None,
                      "emails": c.get("emails", [])})
    conv_emails = {e for c in convs for e in c["emails"]}

    def view(pkey):
        mine = lambda email: pkey == "all" or (found.get(email) or {}).get("p") == pkey  # noqa: E731
        vc = [c for c in convs if pkey == "all" or c["p"] == pkey]
        people = {e: cl for e, cl in clicks.items() if mine(e)}
        with_deal = sum(1 for e in people if (found.get(e) or {}).get("p"))
        why = {"no_contact": 0, "no_deal": 0, "unknown": 0}
        if pkey == "all":
            for e in people:
                f = found.get(e)
                if not f:
                    why["unknown"] += 1
                elif not f.get("p"):
                    why[f.get("why", "unknown")] = why.get(f.get("why", "unknown"), 0) + 1
        lt = {}
        for e, cl in people.items():
            for k in {k for _t, k in cl}:
                x = lt.setdefault(k, dict(letters[k], clickers=0, with_deal=0, conv=0))
                x["clickers"] += 1
                if (found.get(e) or {}).get("p"):
                    x["with_deal"] += 1
        other = {}
        for c in vc:
            if c["letter_key"]:
                lt.setdefault(c["letter_key"], dict(letters[c["letter_key"]], clickers=0, with_deal=0, conv=0))["conv"] += 1
            else:
                o = other.setdefault(c["letter"], {"label": c["letter"], "conv": 0})
                o["conv"] += 1
        weeks, open_ = {}, 0
        for e, cl in people.items():
            first, last = dt_(cl[0][0]), dt_(cl[-1][0])
            wk = (first - dt.timedelta(days=first.weekday())).date().isoformat()
            w = weeks.setdefault(wk, {"week": wk, "clickers": 0, "with_deal": 0, "conv": 0, "open": 0})
            w["clickers"] += 1
            has = bool((found.get(e) or {}).get("p"))
            w["with_deal"] += has
            if e in conv_emails and any(c["p"] == pkey or pkey == "all" for c in convs if e in c["emails"]):
                w["conv"] += 1
            elif has and now < last + dt.timedelta(days=win):
                w["open"] += 1
                open_ += 1
        lags = sorted(c["lag_h"] for c in vc if c["lag_h"] is not None)
        chain = sum(1 for c in vc if c["chain"])
        return {
            "clickers": len(people), "with_deal": with_deal, "why": why, "conv": len(vc), "conv_chain": chain,
            "open": open_, "lag_median_h": lags[len(lags) // 2] if lags else None,
            "letters": sorted(lt.values(), key=lambda x: (x["scenario"], x["lang"], x["step"])),
            "other_letters": sorted(other.values(), key=lambda x: -x["conv"]),
            "weeks": sorted(weeks.values(), key=lambda x: x["week"]),
            "deals": sorted([{k: v for k, v in c.items() if k not in ("emails", "letter_key")} for c in vc],
                            key=lambda d: d["at"], reverse=True),
        }

    views = {"all": view("all")}
    for k, _n in pipes:
        views[k] = view(k)
    views["all"]["by_pipe"] = {k: {"with_deal": views[k]["with_deal"], "conv": views[k]["conv"], "conv_chain": views[k]["conv_chain"]}
                               for k, _n in pipes}
    tech = [c for c in convs if c["p"] not in {k for k, _ in pipes}]
    out["_convs"] = convs
    out.update({"since": since, "touch_at": touch["generated_at"], "amo_at": tg.get("generated_at"), "views": views,
                "other_pipe_conv": len(tech), "amo_url": f"https://{(cfg.get('amo') or {}).get('subdomain', '')}.amocrm.ru/leads/detail/"})
    return out


def build_campaigns(cfg, path):
    """Массовые рассылки: по строке на выпуск + продукт и язык."""
    c = cfg.get("campaigns", {})
    out = {"rows": [], "generated_at": None, "since": None, "hidden": 0,
           "min_sent": int(c.get("min_sent", 0)),
           "thresholds": c.get("thresholds") or {"unsub": 0.008, "bounce": 0.03}}
    payload = {"rows": []}
    if path.exists():
        with open(path, encoding="utf-8") as f:
            payload = json.load(f)
    out["generated_at"], out["since"] = payload.get("generated_at"), payload.get("since")
    manual = load_manual_campaigns()
    rules = [(p, [m.lower() for m in ms]) for p, ms in (c.get("products") or {}).items()]
    default = c.get("default_product") or "Capitalist"
    excl = [(e.get("dt", "")[:16], (e.get("subject") or "").strip().lower()) for e in c.get("exclude", [])]
    for r in payload.get("rows", []) + manual:
        if not r.get("source") and any(r["dt"][:16] == d and r["subject"].lower().startswith(sub) for d, sub in excl):
            continue
        if r["sent"] < out["min_sent"] and not r.get("source"):
            out["hidden"] += 1
            continue
        # Язык — по теме: название выпуска в Sendsay часто русское и у английских рассылок.
        hay = f"{r['name']} {r['subject']}".lower()
        r = dict(r, product=r.get("product") or next((p for p, ms in rules if any(m in hay for m in ms)), default),
                 lang=detect_lang(r["subject"] or r["name"]), d=r["dt"][:10])
        out["rows"].append(r)
    out["rows"].sort(key=lambda r: (r["dt"], r["id"]))
    return out


def load_manual_campaigns():
    """Рассылки, отправленные не через Sendsay (например, из amo), — цифры вносятся вручную.
    Источник: секрет MANUAL_CAMPAIGNS (JSON-список) или локальный data/campaigns_manual.json.
    В публичный репозиторий не попадают, на сайт — только в зашифрованных данных."""
    raw = os.environ.get("MANUAL_CAMPAIGNS", "").strip()
    local = ROOT / "data" / "campaigns_manual.json"
    if not raw and local.exists():
        raw = local.read_text(encoding="utf-8")
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except json.JSONDecodeError as e:
        print(f"::warning::MANUAL_CAMPAIGNS: не JSON ({e}) — ручные рассылки пропущены")
        return []
    rows = []
    for i, m in enumerate(items):
        dt_ = str(m.get("dt", "")).strip()[:16]
        if len(dt_) < 16:
            print(f"::warning::MANUAL_CAMPAIGNS: у записи {i + 1} нет даты «ГГГГ-ММ-ДД ЧЧ:ММ» — пропущена")
            continue
        row = {"id": str(m.get("id") or f"manual-{i + 1}"), "dt": dt_, "name": (m.get("name") or "").strip(),
               "subject": (m.get("subject") or "").strip(), "source": (m.get("source") or "вручную").strip()}
        if m.get("product"):
            row["product"] = m["product"]
        for k in METRICS:
            row[k] = int(m.get(k) or 0)
        # Если сервис отдаёт только уникальные открытия/клики — общие считаем равными им.
        row["opens"] = row["opens"] or row["u_opens"]
        row["clicks"] = row["clicks"] or row["u_clicks"]
        row["bounced"] = row["bounced"] or max(0, row["sent"] - row["delivered"])
        rows.append(row)
    return rows


def write_summary(alerts, meta, rows, generated_at):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    # Сводка запуска в публичном репозитории видна всем — без цифр и названий писем, только количество.
    lines = [f"## Триггерные рассылки — данные на {generated_at}", "",
             f"Алертов: {len(alerts)}. Подробности — в отчёте (по паролю)."]
    with open(path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main():
    data_path = DATA_FILE
    if "--data" in sys.argv:
        data_path = ROOT / sys.argv[sys.argv.index("--data") + 1]
    touch_path = ROOT / "data" / "touch.json"
    if "--touch" in sys.argv:
        touch_path = ROOT / sys.argv[sys.argv.index("--touch") + 1]
    touch = None
    if touch_path.exists():
        with open(touch_path, encoding="utf-8") as f:
            touch = json.load(f)
    camp_path = CAMPAIGNS_FILE
    if "--campaigns" in sys.argv:
        camp_path = ROOT / sys.argv[sys.argv.index("--campaigns") + 1]
    amo_path = ROOT / "data" / "amo.json"
    if "--amo" in sys.argv:
        amo_path = ROOT / sys.argv[sys.argv.index("--amo") + 1]
    amo = None
    if amo_path.exists():
        with open(amo_path, encoding="utf-8") as f:
            amo = json.load(f)
    tg_path = ROOT / "data" / "amo_tg.json"
    if "--amo-tg" in sys.argv:
        tg_path = ROOT / sys.argv[sys.argv.index("--amo-tg") + 1]
    tg = None
    if tg_path.exists():
        with open(tg_path, encoding="utf-8") as f:
            tg = json.load(f)
    cfg = load_config()
    if data_path.exists():
        with open(data_path, encoding="utf-8") as f:
            payload = json.load(f)
    else:
        payload = {"generated_at": None, "source": None, "rows": []}
    excluded = set(map(str, cfg.get("exclude_scenarios", [])))
    rows = [r for r in payload["rows"] if r["seq"] not in excluded]

    # merge_into: письма старого сценария (например, EN-цепочки до объединения в ru+en)
    # показываются в карточках нового. В data/daily.json строки остаются с исходным ID.
    merges = {s: str(c["merge_into"]) for s, c in cfg.get("scenarios", {}).items() if c.get("merge_into")}
    for r in rows:
        if r["seq"] in merges:
            r["src_seq"] = r["seq"]
            r["seq"] = merges[r["seq"]]

    # Порядок: сначала сценарии из config.json в их порядке, затем найденные автоматически.
    configured = list(cfg.get("scenarios", {}))
    configured = [s for s in configured if s not in excluded and s not in merges]
    discovered = sorted({r["seq"] for r in rows} - set(configured), key=int)
    meta = scenario_meta(cfg, configured + discovered)
    for r in rows:
        r["lang"] = row_lang(r, meta)
    assign_letters(rows, cfg)

    today = dt.datetime.now(MSK).date()
    alerts = compute_alerts(rows, meta, cfg, today) if rows else []

    # alerts.json коммитится вместе с данными — в истории git видно, когда что сработало.
    if data_path == DATA_FILE:
        ALERTS_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(ALERTS_FILE, "w", encoding="utf-8") as f:
            json.dump({"date": today.isoformat(), "alerts": alerts}, f, ensure_ascii=False, indent=1)
            f.write("\n")

    site = ROOT / "_site"
    if site.exists():
        shutil.rmtree(site)
    shutil.copytree(ROOT / "site", site)
    report = {
        "generated_at": payload.get("generated_at"),
        "source": payload.get("source"),
        "today": today.isoformat(),
        "scenarios": meta,
        "alerts": alerts,
        "thresholds": {"unsub": cfg["alerts"]["unsub_rate_max"], "bounce": cfg["alerts"]["bounce_rate_max"]},
        "benchmarks": cfg.get("benchmarks"),
        "display": {"min_delivered": cfg.get("display", {}).get("min_delivered", 50),
                    "rate_window_days": cfg["alerts"].get("rate_window_days", 14)},
        "rows": rows,
        "campaigns": build_campaigns(cfg, camp_path),
        "crm": build_crm_tabs(cfg, rows, merges, touch, amo, build_tg(cfg, rows, meta, merges, touch, tg).get("_convs")),
        "conv": build_conversions(cfg, rows, meta, merges, touch, os.environ.get("REPORT_PASSWORD", "")),
    }
    raw = json.dumps(report, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    password = os.environ.get("REPORT_PASSWORD", "")
    if password:
        # PBKDF2-SHA256 -> ключ AES-256-GCM; страница расшифровывает в браузере по паролю (WebCrypto).
        import base64
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
        salt, iv = os.urandom(16), os.urandom(12)
        key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=ENC_ITER).derive(password.encode("utf-8"))
        b64 = lambda x: base64.b64encode(x).decode()  # noqa: E731
        with open(site / "report.enc.json", "w", encoding="utf-8") as f:
            json.dump({"v": 1, "iter": ENC_ITER, "salt": b64(salt), "iv": b64(iv),
                       "ct": b64(AESGCM(key).encrypt(iv, raw, None))}, f)
        print("Данные зашифрованы: _site/report.enc.json")
    elif os.environ.get("REQUIRE_ENCRYPTION") == "1":
        # Без пароля публикуем страницу без данных: открытые цифры на сайт не попадают.
        msg = "Нет секрета REPORT_PASSWORD — отчёт опубликован без данных. Добавьте секрет и перезапустите workflow."
        print(f"::warning::{msg}")
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
                f.write(f"### ⚠️ {msg}\n")
    else:
        with open(site / "report.json", "wb") as f:
            f.write(raw)  # без шифрования — только для локальной проверки
    (site / ".nojekyll").touch()

    write_summary(alerts, meta, rows, payload.get("generated_at"))
    print(f"Сайт собран: _site/ ({len(rows)} строк, {len(alerts)} алертов)")


if __name__ == "__main__":
    main()
