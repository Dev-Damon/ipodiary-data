"""
IPODiary 데이터 수집기 (서버리스: GitHub Actions에서 주기 실행)

38커뮤니케이션에서 공모주 청약일정과 신규상장 성과를 수집해
data/ipos.json, data/listings.json, data/meta.json 으로 저장한다.

- 청약일정(o=k): 종목명, 청약기간, 확정공모가, 밴드, 경쟁률, 주간사
- 신규상장(o=nw): 상장일, 공모가, 시초가, 첫날종가, 현재가

주의: 38커뮤는 HTTPS 핸드셰이크가 실패하므로 HTTP만 사용, 인코딩은 EUC-KR.
"""

import io
import json
import os
import re
import sys
import time
import zipfile
from datetime import datetime, timedelta, timezone

import requests
from bs4 import BeautifulSoup

DART_KEY = os.environ.get("DART_API_KEY", "").strip()

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

SCHEDULE_URL = "http://www.38.co.kr/html/fund/index.htm?o=k"
LISTING_URL = "http://www.38.co.kr/html/fund/index.htm?o=nw"
DETAIL_URL = "http://www.38.co.kr/html/fund/?o=v&no={no}"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; IPODiaryBot/1.0)"}
OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


def _clean(v):
    v = (v or "").strip()
    return v if v and v != "-" else None


def _num(v):
    v = _clean(v)
    if not v:
        return None
    digits = re.sub(r"[^\d]", "", v)
    return int(digits) if digits else None


def _fetch(url):
    r = requests.get(url, headers=HEADERS, timeout=25)
    r.encoding = "euc-kr"
    r.raise_for_status()
    return r.text


def parse_schedule(html):
    """공모주 청약일정 표 파싱."""
    soup = BeautifulSoup(html, "html.parser")
    target = None
    for table in soup.find_all("table"):
        head = table.get_text()
        if "종목명" in head and "공모주일정" in head and "주간사" in head:
            target = table
            break
    if target is None:
        return []

    records = []
    for tr in target.find_all("tr"):
        cells = tr.find_all("td")
        if len(cells) < 6:
            continue
        name = _clean(cells[0].get_text())
        period = _clean(cells[1].get_text())
        if not name or not period:
            continue
        if not re.fullmatch(r"\d{4}\.\d{2}\.\d{2}\s*~\s*\d{2}\.\d{2}", period):
            continue
        if "공모뉴스" in name or "공모주일정" in name:
            continue
        underwriters = [u.strip() for u in re.split(r"[,/]", cells[5].get_text())
                        if u.strip()]
        # 상세 페이지 번호 (종목명 링크의 no= 파라미터)
        detail_no = None
        link = cells[0].find("a", href=True)
        if link:
            m = re.search(r"no=(\d+)", link["href"])
            if m:
                detail_no = m.group(1)
        records.append({
            "name": name,
            "subscription_period": period,
            "confirmed_price": _num(cells[2].get_text()),
            "band": _clean(cells[3].get_text()),
            "competition_rate": _clean(cells[4].get_text()),
            "underwriters": underwriters,
            "detail_no": detail_no,
        })
    return records


def parse_underwriter_table(soup):
    """인수회사 표 파싱: 증권사별 배정 물량·역할(대표/공동)·청약한도.

    예: 인수회사 | 주식수              | 청약한도 | 기타
        KB증권   | 384,750 ~ 461,700 주 | - 주    | 대표
    """
    # 38커뮤는 중첩 레이아웃 테이블 구조 → 두 키워드를 모두 포함하는
    # 가장 안쪽(텍스트가 가장 짧은) 테이블이 실제 인수회사 표
    candidates = [
        t for t in soup.find_all("table")
        if "인수회사" in t.get_text() and "주식수" in t.get_text()
    ]
    if not candidates:
        return []
    target = min(candidates, key=lambda t: len(t.get_text()))

    def upper_num(s):
        """'384,750 ~ 461,700 주' → 461700 (범위면 상단)."""
        nums = re.findall(r"[\d,]{2,}", s or "")
        if not nums:
            return None
        return int(nums[-1].replace(",", ""))

    conds = []
    for tr in target.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in tr.find_all("td")]
        if len(cells) < 2 or "인수회사" in cells[0]:
            continue
        broker = cells[0].strip()
        # 증권사명만: 짧은 텍스트 + '증권' 포함 (본문 텍스트 블록 배제)
        if not broker or "증권" not in broker or len(broker) > 20:
            continue
        shares = upper_num(cells[1]) if len(cells) > 1 else None
        limit = upper_num(cells[2]) if len(cells) > 2 else None
        role = None
        if len(cells) > 3 and cells[3].strip() in ("대표", "공동", "인수", "주간"):
            role = cells[3].strip()
        conds.append({
            "broker": broker,
            "allocation": shares,
            "limit": limit,
            "role": role,
        })

    # 배정 비중(%) 계산
    total = sum(c["allocation"] or 0 for c in conds)
    if total > 0:
        for c in conds:
            if c["allocation"]:
                c["allocation_pct"] = round(c["allocation"] / total * 100, 1)
    return conds


_DART_LIST = "https://opendart.fss.or.kr/api/list.json"
_filings_cache = None


def _dart_list(params):
    """DART 공시목록 전체 페이지를 모아 반환 (page_count 최대 100이라 넘치면 잘린다)."""
    rows, page = [], 1
    while True:
        try:
            r = requests.get(
                _DART_LIST,
                params={**params, "crtfc_key": DART_KEY, "page_no": page, "page_count": 100},
                timeout=20,
            ).json()
        except Exception:
            break
        if r.get("status") != "000":
            if r.get("status") != "013":  # 013 = 조회 결과 없음
                print(f"[DART] list {r.get('status')} {r.get('message')}")
            break
        rows += r.get("list", [])
        if page >= int(r.get("total_page", 1)):
            break
        page += 1
        time.sleep(0.2)
    return rows


def _dart_name(name):
    """38커뮤 이름의 '(구.옛이름)' 꼬리를 떼서 DART 회사명과 맞춘다."""
    return re.sub(r"\(구\.[^)]*\)", "", name).strip()


def _decode(b):
    """DART 원문은 대개 UTF-8이지만 EUC-KR 문서도 있다(ignore로 읽으면 한글이 통째로 빠짐)."""
    for enc in ("utf-8", "cp949"):
        try:
            return b.decode(enc)
        except UnicodeDecodeError:
            pass
    return b.decode("utf-8", "ignore")


def parse_min_shares(text):
    """청약단위 표 'N주 이상 ~ M주 이하'의 최소 N. 없으면 None.
    물결은 문서마다 ~ ∼ ～ 등으로 다르고 보이지 않는 문자가 끼기도 해 사이는 숫자 아닌 아무 글자."""
    text = re.sub(r"[\u200b-\u200f\u2060\ufeff\u00ad]", "", text)  # 보이지 않는 문자
    text = re.sub(r"\s+", " ", text)
    pat = r"(\d+)\s*주\s*이상\D{0,6}?[\d,]+\s*주\s*이하"
    # '[○○증권 청약단위]' 표 바로 뒤를 먼저 본다. 문서의 다른 표('0주 이상 ~ …')가
    # 섞여 최솟값이 0이 되면 '없음'으로 처리되던 문제(에이엘로봇·이에스티).
    for scope in [text[i:i + 400] for i in (m.end() for m in re.finditer(r"청약\s*단위\s*\]", text))] + [text]:
        mins = [int(m) for m in re.findall(pat, scope) if int(m) > 0]
        if mins:
            return min(mins)
    return None


def dart_min_shares(name):
    """DART 공시에서 일반청약자 최소 청약수량 추출.

    '청약단위 20주 이상 ~ 100주 이하 10주' 표에서 'N주 이상 ~ M주 이하'의
    최소 N을 취한다. (38커뮤에는 없는 정보 — 청약 예상금액 정확도의 핵심)
    [발행조건확정] 문서는 이 표를 '(중략)'으로 빼는 경우가 많아(예: 옵토닉스)
    투자설명서 → 증권신고서 → 발행조건확정 순으로 표가 나올 때까지 본다.
    """
    global _filings_cache
    if not DART_KEY:
        return None
    end = datetime.now()
    bgn = end - timedelta(days=89)  # corp_code 없이 조회는 3개월까지만 허용
    span = {"bgn_de": bgn.strftime("%Y%m%d"), "end_de": end.strftime("%Y%m%d")}
    if _filings_cache is None:
        _filings_cache = _dart_list({**span, "pblntf_detail_ty": "C001"})
    dname = _dart_name(name)
    hit = next((x for x in _filings_cache if x["corp_name"] == dname), None)
    if not hit:
        print(f"[DART] {name}: 공시목록({len(_filings_cache)}건)에 회사명 없음")
        return None
    # 그 회사 발행공시 전부(투자설명서가 C001 밖으로 분류돼도 잡히게)
    rows = _dart_list({**span, "corp_code": hit["corp_code"], "pblntf_ty": "C"}) or [hit]
    rows.sort(key=lambda x: x["rcept_no"], reverse=True)  # 최신 우선

    def rank(nm):
        if "투자설명서" in nm:
            return 0
        if "발행조건확정" in nm:
            return 2
        if "증권신고서" in nm:
            return 1
        return None

    cands = sorted(
        (x for x in rows if rank(x["report_nm"]) is not None),
        key=lambda x: rank(x["report_nm"]),
    )
    for x in cands[:4]:
        try:
            d = requests.get(
                "https://opendart.fss.or.kr/api/document.xml",
                params={"crtfc_key": DART_KEY, "rcept_no": x["rcept_no"]},
                timeout=40,
            )
            z = zipfile.ZipFile(io.BytesIO(d.content))
            html = " ".join(_decode(z.read(n)) for n in z.namelist())
        except Exception:
            continue
        text = BeautifulSoup(html, "html.parser").get_text(" ")
        ms = parse_min_shares(text)
        if ms:
            return ms
        time.sleep(0.3)
    print(f"[DART] {name}: 문서 {len(cands)}건({', '.join(x['report_nm'] for x in cands[:4])})에서 청약단위 표 못 찾음")
    return None


def _corp_code(name):
    """38커뮤 종목명 → DART corp_code (최근 3개월 증권신고 공시 기준). 없으면 None."""
    global _filings_cache
    if _filings_cache is None:
        end = datetime.now()
        _filings_cache = _dart_list({
            "bgn_de": (end - timedelta(days=89)).strftime("%Y%m%d"),
            "end_de": end.strftime("%Y%m%d"),
            "pblntf_detail_ty": "C001",
        })
    dname = _dart_name(name)
    hit = next((x for x in _filings_cache if x["corp_name"] == dname), None)
    return hit["corp_code"] if hit else None


def _period_end(rec):
    """'2026.11.27~11.30' → date(2026, 11, 30). 실패 시 None."""
    m = re.match(r"(\d{4})\.(\d{2})\.(\d{2})\s*~\s*(\d{2})\.(\d{2})", rec.get("subscription_period") or "")
    if not m:
        return None
    y, sm, sd, em, ed = map(int, m.groups())
    try:
        return datetime(y + (1 if em < sm else 0), em, ed).date()
    except ValueError:
        return None


def mark_withdrawn(schedule):
    """공모 철회 표시. 38커뮤는 철회 종목에 표시 없이 하루쯤 뒤 목록에서 지우기만 한다
    (에이엔에이치스트럭쳐: DART 철회신고서 11/26, 38 삭제 11/27 오후 — 그동안 앱엔 정상 종목).
    청약 전·중인 종목은 DART 철회신고서를 확인해 withdrawn=True로 표시하고,
    38에서 사라져도 청약 마감 3일 뒤까지 목록에 남겨 앱이 '공모 철회'로 보여주게 한다."""
    cache_path = os.path.join(OUT_DIR, "dart_withdrawn.json")
    try:
        with open(cache_path, encoding="utf-8") as f:
            cache = json.load(f)
    except Exception:
        cache = {}
    prev = []  # 지금까지 본 모든 종목(보관분) — 직전 수집에서 이미 빠진 종목도 잡는다
    for fn in ("ipos_archive.json", "ipos.json"):
        try:
            with open(os.path.join(OUT_DIR, fn), encoding="utf-8") as f:
                prev = json.load(f)
            break
        except Exception:
            pass

    today = datetime.now(timezone(timedelta(hours=9))).date()
    names = {r["name"] for r in schedule}
    # 38에서 빠진 종목 중 아직 청약 전·중이던 것(철회 의심) + 이미 철회 표시된 것
    dropped = [
        r for r in prev
        if r.get("name") and r["name"] not in names
        and (_period_end(r) or today) >= today - timedelta(days=3)
    ]

    span = {
        "bgn_de": (today - timedelta(days=89)).strftime("%Y%m%d"),
        "end_de": today.strftime("%Y%m%d"),
    }
    marked = 0
    for rec in schedule + dropped:
        name = rec["name"]
        end = _period_end(rec)
        if name not in cache and DART_KEY and (end is None or end >= today - timedelta(days=1)):
            code = _corp_code(name)
            if code:
                rows = _dart_list({**span, "corp_code": code, "pblntf_ty": "C"})
                w = next((x for x in rows if "철회신고서" in x["report_nm"]), None)
                if w:
                    d = w["rcept_dt"]
                    cache[name] = f"{d[:4]}.{d[4:6]}.{d[6:]}"
                    print(f"[DART] {name}: 철회신고서 {cache[name]}")
                time.sleep(0.2)
        if name in cache:
            rec["withdrawn"] = True
            rec["withdrawn_date"] = cache[name]
            marked += 1

    # 철회된 종목만 다시 붙인다(그냥 지나간 종목은 예전처럼 빠진다)
    schedule = schedule + [r for r in dropped if r.get("withdrawn")]
    with open(cache_path, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=1)
    print(f"[보강] 공모 철회 {marked}종목")
    return schedule


MIN_SHARES_TRIES = 6  # 못 찾은 종목 재시도 한도(공시가 늦게 올라오는 경우 대비)


def add_min_shares(schedule):
    """확정공모가 종목의 최소 청약수량을 DART에서 보강 (캐시 사용)."""
    cache_path = os.path.join(OUT_DIR, "dart_min_shares.json")
    cache = {}
    try:
        with open(cache_path, encoding="utf-8") as f:
            cache = json.load(f)
    except Exception:
        pass

    found = 0
    for rec in schedule:
        name = rec["name"]
        price = rec.get("confirmed_price")
        if not price or "스팩" in name:
            continue
        c = cache.get(name)
        if c and c.get("price") == price:
            if c.get("min_shares"):
                rec["min_shares"] = c["min_shares"]
                found += 1
                continue
            # 예전엔 못 찾으면(None) 영영 다시 안 봤다 → 10주로 굳는 원인. 한도 내 재시도.
            if c.get("tries", 1) >= MIN_SHARES_TRIES:
                continue
        tries = (c.get("tries", 1) + 1) if (c and c.get("price") == price) else 1
        ms = dart_min_shares(name)
        cache[name] = {"min_shares": ms, "price": price}
        if not ms:
            cache[name]["tries"] = tries
        if ms:
            rec["min_shares"] = ms
            found += 1
        time.sleep(0.3)  # DART 예의상 간격

    with open(cache_path, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=1)
    print(f"[보강] 최소청약수량(DART) {found}종목")
    return schedule


def load_broker_fees():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "broker_fees.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"default": 2000}


def parse_detail(html):
    """종목 상세 페이지에서 증거금율·납입/환불일·인수회사별 물량 등 추출."""
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(" ")
    text = re.sub(r"\s+", " ", text)

    def find(pat, group=1):
        m = re.search(pat, text)
        return m.group(group) if m else None

    out = {}
    market = find(r"시장구분\s*(코스닥|코스피|유가증권|코넥스)")
    if market == "유가증권":
        market = "코스피"
    out["market"] = market
    out["payment_date"] = find(r"납입일\s*(\d{4}\.\d{2}\.\d{2})")
    out["refund_date"] = find(r"환불일\s*(\d{4}\.\d{2}\.\d{2})")
    out["listing_date"] = find(r"상장일\s*(\d{4}\.\d{2}\.\d{2})")
    out["par_value"] = _num(find(r"액면가\s*([\d,]+)\s*원"))
    out["total_shares"] = _num(find(r"총공모주식수\s*([\d,]+)\s*주"))
    out["mandatory_holding"] = find(r"의무보유확약\s*([\d.]+%)")
    out["max_subscription"] = find(r"청약\s*최고한도\s*:?\s*([\d,~]+)\s*주")
    # 수요예측 기관경쟁률 (예: "기관경쟁률 714.52") — 확정공모가 전에는 없음
    rate_s = find(r"기관경쟁률\s*:?\s*([\d,]+(?:\.\d+)?)")
    if rate_s:
        try:
            out["institutional_rate"] = float(rate_s.replace(",", ""))
        except ValueError:
            pass

    # 일반청약자 증거금율: '청약 최고한도' 직전에 오는 비율 (기관은 별도)
    rate = find(r"청약증거금율\s*:\s*([\d.]+)%\s*청약\s*최고한도")
    if rate is None:
        # 폴백: 마지막 증거금율 항목
        all_rates = re.findall(r"청약증거금율\s*:\s*([\d.]+)%", text)
        rate = all_rates[-1] if all_rates else None
    out["deposit_rate"] = (float(rate) / 100) if rate else None

    # 인수회사별 배정 물량 (공동주관 유불리 판단용)
    conds = parse_underwriter_table(soup)
    if conds:
        out["broker_conditions"] = conds

    return {k: v for k, v in out.items() if v is not None}


def enrich_with_details(records):
    """각 종목의 상세 페이지를 조회해 필드 보강. 실패해도 목록 데이터는 유지."""
    fees = load_broker_fees()
    default_fee = fees.get("default", 2000)
    for rec in records:
        no = rec.get("detail_no")
        if not no:
            continue
        try:
            detail = parse_detail(_fetch(DETAIL_URL.format(no=no)))
            rec.update(detail)
        except Exception as e:
            print(f"[경고] 상세 실패 {rec['name']}: {type(e).__name__}")
        # 인수회사 표가 없으면 주간사 목록으로라도 골격 생성
        if "broker_conditions" not in rec and rec.get("underwriters"):
            rec["broker_conditions"] = [
                {"broker": u} for u in rec["underwriters"]
            ]
        # 증권사별 수수료 merge (수동 큐레이션 테이블)
        for c in rec.get("broker_conditions", []):
            c["fee"] = fees.get(c["broker"], default_fee)
        time.sleep(0.4)  # 예의상 간격
    return records


def parse_listings(html):
    """신규상장 표 파싱 (상장일 + 성과)."""
    soup = BeautifulSoup(html, "html.parser")
    target = None
    for table in soup.find_all("table"):
        head = table.get_text()
        if "신규상장일" in head and "공모가" in head and "시초가" in head:
            target = table
            break
    if target is None:
        return []

    records = []
    for tr in target.find_all("tr"):
        cells = [c.get_text(strip=True) for c in tr.find_all("td")]
        if len(cells) < 8:
            continue
        name, listing_date = cells[0], cells[1]
        if not re.fullmatch(r"\d{4}/\d{2}/\d{2}", listing_date):
            continue
        records.append({
            "name": name,
            "listing_date": listing_date.replace("/", "."),
            "current_price": _num(cells[2]),
            "offer_price": _num(cells[4]),
            "opening_price": _num(cells[6]),
            "opening_vs_offer": _clean(cells[7]),
            "first_day_close": _num(cells[8]) if len(cells) > 8 else None,
        })
    return records


RICHBOOST_RSS = "https://richboost.stonesoft.co.kr/rss.xml"
GOOGLE_NEWS_RSS = "https://news.google.com/rss/search?q={q}&hl=ko&gl=KR&ceid=KR:ko"


def _rss_items(query, limit):
    """구글 뉴스 RSS 검색 → [{title, date, url}] (링크는 원 언론사 기사)."""
    import xml.etree.ElementTree as ET
    from urllib.parse import quote
    r = requests.get(GOOGLE_NEWS_RSS.format(q=quote(query)),
                     headers=HEADERS, timeout=20)
    r.raise_for_status()
    root = ET.fromstring(r.content)
    out = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub = (item.findtext("pubDate") or "").strip()
        if title and link:
            out.append({"title": title, "date": pub, "url": link})
        if len(out) >= limit:
            break
    return out


def collect_ipo_news(schedule):
    """가장 임박한 청약 종목 3개 × 기사 1개씩 (구글 뉴스 검색).

    - 정렬: 청약 시작일 임박순 → 같은 날이면 기관경쟁률 높은 순
    - 같은 날 시작 종목이 3번째와 겹치면 모두 포함 (상한 5)
    - 기사 없는 종목은 스킵, 3건 미만이면 일반 공모주 뉴스로 보충
    """
    today = datetime.now()
    cands = []
    for rec in schedule:
        m = re.match(r"(\d{4})\.(\d{2})\.(\d{2})",
                     rec.get("subscription_period", ""))
        if not m:
            continue
        start = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if (start - today).days > 14 or (today - start).days > 2:
            continue  # 너무 멀거나 이미 마감 지난 종목 제외
        cands.append((start, -(rec.get("institutional_rate") or 0), rec["name"]))

    cands.sort()
    # 기본 3개 + 3번째와 같은 날 시작하는 종목은 포함 (상한 5)
    targets = []
    for i, (start, _, name) in enumerate(cands):
        if i < 3 or (len(targets) < 5 and start == cands[2][0]):
            targets.append((start, name))

    items, seen = [], set()
    for _, name in targets:
        try:
            for it in _rss_items(f'"{name}" 공모주', 3):  # 종목당 최대 3건
                if it["url"] in seen:
                    continue
                seen.add(it["url"])
                it["ipo"] = name  # 종목 연결 (상세 화면 '관련 기사'용)
                items.append(it)
        except Exception as e:
            print(f"[경고] 뉴스 검색 실패 {name}: {type(e).__name__}")
        time.sleep(0.3)

    # 종목 기사가 부족하면 일반 공모주 뉴스로 3건까지 보충
    if len(items) < 3:
        try:
            for it in _rss_items("공모주 청약", 4):
                if len(items) >= 3:
                    break
                if it["url"] not in seen:
                    seen.add(it["url"])
                    items.append(it)
        except Exception:
            pass
    return items[:15]


def parse_richboost():
    """리치부스트(자체 블로그) RSS → 최신 글 목록."""
    import xml.etree.ElementTree as ET
    try:
        r = requests.get(RICHBOOST_RSS, timeout=20)
        r.raise_for_status()
        root = ET.fromstring(r.content)
        items = []
        for item in root.iter("item"):
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            pub = (item.findtext("pubDate") or "").strip()
            if title and link:
                items.append({"title": title, "date": pub, "url": link})
            if len(items) >= 5:
                break
        return items
    except Exception as e:
        print(f"[경고] 리치부스트 RSS 실패: {type(e).__name__}")
        return []


def save(name, obj):
    path = os.path.join(OUT_DIR, name)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    print(f"[저장] {path}")


def _period_start(rec):
    """'2026.11.05~11.06' → '2026.11.05' (정렬용)."""
    return (rec.get("subscription_period") or "").split("~")[0].strip()


def update_archive(schedule):
    """지난 종목 보관: 38커뮤 일정은 최근 한 달 남짓만 보여 지나간 종목이 사라진다.
    data/ipos_archive.json에 이름 기준으로 계속 쌓아(최신 수집이 덮어씀) 앱의 '지난 종목 기록'에 쓴다."""
    path = os.path.join(OUT_DIR, "ipos_archive.json")
    try:
        with open(path, encoding="utf-8") as f:
            archive = {r["name"]: r for r in json.load(f) if r.get("name")}
    except Exception:
        archive = {}
    for rec in schedule:
        if rec.get("name"):
            archive[rec["name"]] = rec
    rows = sorted(archive.values(), key=_period_start, reverse=True)
    save("ipos_archive.json", rows)
    print(f"[보관] 지난 종목 포함 {len(rows)}종목")


def main():
    os.makedirs(OUT_DIR, exist_ok=True)

    schedule_html = _fetch(SCHEDULE_URL)
    schedule = parse_schedule(schedule_html)
    print(f"[수집] 청약일정 {len(schedule)}종목")

    # 뉴스: 청약 임박 종목 구글 뉴스 검색 + 리치부스트 최신 글
    news = {
        "ipo_news": collect_ipo_news(schedule),
        "richboost": parse_richboost(),
    }
    print(f"[수집] 뉴스 {len(news['ipo_news'])}건 / 리치부스트 {len(news['richboost'])}건")
    schedule = enrich_with_details(schedule)
    enriched = sum(1 for r in schedule if "deposit_rate" in r or "refund_date" in r)
    print(f"[보강] 상세 정보 {enriched}/{len(schedule)}종목")
    schedule = add_min_shares(schedule)  # 최소청약수량 (DART)
    if schedule:
        schedule = mark_withdrawn(schedule)  # 공모 철회 (DART 철회신고서)
    listings = parse_listings(_fetch(LISTING_URL))
    print(f"[수집] 신규상장 {len(listings)}종목")

    if not schedule and not listings:
        # 파서가 완전히 깨진 경우 기존 데이터를 지우지 않도록 실패 처리
        print("[오류] 수집 결과 0건 - 페이지 구조 변경 가능성. 저장하지 않음.")
        sys.exit(1)

    save("ipos.json", schedule)
    if schedule:
        update_archive(schedule)
    save("listings.json", listings)
    save("news.json", news)
    save("meta.json", {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "source": "38communication",
        "ipos_count": len(schedule),
        "listings_count": len(listings),
    })
    print("[완료]")


if __name__ == "__main__":
    main()
