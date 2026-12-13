"""
Daglig elpris-mail: finder det billigste ladevindue de næste nætter og sender en anbefaling.

Data: Strømligning API (https://stromligning.dk) – priser inkl. nettarif, Energinet, elafgift
og moms, samt Strømlignings 7-dages prognose. Gratis til privat, ikke-kommerciel brug.

Indstillinger (miljøvariabler):
  MAIL_USER, MAIL_APP_PASSWORD, MAIL_TO   (secrets i GitHub; MAIL_TO kan være kommasepareret)
  SUPPLIER_ID      netselskab hos Strømligning (standard: radius_c)
  CHARGE_HOURS     antal timer bilen skal lade (standard: 4)
  WINDOW_START     tidligste starttime om aftenen (standard: 21)
  WINDOW_END       ladning skal være færdig kl. (standard: 7)
  CHARGE_KWH       kWh pr. opladning, til at regne besparelse i kr (standard: 40)
  MIN_SAVING       kr/kWh prognosen skal slå i nat med, før vi anbefaler at vente (standard: 0.20)
  NIGHTS           antal nætter at kigge frem (standard: 5)
  SCHEDULE         sættes af GitHub (den cron, der startede kørslen)
  DRY_RUN=1        print mailen i stedet for at sende
"""

import json
import os
import smtplib
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Copenhagen")
API = "https://stromligning.dk/api"
SEND_HOUR_LOCAL = 14

DAYS = ["mandag", "tirsdag", "onsdag", "torsdag", "fredag", "lørdag", "søndag"]
MONTHS = ["januar", "februar", "marts", "april", "maj", "juni", "juli", "august",
          "september", "oktober", "november", "december"]


def env_int(name, default):
    return int(os.environ.get(name, default))


def env_float(name, default):
    return float(os.environ.get(name, default))


def kr(x):
    return f"{x:.2f}".replace(".", ",")


def day_name(d):
    return f"{DAYS[d.weekday()]} {d.day}. {MONTHS[d.month - 1]}"


def should_run_now():
    """GitHub-cron kører i UTC. Vi har to tidsplaner (vinter/sommer) og sender kun fra den,
    der svarer til kl. 14 dansk tid i dag. Manuelle kørsler sender altid."""
    sched = os.environ.get("SCHEDULE", "").strip()
    if not sched:
        return True
    minute, hour = sched.split()[:2]
    today_utc = datetime.now(timezone.utc).date()
    planned = datetime(today_utc.year, today_utc.month, today_utc.day,
                       int(hour), int(minute), tzinfo=timezone.utc)
    return planned.astimezone(TZ).hour == SEND_HOUR_LOCAL


def get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "elpris-mail (privat brug)"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def fetch_prices(supplier):
    start = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    url = (f"{API}/prices?supplierId={supplier}&forecast=true&aggregation=1h"
           f"&from={urllib.request.quote(start.isoformat())}")
    data = get_json(url)
    rows = []
    for p in data["prices"]:
        t = datetime.fromisoformat(p["date"].replace("Z", "+00:00")).astimezone(TZ)
        rows.append({"t": t, "price": p["price"]["total"], "forecast": bool(p.get("forecast"))})
    rows.sort(key=lambda r: r["t"])
    return rows


def fetch_outlook():
    """Strømlignings skrevne vurdering af ugen (markdown-tekst). Fejler den, sendes mailen uden."""
    try:
        data = get_json(f"{API}/outlooks?page=prognose")
        if isinstance(data, list):
            data = data[-1] if data else {}
        text = data.get("text")
        if isinstance(text, str) and text.strip():
            return text.strip()
    except Exception as e:
        print("Kunne ikke hente vurdering:", e)
    return None


def md_to_html(text):
    import html as h
    import re
    paras = []
    for p in text.split("\n\n"):
        p = h.escape(p.strip())
        p = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", p)
        if p:
            paras.append(f"<p style='margin:6px 0'>{p}</p>")
    return "".join(paras)


def md_to_plain(text):
    return text.replace("**", "")


def best_window(rows, start, end, hours):
    """Billigste sammenhængende blok på `hours` timer, der starter >= start og slutter <= end."""
    by_time = {r["t"]: r for r in rows}
    best = None
    t = start
    while t + timedelta(hours=hours) <= end:
        block = [by_time.get(t + timedelta(hours=i)) for i in range(hours)]
        if all(block):
            avg = sum(b["price"] for b in block) / hours
            if best is None or avg < best["avg"]:
                best = {"start": t, "end": t + timedelta(hours=hours), "avg": avg,
                        "forecast": any(b["forecast"] for b in block)}
        t += timedelta(hours=1)
    return best


def analyse(rows, cfg):
    today = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    nights = []
    for n in range(cfg["nights"]):
        evening = today + timedelta(days=n)
        start = evening.replace(hour=cfg["window_start"])
        end = (evening + timedelta(days=1)).replace(hour=cfg["window_end"])
        w = best_window(rows, start, end, cfg["hours"])
        if w:
            w["label"] = "I nat" if n == 0 else f"Natten til {day_name(evening + timedelta(days=1))}"
            w["n"] = n
            nights.append(w)
    return nights


SHORT_DAYS = ["man.", "tirs.", "ons.", "tors.", "fre.", "lør.", "søn."]


def short_night(w):
    """'i nat' eller fx 'natten til fre. 18/12' (morgenen hvor ladningen slutter)."""
    if w["n"] == 0:
        return "i nat"
    d = w["end"]
    return f"natten til {SHORT_DAYS[d.weekday()]} {d.day}/{d.month}"


def recommend(nights, cfg):
    """Returnerer (emne, en-linjes anbefaling, den anbefalede nat)."""
    if not nights:
        return "Elpris: ingen data i dag", "Kunne ikke hente priser for de kommende nætter.", None
    tonight = nights[0]
    later = nights[1:]
    if tonight["n"] != 0 or not later:
        best = min(nights, key=lambda w: w["avg"])
        return (f"Elpris: Billigst {short_night(best)} kl. {best['start']:%H}–{best['end']:%H} – "
                f"{kr(best['avg'])} kr/kWh"), "Der er ikke nok data til at sammenligne nætterne.", best
    best_later = min(later, key=lambda w: w["avg"])
    saving = tonight["avg"] - best_later["avg"]
    kwh = cfg["kwh"]
    if saving >= cfg["min_saving"]:
        subject = (f"Elpris: Vent – {short_night(best_later)} kl. {best_later['start']:%H}–{best_later['end']:%H} – "
                   f"{kr(best_later['avg'])} kr/kWh (i nat {kr(tonight['avg'])})")
        line = (f"Vent og lad {short_night(best_later)} kl. {best_later['start']:%H}–{best_later['end']:%H}. "
                f"Det sparer ca. {saving * kwh:.0f} kr på {kwh:.0f} kWh, hvis prognosen holder.")
        return subject, line, best_later
    subject = f"Elpris: Lad i nat kl. {tonight['start']:%H}–{tonight['end']:%H} – {kr(tonight['avg'])} kr/kWh"
    if saving > 0:
        line = (f"Lad i nat kl. {tonight['start']:%H}–{tonight['end']:%H}. "
                f"At vente sparer højst ca. {saving * kwh:.0f} kr på {kwh:.0f} kWh.")
    else:
        line = f"Lad i nat kl. {tonight['start']:%H}–{tonight['end']:%H}. Det ser ud til at være den billigste nat."
    return subject, line, tonight


def short_label(w):
    t = short_night(w)
    return t[0].upper() + t[1:]


def first_paragraph(outlook):
    if not outlook:
        return None
    return md_to_plain(outlook.split("\n\n")[0]).strip() or None


def build_mail(nights, line, pick, outlook, cfg):
    rows_txt, rows_html = [], []
    for w in nights:
        mark = "*" if w["forecast"] else ""
        is_pick = pick is not None and w["n"] == pick["n"]
        rows_txt.append(f"{'→' if is_pick else ' '} {short_label(w):<22} {w['start']:%H}–{w['end']:%H}  "
                        f"{kr(w['avg'])}{mark}")
        style = "font-weight:bold;background:#eef6ee" if is_pick else ""
        rows_html.append(
            f"<tr style='{style}'><td style='padding:5px 14px 5px 6px'>{short_label(w)}</td>"
            f"<td style='padding:5px 14px 5px 0'>{w['start']:%H}–{w['end']:%H}</td>"
            f"<td style='padding:5px 6px 5px 0;text-align:right'>{kr(w['avg'])}{mark}</td></tr>")

    note = "* prognose, typisk ±0,30 kr/kWh. Priser i kr/kWh alt inkl. undtagen elselskabets tillæg."
    footer = (f"{cfg['hours']} timers ladning mellem kl. {cfg['window_start']} og {cfg['window_end']}. "
              f"Data: Strømligning (stromligning.dk/prognose).")
    plain = "\n".join([line, "", *rows_txt, "", note,
                        *(["", "Strømlignings vurdering:", md_to_plain(outlook)] if outlook else []),
                        "", footer])
    html = f"""<div style="font-family:-apple-system,Segoe UI,Arial,sans-serif;font-size:15px;color:#222;max-width:520px">
<p style="margin:0 0 12px">{line}</p>
<table style="border-collapse:collapse;font-size:14px">{''.join(rows_html)}</table>
<p style="color:#777;font-size:12px;margin:6px 0 14px">{note}</p>
{f'<hr style="border:none;border-top:1px solid #ddd;margin:16px 0 10px"><p style="margin:0 0 4px"><b>Strømlignings vurdering</b></p><div style="font-size:14px;color:#444;margin-bottom:14px">{md_to_html(outlook)}</div>' if outlook else ''}
<p style="color:#999;font-size:11px;margin:0">{cfg['hours']} timers ladning mellem kl. {cfg['window_start']} og {cfg['window_end']}.
Data: <a href="https://stromligning.dk/prognose" style="color:#999">Strømligning</a>.</p>
</div>"""
    return plain, html


def send(subject, plain, html):
    user = os.environ["MAIL_USER"]
    password = os.environ["MAIL_APP_PASSWORD"].replace(" ", "")
    to = [a.strip() for a in os.environ["MAIL_TO"].split(",") if a.strip()]
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"Elpris <{user}>"
    msg["To"] = ", ".join(to)
    msg.set_content(plain)
    msg.add_alternative(html, subtype="html")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(user, password)
        s.send_message(msg)
    print(f"Sendt til {len(to)} modtager(e).")


def main():
    if not should_run_now():
        print("Ikke kl. 14 dansk tid for denne tidsplan – springer over.")
        return
    cfg = {
        "supplier": os.environ.get("SUPPLIER_ID", "radius_c"),
        "hours": env_int("CHARGE_HOURS", 4),
        "window_start": env_int("WINDOW_START", 21),
        "window_end": env_int("WINDOW_END", 7),
        "kwh": env_float("CHARGE_KWH", 40),
        "min_saving": env_float("MIN_SAVING", 0.20),
        "nights": env_int("NIGHTS", 5),
    }
    rows = fetch_prices(cfg["supplier"])
    nights = analyse(rows, cfg)
    subject, line, pick = recommend(nights, cfg)
    outlook = fetch_outlook()
    plain, html = build_mail(nights, line, pick, outlook, cfg)
    if os.environ.get("DRY_RUN") == "1":
        print("EMNE:", subject, "\n")
        print(plain)
        return
    send(subject, plain, html)


if __name__ == "__main__":
    sys.exit(main())
