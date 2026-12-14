"""
RHIS Parallel Extractor v2 (GUI)
--------------------------------
- लॉगिन + unit चुनना + unit-वार तारीख़ सीमा, सब एक विंडो में
- हर महीना अलग session (अलग लॉगिन) में, headless Chrome, कई एक साथ
- output/process.txt में live log (कितना हुआ, कितना बाकी)
"""
import asyncio
import csv
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import traceback
from calendar import monthrange
from datetime import date, timedelta
from pathlib import Path

try:                                   # बैकग्राउंड प्रोसेस को GUI लाइब्रेरी नहीं चाहिए
    import tkinter as tk
    from tkinter import messagebox, scrolledtext, ttk
except ImportError:
    tk = messagebox = scrolledtext = ttk = None

from playwright.async_api import async_playwright

if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")

# ------------------------------------------------------------------ paths / config
FROZEN = getattr(sys, "frozen", False)
APP_DIR = Path(sys.executable).parent if FROZEN else Path(__file__).resolve().parent
RES_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR))
JS_CODE = (RES_DIR / "extract.js").read_text(encoding="utf-8")

LIST_URL_PATH = "/rhis/pf/invoiceBillingListForm/view/invoiceList/"
PREFIX = "patientInvoicesListPage:searchTable1:"

DEFAULT_CFG = {
    "base_url": "http://10.20.0.5",
    "sessions": 6,                 # एक साथ चलने वाले सेशन (GUI में बदल सकते हो)
    "invoice_workers": 6,
    "parallel_pages": 6,
    "phone_only": False,
    "retries": 3,
    "browser_channel": "chrome",   # "chrome" या "msedge"
    "output_dir": "output",
    # ---- इंतज़ार की सेटिंग (सर्वर धीमा हो तो बढ़ाओ) ----
    "search_wait_sec": 90,         # Search दबाने के बाद टेबल बदलने का इंतज़ार
    "page_wait_sec": 60,           # पेज बदलने के क्लिक के बाद टेबल बदलने का इंतज़ार
    "late_wait_sec": 90,           # टेबल न बदले तो देर से बदलने का अतिरिक्त इंतज़ार
    "page2_retries": 6,            # पेज 2 खुलने की कोशिशें
    "none_wait_sec": 5,            # पेज 2 का लिंक न दिखे तो हर बार इतना रुकना
    "verify_tries": 8,             # हर पेज की जाँच / दोबारा खींचने की कोशिशें
    "fetch_tries": 5,              # पेज और invoice रिक्वेस्ट की कोशिशें
    "nav_timeout_sec": 120,        # पोर्टल का पेज खुलने का इंतज़ार (Playwright)
    "stall_min": 20,               # इतने मिनट कोई progress न बदले तो job अटका माना जाएगा
    "job_timeout_min": 720,        # एक job की कुल अधिकतम समय सीमा (बड़े महीनों के लिए काफ़ी लंबी)
    "dept_match": "billing",       # unit बदलने पर Department में जिस नाम का हिस्सा चुनना है
    "selectors": {
        "branch": '[id="updatePreSettings:preferencesBranch"]',
        "dept": '[id="updatePreSettings:predeplist"]',
        "floor": '[id="updatePreSettings:preferencesLocation"]',
        "update_btn": '[id="updatePreSettings:updateCmdNew"]',
    },
}
# branch = पोर्टल के "Branch" dropdown की ID (discover.txt से) — पोर्टल की सारी 19 branches
DEFAULT_UNITS = [
    {"name": "Jaipur", "branch": "17423461"},
    {"name": "Indore", "branch": "17423317"},
    {"name": "Surat", "branch": "17423463"},
    {"name": "Mohali", "branch": "17423460"},
    {"name": "Vapi", "branch": "17423464"},
    {"name": "Jabalpur", "branch": "17423318"},
    {"name": "Krishna", "branch": "17423313"},
    {"name": "Naroda", "branch": "17423314"},
    {"name": "SG", "branch": "17423312"},                      # SHALBY LIMITED
    {"name": "Shalby International", "branch": "17423474"},
    {"name": "Vijay Shalby", "branch": "17423315"},
    {"name": "Vrundavan", "branch": "17423475"},
    {"name": "Mumbai", "branch": "17423468"},
    {"name": "Corporate", "branch": "17423467"},
    {"name": "Jodhpur OPD", "branch": "17423469"},
    {"name": "Zynova", "branch": "17423465"},
    {"name": "SOCE Gwalior", "branch": "17423471"},
    {"name": "SOCE Lucknow", "branch": "17423470"},
    {"name": "SOCE Rajkot", "branch": "17423473"},
]

COLS_ALL = ["Unit", "Month", "Page", "Row", "InvoiceId", "InvoiceNo", "VisitNo", "InvoiceDate", "ListStatus",
            "PatientName", "MRN", "Gender", "Sponsor", "Phone", "Phone10", "Age", "CurrentVisit", "PatientType",
            "Tariff", "InvoiceStatus", "TotalInvoiceAmount", "PatientPayable", "CollectedAmount",
            "InvoiceBalance", "TotalDeposit", "ServiceNames", "Consultant", "Note"]
COLS_UNIQ = ["Unit", "PatientName", "MRN", "Gender", "Age", "Phone", "Phone10"]


def load_cfg():
    cfg = json.loads(json.dumps(DEFAULT_CFG))
    p = APP_DIR / "config.json"
    if p.exists():
        user = json.loads(p.read_text(encoding="utf-8"))
        sel = user.pop("selectors", {})
        cfg.update(user)
        cfg["selectors"].update(sel)
    return cfg


def load_units():
    out = [dict(u) for u in DEFAULT_UNITS]
    p = APP_DIR / "units.json"
    if p.exists():
        for u in json.loads(p.read_text(encoding="utf-8")):
            hit = next((x for x in out if x["name"].lower() == u["name"].lower()), None)
            if hit:
                hit.update({k: v for k, v in u.items() if v})
            else:
                out.append(dict(u))
    return out


# ------------------------------------------------------------------ dates
def safe(name):
    return re.sub(r"[^0-9A-Za-z]+", "_", name).strip("_")


def parse_dmy(s):
    d, m, y = re.split(r"[-/.]", s.strip())
    return date(int(y), int(m), int(d))


def segments(start, end):
    """तारीख़ सीमा को कैलेंडर-महीनों में तोड़ना (पहला/आख़िरी महीना आंशिक हो सकता है)"""
    end = min(end, date.today())
    out, cur = [], start
    while cur <= end:
        last = date(cur.year, cur.month, monthrange(cur.year, cur.month)[1])
        out.append((cur, min(last, end)))
        cur = last + timedelta(days=1)
    return out


# ------------------------------------------------------------------ CSV
def q(v):
    x = "" if v is None else str(v)
    if re.match(r"^[=+@\-\t\r]", x) and not re.match(r"^-?\d+(\.\d+)?$", x):
        x = "'" + x
    return '"' + x.replace('"', '""') + '"'


def write_csv(path, rows, cols):
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        f.write(",".join(cols) + "\n")
        for r in rows:
            f.write(",".join(
                f'="{r[c]}"' if c in ("Phone", "Phone10") and r.get(c) else q(r.get(c))
                for c in cols) + "\n")


def read_csv_rows(path):
    import csv as _csv
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = list(_csv.DictReader(f))
    for r in rows:
        for c in ("Phone", "Phone10"):
            if (r.get(c) or "").startswith('="'):
                r[c] = r[c][2:-1]
    return rows


# ------------------------------------------------------------------ tracker (process.txt + state.json)
def pid_alive(pid):
    if not pid:
        return False
    if os.name == "nt":
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, int(pid))
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k.GetExitCodeProcess(h, ctypes.byref(code))
        k.CloseHandle(h)
        return bool(ok) and code.value == 259          # STILL_ACTIVE
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


class Tracker:
    """process.txt (live log) + state.json (GUI इसे पढ़कर स्थिति दिखाता है, भले रन अलग प्रोसेस में हो)"""

    def __init__(self, out_dir):
        self.out = out_dir
        self.path = out_dir / "process.txt"
        self.state_path = out_dir / "state.json"
        self.lock = threading.Lock()
        self.total = self.done = self.failed = self.skipped = self.running = 0
        self.active, self.fatal, self.pid = True, "", os.getpid()
        self.jobs = {}
        self._last = 0.0

    def pending(self):
        return self.total - self.done - self.skipped - self.failed

    def save(self, force=False):
        now = time.time()
        if not force and now - self._last < 1.5:
            return
        self._last = now
        st = {"pid": self.pid, "active": self.active, "fatal": self.fatal, "total": self.total,
              "done": self.done, "skipped": self.skipped, "failed": self.failed, "running": self.running,
              "updated": time.strftime("%Y-%m-%d %H:%M:%S"), "jobs": self.jobs}
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def line(self, msg):
        with self.lock:
            s = (f"{time.strftime('%Y-%m-%d %H:%M:%S')} | पूरा {self.done + self.skipped}/{self.total}"
                 f" | बाकी {self.pending()} | चल रहे {self.running} | fail {self.failed} | {msg}")
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(s + "\n")
                f.flush()
            self.save()

    def add_job(self, jid, unit, period):
        self.jobs[jid] = [unit, period, "⏳ कतार में", "", ""]

    def job(self, jid, status, rows="", secs=""):
        j = self.jobs.get(jid)
        if j:
            j[2], j[3], j[4] = status, rows, secs
        self.save()

    def finish(self):
        self.active = False
        self.save(force=True)


# ------------------------------------------------------------------ browser actions
async def launch(pw, cfg, headless=True):
    for ch in (cfg["browser_channel"], "chrome", "msedge"):
        try:
            return await pw.chromium.launch(channel=ch, headless=headless)
        except Exception:
            continue
    raise RuntimeError("Chrome/Edge नहीं मिला। कंप्यूटर में Google Chrome इंस्टॉल होना चाहिए।")


async def login(page, cfg, user, pwd):
    await page.goto(f"{cfg['base_url']}/rhis/Login.jsf", wait_until="domcontentloaded")
    await page.fill("#j_username", user)
    await page.fill('input[name="j_password"]', pwd)
    await page.click('input[name="Login"]')
    await page.wait_for_load_state("load")
    if "Login.jsf" in page.url:
        raise RuntimeError("लॉगिन नहीं हुआ (यूज़रनेम/पासवर्ड जाँचो)")


async def open_list(page, cfg):
    await page.goto(cfg["base_url"] + LIST_URL_PATH, wait_until="load")
    await page.wait_for_selector(f'[id="{PREFIX}commonSearchButton1"]',
                                 timeout=cfg["nav_timeout_sec"] * 1000, state="attached")


async def read_select(page, selector):
    return await page.evaluate(
        """(sel) => { const s = document.querySelector(sel); if (!s) return null;
            return { value: s.value, options: [...s.options].map(o => ({v: o.value, t: o.text.trim()})) }; }""",
        selector)


async def set_select(page, selector, value):
    await page.evaluate(
        """([sel, v]) => { const s = document.querySelector(sel); s.value = v;
            s.dispatchEvent(new Event('change', {bubbles: true})); }""", [selector, value])


def pick_branch(unit, options):
    if unit.get("branch"):
        for o in options:
            if o["v"] == str(unit["branch"]):
                return o
    needle = (unit.get("match") or unit["name"]).lower()
    hits = [o for o in options if o["v"] and needle in o["t"].lower()]
    if len(hits) == 1:
        return hits[0]
    raise RuntimeError(f"unit '{unit['name']}' Branch dropdown में {'नहीं मिला' if not hits else 'कई बार मिला'} "
                       f"— units.json में उसकी 'branch' ID डालो")


async def switch_unit(page, cfg, unit):
    """Branch बदलता है, Department/Floor चुनता है, Update दबाता है। (branch_id, ब्योरा) लौटाता है"""
    sel = cfg["selectors"]
    await open_list(page, cfg)
    b = await read_select(page, sel["branch"])
    if not b:
        raise RuntimeError("Branch dropdown नहीं मिला — 'Discover' चलाकर selectors जाँचो")
    target = pick_branch(unit, b["options"])
    detail = f"branch={target['t']}"
    if b["value"] != target["v"]:
        await set_select(page, sel["branch"], target["v"])
        # a4j: Department/Floor की सूचियाँ नई branch के हिसाब से दोबारा बनती हैं
        for _ in range(30):
            await page.wait_for_timeout(500)
            d = await read_select(page, sel["dept"])
            if d and any(o["v"] for o in d["options"]):
                break
        await page.wait_for_timeout(800)

        d = await read_select(page, sel["dept"])
        opts = [o for o in d["options"] if o["v"]]
        if not opts:
            raise RuntimeError(f"{unit['name']}: Department सूची खाली आई")
        want = unit.get("dept")
        pick = next((o for o in opts if o["v"] == str(want)), None) if want else None
        if not pick:
            pick = next((o for o in opts if cfg["dept_match"].lower() in o["t"].lower()), opts[0])
        await set_select(page, sel["dept"], pick["v"])
        await page.wait_for_timeout(1500)
        detail += f", dept={pick['t']}"

        f = await read_select(page, sel["floor"])
        if f:
            fopts = [o for o in f["options"] if o["v"]]
            want = unit.get("floor")
            cur_ok = f["value"] and any(o["v"] == f["value"] for o in fopts)
            fpick = next((o for o in fopts if o["v"] == str(want)), None) if want else None
            if fpick:
                await set_select(page, sel["floor"], fpick["v"])
            elif not cur_ok and fopts:
                fpick = fopts[0]
                await set_select(page, sel["floor"], fpick["v"])
            else:
                fpick = next((o for o in fopts if o["v"] == f["value"]), None)
            await page.wait_for_timeout(1200)
            detail += f", floor={fpick['t'] if fpick else '?'}"

        await page.evaluate("(sel) => document.querySelector(sel).click()", sel["update_btn"])
        await page.wait_for_timeout(3500)
    await open_list(page, cfg)
    again = await read_select(page, sel["branch"])
    if not again or again["value"] != target["v"]:
        raise RuntimeError(f"unit बदला नहीं ({unit['name']}): चुनी {target['v']}, अभी {again and again['value']}")
    return target["v"], detail


async def ensure_filters(page):
    for idx, op in ((0, ">="), (1, "<=")):
        pid = f'[id="{PREFIX}{idx}:propertyField1"]'
        val = await page.evaluate("(s)=>document.querySelector(s)?.value", pid)
        if val != "invoice.createdDatetime":
            await page.evaluate(
                """(s) => { const e = document.querySelector(s); e.value = 'invoice.createdDatetime';
                    e.dispatchEvent(new Event('change', {bubbles: true})); }""", pid)
            await page.wait_for_timeout(2500)
            val = await page.evaluate("(s)=>document.querySelector(s)?.value", pid)
            if val != "invoice.createdDatetime":
                raise RuntimeError(f"फ़िल्टर row {idx+1} में 'Invoice Date' सेट नहीं हुआ (अभी: {val})")
        ok = await page.evaluate(
            """([p, op]) => { const sels = [...document.querySelectorAll('select')]
                .filter(s => s.name && s.name.startsWith(p) && [...s.options].some(o => o.value === op));
                if (!sels.length) return null;
                const s = sels[0];
                if (s.value !== op) { s.value = op; s.dispatchEvent(new Event('change', {bubbles: true})); }
                return s.value === op; }""", [f"{PREFIX}{idx}:", op])
        if ok is False:
            raise RuntimeError(f"फ़िल्टर row {idx+1} में '{op}' सेट नहीं हुआ")


WATCH_POLL = 10


def fmt_prog(p):
    st = p.get("stage")
    if st == "search":
        return "Search चल रहा है"
    if st == "list":
        return f"लिस्ट पढ़ रहा: पेज {p.get('page')}, अब तक {p.get('rows')} रो"
    if st == "invoices":
        return f"invoice पेज: {p.get('done')}/{p.get('total')}"
    return str(p)


async def run_watched(page, cfg, job, loc, tr, tag):
    """job चलाता है; progress हर 30 सेकंड में लिखता है; कुछ बदले ही नहीं (stall) तो रोक देता है"""
    task = asyncio.ensure_future(run_job(page, cfg, job, loc))
    t0 = last_change = time.time()
    last, logged = None, None
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=WATCH_POLL)
            if done:
                return task.result()
            now = time.time()
            try:
                p = await page.evaluate("window.__prog || null")
            except Exception:
                p = last
            if p != last:
                last, last_change = p, now
            if p and p != logged and (logged is None or now - getattr(run_watched, "_t", 0) >= 30):
                tr.line(f"… {tag}: {fmt_prog(p)}")
                logged, run_watched._t = p, now
            if now - last_change > cfg["stall_min"] * 60:
                raise asyncio.TimeoutError(f"{cfg['stall_min']} मिनट से कोई progress नहीं बदला")
            if now - t0 > cfg["job_timeout_min"] * 60:
                raise asyncio.TimeoutError("job की कुल समय सीमा पार")
    finally:
        if not task.done():
            task.cancel()


async def run_job(page, cfg, job, expected_loc):
    await open_list(page, cfg)
    info = await read_select(page, cfg["selectors"]["branch"])
    if info and expected_loc and info["value"] != expected_loc:
        raise RuntimeError("unit बीच में बदल गया (शायद एक ही ID के दूसरे सेशन ने बदला)")
    await ensure_filters(page)
    return await page.evaluate(JS_CODE, {
        "START_DATE": job["start"], "END_DATE": job["end"],
        "WORKERS": cfg["invoice_workers"], "PAGE_CONC": cfg["parallel_pages"],
        "PHONE_ONLY": cfg["phone_only"], "SEARCH_WAIT_SEC": cfg["search_wait_sec"],
        "PAGE_WAIT_SEC": cfg["page_wait_sec"], "LATE_WAIT_SEC": cfg["late_wait_sec"],
        "PAGE2_RETRIES": cfg["page2_retries"], "NONE_WAIT_SEC": cfg["none_wait_sec"],
        "VERIFY_TRIES": cfg["verify_tries"], "FETCH_TRIES": cfg["fetch_tries"]})


# ------------------------------------------------------------------ main async runner
async def run_all(cfg, user, pwd, plan, sessions, tr, stop):
    out = tr.out
    jobs = []
    for u, s, e in plan:
        for i, (a, b) in enumerate(segments(s, e)):
            jid = f"{u['name']}|{a.isoformat()}"
            jobs.append({"id": jid, "unit": u, "start": a.isoformat(), "end": b.isoformat(),
                         "month": a.strftime("%Y-%m"),
                         "path": out / f"invoice_{safe(u['name'])}_{a.isoformat()}_to_{b.isoformat()}.csv"})
    tr.total = len(jobs)
    tr.save(force=True)
    tr.line(f"===== नया रन शुरू: {len(plan)} unit, {len(jobs)} jobs, {sessions} सेशन एक साथ =====")

    jq = asyncio.Queue()
    collected, failed = [], []
    for j in jobs:
        tr.add_job(j["id"], j["unit"]["name"], f"{j['start']} → {j['end']}")
        if j["path"].exists() and j["path"].with_suffix(".ok").exists() and j["path"].stat().st_size > 50:
            collected.extend(read_csv_rows(j["path"]))
            tr.skipped += 1
            tr.job(j["id"], "⏭ पहले से बना")
        else:
            jq.put_nowait(j)
    if tr.skipped:
        tr.line(f"{tr.skipped} jobs पहले से जाँचे हुए बने थे, छोड़ दिए")
    legacy = sum(1 for j in jobs if j["path"].exists() and not j["path"].with_suffix(".ok").exists())
    if legacy:
        tr.line(f"ℹ️ {legacy} पुरानी बिना-जाँच वाली फ़ाइलें मिलीं, उन्हें दोबारा चलाया जाएगा")

    async with async_playwright() as pw:
        browser = await launch(pw, cfg, headless=True)

        # पहले एक बार लॉगिन जाँच, ताकि गलत पासवर्ड पर सारे jobs fail न हों
        if jq.qsize():
            ctx0 = await browser.new_context()
            pg0 = await ctx0.new_page()
            try:
                await login(pg0, cfg, user, pwd)
            finally:
                await ctx0.close()
            tr.line("लॉगिन जाँच ठीक ✅")

        async def watcher():
            while not stop.is_set():
                await asyncio.sleep(0.5)
            try:
                await browser.close()
            except Exception:
                pass

        wtask = asyncio.ensure_future(watcher())

        async def flagwatch():                      # GUI का Stop बटन output\\stop.flag बनाता है
            while not stop.is_set():
                if (out / "stop.flag").exists():
                    tr.line("⏹ Stop संकेत मिला, रोक रहा हूँ…")
                    stop.set()
                    return
                await asyncio.sleep(2)

        flagtask = asyncio.ensure_future(flagwatch())

        async def worker(wid):
            ctx = page = None
            logged, current_unit, loc = False, None, None
            try:
                while not stop.is_set():
                    try:
                        job = jq.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    tag = f"[S{wid+1}] {job['unit']['name']} {job['start']}→{job['end']}"
                    tr.running += 1
                    tr.job(job["id"], "🔄 चल रहा")
                    tr.line(f"शुरू {tag}")
                    ok = False
                    for attempt in range(1, cfg["retries"] + 1):
                        if stop.is_set():
                            break
                        try:
                            if not logged:
                                if ctx:
                                    try: await ctx.close()
                                    except Exception: pass
                                ctx = await browser.new_context(viewport={"width": 1400, "height": 900})
                                page = await ctx.new_page()
                                page.set_default_timeout(cfg["nav_timeout_sec"] * 1000)
                                page.on("dialog", lambda d: asyncio.ensure_future(d.accept()))
                                await login(page, cfg, user, pwd)
                                logged, current_unit = True, None
                            if current_unit != job["unit"]["name"]:
                                loc, detail = await switch_unit(page, cfg, job["unit"])
                                current_unit = job["unit"]["name"]
                                tr.line(f"🏥 [S{wid+1}] unit सेट: {job['unit']['name']} ({detail})")
                            t0 = time.time()
                            res = await run_watched(page, cfg, job, loc, tr, tag)
                            if res.get("error"):
                                raise RuntimeError(res["error"])
                            if res.get("incomplete"):
                                raise RuntimeError("अधूरा: " + (res.get("stopReason") or "?"))
                            rows = res["rows"]
                            for r in rows:
                                r["Unit"], r["Month"] = job["unit"]["name"], job["month"]
                            write_csv(job["path"], rows, COLS_ALL)
                            job["path"].with_suffix(".ok").write_text(
                                json.dumps({"rows": len(rows), "single10": bool(res.get("single10")),
                                            "finished": time.strftime("%Y-%m-%d %H:%M:%S")}), encoding="utf-8")
                            if res.get("single10"):
                                tr.line(f"⚠️ {tag}: ठीक 10 रो — पेज 2 का लिंक नहीं मिला, एक बार जाँच लेना")
                            collected.extend(rows)
                            secs = time.time() - t0
                            tr.running -= 1; tr.done += 1; ok = True
                            tr.job(job["id"], "✅ पूरा", len(rows), f"{secs/60:.1f} मि")
                            tr.line(f"✅ पूरा {tag}: {len(rows)} रो, {secs/60:.1f} मिनट"
                                    + (" (कोई invoice नहीं)" if res.get("empty") else ""))
                            break
                        except Exception as e:
                            if stop.is_set():
                                break
                            tr.line(f"⚠️ {tag} कोशिश {attempt}/{cfg['retries']}: {type(e).__name__}: {e}")
                            logged = False
                            await asyncio.sleep(3)
                    if not ok:
                        tr.running -= 1
                        if stop.is_set():
                            tr.job(job["id"], "⏹ रुका")
                        else:
                            tr.failed += 1
                            failed.append(f"{job['unit']['name']} {job['start']}→{job['end']}")
                            tr.job(job["id"], "❌ fail")
                            tr.line(f"❌ FAIL {tag}")
            finally:
                if ctx:
                    try: await ctx.close()
                    except Exception: pass

        n = max(1, min(sessions, jq.qsize() or 1))
        await asyncio.gather(*[worker(i) for i in range(n)], return_exceptions=True)
        wtask.cancel()
        flagtask.cancel()
        if not stop.is_set():
            try: await browser.close()
            except Exception: pass

    # ---- कुल फ़ाइलें ----
    if collected:
        by_unit = {}
        for r in collected:
            by_unit.setdefault(r["Unit"], []).append(r)
        for un, rs in by_unit.items():
            write_csv(out / f"UNIT_{safe(un)}_invoice_full.csv", rs, COLS_ALL)
        uniq = {}
        for r in collected:
            k = (r["Unit"], r.get("MRN") or "K" + (r.get("InvoiceId") or ""))
            if k not in uniq or (not uniq[k].get("Phone") and r.get("Phone")):
                uniq[k] = r
        write_csv(out / "ALL_unique_patients_phone.csv", list(uniq.values()), COLS_UNIQ)
        tr.line(f"📦 कुल रो: {len(collected)} | यूनिक मरीज़: {len(uniq)} | फ़ोल्डर: {out}")
    if stop.is_set():
        tr.line("⏹ रन रोक दिया गया (दोबारा Start करोगे तो बने हुए jobs छूट जाएँगे)")
    elif failed:
        tr.line("❌ fail jobs: " + ", ".join(failed) + " — दोबारा Start दबाओ, सिर्फ़ यही चलेंगे")
    else:
        tr.line("🎉 सब jobs पूरे")


async def discover_async(cfg, user, pwd, path):
    async with async_playwright() as pw:
        browser = await launch(pw, cfg, headless=False)
        page = await (await browser.new_context()).new_page()
        await login(page, cfg, user, pwd)
        await open_list(page, cfg)
        info = await page.evaluate("""() => {
            const o = {selects: [], buttons: []};
            document.querySelectorAll('select').forEach(s => o.selects.push({id: s.id, name: s.name,
                visible: !!s.getClientRects().length, value: s.value,
                options: [...s.options].slice(0, 80).map(x => x.value + ' = ' + x.text.trim())}));
            document.querySelectorAll('input[type=submit],input[type=button],button,a').forEach(b => {
                if (/updatePreSettings|branch|location|unit/i.test(b.id + b.name + b.textContent))
                    o.buttons.push({id: b.id, name: b.name, tag: b.tagName, text: (b.value || b.textContent || '').trim().slice(0, 40)});
            });
            return o; }""")
        path.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
        await page.screenshot(path=str(path.with_suffix(".png")), full_page=True)
        await browser.close()


# ------------------------------------------------------------------ background run
def bg_main(plan_path):
    """अलग (बिना विंडो वाले) प्रोसेस में पूरा रन। GUI बंद होने पर भी यह चलता रहता है।"""
    spec = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    out = Path(spec["out"])
    out.mkdir(exist_ok=True)
    tr = Tracker(out)
    tr.save(force=True)
    pwd = os.environ.pop("RHIS_PWD", "")
    cfg = load_cfg()
    stop = threading.Event()
    try:
        (out / "stop.flag").unlink()
    except FileNotFoundError:
        pass
    plan = [(x["unit"], date.fromisoformat(x["start"]), date.fromisoformat(x["end"])) for x in spec["plan"]]
    try:
        asyncio.run(run_all(cfg, spec["user"], pwd, plan, spec["sessions"], tr, stop))
    except Exception as e:
        tr.fatal = str(e)
        tr.line("❌ गंभीर एरर: " + str(e))
        (out / "error.txt").write_text(traceback.format_exc(), encoding="utf-8")
    finally:
        tr.finish()


def tail(path, n=14):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 12000))
            data = f.read().decode("utf-8", errors="ignore")
        return data.splitlines()[-n:]
    except Exception:
        return []


# ------------------------------------------------------------------ GUI
class App:
    def __init__(self, root):
        self.root = root
        self.cfg = load_cfg()
        self.units = load_units()
        self.ui_q = queue.Queue()
        self.disc_busy = False
        self.bg_alive = False
        self.out = APP_DIR / self.cfg["output_dir"]
        self.row_cache = {}
        self.log_sig = None
        self.shown_fatal = ""
        root.title("RHIS Extractor — Shalby")
        root.geometry("1180x900")
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.build()
        self.poll()
        self.poll_state()

    def build(self):
        r = self.root
        top = ttk.LabelFrame(r, text=" 1) RHIS लॉगिन ")
        top.pack(fill="x", padx=10, pady=(10, 4))
        ttk.Label(top, text="ID:").grid(row=0, column=0, padx=6, pady=6)
        self.e_user = ttk.Entry(top, width=18); self.e_user.grid(row=0, column=1)
        ttk.Label(top, text="Password:").grid(row=0, column=2, padx=6)
        self.e_pwd = ttk.Entry(top, width=18, show="•"); self.e_pwd.grid(row=0, column=3)
        ttk.Label(top, text="एक साथ सेशन:").grid(row=0, column=4, padx=(18, 6))
        self.sess = tk.IntVar(value=self.cfg["sessions"])
        ttk.Spinbox(top, from_=1, to=20, width=4, textvariable=self.sess).grid(row=0, column=5)
        ttk.Label(top, text="(ज़्यादा = तेज़, पर सर्वर पर भार)", foreground="#64748b").grid(row=0, column=6, padx=6)

        mid = ttk.LabelFrame(r, text=" 2) Unit चुनो और हर unit की तारीख़ सीमा (DD-MM-YYYY) ")
        mid.pack(fill="x", padx=10, pady=4)
        bar = ttk.Frame(mid); bar.pack(fill="x", padx=6, pady=4)
        ttk.Button(bar, text="✔ सब चुनो", command=lambda: self.set_all(True)).pack(side="left")
        ttk.Button(bar, text="✖ सब हटाओ", command=lambda: self.set_all(False)).pack(side="left", padx=6)
        ttk.Button(bar, text="पहली चुनी unit की तारीख़ सब चुनी units में लगाओ", command=self.copy_dates).pack(side="left", padx=6)

        grid = ttk.Frame(mid); grid.pack(fill="x", padx=6, pady=4)
        for g in range((len(self.units) + 6) // 7):
            for c, t in enumerate(("", "Unit", "From", "To")):
                ttk.Label(grid, text=t, font=("Segoe UI", 9, "bold")).grid(row=0, column=g * 5 + c, padx=6, sticky="w")
        today = date.today()
        d_from = date(today.year, 1, 1).strftime("%d-%m-%Y")
        d_to = today.strftime("%d-%m-%Y")
        self.rows = []
        per_col = 7
        for i, u in enumerate(self.units):
            col, rr = (i // per_col) * 5, i % per_col + 1
            v = tk.BooleanVar(value=False)
            f, t = tk.StringVar(value=d_from), tk.StringVar(value=d_to)
            ttk.Checkbutton(grid, variable=v).grid(row=rr, column=col)
            ttk.Label(grid, text=u["name"], width=19).grid(row=rr, column=col + 1, sticky="w")
            ttk.Entry(grid, textvariable=f, width=11).grid(row=rr, column=col + 2, padx=2, pady=1)
            ttk.Entry(grid, textvariable=t, width=11).grid(row=rr, column=col + 3, padx=2, pady=1)
            self.rows.append((u, v, f, t))

        act = ttk.Frame(r); act.pack(fill="x", padx=10, pady=6)
        self.b_start = ttk.Button(act, text="▶ Start (बैकग्राउंड में)", command=self.start); self.b_start.pack(side="left")
        self.b_stop = ttk.Button(act, text="⏹ Stop", command=self.on_stop, state="disabled"); self.b_stop.pack(side="left", padx=6)
        ttk.Button(act, text="📂 output फ़ोल्डर", command=self.open_out).pack(side="left", padx=6)
        ttk.Button(act, text="📄 process.txt खोलो", command=self.open_log).pack(side="left")
        self.b_disc = ttk.Button(act, text="🔍 Discover (unit जानकारी)", command=self.discover); self.b_disc.pack(side="right")
        ttk.Label(r, text="Start के बाद यह ऐप बंद कर सकते हो — काम बैकग्राउंड में चलता रहेगा। "
                          "बस PC चालू रहे, sleep/log-off/shutdown न हो। दोबारा खोलने पर स्थिति यहीं दिखेगी।",
                  foreground="#1d4ed8").pack(anchor="w", padx=12)

        self.lbl = ttk.Label(r, text="तैयार")
        self.lbl.pack(anchor="w", padx=12, pady=(4, 0))
        self.pb = ttk.Progressbar(r, mode="determinate"); self.pb.pack(fill="x", padx=10, pady=(2, 6))

        cols = ("unit", "period", "status", "rows", "time")
        self.tree = ttk.Treeview(r, columns=cols, show="headings", height=11)
        for c, t, w in (("unit", "Unit", 130), ("period", "तारीख़ सीमा", 220), ("status", "स्थिति", 140),
                        ("rows", "रो", 80), ("time", "समय", 80)):
            self.tree.heading(c, text=t); self.tree.column(c, width=w, anchor="w")
        self.tree.tag_configure("done", foreground="#15803d")
        self.tree.tag_configure("fail", foreground="#b91c1c")
        self.tree.tag_configure("run", foreground="#1d4ed8")
        sb = ttk.Scrollbar(r, command=self.tree.yview); self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(fill="both", expand=True, padx=(10, 0), side="top")
        self.logbox = scrolledtext.ScrolledText(r, height=9, font=("Consolas", 9), state="disabled")
        self.logbox.pack(fill="x", padx=10, pady=8)

    # ---- helpers
    def set_all(self, val):
        for _, v, _, _ in self.rows:
            v.set(val)

    def copy_dates(self):
        chosen = [x for x in self.rows if x[1].get()]
        if not chosen:
            return
        f, t = chosen[0][2].get(), chosen[0][3].get()
        for _, v, vf, vt in chosen:
            vf.set(f); vt.set(t)

    def open_out(self):
        self.out.mkdir(exist_ok=True)
        if os.name == "nt":
            os.startfile(self.out)

    def open_log(self):
        p = self.out / "process.txt"
        if p.exists() and os.name == "nt":
            os.startfile(p)
        else:
            messagebox.showinfo("process.txt", "अभी process.txt नहीं बनी (Start के बाद बनेगी)।")

    def set_log(self, lines):
        self.logbox.configure(state="normal")
        self.logbox.delete("1.0", "end")
        self.logbox.insert("end", "\n".join(lines))
        self.logbox.see("end")
        self.logbox.configure(state="disabled")

    def refresh_buttons(self):
        idle = not self.bg_alive and not self.disc_busy
        self.b_start.configure(state="normal" if idle else "disabled")
        self.b_disc.configure(state="normal" if idle else "disabled")
        self.b_stop.configure(state="normal" if self.bg_alive else "disabled")

    def creds(self):
        u, p = self.e_user.get().strip(), self.e_pwd.get()
        if not u or not p:
            messagebox.showwarning("लॉगिन", "ID और Password भरो।")
            return None
        return u, p

    # ---- actions
    def start(self):
        c = self.creds()
        if not c:
            return
        plan = []
        for u, v, f, t in self.rows:
            if not v.get():
                continue
            try:
                s, e = parse_dmy(f.get()), parse_dmy(t.get())
            except Exception:
                messagebox.showwarning("तारीख़", f"{u['name']}: तारीख़ DD-MM-YYYY में लिखो।"); return
            if s > e:
                messagebox.showwarning("तारीख़", f"{u['name']}: From, To से बड़ी है।"); return
            plan.append((u, s, e))
        if not plan:
            messagebox.showwarning("Unit", "कम से कम एक unit चुनो।"); return
        total_jobs = sum(len(segments(s, e)) for _, s, e in plan)
        if not messagebox.askyesno("पक्का?", f"{len(plan)} unit, कुल {total_jobs} महीने-jobs बैकग्राउंड में चलेंगे।\n"
                                             "शुरू करने के बाद आप यह ऐप बंद कर सकते हो।\n\nशुरू करें?"):
            return
        self.out.mkdir(exist_ok=True)
        for old in ("state.json", "stop.flag"):
            try:
                (self.out / old).unlink()
            except FileNotFoundError:
                pass
        spec = {"user": c[0], "sessions": max(1, min(20, int(self.sess.get()))), "out": str(self.out),
                "plan": [{"unit": u, "start": s.isoformat(), "end": e.isoformat()} for u, s, e in plan]}
        plan_path = self.out / "plan.json"          # पासवर्ड इसमें नहीं लिखा जाता
        plan_path.write_text(json.dumps(spec, ensure_ascii=False, indent=1), encoding="utf-8")

        env = os.environ.copy()
        env["RHIS_PWD"] = c[1]
        env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"   # exe अपने ही exe को चलाए तो नई temp-डायरेक्टरी ले
        env.pop("_MEIPASS2", None)
        cmd = [sys.executable, "--bg", str(plan_path)] if FROZEN else \
              [sys.executable, str(Path(__file__).resolve()), "--bg", str(plan_path)]
        kw = dict(env=env, cwd=str(APP_DIR), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                  stderr=subprocess.DEVNULL, close_fds=True)
        if os.name == "nt":
            kw["creationflags"] = 0x00000008 | 0x00000200 | 0x08000000   # DETACHED | NEW_GROUP | NO_WINDOW
        else:
            kw["start_new_session"] = True
        try:
            subprocess.Popen(cmd, **kw)
        except Exception as e:
            messagebox.showerror("एरर", f"बैकग्राउंड रन शुरू नहीं हुआ: {e}")
            return
        self.row_cache.clear()
        self.tree.delete(*self.tree.get_children())
        self.shown_fatal = ""
        self.lbl.configure(text="बैकग्राउंड रन शुरू हो रहा है…")
        self.bg_alive = True
        self.refresh_buttons()

    def on_stop(self):
        if messagebox.askyesno("Stop", "रोकें? चल रहे jobs अधूरे छूट जाएँगे (बने हुए महीने सुरक्षित हैं)।"):
            self.out.mkdir(exist_ok=True)
            (self.out / "stop.flag").write_text("stop", encoding="utf-8")
            self.lbl.configure(text="Stop संकेत भेज दिया, रुकने में थोड़ा समय लगेगा…")

    def discover(self):
        c = self.creds()
        if not c:
            return
        self.disc_busy = True
        self.refresh_buttons()
        path = APP_DIR / "discover.txt"

        def go():
            try:
                asyncio.run(discover_async(self.cfg, c[0], c[1], path))
                self.ui_q.put(("info", f"discover.txt और discover.png बन गईं:\n{APP_DIR}"))
            except Exception as e:
                self.ui_q.put(("fatal", str(e)))
            finally:
                self.ui_q.put(("finished",))
        threading.Thread(target=go, daemon=True).start()

    def on_close(self):
        if self.bg_alive:
            messagebox.showinfo("बैकग्राउंड रन चालू है",
                                "ऐप बंद करने पर भी रन चलता रहेगा।\nस्थिति के लिए output\\process.txt देखो, "
                                "या यह ऐप दोबारा खोलो।\n\nध्यान रहे: PC sleep/log-off/shutdown न हो।")
        self.root.destroy()

    # ---- state.json से स्थिति दिखाना (बैकग्राउंड रन अलग प्रोसेस में है)
    def poll_state(self):
        try:
            st = None
            try:
                st = json.loads((self.out / "state.json").read_text(encoding="utf-8"))
            except Exception:
                pass
            alive = False
            if st:
                alive = bool(st.get("active")) and pid_alive(st.get("pid"))
                total, done, failed = st["total"], st["done"] + st["skipped"], st["failed"]
                self.pb.configure(maximum=max(total, 1), value=done + failed)
                msg = (f"कुल {total} | पूरा {done} | बाकी {total - done - failed} | "
                       f"चल रहे {st['running']} | fail {failed} | अपडेट {st['updated']}")
                if st.get("active") and not alive:
                    msg += "  ⚠️ बैकग्राउंड रन अचानक रुक गया (PC बंद/log-off?) — दोबारा Start करो"
                elif not st.get("active"):
                    msg += "  ✔ रन ख़त्म"
                self.lbl.configure(text=msg)
                for jid, (unit, period, status, rows, secs) in st["jobs"].items():
                    vals = (unit, period, status, rows, secs)
                    if self.row_cache.get(jid) == vals:
                        continue
                    tag = "done" if status[:1] in ("✅", "⏭") else "fail" if status[:1] == "❌" else "run"
                    if jid in self.row_cache:
                        self.tree.item(jid, values=vals, tags=(tag,))
                    else:
                        self.tree.insert("", "end", iid=jid, values=vals, tags=(tag,))
                    self.row_cache[jid] = vals
                fatal = st.get("fatal") or ""
                if fatal and fatal != self.shown_fatal:
                    self.shown_fatal = fatal
                    messagebox.showerror("एरर", fatal)
            lp = self.out / "process.txt"
            if lp.exists():
                sig = (lp.stat().st_mtime, lp.stat().st_size)
                if sig != self.log_sig:
                    self.log_sig = sig
                    self.set_log(tail(lp))
            self.bg_alive = alive
            self.refresh_buttons()
        except Exception:
            pass
        self.root.after(2000, self.poll_state)

    def poll(self):
        try:
            while True:
                ev = self.ui_q.get_nowait()
                if ev[0] == "fatal":
                    messagebox.showerror("एरर", ev[1])
                elif ev[0] == "info":
                    messagebox.showinfo("हो गया", ev[1])
                elif ev[0] == "finished":
                    self.disc_busy = False
                    self.refresh_buttons()
        except queue.Empty:
            pass
        self.root.after(300, self.poll)


def main():
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista" if os.name == "nt" else "clam")
    except Exception:
        pass
    App(root)
    root.mainloop()


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--bg":
        bg_main(sys.argv[2])
    else:
        main()
