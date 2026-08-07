#!/usr/bin/env python3
"""팩 조립기 — 컬럼 하나당 LLM 1회 호출에 넣을 재료를 결정론으로 조립한다.

  python3 scripts/build_pack.py --out data/render-bundle/packs-fineract.js
  python3 scripts/build_pack.py --column m_loan.loan_status_id --print   # 단건 확인
  python3 scripts/build_pack.py --measure                                # 부피만 실측

재료:
  ① ORM 정의        signal-store의 orm 슬롯 (field·java_type·어노테이션·join_column)
  ② 값 프로파일      signal-store의 profile 슬롯 (분포·min/max·추론 형식)
  ③ 소스 폐포        1홉(식별자 변형) → 검색 → 2홉(결과의 타입명) → 고정점
  ④ 참조 테이블      signal-store의 reftable 링크 등급 + 그룹 정의
  ⑤-a enum 정의     signal-store의 enum 슬롯 (정의 전문 또는 근거 붙은 후보)

verify/audit/packcrawl-prototype.py(enrich-demo)의 후속. 프로토타입은 스냅샷 궤적에서
ORM을 읽었으나, 팩은 에이전틱 실행 없이 만들어져야 하므로 번들에서 직접 읽는다.

─── ③ 선별 규칙의 실측 근거 (2026-08-06, A 궤적 584컬럼) ───────────────
도구의 절단 축은 매치가 아니라 **파일**이었다(5파일 표시 / 48파일 미표시).
그리고 절단된 grep 392회 중 **44%가 확인 없이 바로 답했다**.

무엇을 담아야 하는지는 에이전트가 실제로 연 파일이 말해준다:
  read_file로 연 파일 163개 중 정의가 68% (@Entity 34% + enum 선언 34%)
  반면 grep이 보여준 파일 1,366개 중 정의는 30% — 70%가 정의 아닌 것

정의 파일은 **절대 수가 작다**(식별자당 1~4개). loanStatus 19파일 중 정의 4,
chargePaymentMode 9 중 1, loanSubStatus 2 중 2.

따라서 "부피 대 커버리지"는 트레이드오프가 아니다. **정의를 전량 담아도 부피가 늘지
않으면서 적중률만 오른다.** 사용처를 줄이는 것으로 부피를 상쇄한다.

FK 컬럼은 폐포를 만들지 않는다 — ④가 "코드사전 대상 아님"으로 종결하고, 부피 상위도
FK가 도배한다(loan_id 2,934매치). 이 한 줄이 낭비 op 142건과 부피 폭발을 동시에 없앤다.

적중률 76% — "에이전트가 read_file로 열었던 파일이 팩에 있는가"로 쟀다.
**분모가 보수적이다.** 에이전트는 절단된 grep으로 판단했고 절단 392회 중 44%는 확인조차
안 했으므로, 에이전트가 연 파일이 정답 집합이라는 보장이 없다. 팩이 에이전트가 못 본
정의를 담았다면 그건 이 76%에 잡히지 않는다 — 실제 커버리지는 이보다 높을 수 있다.
"""
import argparse, json, re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# ── 선별 상수 (위 실측에 근거. 감으로 정하지 않는다) ──────────────────
MAX_HOPS = 3            # 프로토타입 실측: 2홉에서 대부분 닫힌다
MAX_DEF_FILES = 6       # 식별자 하나당 정의 파일 상한 (식별자당 1~4개라 실질 무제한)
MAX_USE_FILES = 4       # 사용처 파일 상한 — 도구의 5파일과 비슷하게 유지
USE_PER_FILE = 2        # 사용처 파일당 발췌 수
WINDOW = 3              # 발췌 앞뒤 줄 수
DEF_BLOCK_CAP = 1500    # 정의 블록 문자 상한
USE_SEG_CAP = 400       # 사용처 발췌 문자 상한
PACK_CHAR_CAP = 60000   # 컬럼당 폐포 총량 상한 (약 16k 토큰)

# 정의 총량 상한 — "정의는 절대 수가 작다"는 식별자 **하나당** 이야기다.
# 폐포는 여러 시드 × 여러 홉이라 정의가 누적된다(status_enum에서 111개까지 갔다).
# 실제로 필요한 정의는 그보다 훨씬 적다: A 궤적 584컬럼에서 read_file로 연 파일이
# 통틀어 163개, 컬럼당 0.3개다. 1홉 정의는 전량 지키고 2홉 이상은 관련도 상위만 남긴다.
MAX_DEFS_TOTAL = 12
# 코퍼스에 너무 넓게 퍼진 시드는 2홉 확산을 통제 불가로 만든다(status, client 등).
# 검색은 하되 거기서 파생시키지 않는다.
GENERIC_FILE_THRESHOLD = 120
NEXT_HOP_LIMIT = 4      # 프로토타입의 8은 확산이 과했다
# enum 타입명 시드 승격 — 2026-08-06 실측 결과 **효과가 입증되지 않아 껐다**(CAP=0).
# 동기는 옳았다: 적중 실패 15건이 전부 "컬럼명 변형에 도메인 접두사·Type 접미사가 붙은
# 타입명"이었다(interest_calculation_type_enum → SavingsInterestCalculationType).
# 그러나 이름 유사도로는 그 타입에 도달하지 못한다:
#   임계 0.55 — 컬럼당 최대 42개가 붙어 부피 3배, 적중률 76%→63%로 하락
#   임계 0.80 — 60컬럼 중 30컬럼에서 승격되지만 **적중률이 움직이지 않는다**.
#               승격된 것이 GroupingTypeStatus·AccountNumberPrefixType 등 엉뚱한 타입이다.
#   한때 81%가 나온 것은 승격의 정확도가 아니라 폐포가 넓어진 부산물이었다.
# NthDayType(sim 0.29)처럼 이름이 닮지 않은 타입은 원리적으로 이 경로 밖이다.
# 되살리려면 이름 유사도가 아닌 다른 신호(패키지 경로·@Convert 대상 추적)가 필요하다.
ENUM_SEED_SIM = 0.8
ENUM_SEED_CAP = 0


def load_js_global(path: Path, var: str):
    t = path.read_text(encoding="utf-8")
    i = t.find("{", t.find(var))
    return json.loads(t[i:t.rfind("}") + 1])


def snake_to_camel(c: str) -> str:
    p = c.split("_")
    return p[0] + "".join(x.title() for x in p[1:])


def seed_terms(cid: str, orm: dict, enum_types=None) -> list:
    """1홉 시드 — 컬럼명·field·java_type·테이블명의 변형 + 유사한 enum 타입명.
    실측상 grep/find_refs 636건의 89.5%가 앞의 넷에서 파생됐다.

    enum 타입명을 시드에 넣는 이유 — 적중률 실측(2026-08-06)에서 놓친 15건이
    전부 같은 패턴이었다: 컬럼명 변형에 **도메인 접두사나 Type 접미사가 붙은** 타입명.
      interest_calculation_type_enum → SavingsInterestCalculationType
      charge_calculation_enum        → ChargeCalculationType
      rest_frequency_nth_day_enum    → NthDayType
    ⑤-a가 이미 코퍼스의 enum 타입 87개를 인덱싱해뒀으므로, 이름이 닮은 것을
    1홉 시드로 승격한다. 새 신호를 만드는 게 아니라 있는 자산을 쓰는 것이다."""
    table, col = cid.split(".", 1)
    out = {col, snake_to_camel(col)}
    for suf in ("_cv_id", "_type_enum", "_enum", "_id"):
        if col.endswith(suf):
            base = col[: -len(suf)]
            out |= {base, snake_to_camel(base)}
    if orm.get("field"):
        out.add(orm["field"])
    # CodeValue 는 코드값 FK 10컬럼 전부의 java_type 이라 시드로 쓰면 같은 일반 파일
    # 8개를 모든 컬럼에 붙인다. 컬럼을 가르지 못하는 이름은 시드가 아니다 — Long·String 과 같다.
    if orm.get("java_type") and orm["java_type"] not in ("Long", "Integer", "String",
                                                          "Boolean", "BigDecimal", "CodeValue"):
        out.add(orm["java_type"])
    out.add(table)
    seeds = {t for t in out if len(t) >= 4}
    promoted = []

    # 임계·상한의 근거 (2026-08-06 실측): 임계 0.55는 컬럼당 최대 42개를 붙여
    # 부피를 3배로 만들고 적중률을 76%→63%로 떨어뜨렸다. 0.8이면 중앙 0 · 최대 9다.
    # 상한 2를 더 걸어 최악을 막는다. 회수되는 것: sim 1.00 SavingsInterestCalculationType,
    # 0.86 LoanTermVariationType, 0.80 RecalculationFrequencyType.
    # 회수 못 하는 것: NthDayType(sim 0.29) — 이름이 닮지 않아 원리적으로 이 경로 밖이다.
    if enum_types:
        base = snake_to_camel(re.sub(r"_enum$|_cv_id$|_id$", "", col))
        fld = orm.get("field") or ""
        scored = []
        for t in sorted(enum_types):
            if t in seeds:
                continue
            sim = max(_bigram_sim(base, t), _bigram_sim(fld, t))
            if sim > ENUM_SEED_SIM:
                scored.append((sim, t))
        scored.sort(reverse=True)
        promoted = [t for _, t in scored[:ENUM_SEED_CAP]]
    return list(seeds), promoted


def _defs_only(corpus, term, defs, hop):
    """enum 승격 시드는 **정의만** 가져온다. 목적이 그 타입의 정의를 팩에 넣는 것이지
    폐포 확장이 아니다. 확장까지 하면 부피가 2.7배로 뛰고 적중률은 5%p만 오른다
    (2026-08-06 실측: 20k→54k자 / 76%→81%)."""
    for h in search(corpus, term):
        if not h["is_def"]:
            continue
        defs.append({"symbol": term, "file": h["file"], "hop": hop,
                     "text": excerpt_def(h, term), "via": "enum_type_seed"})
        break


def _bigram_sim(a: str, b: str) -> float:
    A = re.sub(r"[^a-z0-9]", "", str(a).lower())
    B = re.sub(r"[^a-z0-9]", "", str(b).lower())
    ga = {A[i:i + 2] for i in range(len(A) - 1)}
    gb = {B[i:i + 2] for i in range(len(B) - 1)}
    return (len(ga & gb) / len(ga)) if ga else 0.0


_ENUM_DECL_NAME = re.compile(r"\benum\s+([A-Z][A-Za-z0-9_]*)")
_ENUM_CODE_CONST = re.compile(r"^\s*([A-Z][A-Z0-9_]*)\s*\(\s*(-?\d+)\s*", re.M)


def build_enum_type_index(corpus: dict) -> set:
    """코드값 2개 이상인 enum 타입명 전체 (2026-08-06 기준 87개).
    번들의 컬럼별 enum 슬롯은 도달한 20개뿐이라 시드 풀로는 부분집합이다."""
    out = set()
    for src in corpus.values():
        for m in _ENUM_DECL_NAME.finditer(src):
            end = src.find("\n}", m.start())
            body = src[m.start(): end + 2 if end > 0 else len(src)]
            if len(_ENUM_CODE_CONST.findall(body)) >= 2:
                out.add(m.group(1))
    return out


_DEF_ENUM = re.compile(r"\benum\s+[A-Z]")
_DEF_ENTITY = re.compile(r"@Entity\b")
_DEF_CONV = re.compile(r"\bclass\s+[A-Z]\w*Converter\b")


def is_def_file(src: str, term: str, path: str) -> bool:
    """정의 파일 판정 — 에이전트가 실제로 연 파일의 68%가 이 셋이었다."""
    if _DEF_ENUM.search(src) or _DEF_ENTITY.search(src) or _DEF_CONV.search(src):
        return True
    return path.endswith("/" + term + ".java")


def search(corpus: dict, term: str) -> list:
    pat = re.compile(r"\b" + re.escape(term) + r"\b")
    hits = []
    for path, src in corpus.items():
        if term not in src:
            continue
        lines = src.split("\n")
        idxs = [i for i, l in enumerate(lines) if pat.search(l)]
        if not idxs:
            continue
        hits.append({"file": path, "is_def": is_def_file(src, term, path),
                     "n": len(idxs), "idxs": idxs, "lines": lines})
    hits.sort(key=lambda h: (not h["is_def"], -h["n"]))
    return hits


_CAMEL = re.compile(r"\b([A-Z][A-Za-z0-9]{5,})\b")


def next_hop(hits: list, term: str, limit: int = NEXT_HOP_LIMIT) -> list:
    """2홉 후보 — 결과에 등장한 타입명과 파일 stem.
    지침 실측의 '폐포 밖 15건' 중 (a)형이 여기서 나온다: 타입명을 2홉에서 얻고
    class/enum 접두사만 붙인 것. 그래서 stem도 후보에 넣는다."""
    out = set()
    for h in hits[:MAX_DEF_FILES]:
        for i in h["idxs"][:6]:
            for l in h["lines"][max(0, i - 1): i + 2]:
                for m in _CAMEL.finditer(l):
                    w = m.group(1)
                    if w != term and not w.isupper():
                        out.add(w)
        stem = h["file"].split("/")[-1].replace(".java", "")
        if stem != term:
            out.add(stem)
    core = [c.title() for c in re.findall(r"[A-Z][a-z]+|[a-z]+", term) if len(c) > 3]
    ranked = [(sum(1 for c in core if c in w), w) for w in out]
    ranked = [(s, w) for s, w in ranked if s > 0]
    ranked.sort(reverse=True)
    return [w for _, w in ranked[:limit]]


def excerpt_def(h: dict, term: str) -> str:
    txt = "\n".join(h["lines"])
    m = re.search(r"(public\s+)?enum\s+" + re.escape(term) + r"[\s\S]{0,1500}?;", txt)
    if m:
        return m.group()[:DEF_BLOCK_CAP]
    i = h["idxs"][0]
    return "\n".join(h["lines"][max(0, i - WINDOW): i + WINDOW * 3])[:DEF_BLOCK_CAP]


def build_closure(cid: str, orm: dict, corpus: dict, enum_types=None) -> dict:
    """③ — 정의는 전량, 사용처는 상한. 부피가 PACK_CHAR_CAP을 넘으면 사용처부터 자른다."""
    defs, uses, queries, absent = [], {}, [], []
    frontier, promoted = seed_terms(cid, orm, enum_types)
    searched = set()
    for hop in range(MAX_HOPS):
        nxt = []
        for term in frontier:
            if term in searched:
                continue
            searched.add(term)
            hits = search(corpus, term)
            queries.append({"hop": hop + 1, "term": term, "files": len(hits),
                            "has_def": any(h["is_def"] for h in hits)})
            if not hits:
                absent.append(term)
                continue
            dfiles = [h for h in hits if h["is_def"]][:MAX_DEF_FILES]
            ufiles = [h for h in hits if not h["is_def"]][:MAX_USE_FILES]
            for h in dfiles:
                defs.append({"symbol": term, "file": h["file"], "hop": hop + 1,
                             "text": excerpt_def(h, term)})
            for h in ufiles:
                segs = uses.setdefault(h["file"], [])
                for i in h["idxs"][:USE_PER_FILE]:
                    segs.append("\n".join(h["lines"][max(0, i - WINDOW): i + WINDOW + 1])[:USE_SEG_CAP])
            # 너무 넓게 퍼진 시드에서는 파생시키지 않는다 — 2홉 확산 통제
            if len(hits) <= GENERIC_FILE_THRESHOLD:
                nxt += next_hop(hits, term)
            else:
                queries[-1]["generic"] = True
        frontier = [t for t in dict.fromkeys(nxt) if t not in searched]
        if not frontier:
            break

    for t in promoted:
        if t not in searched:
            _defs_only(corpus, t, defs, 1)

    # 정의 상한 — 1홉은 전량 유지, 2홉 이상은 시드 어휘와의 관련도 상위만
    seeds = set(seed_terms(cid, orm, enum_types)[0])
    core = {c.lower() for s in seeds for c in re.findall(r"[A-Z][a-z]+|[a-z]+", s) if len(c) > 3}
    def rel(d):
        w = d["symbol"].lower()
        return sum(1 for c in core if c in w)
    dropped_defs = 0
    if len(defs) > MAX_DEFS_TOTAL:
        hop1 = [d for d in defs if d["hop"] == 1]
        rest = sorted((d for d in defs if d["hop"] > 1), key=lambda d: (-rel(d), d["hop"]))
        keep = hop1 + rest[: max(0, MAX_DEFS_TOTAL - len(hop1))]
        dropped_defs = len(defs) - len(keep)
        defs = keep

    # 부피 상한 — 정의는 지키고 사용처부터 자른다
    def size():
        return sum(len(d["text"]) for d in defs) + sum(len(s) for v in uses.values() for s in v)
    trimmed = 0
    while size() > PACK_CHAR_CAP and uses:
        worst = max(uses, key=lambda k: sum(len(s) for s in uses[k]))
        uses.pop(worst)
        trimmed += 1
    return {"queries": queries, "definitions": defs, "usages": uses,
            "absent_terms": absent, "trimmed_use_files": trimmed,
            "dropped_defs": dropped_defs, "chars": size()}


def build_pack(cid: str, store: dict, corpus: dict, enum_types=None) -> dict:
    col = store["columns"][cid]
    orm = col.get("orm") or {}
    rt = col.get("reftable") or {}
    pack = {
        "column": cid,
        "schema": col.get("schema"),
        "orm": orm,                                    # ①
        "profile": col.get("profile"),                 # ②
        "reftable": dict(rt),                          # ④
        "enum": col.get("enum"),                       # ⑤-a
    }
    # ④ 후보 그룹의 정의 전문을 붙인다(전역 dump 참조 없이 팩만으로 판단 가능하게)
    dump = store.get("reftable_dump") or {}
    if rt.get("candidates"):
        pack["reftable"]["definitions"] = {g: dump[g] for g in rt["candidates"] if g in dump}
    # ③ — 참조·감사 컬럼은 폐포를 만들지 않는다. 코드값 FK는 예외다.
    #
    # 코드값 FK도 한때 함께 생략했는데, 그 10컬럼의 산출이 전부 나빴다(2026-08-06).
    # 재료를 통째로 빼앗긴 모델이 note 문구만 붙들고 "고정된 코드 체계가 아니다" 같은
    # 거짓 서술을 지어냈다. 라벨 행은 코퍼스 밖이라 어차피 codedict 는 못 채우지만,
    # 참조하는 코드 그룹의 이름은 코퍼스에 있다 —
    #   ClientApiConstants.GENDER = "Gender"  ·  Client.updateGender(CodeValue gender)
    # 그룹 이름에 닿으면 "무엇을 물어야 하는지"를 적을 수 있고, 그게 이 컬럼들에서
    # 재료로 낼 수 있는 최선이다.
    if rt.get("note") and rt.get("kind") != "codevalue_fk":
        pack["closure"] = {"skipped": True, "reason": rt["note"]}
    else:
        pack["closure"] = build_closure(cid, orm, corpus, enum_types)
    return pack


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--store", default="data/render-bundle/signal-store-fineractnew.js")
    ap.add_argument("--corpus", default="data/render-bundle/corpus-index-fineract.js")
    ap.add_argument("--out", default="")
    ap.add_argument("--column", default="")
    ap.add_argument("--print", action="store_true")
    ap.add_argument("--measure", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()

    store = load_js_global(ROOT / a.store, "SIGNAL_STORE")
    corpus = load_js_global(ROOT / a.corpus, "CORPUS")
    enum_types = build_enum_type_index(corpus)   # 전체 87개
    cids = [a.column] if a.column else list(store["columns"])
    if a.limit:
        cids = cids[: a.limit]

    packs, sizes = {}, []
    for i, cid in enumerate(cids, 1):
        p = build_pack(cid, store, corpus, enum_types)
        packs[cid] = p
        sizes.append((cid, len(json.dumps(p, ensure_ascii=False))))
        if a.measure and i % 50 == 0:
            print(f"  {i}/{len(cids)}…", flush=True)

    if a.print:
        print(json.dumps(packs[cids[0]], ensure_ascii=False, indent=1)[:4000])
    if a.measure or not a.out:
        s = sorted(x[1] for x in sizes)
        q = lambda p: s[int(len(s) * p)] if s else 0
        tok = lambda c: round(c / 3.5)
        print(f"\n팩 부피 (컬럼 {len(s)})")
        print(f"  중앙 {q(.5):,}자 (~{tok(q(.5)):,}토큰) · p90 {q(.9):,}자 (~{tok(q(.9)):,}) "
              f"· p99 {q(.99):,}자 · 최대 {s[-1]:,}자 (~{tok(s[-1]):,}토큰)")
        print(f"  총합 {sum(s)/1024/1024:.1f}MB · 전체 입력 추정 {tok(sum(s)):,}토큰")
        skipped = sum(1 for c in packs.values() if c["closure"].get("skipped"))
        trimmed = sum(1 for c in packs.values() if c["closure"].get("trimmed_use_files"))
        print(f"  폐포 생략(FK·감사) {skipped} · 부피 상한으로 사용처 절단 {trimmed}")
        print("\n  상위 5:")
        for cid, n in sorted(sizes, key=lambda x: -x[1])[:5]:
            print(f"   {n:>8,}자  {cid}")
    if a.out:
        out = ROOT / a.out
        out.write_text("window.RENDER_PACKS = " + json.dumps(packs, ensure_ascii=False) + ";\n",
                       encoding="utf-8")
        print(f"\n저장: {a.out} ({out.stat().st_size/1024/1024:.1f}MB)")


if __name__ == "__main__":
    main()
