# -*- coding: utf-8 -*-
"""
GitHub Actions 에서 실행: 비즈박스 결재문서 → 오늘 연구원 현황 → 비밀번호로 잠근 웹페이지(site/index.html)

필요한 비밀값(Settings > Secrets and variables > Actions):
  BIZBOX_ID, BIZBOX_PW  : 비즈박스 로그인
  BOARD_PASSWORD        : 직원들이 현황판을 열 때 쓰는 공용 비밀번호
  ROSTER_JSON           : 명단 (부서별 이름)  ← 공개 저장소라 코드에 넣지 않음

실행 기록에는 사람 이름·문서 제목을 남기지 않는다.
"""
import base64
import hashlib
import json
import os
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from playwright.sync_api import sync_playwright

import subprocess

from bizbox_parser import parse_document, parse_flex, parse_title, today_window

KST = ZoneInfo("Asia/Seoul")
BASE = os.environ.get("BIZBOX_URL", "http://gwa.mire.re.kr").rstrip("/")
HERE = Path(__file__).resolve().parent
SITE = HERE / "site"
CACHE = HERE / "cache" / "cache.bin"
LOOKBACK_DAYS = 31
PARALLEL = 4
TARGET_FORMS = ("근태신청서", "출장신청서", "출장신청서(관내)", "외부강의·회의신고서")
PBKDF2_ITER = 150_000
SALT = hashlib.sha256(b"mire-presence-board").digest()[:16]  # 고정 salt: 직원 브라우저에 저장한 키가 갱신 후에도 유효


def log(msg):
    print(datetime.now(KST).strftime("[%H:%M:%S] ") + msg, flush=True)


# ---------------------------------------------------------------- 암호화
def page_key(password):
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), SALT, PBKDF2_ITER, dklen=32)


def cache_key(password):
    return hashlib.sha256(("cache|" + password).encode("utf-8")).digest()


def encrypt(key, data: bytes):
    iv = os.urandom(12)
    return iv, AESGCM(key).encrypt(iv, data, None)


def load_cache(pw):
    try:
        raw = CACHE.read_bytes()
        return json.loads(AESGCM(cache_key(pw)).decrypt(raw[:12], raw[12:], None))
    except Exception:
        return {"docs": {}, "fails": {}}


def save_cache(pw, c):
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    iv, ct = encrypt(cache_key(pw), json.dumps(c, ensure_ascii=False).encode("utf-8"))
    CACHE.write_bytes(iv + ct)


# ---------------------------------------------------------------- 브라우저 안 JS
JS_LIST = """
async ([from, to, tiname]) => {
  const body = new URLSearchParams({fromDate:from, toDate:to, tiname:tiname, diTitle:'', diDocFlag:'',
      userName:'', draftUserName:'', docNum:'', aiTitle:'', page:'1', pageSize:'1000'});
  const r = await fetch('/ea/neos/edoc/document/search/board/SearchBoardAllListData.do',
      {method:'POST', headers:{'Content-Type':'application/x-www-form-urlencoded; charset=UTF-8'}, body});
  const t = await r.text();
  try { return JSON.parse(t); } catch(e) { return {error:'notjson'}; }
}
"""

JS_DOCTEXT = """
async ([ids, timeoutMs]) => {
  async function one(id) {
    const f = document.createElement('iframe');
    f.style.cssText = 'position:absolute;left:-4000px;top:0;width:900px;height:1200px;';
    document.body.appendChild(f);
    f.src = '/ea/edoc/eapproval/docCommonDraftView.do?multiViewYN=N&diKeyCode=' + id + '&mode=reading&diStatus=';
    const t0 = Date.now(); let txt = null;
    while (Date.now() - t0 < timeoutMs) {
      await new Promise(r => setTimeout(r, 700));
      try {
        const w = f.contentWindow;
        if (w && w.wHwpCtrl && w.wHwpCtrl.GetTextFile) {
          const t = await new Promise(res => {
            const tm = setTimeout(() => res(''), 4000);
            try { w.wHwpCtrl.GetTextFile('TEXT', '', d => { clearTimeout(tm); res(d || ''); }); }
            catch(e) { clearTimeout(tm); res(''); }
          });
          if (t && t.replace(/\\s/g, '').length > 30) { txt = t; break; }
        }
      } catch(e) {}
    }
    f.remove();
    return [id, txt];
  }
  return await Promise.all(ids.map(one));
}
"""


JS_DIAG = """
async (id) => {
  const f = document.createElement('iframe');
  f.style.cssText = 'position:absolute;left:-4000px;top:0;width:900px;height:1200px;';
  document.body.appendChild(f);
  f.src = '/ea/edoc/eapproval/docCommonDraftView.do?multiViewYN=N&diKeyCode=' + id + '&mode=reading&diStatus=';
  await new Promise(r => setTimeout(r, 15000));
  const w = f.contentWindow, d = f.contentDocument, out = {};
  try {
    out.url = w.location.pathname;
    out.ready = d.readyState;
    out.wHwpCtrl = typeof w.wHwpCtrl;
    out.HwpCtrl = typeof w.HwpCtrl;
    out.isWebHwp = String(w.isWebHwp);
    out.hasGetText = !!(w.wHwpCtrl && w.wHwpCtrl.GetTextFile);
    out.inner = [...d.querySelectorAll('iframe')].map(x => (x.src || '').replace(/\\?.*$/, '').slice(-60));
    const hw = [...d.querySelectorAll('iframe')].find(x => (x.src||'').includes('webhwpctrl'));
    if (hw) { try { out.hwpReady = hw.contentDocument.readyState; out.hwpBodyLen = hw.contentDocument.body.innerHTML.length; } catch(e) { out.hwpErr = String(e).slice(0,120); } }
    if (out.hasGetText) {
      out.textLen = await new Promise(res => { const tm = setTimeout(() => res(-1), 8000);
        try { w.wHwpCtrl.GetTextFile('TEXT', '', t => { clearTimeout(tm); res((t||'').length); }); } catch(e) { clearTimeout(tm); res('err:' + String(e).slice(0,100)); } });
    }
  } catch(e) { out.err = String(e).slice(0, 150); }
  f.remove();
  return out;
}
"""


JS_DOC_SESSION = """
async (id) => {
  const r = await fetch('/ea/edoc/eapproval/docCommonDraftView.do?multiViewYN=N&diKeyCode=' + id + '&mode=reading&diStatus=');
  const t = await r.text();
  return !t.includes('로그아웃된 상태');
}
"""


class DocSessionLost(Exception):
    pass


def check_doc_session(page, any_id):
    if not page.evaluate(JS_DOC_SESSION, any_id):
        raise DocSessionLost()


def is_login_page(page):
    u = page.url
    return "egovLoginUsr" in u or "/uat/uia/" in u


def login(page, uid, pw, force=False):
    if force:
        page.context.clear_cookies()   # 남은 세션을 지우고 처음부터 로그인
    page.goto(BASE + "/gw/userMain.do", wait_until="domcontentloaded")
    page.wait_for_timeout(2000)
    if not is_login_page(page):
        return
    page.get_by_placeholder("아이디 입력").fill(uid)
    pwbox = page.get_by_placeholder("패스워드 입력")
    pwbox.fill(pw)
    pwbox.press("Enter")
    for _ in range(30):
        page.wait_for_timeout(1000)
        if not is_login_page(page):
            log("비즈박스 로그인 성공")
            page.wait_for_timeout(2000)
            return
    raise SystemExit("비즈박스 로그인 실패 (아이디/비밀번호 또는 로그인 화면 변경 확인 필요)")


# ---------------------------------------------------------------- 수집
class SessionLost(Exception):
    pass


def collect(page, cache, staff_names, today):
    page.goto(BASE + "/ea/neos/edoc/document/search/board/SearchBoardAllListView.do?menu_no=104070000",
              wait_until="domcontentloaded")
    if is_login_page(page):
        raise SessionLost()
    frm = (today - timedelta(days=LOOKBACK_DAYS)).isoformat()
    docs = {}
    for tiname in ("근태", "출장신청", "외부강의", "해외"):
        res = page.evaluate(JS_LIST, [frm, today.isoformat(), tiname])
        if not isinstance(res, dict) or res.get("error"):
            raise SessionLost()
        for x in res.get("list", []):
            fn = x.get("FROMNAME", "")
            if fn in TARGET_FORMS or "해외출장" in fn:
                try:
                    reg = date.fromisoformat(x.get("REGDATE", "")[:10])
                except ValueError:
                    reg = today
                docs[str(x["C_DIKEYCODE"])] = {
                    "form": fn, "title": x.get("C_DITITLE", ""), "drafter": x.get("DRAFTUSERNAME", ""),
                    "reg": reg, "secret": (x.get("C_DISECRETGRADE") or "000") != "000"}
    fails = cache.setdefault("fails", {})
    tdocs = cache.setdefault("tdocs", {})

    def ser(entries):
        return [{**e, "sdate": e["sdate"].isoformat(), "edate": e["edate"].isoformat()} for e in entries]

    def from_title(k):
        d = docs[k]
        tdocs[k] = ser(parse_title(d["form"], d["title"], d["reg"], d["drafter"], staff_names))

    # 보안문서: 본문을 열 수 없으니 제목으로
    for k, d in docs.items():
        if d["secret"] and k not in tdocs and k not in cache["docs"]:
            from_title(k)
    new_ids = [k for k in docs if not docs[k]["secret"] and k not in cache["docs"] and fails.get(k, 0) < 3]
    if new_ids:
        log(f"대상 문서 {len(docs)}건, 새로 읽을 문서 {len(new_ids)}건")
    if new_ids and os.environ.get("DIAG_ONLY"):
        try:
            log("진단: " + json.dumps(page.evaluate(JS_DIAG, new_ids[0]), ensure_ascii=False))
        except Exception as e:
            log("진단 실패: " + str(e)[:200])
        raise SystemExit("진단만 실행하고 종료")
    if new_ids:
        check_doc_session(page, new_ids[0])
    t0 = time.time()
    for i in range(0, len(new_ids), PARALLEL):
        chunk = new_ids[i:i + PARALLEL]
        for k, txt in page.evaluate(JS_DOCTEXT, [chunk, 25000]):
            k = str(k)
            entries = parse_document(docs[k]["form"], txt, staff_names) if txt else []
            if not txt:
                fails[k] = fails.get(k, 0) + 1
                from_title(k)          # 본문을 못 읽으면 일단 제목으로
                continue
            if not entries:            # 본문은 읽었는데 이름/날짜를 못 찾으면 제목으로 보완
                from_title(k)
            cache["docs"][k] = ser(entries)
        if (i // PARALLEL) % 10 == 9:
            ok = sum(1 for k in new_ids[:i + PARALLEL] if k in cache["docs"])
            log(f"  {min(i + PARALLEL, len(new_ids))}/{len(new_ids)} 읽음, 성공 {ok} ({time.time() - t0:.0f}초)")
    cache["docs"] = {k: v for k, v in cache["docs"].items() if k in docs}
    cache["fails"] = {k: v for k, v in fails.items() if k in docs}
    cache["tdocs"] = {k: v for k, v in tdocs.items() if k in docs}

    out, seen = [], set()
    for k in docs:
        entries = cache["docs"].get(k) or cache["tdocs"].get(k) or []
        for e in entries:
            ee = {**e, "sdate": date.fromisoformat(e["sdate"]), "edate": date.fromisoformat(e["edate"])}
            w = today_window(ee, today)
            if w:
                key = (e["name"], e["kind"], w[0], w[1])
                if key not in seen:
                    seen.add(key)
                    item = {"name": e["name"], "kind": e["kind"], "start": w[0], "end": w[1]}
                    if e.get("note"):
                        item["note"] = e["note"]
                    out.append(item)
    out.sort(key=lambda x: (x["name"], x["start"]))
    return out


FLEX_LOOKBACK_DAYS = 200


def collect_flex(page, cache, today):
    """유연근무 신청/해제 → 오늘 근무시간이 평소(09~18)와 다른 사람 {이름: {start,end} 또는 {off:true}}"""
    frm = (today - timedelta(days=FLEX_LOOKBACK_DAYS)).isoformat()
    res = page.evaluate(JS_LIST, [frm, today.isoformat(), "유연"])
    if not isinstance(res, dict) or res.get("error"):
        raise SessionLost()
    ids = [str(x["C_DIKEYCODE"]) for x in res.get("list", []) if "유연근무" in x.get("FROMNAME", "")]
    flex = cache.setdefault("flex", {})
    ffails = cache.setdefault("flex_fails", {})
    new_ids = [k for k in ids if k not in flex and ffails.get(k, 0) < 3]
    if new_ids:
        check_doc_session(page, new_ids[0])
        log(f"유연근무 문서 {len(new_ids)}건 확인")
    for i in range(0, len(new_ids), PARALLEL):
        for k, txt in page.evaluate(JS_DOCTEXT, [new_ids[i:i + PARALLEL], 25000]):
            k = str(k)
            r = parse_flex(txt) if txt else None
            if r is None:
                if not txt:
                    ffails[k] = ffails.get(k, 0) + 1
                else:
                    flex[k] = None   # 읽었지만 형식이 달라 해석 못함 → 다시 열지 않음
                continue
            r["sdate"], r["edate"] = r["sdate"].isoformat(), r["edate"].isoformat()
            if "days" in r:
                r["days"] = {str(d): v for d, v in r["days"].items()}
            flex[k] = r
    cache["flex"] = {k: v for k, v in flex.items() if k in ids}
    cache["flex_fails"] = {k: v for k, v in ffails.items() if k in ids}

    # 사람별로 오늘에 걸친 문서 중 가장 나중 문서(문서번호 큰 것)를 따름
    latest = {}
    for k, r in cache["flex"].items():
        if not r or not (r["sdate"] <= today.isoformat() <= r["edate"]):
            continue
        if r["name"] not in latest or int(k) > latest[r["name"]][0]:
            latest[r["name"]] = (int(k), r)
    out = {}
    wd = str(today.weekday())
    for nm, (_, r) in latest.items():
        if r["type"] != "apply" or wd not in r["days"]:
            continue
        t = r["days"][wd]
        if t is None:
            out[nm] = {"off": True}
        elif t != ["09:00", "18:00"]:
            out[nm] = {"start": t[0], "end": t[1]}
    return out


# ---------------------------------------------------------------- 페이지 만들기
def build_site(board_pw, today, depts, entries, flex=None):
    data = {"date": today.isoformat(),
            "generated_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S"),
            "depts": depts, "entries": entries, "flex": flex or {}}
    iv, ct = encrypt(page_key(board_pw), json.dumps(data, ensure_ascii=False).encode("utf-8"))
    blob = {"salt": base64.b64encode(SALT).decode(), "iter": PBKDF2_ITER,
            "iv": base64.b64encode(iv).decode(), "ct": base64.b64encode(ct).decode()}
    tpl = (HERE / "template_locked.html").read_text(encoding="utf-8")
    html = tpl.replace("/*__BLOB__*/null", json.dumps(blob))
    SITE.mkdir(parents=True, exist_ok=True)
    (SITE / "index.html").write_text(html, encoding="utf-8")
    (SITE / ".nojekyll").write_text("", encoding="utf-8")


def publish():
    """site/ 를 gh-pages 브랜치에 강제로 올림 (기록이 쌓이지 않게 커밋 1개만 유지)"""
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not repo or not token:
        log("(로컬 실행: 게시 생략)")
        return
    url = f"https://x-access-token:{token}@github.com/{repo}.git"
    cmds = [["git", "init", "-q", "-b", "gh-pages"],
            ["git", "config", "user.name", "board-bot"],
            ["git", "config", "user.email", "board-bot@users.noreply.github.com"],
            ["git", "add", "-A"],
            ["git", "commit", "-q", "-m", "update board"],
            ["git", "push", "-q", "-f", url, "gh-pages"]]
    shutil_rm(SITE / ".git")
    for c in cmds:
        r = subprocess.run(c, cwd=SITE, capture_output=True, text=True)
        if r.returncode != 0:
            log("게시 실패: " + " ".join(c[:2]) + " " + (r.stderr or "").replace(token, "***")[:200])
            return
    shutil_rm(SITE / ".git")


def shutil_rm(p):
    import shutil
    shutil.rmtree(p, ignore_errors=True)


def main():
    uid, pw = os.environ.get("BIZBOX_ID", ""), os.environ.get("BIZBOX_PW", "")
    board_pw = os.environ.get("BOARD_PASSWORD", "")
    roster = os.environ.get("ROSTER_JSON", "")
    missing = [n for n, v in (("BIZBOX_ID", uid), ("BIZBOX_PW", pw), ("BOARD_PASSWORD", board_pw),
                              ("ROSTER_JSON", roster)) if not v]
    if missing:
        raise SystemExit("비밀값이 없습니다: " + ", ".join(missing))
    depts = json.loads(roster)
    depts = depts.get("groups", depts) if isinstance(depts, dict) else depts
    staff_names = [m if isinstance(m, str) else m["name"] for g in depts for m in g["members"]]
    today = datetime.now(KST).date()

    cache = load_cache(board_pw)
    if not cache.get("v_fix_session"):   # 세션 문제로 쌓인 실패 기록 초기화 (1회)
        cache["fails"], cache["flex_fails"], cache["v_fix_session"] = {}, {}, 1
    log(f"저장된 문서 {len(cache['docs'])}건")
    loop_until = os.environ.get("LOOP_UNTIL", "")          # 예: "19:00" (한국시간), "none" = 한 번만
    if loop_until == "none":
        loop_until = ""
    max_min = int(os.environ.get("MAX_MINUTES", "330"))
    interval = int(os.environ.get("INTERVAL_MINUTES", "10")) * 60
    started = time.time()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(
            viewport={"width": 1100, "height": 800}, locale="ko-KR", timezone_id="Asia/Seoul",
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"))
        ctx.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
        page = ctx.new_page()
        login(page, uid, pw)
        while True:
            t_iter = time.time()
            today = datetime.now(KST).date()
            try:
                entries = collect(page, cache, staff_names, today)
            except (SessionLost, DocSessionLost) as e:
                log("로그인이 끊겨 다시 로그인합니다" + (" (문서 본문)" if isinstance(e, DocSessionLost) else ""))
                login(page, uid, pw, force=True)
                entries = collect(page, cache, staff_names, today)
            try:
                flex = collect_flex(page, cache, today)
            except (SessionLost, DocSessionLost):
                login(page, uid, pw, force=True)
                flex = collect_flex(page, cache, today)
            except Exception as e:
                log("유연근무 확인 중 오류: " + type(e).__name__)
                flex = {}
            save_cache(board_pw, cache)
            build_site(board_pw, today, depts, entries, flex)
            publish()
            log(f"현황판 갱신 — 오늘 해당 {len(entries)}건, 유연근무 {len(flex)}명")
            if not loop_until:
                break
            now = datetime.now(KST)
            hh, mm = map(int, loop_until.split(":"))
            if (now.hour, now.minute) >= (hh, mm) or (time.time() - started) / 60 > max_min - 15:
                log("반복 종료 시각이 되어 끝냅니다")
                break
            time.sleep(max(30, interval - (time.time() - t_iter)))
        browser.close()


if __name__ == "__main__":
    sys.path.insert(0, str(HERE))
    main()
