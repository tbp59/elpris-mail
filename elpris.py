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


def recommend(nights, cfg):
    if not nights:
        return "Ingen data", "Kunne ikke finde priser for de kommende nætter."
    tonight = nights[0]
    later = nights[1:]
    if tonight["n"] != 0 or not later:
        return "Lad i nat", "Der er ikke nok prognose til at sammenligne med."
    cheapest_later = min(later, key=lambda w: w["avg"])
    saving = tonight["avg"] - cheapest_later["avg"]
    kwh = cfg["kwh"]
    if saving >= cfg["min_saving"]:
        subject = (f"Overvej at vente: {cheapest_later['label'].lower()} "
                   f"ca. {kr(saving)} kr/kWh billigere")
        text = (f"{cheapest_later['label']} kl. {cheapest_later['start']:%H}–{cheapest_later['end']:%H} "
                f"ventes ca. {kr(cheapest_later['avg'])} kr/kWh mod {kr(tonight['avg'])} kr/kWh i nat. "
                f"Det svarer til ca. {saving * kwh:.0f} kr på en opladning af {kwh:.0f} kWh. "
                f"Husk at det er en prognose – den rammer i snit ca. 0,30 kr/kWh ved siden af.")
    else:
        subject = f"Lad i nat kl. {tonight['start']:%H}–{tonight['end']:%H} ({kr(tonight['avg'])} kr/kWh)"
        if saving > 0:
            text = (f"De næste nætter ventes kun ca. {kr(saving)} kr/kWh billigere "
                    f"(ca. {saving * kwh:.0f} kr pr. {kwh:.0f} kWh) – for lidt til at vente på en usikker prognose.")
        else:
            text = "I nat ser ud til at være den billigste nat i den kommende periode."
    return subject, text


def build_mail(nights, subject, text, outlook, cfg):
    rows_txt = []
    rows_html = []
    for w in nights:
        status = "prognose" if w["forecast"] else "kendt pris"
        rows_txt.append(f"  {w['label']:<34} kl. {w['start']:%H}–{w['end']:%H}  "
                        f"{kr(w['avg'])} kr/kWh  ({status})")
        bold = " style=\"font-weight:bold\"" if w["n"] == 0 else ""
        rows_html.append(
            f"<tr{bold}><td style='padding:4px 12px 4px 0'>{w['label']}</td>"
            f"<td style='padding:4px 12px 4px 0'>kl. {w['start']:%H}–{w['end']:%H}</td>"
            f"<td style='padding:4px 12px 4px 0;text-align:right'>{kr(w['avg'])} kr/kWh</td>"
            f"<td style='padding:4px 0;color:#666'>{status}</td></tr>")

    settings = (f"{cfg['hours']} timers ladning mellem kl. {cfg['window_start']} og {cfg['window_end']}, "
                f"netselskab {cfg['supplier']}, priser alt inkl. undtagen elselskabets tillæg.")
    plain = "\n".join([
        text, "",
        "Billigste ladevindue pr. nat:",
        *rows_txt, "",
        *( ["Strømlignings vurdering:", md_to_plain(outlook), ""] if outlook else [] ),
        settings,
        "Data: Strømligning – https://stromligning.dk/prognose",
    ])
    html = f"""<div style="font-family:-apple-system,Segoe UI,Arial,sans-serif;font-size:15px;color:#222;max-width:600px">
<p style="font-size:17px"><b>{subject}</b></p>
<p>{text}</p>
<p style="margin-bottom:4px"><b>Billigste ladevindue pr. nat</b></p>
<table style="border-collapse:collapse;font-size:14px">{''.join(rows_html)}</table>
{f'<p style="margin-top:16px;margin-bottom:4px"><b>Strømlignings vurdering</b></p>{md_to_html(outlook)}' if outlook else ''}
<p style="color:#777;font-size:12px;margin-top:20px">{settings}<br>
Data: <a href="https://stromligning.dk/prognose">Strømligning</a>.</p>
</div>"""
    return plain, html


def send(subject, plain, html):
    user = os.environ["MAIL_USER"]
    password = os.environ["MAIL_APP_PASSWORD"].replace(" ", "")
    to = [a.strip() for a in os.environ["MAIL_TO"].split(",") if a.strip()]
    msg = EmailMessage()
    msg["Subject"] = f"⚡ {subject}"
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
    subject, text = recommend(nights, cfg)
    outlook = fetch_outlook()
    plain, html = build_mail(nights, subject, text, outlook, cfg)
    if os.environ.get("DRY_RUN") == "1":
        print("EMNE:", subject, "\n")
        print(plain)
        return
    send(subject, plain, html)


if __name__ == "__main__":
    sys.exit(main())
