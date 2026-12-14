async (cfg) => {
  // V8 console script का headless रूप: कोई पैनल/alert/CSV नहीं, नतीजा return होता है
  const { START_DATE, END_DATE, WORKERS, PAGE_CONC, PHONE_ONLY, SEARCH_WAIT_SEC } = cfg;
  // इंतज़ार की सेटिंग (config.json से आती हैं; सर्वर धीमा हो तो बढ़ाओ)
  const PAGE_WAIT_SEC = cfg.PAGE_WAIT_SEC || 60;        // क्लिक के बाद टेबल बदलने का इंतज़ार
  const LATE_WAIT_SEC = cfg.LATE_WAIT_SEC || 90;        // टेबल न बदली तो देर से बदलने का अतिरिक्त इंतज़ार
  const PAGE2_RETRIES = cfg.PAGE2_RETRIES || 6;         // पेज 2 के लिए कोशिशें
  const NONE_WAIT_SEC = cfg.NONE_WAIT_SEC || 5;         // पेज 2 का लिंक न दिखे तो हर बार इतना रुकना
  const VERIFY_TRIES = cfg.VERIFY_TRIES || 8;           // हर पेज की जाँच/दोबारा खींचने की कोशिशें
  const FETCH_TRIES = cfg.FETCH_TRIES || 5;             // पेज/invoice रिक्वेस्ट की कोशिशें
  const PREFIX = "patientInvoicesListPage:searchTable1:";
  const TABLE_ID = 'patientInvoicesListPage:invoicesDataTable';
  const SEARCH_BTN_ID = PREFIX + 'commonSearchButton1';
  const ROWS_PER_PAGE = 10;

  const logs = [];
  const log = (...a) => logs.push(a.join(' '));
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const clean = s => (s || '').replace(/\u00a0|&nbsp;/g, ' ').replace(/\s+/g, ' ').trim();
  const pad = n => String(n).padStart(2, '0');
  const localDate = d => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  const fmtPortal = v => new Date(v + "T00:00:00").toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric" });
  const parsePortal = v => { const d = new Date(v); return isNaN(d) ? null : localDate(d); };
  const dateInput = i => document.getElementById(PREFIX + i + ":calendarValueField1InputDate");
  const dateHidden = i => document.getElementById(PREFIX + i + ":calendarValueField1InputCurrentDate");

  const fail = m => ({ error: m, logs });
  const prog = o => { window.__prog = o; };
  prog({ stage: 'start' });

  function ajaxBusy() {
    const el = document.getElementById('_viewRoot:status:start');
    return !!(el && el.getClientRects().length &&
      getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none');
  }
  function liveScroller() {
    const list = [...document.querySelectorAll('.rich-datascr')]
      .filter(e => e.getClientRects().length && !/patQAFormId/.test(e.id) && !e.closest('[id^="patQAFormId"]'));
    return list.find(e => /patientInvoicesListPage/.test(e.id)) || (list.length === 1 ? list[0] : null);
  }
  function livePage() {
    const sc = liveScroller();
    if (!sc) return null;
    const a = sc.querySelector('.rich-datascr-act:not(.rich-datascr-inact)');
    const n = clean(a?.textContent);
    return /^\d+$/.test(n) ? Number(n) : null;
  }
  function firstRowSig() {
    const t = document.getElementById(TABLE_ID);
    const tr = t && [...t.querySelectorAll('tr.rich-table-row')].find(r => r.closest('table') === t);
    return tr ? clean(tr.textContent).slice(0, 120) : '';
  }

  // ---- 0) तारीख़ें + Search ----
  if (!dateInput(0) || !dateInput(1) || !document.getElementById(SEARCH_BTN_ID))
    return fail('तारीख़ फ़ील्ड/Search बटन नहीं मिले (Invoice List पेज नहीं खुला?)');

  function setPortalDate(idx, dateStr) {
    const [y, m, dd] = dateStr.split('-').map(Number);
    const dt = new Date(y, m - 1, dd);
    const input = dateInput(idx), hidden = dateHidden(idx);
    const comp = document.getElementById(PREFIX + idx + ":calendarValueField1")?.component;
    try { if (comp && typeof comp.selectDate === 'function') comp.selectDate(dt); } catch (e) { log('selectDate एरर: ' + e.message); }
    if (parsePortal(input.value) !== dateStr) {
      input.value = fmtPortal(dateStr);
      if (hidden) hidden.value = `${pad(m)}/${y}`;
      input.dispatchEvent(new Event('change', { bubbles: true }));
    }
    return parsePortal(input.value) === dateStr;
  }
  if (!setPortalDate(0, START_DATE) || !setPortalDate(1, END_DATE))
    return fail('पोर्टल में तारीख़ें नहीं भर पाईं');

  prog({ stage: 'search' });
  const oldTable = document.getElementById(TABLE_ID);
  const oldSig = firstRowSig();
  document.getElementById(SEARCH_BTN_ID).click();
  let changed = false;
  for (let i = 0; i < SEARCH_WAIT_SEC * 4; i++) {
    await sleep(250);
    const t = document.getElementById(TABLE_ID);
    if (t && !ajaxBusy() && (t !== oldTable || firstRowSig() !== oldSig)) { changed = true; break; }
  }
  await sleep(1200);
  if (!changed) log('टेबल नहीं बदली (रिज़ल्ट वही या सर्वर धीमा)');
  if (parsePortal(dateInput(0)?.value) !== START_DATE || parsePortal(dateInput(1)?.value) !== END_DATE)
    return fail('Search के बाद पोर्टल में तारीख़ें बदली दिखीं: ' + dateInput(0)?.value + ' -> ' + dateInput(1)?.value);

  // ---- चरण A: लिस्ट ----
  const blank = { Phone: '', Phone10: '', Age: '', CurrentVisit: '', PatientType: '', Tariff: '',
    InvoiceStatus: '', TotalInvoiceAmount: '', PatientPayable: '', CollectedAmount: '',
    InvoiceBalance: '', TotalDeposit: '', ServiceNames: '', Consultant: '' };
  const NOT_OPENED = 'invoice पेज खुला ही नहीं';
  const NO_LINK_NOTE = 'invoice लिंक पहचाना नहीं (Draft/रिपोर्ट लिंक?)';

  const results = [], seen = new Set(), pagesLog = [];
  let stopReason = '', incomplete = false, pageSize = 0, pageNo = 1, fastMode = false;

  function getColMap() {
    const t = document.getElementById(TABLE_ID);
    if (!t) return null;
    const heads = [...t.querySelectorAll('thead th, thead td')].map(h => clean(h.innerText).toLowerCase());
    const ci = n => heads.findIndex(h => h.includes(n));
    return { name: ci('patient name'), visit: ci('visit no'), inv: ci('invoice no'),
      date: ci('invoice date'), spon: ci('sponsor name'), stat: ci('invoice status') };
  }
  const COL = getColMap();
  const liveTable = document.getElementById(TABLE_ID);
  const sampleRow = liveTable && [...liveTable.querySelectorAll('tr.rich-table-row')].find(r => r.closest('table') === liveTable);
  const CELLS = sampleRow ? sampleRow.cells.length : 0;
  if (!COL || !CELLS) return { rows: [], pagesLog: [], empty: true, logs };

  const keyOf = r => r.InvoiceId ? 'I' + r.InvoiceId : r.InvoiceNo ? 'N' + r.InvoiceNo :
    'X' + [r.InvoiceDate, r.PatientName, r.VisitNo, r.Sponsor].join('|');

  function parseRows(root) {
    root.querySelectorAll('script,style').forEach(e => e.remove());
    const out = [];
    root.querySelectorAll('tr.rich-table-row').forEach(tr => {
      if (tr.cells.length !== CELLS) return;
      if (tr.parentElement && tr.parentElement.tagName !== 'TBODY') return;
      const m = tr.outerHTML.match(/invoiceBillingForm\/view\/(\d+)/);
      const tds = [...tr.cells].map(td => clean(td.textContent));
      const raw = tds[COL.name] || '';
      const nm = raw.match(/^(.*?)\s+([A-Z]{2,5}-?\d{4,})\S*\s*,\s*([A-Za-z]+)\s*$/);
      out.push({
        InvoiceId: m ? m[1] : '', InvoiceNo: tds[COL.inv] || '', VisitNo: tds[COL.visit] || '',
        InvoiceDate: tds[COL.date] || '', ListStatus: COL.stat >= 0 ? (tds[COL.stat] || '') : '',
        PatientName: nm ? nm[1] : raw, MRN: nm ? nm[2] : '', Gender: nm ? nm[3] : '',
        Sponsor: tds[COL.spon] || ''
      });
    });
    return out;
  }
  const readDom = () => { const t = document.getElementById(TABLE_ID); return t ? parseRows(t.cloneNode(true)) : []; };
  function addRows(rows, pg) {
    let added = 0;
    rows.forEach((r, i) => {
      const k = keyOf(r);
      if (seen.has(k)) return;
      seen.add(k);
      results.push({ Page: pg, Row: i + 1, ...r, ...blank, Note: r.InvoiceId ? NOT_OPENED : NO_LINK_NOTE });
      added++;
    });
    return added;
  }
  const countDupes = rows => rows.filter(r => seen.has(keyOf(r))).length;

  let tmpl = null;
  const xOpen = XMLHttpRequest.prototype.open, xSend = XMLHttpRequest.prototype.send;
  function hookOn() {
    XMLHttpRequest.prototype.open = function (m, u) { this.__u = u; return xOpen.apply(this, arguments); };
    XMLHttpRequest.prototype.send = function (b) {
      try {
        if (typeof b === 'string' && /(^|&)AJAXREQUEST=/.test(b) && /(^|&)ajaxSingle=[^&]*invoicesDataTable/.test(b))
          tmpl = { url: this.__u, body: b };
      } catch (e) {}
      return xSend.apply(this, arguments);
    };
  }
  function hookOff() { XMLHttpRequest.prototype.open = xOpen; XMLHttpRequest.prototype.send = xSend; }

  async function fetchPage(p) {
    const enc = (tmpl.body.match(/(?:^|&)ajaxSingle=([^&]*)/) || [])[1];
    const re = new RegExp('(^|&)' + enc.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '=[^&]*');
    const body = tmpl.body.replace(re, (m0, a) => a + enc + '=' + p);
    let lastErr;
    for (let k = 0; k < FETCH_TRIES; k++) {
      try {
        const r = await fetch(tmpl.url, { method: 'POST', credentials: 'include',
          headers: { 'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8' }, body });
        const text = await r.text();
        const doc = new DOMParser().parseFromString(text, 'text/html');
        const a = doc.querySelector('.rich-datascr-act:not(.rich-datascr-inact)');
        const n = clean(a?.textContent);
        return { rows: parseRows(doc.body || doc.documentElement),
          act: /^\d+$/.test(n) ? Number(n) : null, ok: /invoicesDataTable|rich-datascr/.test(text) };
      } catch (e) { lastErr = e; await sleep(1000 * (k + 1)); }
    }
    throw lastErr;
  }

  async function getVerifiedPage(p, first, solo) {
    let res = (first && !first.err) ? first : null;
    let fromBatch = !!res && !solo, refetched = false, lastMsg = first?.err ? first.err.message : '';
    let beyondVotes = 0, lastSig = '', weird = false;
    for (let k = 0; k < VERIFY_TRIES; k++) {
      if (!res) {
        try { res = await fetchPage(p); fromBatch = false; refetched = true; }
        catch (e) { lastMsg = e.message; await sleep(500 * (k + 1)); continue; }
      }
      const rows = res.rows, dupes = countDupes(rows), actOk = res.act === null || res.act === p;
      if (fromBatch) {
        if (actOk && dupes === 0 && rows.length === pageSize) return { ...res, refetched };
        res = null; continue;
      }
      const beyondish = rows.length === 0 || dupes === rows.length;
      if (beyondish) {
        if (rows.length === 0 && !res.ok) weird = true;
        if (++beyondVotes >= 2) return { rows: [], act: res.act, beyond: true, weird, refetched };
        res = null; await sleep(500); continue;
      }
      if (!actOk || dupes > 0) { res = null; await sleep(400); continue; }
      if (rows.length === pageSize) return { ...res, refetched };
      const sig = rows.map(keyOf).join(',');
      if (sig === lastSig) return { ...res, last: true, refetched };
      lastSig = sig; res = null; await sleep(400);
    }
    throw new Error(`पेज ${p} सत्यापित नहीं हो पाया${lastMsg ? ' (' + lastMsg + ')' : ''}`);
  }

  // लौटाता है: 'ok' (अगला पेज खुल गया), 'none' (अगले पेज का लिंक ही नहीं), 'fail' (क्लिक हुआ पर टेबल नहीं बदली)
  async function goNext() {
    const before = firstRowSig();
    const sc = liveScroller();
    if (!sc) return 'none';
    const cur = livePage() || window.__pg || 1;
    const want = String(cur + 1);
    const target = [...sc.querySelectorAll('td,a,button,span')]
      .filter(e => clean(e.textContent) === want && ![...e.children].some(c => clean(c.textContent) === want))
      .find(e => !e.closest('[aria-disabled="true"], .rich-datascr-act'));
    if (!target) return 'none';
    target.click();
    window.__pg = cur + 1;
    for (let i = 0; i < PAGE_WAIT_SEC * 10; i++) {
      await sleep(100);
      const now = firstRowSig(), pg = livePage();
      if (now && now !== before && (pg === null || pg === cur + 1) && !ajaxBusy()) {
        await sleep(350);
        if (firstRowSig() === now) return 'ok';
      }
    }
    return 'fail';
  }

  // InvoiceDate "30/06/2021 22:42" -> "2021-06-30"
  const isoOf = s => { const m = (s || '').match(/(\d{2})\/(\d{2})\/(\d{4})/); return m ? `${m[3]}-${m[2]}-${m[1]}` : ''; };
  const outOfRange = rows => rows.filter(r => { const d = isoOf(r.InvoiceDate); return d && (d < START_DATE || d > END_DATE); }).length;

  window.__pg = 1;
  const rows1 = readDom();
  if (!rows1.length) return { rows: [], pagesLog: [], empty: true, logs };
  if (livePage() !== null && livePage() !== 1) return fail('पोर्टल पेज 1 पर नहीं है');
  if (outOfRange(rows1) > 0)
    return fail('Search का नतीजा चुनी तारीख़ों (' + START_DATE + ' → ' + END_DATE + ') का नहीं दिखा, पहली रो: ' + rows1[0].InvoiceDate);
  pageSize = rows1.length;
  addRows(rows1, 1);
  prog({ stage: 'list', page: 1, rows: results.length });
  pagesLog.push({ page: 1, rows: rows1.length, new: rows1.length, status: 'OK' });
  let listDone = rows1.length < ROWS_PER_PAGE;

  let rows2 = null, single10 = false;
  if (!listDone) {
    const sig1 = firstRowSig();
    hookOn();
    let g = await goNext();
    for (let t = 0; t < PAGE2_RETRIES && g !== 'ok'; t++) {
      if (g === 'fail') {
        // क्लिक हो चुका था, टेबल देर से बदल रही हो सकती है: 40 सेकंड तक इंतज़ार
        for (let i = 0; i < LATE_WAIT_SEC * 10; i++) {
          await sleep(100);
          if (livePage() === 2 && firstRowSig() !== sig1 && !ajaxBusy()) { await sleep(350); g = 'ok'; break; }
        }
        if (g === 'ok') break;
        window.__pg = 1;
      } else {
        await sleep(NONE_WAIT_SEC * 1000);
      }
      g = await goNext();
    }
    hookOff();
    if (g === 'none') {
      listDone = true; single10 = true;
      log('पेज 2 का लिंक नहीं मिला: ठीक 10 रो वाला इकलौता पेज माना');
    } else if (g !== 'ok') {
      stopReason = 'पेज 2 नहीं खुला (टेबल नहीं बदली), सर्वर धीमा?'; incomplete = true; listDone = true;
    } else {
      rows2 = readDom();
      if (rows2.length === 0 || countDupes(rows2) > 0 || (livePage() !== null && livePage() !== 2)) {
        stopReason = 'पेज 2 सत्यापित नहीं हुआ'; incomplete = true; listDone = true; rows2 = null;
      } else {
        addRows(rows2, 2); pageNo = 2;
        const isLast2 = rows2.length < pageSize;
        pagesLog.push({ page: 2, rows: rows2.length, new: rows2.length, status: isLast2 ? 'LAST' : 'OK' });
        if (isLast2) listDone = true;
      }
    }
  }
  hookOff();

  if (!listDone) {
    if (tmpl && rows2 && rows2.length === pageSize) {
      fastMode = true;
      let conc = PAGE_CONC, page = 3, finished = false;
      while (!finished) {
        const n = conc, nums = [];
        for (let k = 0; k < n; k++) nums.push(page + k);
        const batch = await Promise.all(nums.map(pg => fetchPage(pg).catch(e => ({ err: e }))));
        if (conc > 1 && batch.every(b => !b.err && b.act === null)) { conc = 1; continue; }
        let refetched = 0;
        for (let k = 0; k < n && !finished; k++) {
          const pg = nums[k];
          let res;
          try { res = await getVerifiedPage(pg, batch[k], n === 1); }
          catch (e) { stopReason = e.message; incomplete = true; finished = true; break; }
          if (res.refetched) refetched++;
          if (res.beyond) {
            pagesLog.push({ page: pg, rows: 0, new: 0, status: 'BEYOND_LAST' });
            if (res.weird) { stopReason = 'आख़िरी पेज के आगे का जवाब असामान्य (सेशन/लॉगिन?)'; incomplete = true; }
            finished = true; break;
          }
          const added = addRows(res.rows, pg);
          pageNo = pg;
          prog({ stage: 'list', page: pg, rows: results.length });
          pagesLog.push({ page: pg, rows: res.rows.length, new: added, status: res.last ? 'LAST' : 'OK' });
          if (res.last) finished = true;
        }
        if (!finished && conc > 1 && refetched >= Math.ceil(n / 2)) conc = Math.max(1, conc >> 1);
        page += n;
      }
    } else {
      let p = 2;
      while (true) {
        const g = await goNext();
        if (g === 'none') break;
        if (g === 'fail') { stopReason = `पेज ${p + 1} नहीं खुला (टेबल नहीं बदली)`; incomplete = true; break; }
        p++; pageNo = p;
        const rows = readDom();
        if (rows.length === 0 || countDupes(rows) > 0 || (livePage() !== null && livePage() !== p)) {
          stopReason = `पेज ${p} सत्यापित नहीं हुआ`; incomplete = true; break;
        }
        addRows(rows, p);
        prog({ stage: 'list', page: p, rows: results.length });
        const isLast = rows.length < pageSize;
        pagesLog.push({ page: p, rows: rows.length, new: rows.length, status: isLast ? 'LAST' : 'OK' });
        if (isLast) break;
      }
    }
  }
  hookOff();
  log(`लिस्ट पूरी: ${results.length} रो, mode=${fastMode ? 'fast' : 'normal'}`);

  const badRange = outOfRange(results);
  if (badRange > 0) { incomplete = true; stopReason = badRange + ' रो चुनी तारीख़ सीमा से बाहर की मिलीं'; }

  // अधूरी लिस्ट: Python इस job को दोबारा चलाएगा
  if (incomplete) return { rows: results, pagesLog, incomplete: true, stopReason, logs };

  // ---- चरण B: हर invoice का view ----
  function parseView(html) {
    const doc = new DOMParser().parseFromString(html, 'text/html');
    let svc = [], svcErr = '';
    const jr = doc.getElementById('jsonRowData');
    if (jr) { try { svc = JSON.parse(jr.getAttribute('value') || '[]'); } catch (e) { svcErr = 'सर्विस का JSON नहीं पढ़ पाया'; } }
    else svcErr = 'सर्विस का डेटा पेज में नहीं मिला';
    const invStatus = doc.getElementById('invoiceFormId:invoiceStatus')?.getAttribute('value') || '';
    doc.querySelectorAll('script,style').forEach(e => e.remove());
    const text = clean(doc.body ? doc.body.textContent : '');
    const i = text.indexOf('MRNO');
    if (i < 0) return null;
    const head = text.slice(i, i + 3000);
    const hv = re => { const m = head.match(re); return m ? clean(m[1]) : ''; };
    const nv = re => { const m = text.match(re); return m ? m[1].replace(/,/g, '') : ''; };
    const uniq = a => [...new Set(a.filter(Boolean))];
    const items = svc.filter(x => x && x.component === true);
    const Phone = hv(/Phone\s*:\s*([0-9+\-]{6,15})/i);
    return {
      Phone, Phone10: Phone.replace(/\D/g, '').slice(-10),
      Age: hv(/Age\s*:\s*(.*?)\s*\|/),
      CurrentVisit: hv(/Current Visit\s*:\s*(.*?)\s*\|/i),
      PatientType: hv(/Patient Type\s*:\s*(.*?)\s*\|/i),
      Tariff: hv(/Tar{1,2}if{1,2}\s*:\s*(.*?)\s*\|/i),
      InvoiceStatus: invStatus,
      TotalInvoiceAmount: nv(/Total Invoice Amount\s*(-?[\d,]+(?:\.\d+)?)/i),
      PatientPayable: nv(/Patient Payable\s*(-?[\d,]+(?:\.\d+)?)/i),
      CollectedAmount: nv(/Collected Amount\s*(-?[\d,]+(?:\.\d+)?)/i),
      InvoiceBalance: nv(/Invoice Balance\s*(-?[\d,]+(?:\.\d+)?)/i),
      TotalDeposit: hv(/Total Deposit\s*:\s*(-?[\d.,]+)/i).replace(/,/g, ''),
      ServiceNames: uniq(items.map(x => String(x.name || '').replace(/^\(\d+\)\s*/, '').trim())).join('; '),
      Consultant: uniq(items.map(x => clean(x.consultantName))).join('; '),
      _svcErr: svcErr,
      _cancel: items.some(x => x.cancelledOrder === true || x.invoiceCancelled === true || x.cancelledInvoice === true)
    };
  }
  async function fetchView(invoiceId) {
    let lastErr = null;
    for (let k = 0; k < FETCH_TRIES; k++) {
      try {
        const r = await fetch(`/rhis/pf/invoiceBillingForm/view/${invoiceId}/`, { credentials: 'include' });
        if (!r.ok) throw new Error('HTTP ' + r.status);
        const info = parseView(await r.text());
        if (info) return info;
        lastErr = new Error('हेडर नहीं मिला (सेशन/लॉगिन?)');
      } catch (e) { lastErr = e; }
      await sleep(1000 * (k + 1));
    }
    throw lastErr;
  }

  const FIELDS = ['Phone','Phone10','Age','CurrentVisit','PatientType','Tariff','InvoiceStatus',
    'TotalInvoiceAmount','PatientPayable','CollectedAmount','InvoiceBalance','TotalDeposit','ServiceNames','Consultant'];
  const PHONE_FIELDS = ['Phone','Phone10','Age'];
  const viewCache = new Map();
  let nextIdx = 0, failStreak = 0, abort = false, doneCount = 0;
  prog({ stage: 'invoices', done: 0, total: results.length });

  function makeNote(row, info, partial) {
    const parts = [];
    if (!info.Phone) parts.push('Phone पोर्टल में खाली है');
    if (partial) parts.push('Phone मोड: बाकी फ़ील्ड खाली');
    else {
      if (info._svcErr) parts.push(info._svcErr);
      if (info._cancel) parts.push('कुछ सर्विस cancel हैं');
    }
    row.Note = parts.join(' | ');
  }
  async function fill(row) {
    try {
      let info, partial = false;
      if (PHONE_ONLY) {
        const key = row.MRN || ('INV' + row.InvoiceId);
        let p = viewCache.get(key);
        const own = !p;
        if (own) {
          p = fetchView(row.InvoiceId);
          viewCache.set(key, p);
          p.then(x => { if (!x.Phone) viewCache.delete(key); }).catch(() => viewCache.delete(key));
        }
        info = await p; partial = !own;
      } else info = await fetchView(row.InvoiceId);
      (partial ? PHONE_FIELDS : FIELDS).forEach(f => { row[f] = info[f]; });
      makeNote(row, info, partial);
      failStreak = 0;
    } catch (e) {
      row.Note = 'Error: ' + e.message;
      failStreak++;
      if (failStreak >= 12 && !abort) { abort = true; stopReason = 'लगातार 12 invoice पेज नहीं खुले (सेशन/लॉगिन ख़त्म?)'; }
    }
  }
  async function worker() {
    while (!abort) {
      const i = nextIdx++;
      if (i >= results.length) return;
      const row = results[i];
      if (!row.InvoiceId) continue;
      await fill(row);
      doneCount++;
      prog({ stage: 'invoices', done: doneCount, total: results.length });
    }
  }
  const jobs = [];
  for (let w = 0; w < WORKERS; w++) jobs.push(worker());
  await Promise.all(jobs);

  if (abort) return { rows: results, pagesLog, incomplete: true, stopReason, logs };
  return { rows: results, pagesLog, incomplete: false, stopReason, single10, logs };
}
