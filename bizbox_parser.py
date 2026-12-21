# -*- coding: utf-8 -*-
"""비즈박스 결재문서 본문(텍스트)에서 '누가 / 무슨 사유로 / 언제' 만 뽑아내는 파서.
연락처·사유 등 다른 내용은 저장하지 않는다."""
import re
from datetime import date

DATE_RE = re.compile(r"(20\d{2})\s*\.\s*(\d{1,2})\s*\.\s*(\d{1,2})")
# 09:00 / 14시 00분 / 10시 분  ( '3시간' 은 제외 )
TIME_RE = re.compile(r"(\d{1,2})\s*:\s*(\d{2})|(\d{1,2})\s*시(?!간)\s*(\d{1,2})?\s*분?")
NAME_RE = re.compile(r"^[가-힣]{2,4}$")
RANK_HINT = re.compile(r"(연구원|관리원|사무원|행정원|기술원|팀장|부장|본부장|센터장|실장|원장|주임|대리|과장|차장|사원|위원)\s*$")


def _lines(text):
    return [l.strip() for l in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]


def _dates(s):
    out = []
    for y, m, d in DATE_RE.findall(s):
        try:
            out.append(date(int(y), int(m), int(d)))
        except ValueError:
            pass
    return out


def _times(s):
    s = DATE_RE.sub(" ", s)  # 날짜 숫자가 시간으로 잡히지 않게
    out = []
    for h1, m1, h2, m2 in TIME_RE.findall(s):
        h = int(h1 or h2)
        m = int(m1 or m2 or 0)
        if 0 <= h <= 24 and 0 <= m < 60:
            out.append(f"{h:02d}:{m:02d}")
    return out


def _period(s):
    ds, ts = _dates(s), _times(s)
    if not ds:
        return None
    p = {"sdate": ds[0], "edate": max(ds[-1], ds[0]), "stime": None, "etime": None}  # 끝날짜 오타 보정
    if len(ts) >= 2:
        p["stime"], p["etime"] = ts[0], ts[-1]
    elif len(ts) == 1:
        p["stime"] = ts[0]
    return p


def _after_label(lines, label_re, stop_re=None, max_lines=6):
    """label 줄 다음부터 내용(stop 전까지)을 합쳐 반환"""
    for i, l in enumerate(lines):
        if label_re.match(l):
            buf = []
            for x in lines[i + 1:i + 1 + max_lines]:
                if stop_re and stop_re.search(x):
                    break
                if x:
                    buf.append(x)
            return buf
    return []


def kind_from_leave(k):
    if re.search(r"연가|병가|휴가|공가", k):
        return "휴가"
    for w in ("조퇴", "외출", "지참"):
        if w in k:
            return w
    return "휴가"  # 연가·병가·특별휴가·공가 등은 모두 '휴가'로 표시


def parse_leave(text):
    """근태신청서 (연가/병가/특별휴가/조퇴 ...)"""
    L = _lines(text)
    name = _after_label(L, re.compile(r"^성\s*명$"), max_lines=2)
    kind = _after_label(L, re.compile(r"^연\s*가\s*구\s*분$"), max_lines=2)
    when = _after_label(L, re.compile(r"^일\s*시$"), re.compile(r"업무\s*인계|사\s*유"), max_lines=40)
    if not name:
        return []
    nm = name[0].split()[0]
    k = kind[0] if kind else (next((l for l in L if l), ""))
    kd = kind_from_leave(k)
    # 한 줄에 '시작 ~ 끝'이 하나씩 (여러 줄 = 여러 날짜)
    periods = [p for p in (_period(l) for l in when if len(_dates(l)) >= 1) if p]
    if len(periods) <= 1:
        p = _period(" ".join(when))
        periods = [p] if p else []
    return [dict(name=nm, kind=kd, **p) for p in periods]


def parse_external(text):
    """외부강의·회의 등 신고서"""
    L = _lines(text)
    name = _after_label(L, re.compile(r"^성\s*명$"), max_lines=2)
    when = _after_label(L, re.compile(r"^일\s*시$"), re.compile(r"일괄|신고|사례금"), max_lines=4)
    if not name:
        return []
    p = _period(" ".join(when))
    if not p:
        return []
    return [dict(name=name[0].split()[0], kind="외부활동", **p)]


def parse_trip(text, kind, staff_names=()):
    """출장신청서 / 출장신청서(관내) : 한 문서에 여러 명이 표로 들어감"""
    L = _lines(text)
    try:
        start = next(i for i, l in enumerate(L) if re.match(r"^서명\s*또는\s*날인", l))
    except StopIteration:
        start = 0
    end = len(L)
    for i in range(start, len(L)):
        if re.search(r"이\s*하\s*(빈\s*칸|여\s*백)|이동사항|지급계정|^여\s*비$", L[i]) or (L[i] == "이" and i + 1 < len(L) and L[i + 1] == "하"):
            end = i
            break
    body = L[start + 1:end]
    staff = set(staff_names)

    # 행 시작 = 직급 줄 다음의 이름 줄
    starts = []
    for i, l in enumerate(body):
        if not NAME_RE.match(l):
            continue
        prev = next((body[j] for j in range(i - 1, -1, -1) if body[j]), "")
        if l in staff or RANK_HINT.search(prev.replace(" ", "")):
            if starts and i - starts[-1] < 2:
                continue
            starts.append(i)
    out = []
    for n, i in enumerate(starts):
        j = starts[n + 1] - 1 if n + 1 < len(starts) else len(body)  # 다음 행의 직급 줄 전까지
        p = _period(" ".join(body[i + 1:j]))
        if p:
            out.append(dict(name=body[i], kind=kind, **p))
    return out


def parse_document(form_name, text, staff_names=()):
    if not text:
        return []
    if form_name.startswith("근태"):
        return parse_leave(text)
    if "외부강의" in form_name:
        return parse_external(text)
    if "출장신청" in form_name:
        if "관내" in form_name:
            kind = "관내출장"
        elif "해외" in form_name or "해외" in text[:300] or "국외" in text[:300]:
            kind = "해외출장"
        else:
            kind = "출장"
        return parse_trip(text, kind, staff_names)
    return []


def today_window(entry, today):
    """해당 건이 오늘에 걸쳐 있으면 (시작 'HH:MM', 끝 'HH:MM') 반환, 아니면 None"""
    if not (entry["sdate"] <= today <= entry["edate"]):
        return None
    s = entry["stime"] if (entry["sdate"] == today and entry["stime"]) else "00:00"
    e = entry["etime"] if (entry["edate"] == today and entry["etime"]) else "24:00"
    if e <= s:
        e = "24:00"
    return s, e


# ---------------------------------------------------------------- 제목에서 읽기 (보안문서 등 본문을 못 열 때)
_TOK = re.compile(r"(20\d{2})\s*[./-]\s*(\d{1,2})\s*[./-]\s*(\d{1,2})|(\d{1,2})\s*[./]\s*(\d{1,2})|(\d+)|([~,～])")


def _title_dates(title, ref):
    """'12/21~24,28' → [(12/21, 12/24), (12/28, 12/28)]  (ref: 등록일, 연도 추정용)"""
    def mk(m, d, y=None):
        y = y or ref.year
        if y == ref.year and m - ref.month >= 6:   # 12월 문서에 1월 날짜 등 → 연도 보정
            y -= 1
        elif y == ref.year and ref.month - m >= 6:
            y += 1
        try:
            return date(y, m, d)
        except ValueError:
            return None

    toks = []
    for y4, m1, d1, m2, d2, num, op in _TOK.findall(title):
        if y4:
            toks.append(("d", mk(int(m1), int(d1), int(y4))))
        elif m2:
            toks.append(("d", mk(int(m2), int(d2))))
        elif num:
            toks.append(("n", int(num)))
        else:
            toks.append(("op", "~" if op in "~～" else ","))
    ranges, last, pending_range = [], None, False
    for i, (t, v) in enumerate(toks):
        if t == "op":
            pending_range = (v == "~") and last is not None
            if v == ",":
                pending_range = False
            continue
        prev_op = toks[i - 1][1] if i > 0 and toks[i - 1][0] == "op" else None
        if t == "n":                       # 맨 숫자는 '~' 또는 ',' 뒤에서만 날짜(일)로 인정
            if prev_op is None or last is None or not (1 <= v <= 31):
                continue
            v = mk(last.month, v)
        if v is None:
            continue
        if pending_range and ranges:
            s, _ = ranges[-1]
            ranges[-1] = (s, max(v, s))
        else:
            ranges.append((v, v))
        last, pending_range = v, False
    return ranges


def parse_title(form_name, title, regdate, drafter="", staff_names=()):
    """제목만으로 항목 만들기. 날짜가 없으면 []"""
    if not title:
        return []
    ranges = _title_dates(title, regdate)
    if not ranges:
        return []
    names = [n for n in staff_names if n and n in title] or ([drafter] if drafter else [])
    if form_name.startswith("근태"):
        kind = kind_from_leave(title)
    elif "외부강의" in form_name:
        kind = "외부활동"
    elif "관내" in form_name:
        kind = "관내출장"
    elif "출장" in form_name:
        kind = "해외출장" if ("해외" in form_name or "해외" in title or "국외" in title) else "출장"
    else:
        return []
    partial = bool(re.search(r"시간|반차|오전|오후", title)) or kind in ("조퇴", "외출", "지참")
    out = []
    for nm in names:
        for s, e in ranges:
            ent = dict(name=nm, kind=kind, sdate=s, edate=e, stime=None, etime=None)
            if partial:
                ent["note"] = "시간 미상"
            out.append(ent)
    return out


# ---------------------------------------------------------------- 유연근무 신청 / 해제
_KDATE = re.compile(r"(20\d{2})\s*년\s*(\d{1,2})\s*월\s*(\d{1,2})\s*일")
_WD = {"월": 0, "화": 1, "수": 2, "목": 3, "금": 4, "토": 5, "일": 6}


def _any_dates(s):
    out = []
    for y, m, d in _KDATE.findall(s):
        try:
            out.append(date(int(y), int(m), int(d)))
        except ValueError:
            pass
    return out or _dates(s)


def parse_flex(text):
    """유연근무 신청서 → {'type':'apply', name, sdate, edate, days:{0:['08:00','17:00'] | None(휴일)}}
       유연근무 해제 신청서 → {'type':'cancel', name, sdate, edate}
       (생년월일·사유 등은 읽지 않음)"""
    if not text:
        return None
    L = _lines(text)
    head = " ".join(L[:6])
    name = _after_label(L, re.compile(r"^성\s*명\s*:?$"), max_lines=2)
    if not name:
        return None
    nm = name[0].split()[0].rstrip(":")
    if "해제" in head:
        when = _after_label(L, re.compile(r"^해제\s*일"), max_lines=3)
        ds = _any_dates(" ".join(when))
        if not ds:
            return None
        return {"type": "cancel", "name": nm, "sdate": ds[0], "edate": max(ds[-1], ds[0])}
    # 신청 기간
    ds = []
    for i, l in enumerate(L):
        if re.match(r"^신청\s*기간", l):
            for x in L[i + 1:i + 8]:
                ds = _any_dates(x)
                if len(ds) >= 1:
                    break
            break
    if not ds:
        return None
    days = {}
    for i, l in enumerate(L):
        m = re.match(r"^([월화수목금토일])요일$", l)
        if not m:
            continue
        nxt = next((x for x in L[i + 1:i + 3] if x), "")
        ts = _times(nxt)
        if "휴" in nxt and not ts:
            days[_WD[m.group(1)]] = None
        elif len(ts) >= 2:
            days[_WD[m.group(1)]] = [ts[0], ts[-1]]
    if not days:
        return None
    return {"type": "apply", "name": nm, "sdate": ds[0], "edate": max(ds[-1], ds[0]), "days": days}
