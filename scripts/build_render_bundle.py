#!/usr/bin/env python3
"""
Fineract 재료(peek_orm, peek_reftable, peek_profile, corpus, slice)를
Render 앱(sookjinroe/semantic-layer-enrich-demo-v1)이 소비할 수 있는
SIGNAL_STORE + CORPUS bundle 형식으로 변환한다.

산출:
  data/render-bundle/signal-store-fineract.js  (window.SIGNAL_STORE)
  data/render-bundle/corpus-index-fineract.js  (window.CORPUS)
  data/render-bundle/README.md                 (Render 앱에 배포하는 방법)

사용법:
  python3 scripts/build_render_bundle.py

Render 앱에서 사용:
  두 .js 파일을 Render 앱의 data/ 폴더에 복사 후, index.html의 mock 로드를
  Fineract 로드로 교체 (README.md 참조).
"""
import argparse, json, re, sqlite3
from pathlib import Path


# ── 우리 archetype → Render 앱 archetype 매핑 ──────────────────────────
ARCHETYPE_MAP = {
    "collision-crux":  "충돌-크럭스",
    "enum-clean":      "enum-clean",
    "reftable-link":   "reftable-link",
    "lineage":         "lineage",
    "trivial":         "자명",
    "technical":       "자명",       # audit는 자명에 가까움
    "unclassified":    "floor",       # 미분류 = 근거 없음
}


# ── schema 슬롯: sqlite에서 실제 컬럼 타입 조회 ────────────────────────
def load_sqlite_schema(sqlite_path: str) -> dict:
    """sqlite에서 모든 테이블의 컬럼 metadata 조회.
       return: {table: {col_name: {type, notnull, pk}}}"""
    conn = sqlite3.connect(sqlite_path)
    result = {}
    for tbl_name, in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"):
        cols = {}
        for row in conn.execute(f'PRAGMA table_info("{tbl_name}")'):
            _, name, typ, notnull, _, pk = row
            cols[name] = {"type": typ or "TEXT", "notnull": bool(notnull), "pk": bool(pk)}
        result[tbl_name] = cols
    conn.close()
    return result


# ── orm 슬롯 변환 ────────────────────────────────────────────────────
def build_orm_slot(field: dict) -> dict:
    """peek_orm의 field → Render orm 스키마."""
    if not field:
        return {"present": False}

    # annotations: 우리가 감지한 주요 어노테이션을 문자열 목록으로
    annotations = []
    if field.get("converter"):
        annotations.append(f'@Convert({field["converter"]})')
    if field.get("enumerated"):
        annotations.append(f'@Enumerated({field["enumerated"]})')
    if field.get("relationship"):
        annotations.append(f'@{field["relationship"]}')

    return {
        "present": True,
        "field": field["java_field"],
        "java_type": field["java_type"],
        "is_id": bool(field.get("is_id")),
        "enum": None,   # 실제 매핑은 코드에 있음 (dig로 발견) — 원칙적 결정
        "annotations": annotations,
        "format_pattern": None,
        "join_column": (field.get("join_column") or {}).get("name") if field.get("join_column") else None,
        "deprecated": False,
    }


# ── profile 슬롯 변환 ─────────────────────────────────────────────────
def build_profile_slot(profile: dict) -> dict:
    """peek_profile → Render profile 스키마."""
    if not profile:
        return {"present": False}

    dv = profile.get("distinct_values") or []
    tv = profile.get("top_values") or []
    row_count = profile.get("row_count", 0) or 0

    # top_values: {값: 비율}
    top_values = {}
    src = dv if dv else tv
    for item in src[:10]:
        if isinstance(item, dict) and "value" in item and "count" in item and row_count > 0:
            top_values[str(item["value"])] = round(item["count"] / row_count, 4)

    # distinct_sample: 값 목록
    distinct_sample = []
    if dv:
        distinct_sample = [item["value"] for item in dv[:20]]

    slot = {
        "present": True,
        "cardinality": profile.get("distinct_count", 0),
        "distinct_sample": distinct_sample,
        "inferred_format": infer_format(profile, distinct_sample),
        "null_rate": profile.get("null_rate", 0) or 0,
        "top_values": top_values,
    }
    # 고카디널리티(distinct_count > 20) 컬럼은 build_peek_profile.py가 distinct_values
    # 대신 min/max/avg를 계산한다. 이전 빌더가 그것을 스키마에 옮기지 않아 584 중 119컬럼의
    # 값 신호가 통째로 비어 있었다 — "신호가 없어서"가 아니라 "옮기지 않아서"였다.
    # (2026-08-06 확인. format·aggregation 판정의 실데이터 근거가 이 셋이다)
    for k in ("min", "max", "avg"):
        if profile.get(k) is not None:
            slot[k] = profile[k]
    return slot


# 저장 형식 추론 — 근거는 실데이터다.
# distinct_sample이 있으면 그것을, 없으면 min/max를 본다(고카디널리티 컬럼).
# 확신이 서는 형태만 이름을 붙이고 나머지는 None으로 둔다 — 틀린 형식은
# NL2SQL이 날짜 리터럴을 잘못 만들게 하므로 빈 슬롯보다 해롭다.
_FORMATS = [
    ("YYYY-MM-DD", r"^\d{4}-\d{2}-\d{2}$"),
    ("YYYY-MM-DD HH:MM:SS", r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}"),
    ("YYYYMMDD", r"^\d{8}$"),
    ("YYYYMM", r"^\d{6}$"),
    ("email", r"^[^@\s]+@[^@\s]+\.[^@\s]+$"),
]


def infer_format(profile: dict, distinct_sample: list) -> str | None:
    import re
    vals = [v for v in (distinct_sample or []) if isinstance(v, str)]
    if not vals:
        vals = [v for v in (profile.get("min"), profile.get("max")) if isinstance(v, str)]
    if not vals:
        return None
    for name, pat in _FORMATS:
        if all(re.match(pat, v) for v in vals):
            return name
    return None


# ── ⑤-a 코퍼스 enum 정의 인덱스 ──────────────────────────────────────
# 이름 일치 경로로 enum 선언을 찾아 정의 전문을 담고, 못 찾으면 후보를 근거와 함께 넘긴다.
#
# 이것은 "부재 증명"이 아니다. found:false는 "이 컬럼의 코드 정의가 어디에도 없다"가
# 아니라 "java_type/field 이름과 일치하는 선언이 없다 = 싼 경로가 닫혔다"만 뜻한다.
# 넓은 부재는 폐포 크롤(⑤-b)이 들어와야 주장할 수 있다.
#
# 2026-08-06 584 전수 실측:
#   코드값 보유 enum 타입 87 · 컬럼 도달 20(java_type 12 + field 8)
#   후보 랭킹 정답 포함률이 top-3에서 50%로 포화 — 상한을 5·10으로 늘려도 오르지 않는다.
#   그래서 상한은 3이고, 유사도 0.5 이하(weak)는 담지 않는다(순수 노이즈).
#   부피는 제약이 아니다: 후보 75컬럼 평균 256자 · 정의 전문 20컬럼 평균 576자.
ENUM_CANDIDATE_CAP = 3
ENUM_LOW_SIM = 0.5

# 값 라벨은 사람이 읽는 문자열이 아니라 i18n 메시지 키다(loanStatus.approved 형태).
# 사람 라벨은 리소스 번들에 있고 코퍼스에 없다 — 한글이 등장하는 코퍼스 파일은 0/2063이다.
ENUM_LABEL_NOTE = "values[].key는 i18n 메시지 키다. 사람이 읽는 라벨은 리소스 번들에 있고 코퍼스에 없다."

_ENUM_DECL = re.compile(r"\benum\s+([A-Z][A-Za-z0-9_]*)")
_ENUM_CONST = re.compile(r'^\s*([A-Z][A-Z0-9_]*)\s*\(\s*(-?\d+)\s*(?:,\s*"([^"]*)")?', re.M)


def build_enum_index(corpus: dict) -> tuple:
    """corpus → ({type: {file, values}}, {file: [type]}). 코드값 2개 이상인 enum만."""
    idx, by_file = {}, {}
    for path, src in corpus.items():
        here = []
        for m in _ENUM_DECL.finditer(src):
            name = m.group(1)
            end = src.find("\n}", m.start())
            body = src[m.start(): end + 2 if end > 0 else len(src)]
            vals = [{"code": c[1], "constant": c[0], "key": c[2] or None}
                    for c in _ENUM_CONST.findall(body)]
            if len(vals) >= 2:
                idx.setdefault(name, {"file": path, "values": vals})
                here.append(name)
        if here:
            by_file[path] = here
    return idx, by_file


def _bigram_sim(a: str, b: str) -> float:
    A, B = _norm(a), _norm(b)
    gb = {B[i:i + 2] for i in range(len(B) - 1)}
    ga = {A[i:i + 2] for i in range(len(A) - 1)}
    return (len(gb & ga) / len(gb)) if gb else 0.0


def build_enum_slot(orm_slot: dict, corpus: dict, idx: dict, by_file: dict) -> dict:
    """{definition: {...}, candidates: [...]} — ⑤-a."""
    jt = (orm_slot or {}).get("java_type")
    fld = (orm_slot or {}).get("field")
    searched = []
    if jt:
        searched.append(f"java_type={jt}")
    if fld:
        searched.append(f"field={fld} → {fld[:1].upper() + fld[1:]}")

    # 1) 이름 정확 일치 → 정의 전문
    for name, why in ((jt, f"java_type={jt} 정확 일치"),
                      (fld and fld[:1].upper() + fld[1:], f"field={fld} 정확 일치")):
        if name and name in idx:
            e = idx[name]
            return {"definition": {"found": True, "type": name, "source": e["file"],
                                   "matched_by": why, "values": e["values"],
                                   "label_note": ENUM_LABEL_NOTE},
                    "candidates": []}

    # 2) 못 찾으면 후보 — field 이름이 등장하는 파일의 enum을 이름 유사도로 정렬
    cands = []
    if fld:
        seen = set()
        for path, names in by_file.items():
            if fld not in corpus.get(path, ""):
                continue
            for n in names:
                if n in seen:
                    continue
                seen.add(n)
                s = _bigram_sim(fld, n)
                if s > ENUM_LOW_SIM:
                    cands.append({"type": n, "strength": "low", "_s": s,
                                  "matched_by": f"field={fld} 가 {n} 선언 파일에 등장 (이름 유사도 {s:.2f})"})
        cands.sort(key=lambda x: -x["_s"])
        cands = [{k: v for k, v in c.items() if k != "_s"} for c in cands[:ENUM_CANDIDATE_CAP]]
    return {"definition": {"found": False, "searched": searched,
                           "note": "이름이 일치하는 enum 선언 없음 — 다른 이름의 정의가 있을 수 있다(폐포 미탐색)"},
            "candidates": cands}


# ── 컬럼 → reftable 그룹 링크 등급 ───────────────────────────────────
# 연결은 데이터에 선언돼 있지 않다(peek_reftable도 "이 컬럼→그룹 연결은 미선언"이라
# 응답한다). 그래서 등급을 매겨 넘기고 확정은 소비자(Render)의 판단으로 남긴다.
#
# 2026-08-06 584 전수 실측으로 정한 규칙:
#   · 값집합 매칭만으로는 변별력이 없다 — 218컬럼이 FK·감사 컬럼의 정수값이 enum 코드
#     범위와 우연히 겹쳐 3개 이상 그룹에 걸린다. 오탐을 막는 것은 이름이지 값 개수가 아니다.
#   · 그래서 초기안의 "값 3종 이상" 가드는 버린다. 그 가드는 오탐을 못 막으면서
#     정탐을 19→7로 깎았다(이름이 완전히 같은 interest_method_enum 등이 값 1종이라 탈락).
#   · 이름 매칭은 부분문자열이 아니라 정확 일치다. 부분문자열이면 sub_status가 status에 걸린다.
#   · FK·감사 컬럼은 아예 제외한다. FK 값은 데이터가 늘면 바뀌므로 사전화 대상이 아니다.
#
# 남는 한계 — 이름이 같아도 테이블 맥락이 다르면 다른 코드 체계일 수 있다
# (m_client_identifier.status vs 전역 status_enum). 기계로 가를 수 없어 등급만 준다.
_AUDIT_COL = re.compile(
    r"^(created_by|last_modified_by|created_on_utc|last_modified_on_utc|.*_userid)$")


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s).lower())


def _is_fk(orm_slot: dict) -> bool:
    if not orm_slot or not orm_slot.get("present"):
        return False
    if orm_slot.get("join_column"):
        return True
    return any("ManyToOne" in a or "OneToOne" in a for a in orm_slot.get("annotations") or [])


def _is_codevalue_fk(orm_slot: dict) -> bool:
    """CodeValue 를 가리키는 FK는 다른 FK와 성질이 반대다.

    m_loan.client_id 는 대출이 늘면 값이 늘어나는 참조다. 반면 m_client.gender_cv_id 는
    m_code_value 의 시드 행을 가리키며, 값은 코드 체계가 개정되지 않는 한 고정이다.
    실측(2026-08-06)이 이를 뒷받침한다 — _cv_id 10컬럼의 실데이터가 서로 겹치지 않는
    연속 블록이었다(Gender {15,16} · ClientClassification {17..20} · 사유코드 {21..28}).

    이 둘을 한 문장("값은 데이터 증가에 따라 변함")으로 묶었더니 산출이 틀렸다. 모델이
    지시를 지키느라 "고정된 코드 체계가 아니므로 사전 매핑이 불가능"이라고 썼는데,
    m_code_value 시드에 대해 이는 사실이 아니다. 빈 슬롯보다 거짓 문장이 나쁘다.

    그리고 이 컬럼들은 라벨에 닿을 수 있다. augment_dump_with_code_value 가 m_code_value
    를 이미 dump 에 넣어두는데(Gender={15:남성,16:여성}), FK 라는 이유로 일찍 return 하는
    바람에 연결을 시도조차 하지 않고 있었다."""
    return bool(orm_slot) and orm_slot.get("java_type") == "CodeValue"


def _codevalue_group(vals: list, cv_groups: dict) -> list:
    """코드값 FK 의 실데이터가 통째로 들어가는 코드 그룹을 찾는다.

    일반 enum 에는 값집합 매칭을 쓰지 않는다 — {0,1,2} 를 쓰는 코드 체계가 널려 있어
    변별력이 없기 때문이다(그래서 _name_exact 가 필요했다). 코드값 FK 는 반대다:
    m_code_value.id 는 그룹을 가로질러 하나의 시퀀스라 값이 겹치지 않는다.
    실측(2026-08-06) — 라벨 46행의 id 46개가 전부 유일했고, 코드값 FK 12컬럼 중 10개가
    정확히 한 그룹에만 걸렸다(Gender {15,16} · ClientClassification {17..20} · …).
    나머지 2개는 실데이터가 없거나(전량 NULL) 코드값 id 가 아니어서 걸리지 않는다 —
    그것도 정확한 결과다.

    이름으로는 이만큼 안 된다: closure_reason_cv_id 의 그룹은 ClientClosureReason 이고
    client_type_cv_id 의 그룹은 ClientTypeCategory 라, 이름 규칙으로 유도되지 않는다."""
    if not vals:
        return []
    return sorted(g for g, rows in cv_groups.items() if all(v in rows for v in vals))


def _name_exact(col_name: str, group: str) -> bool:
    c, g = _norm(col_name), _norm(group)
    return c in (g, re.sub(r"enum$", "", g)) or re.sub(r"enum$", "", c) in (g, re.sub(r"enum$", "", g))


def build_reftable_link(col_name: str, orm_slot: dict, profile_slot: dict, dump: dict,
                        cv_groups: dict = None) -> dict:
    """{present, link, group, candidates} — rows는 담지 않는다(전역 dump에 있음).

    present는 **"선언된 연결이 있는가"**라는 원래 사실을 유지한다. Fineract는 컬럼→그룹
    연결을 어디에도 선언하지 않으므로 584개 전부 False다. 우리가 계산한 것은 link 필드에
    따로 담는다 — 원래 사실은 원래 자리에, 계산한 것은 새 자리에.
    (한때 present를 "링크 계산됨"으로 전용했다가 peek_reftable의 column_linked가 true인데
     note는 "미선언"이라고 말하는 모순을 만들었다. 2026-08-06 되돌림)
    """
    base = {"present": False}          # 선언된 연결 없음 — 코퍼스의 사실
    if _is_codevalue_fk(orm_slot):
        vals = [str(v) for v in (profile_slot.get("distinct_sample") or [])]
        hit = _codevalue_group(vals, cv_groups or {})
        if len(hit) == 1:
            return {**base, "link": "codevalue_ids", "kind": "codevalue_fk",
                    "group": hit[0], "candidates": [hit[0]],
                    "note": "코드값 FK — 고정된 코드 그룹을 참조한다. 실데이터가 이 그룹의 "
                            "코드값 번호와 통째로 맞아떨어진다(번호는 그룹을 가로질러 유일하다)."}
        return {**base, "link": None, "kind": "codevalue_fk",
                "candidates": hit,
                "note": "코드값 FK — 고정된 코드 그룹을 참조하나, 어느 그룹인지 "
                        "실데이터로 좁혀지지 않았다(값이 없거나 여러 그룹에 걸린다)."}
    if _is_fk(orm_slot) or _AUDIT_COL.match(col_name):
        return {**base, "link": None, "kind": "entity_fk",
                "note": "참조·감사 컬럼 — 코드사전 대상이 아님(값은 데이터 증가에 따라 늘어남)"}
    vals = [str(v) for v in (profile_slot.get("distinct_sample") or [])]
    if not vals:
        return {**base, "link": None}
    inset = [g for g, rows in dump.items() if all(v in rows for v in vals)]
    if not inset:
        return {**base, "link": None}
    exact = [g for g in inset if _name_exact(col_name, g)]
    if len(exact) == 1:
        return {**base, "link": "exact_name", "group": exact[0], "candidates": [exact[0]]}
    return {**base, "link": "value_only", "group": None, "candidates": sorted(inset)}


# ── reftable_dump 조립 ───────────────────────────────────────────────
def build_reftable_dump(peek_reftable: dict) -> dict:
    """peek_reftable → Render reftable_dump 스키마.
       {GROUP: {"code": "label"}}"""
    dump = {}
    for group_name, rows in peek_reftable.get("groups", {}).items():
        dump[group_name] = {
            str(row.get("enum_id")): row.get("enum_message_property") or row.get("enum_value") or ""
            for row in rows
        }
    return dump


def augment_dump_with_code_value(dump: dict, sqlite_path: str) -> dict:
    """sqlite의 m_code + m_code_value를 reftable_dump에 통합.
       Fineract의 r_enum_value(정적 XML)와 별개로, m_code_value는 우리 시드 및
       Fineract 초기 데이터가 담기는 DB reference. Render가 CodeValue FK
       (client_type_cv_id 등)의 라벨을 조회할 수 있게 노출.
       그룹명: m_code.code_name, 키: m_code_value.id, 값: m_code_value.code_value

       반환은 **여기서 온 그룹의 이름 집합**이다. 코드값 FK 의 링크는 이 부분집합
       안에서만 값집합 매칭을 하기 때문이다(_codevalue_group 주석 참조) — r_enum_value
       그룹까지 섞으면 겹치는 정수값 때문에 다시 변별력을 잃는다."""
    import sqlite3
    conn = sqlite3.connect(sqlite_path)
    cv_groups = {}
    try:
        q = ("SELECT c.code_name, cv.id, cv.code_value "
             "FROM m_code_value cv JOIN m_code c ON cv.code_id = c.id "
             "WHERE cv.is_active = 1")
        added = 0
        for code_name, cv_id, cv_value in conn.execute(q):
            if not code_name or not cv_value: continue
            dump.setdefault(code_name, {})[str(cv_id)] = cv_value
            cv_groups.setdefault(code_name, {})[str(cv_id)] = cv_value
            added += 1
        print(f"  [i] m_code_value 통합: {added}개 라벨을 reftable_dump에 추가 "
              f"({len(cv_groups)} 그룹)")
    except sqlite3.OperationalError as e:
        print(f"  [!] m_code_value 조회 실패: {e}")
    finally:
        conn.close()
    return cv_groups


# ── column ID 조립 ────────────────────────────────────────────────────
def build_signal_store(slice_columns, peek_orm, peek_profile, peek_reftable,
                       
                       sqlite_schema, corpus=None) -> dict:
    """SIGNAL_STORE 조립."""
    # peek_orm entity 조회 인덱스 (table_name → entity)
    ent_by_table = {}
    for ent in peek_orm.get("entities", []):
        ent_by_table.setdefault(ent["table_name"], []).append(ent)

    # slice 컬럼 → field 인덱스
    def find_field(table, col_name):
        for ent in ent_by_table.get(table, []):
            for f in ent["fields"]:
                col_info = f.get("column") or f.get("join_column")
                if col_info and col_info.get("name") == col_name:
                    return f, ent
        return None, None

    columns = {}
    profiles = peek_profile.get("profiles", {}) if peek_profile else {}

    # reftable_dump를 컬럼 루프보다 먼저 만든다 — 컬럼별 링크 등급 계산에 필요하다.
    reftable_dump = build_reftable_dump(peek_reftable) if peek_reftable else {}
    sqlite_path = str(Path(__file__).resolve().parents[1] / "data/fineract_3domain.sqlite")
    cv_groups = augment_dump_with_code_value(reftable_dump, sqlite_path)

    # ⑤-a: 코퍼스 enum 정의 인덱스 (코드값 2개 이상인 선언만)
    enum_idx, enum_by_file = build_enum_index(corpus or {})
    print(f"  enum 인덱스: {len(enum_idx)} 타입 (코드값 보유)")

    for sc in slice_columns:
        table = sc["table"]
        col_name = sc["column"]
        if not col_name:
            continue

        cid = f"{table}.{col_name}"

        # schema: sqlite 실제 metadata 우선, 없으면 slice metadata
        sq_col = sqlite_schema.get(table, {}).get(col_name)
        if sq_col:
            schema = {
                "table": table,
                "name": col_name,
                "type": sq_col["type"],
                "nullable": not sq_col["notnull"],
                "pk": sq_col["pk"],
                "fk": None,  # FK 정보는 별도 파싱 필요, 우선 null
            }
        else:
            # sqlite에 없는 테이블 (missing 10 컬럼)
            schema = {
                "table": table,
                "name": col_name,
                "type": "TEXT",  # unknown
                "nullable": True,
                "pk": False,
                "fk": None,
            }

        # orm
        field, _ = find_field(table, col_name)
        orm_slot = build_orm_slot(field)

        # profile: peek_profile에서 조회
        profile_slot = build_profile_slot(profiles.get(cid))

        # archetype 매핑
        our_arch = sc.get("archetype", "unclassified")
        render_arch = ARCHETYPE_MAP.get(our_arch, "자명")

        columns[cid] = {
            "archetype": render_arch,
            "schema": schema,
            "orm": orm_slot,
            "reftable": build_reftable_link(col_name, orm_slot, profile_slot, reftable_dump,
                                            cv_groups),
            "enum": build_enum_slot(orm_slot, corpus or {}, enum_idx, enum_by_file),
            "profile": profile_slot,
        }

    return {"columns": columns, "reftable_dump": reftable_dump}


# ── CORPUS 조립 ───────────────────────────────────────────────────────
def build_corpus(corpus_root: Path, include_extensions=(".java", ".xml", ".sql")) -> dict:
    """corpus/ → {path: content} dict."""
    corpus = {}
    for f in corpus_root.rglob("*"):
        if f.is_file() and f.suffix in include_extensions:
            try:
                # 상대 경로 (corpus/... 형태로 유지, Render 앱과 일치)
                # as_posix() 필수 — Windows에서 빌드하면 백슬래시가 섞여
                # 코퍼스 키(슬래시)와 enum source 경로가 어긋난다. read_file 대조가 깨진다.
                rel = f"corpus/{f.relative_to(corpus_root).as_posix()}"
                corpus[rel] = f.read_text(encoding="utf-8", errors="replace")
            except Exception as e:
                print(f"[warn] {f}: {e}")
    return corpus


# ── render-meta 오버라이드 생성 ──────────────────────────────────────
# Render 앱의 render-meta.js는 mock의 6개 테이블만 하드코딩.
# Fineract용 24개 테이블을 별도 render-meta 오버라이드로 제공.

TABLE_LABEL_KO = {
    # portfolio.loanaccount
    "m_loan": "대출",
    "m_loan_transaction": "대출 거래",
    "m_loan_charge": "대출 수수료",
    "m_loan_transaction_relation": "거래 관계",
    "m_loan_recalculation_details": "이자 재계산",
    "m_loan_status_change_history": "대출 상태 이력",
    "m_loan_term_variations": "기간 변경",
    "m_loan_reschedule_request": "재조정 요청",
    "m_loan_reage_parameter": "재적용 파라미터",
    "m_loan_reamortization_parameter": "재상환 파라미터",
    "m_loan_credit_allocation_rule": "여신 배분 규칙",
    "m_loan_payment_allocation_rule": "상환 배분 규칙",
    "m_loan_amortization_allocation_mapping": "상환 매핑",
    "glim_accounts": "GLIM 계좌",
    "gsim_accounts": "GSIM 계좌",
    # portfolio.savings
    "m_savings_account": "예금 계좌",
    "m_savings_account_transaction": "예금 거래",
    "m_savings_account_charge": "예금 수수료",
    "m_savings_product": "예금 상품",
    "m_deposit_account_term_and_preclosure": "정기예금 기간·해지",
    "m_deposit_account_on_hold_transaction": "동결 거래",
    "m_deposit_account_interest_incentives": "이자 인센티브",
    # portfolio.client
    "m_client": "고객",
    "m_client_identifier": "고객 식별정보",
}

def build_render_meta_override(tables: set) -> str:
    """render-meta.js의 TABLE_LABEL·TABLE_ORDER를 Fineract용으로 오버라이드."""
    # 도메인 그룹으로 정렬 (loanaccount → savings → client 순)
    domain_order = {
        "loan": 1, "client": 2, "savings": 3, "deposit": 3,
        "glim": 1, "gsim": 1,
    }
    def sort_key(t):
        for k, v in domain_order.items():
            if k in t: return (v, t)
        return (9, t)
    ordered = sorted(tables, key=sort_key)

    labels_js = ",\n    ".join(
        f'"{t}": "{TABLE_LABEL_KO.get(t, t)}"' for t in ordered
    )
    order_js = ", ".join(f'"{t}"' for t in ordered)

    return f"""// 생성됨: scripts/build_render_bundle.py — 직접 수정 금지.
// render-meta.js의 TABLE_LABEL·TABLE_ORDER를 Fineract용으로 오버라이드.
// index.html에서 render-meta.js 뒤에 이 파일을 로드하면 됨.
(function() {{
  if (!window.RenderMeta) return;
  const FINERACT_TABLE_LABEL = {{
    {labels_js}
  }};
  const FINERACT_TABLE_ORDER = [{order_js}];
  // Render 앱의 원본 TABLE_LABEL·TABLE_ORDER를 Fineract용으로 교체
  Object.assign(window.RenderMeta.TABLE_LABEL, FINERACT_TABLE_LABEL);
  window.RenderMeta.TABLE_ORDER.length = 0;
  window.RenderMeta.TABLE_ORDER.push(...FINERACT_TABLE_ORDER);
}})();
"""
def write_js_bundle(data: dict, var_name: str, output: Path, header: str = ""):
    """Python dict → window.<VAR_NAME> = {...} JS 파일."""
    with output.open("w", encoding="utf-8") as f:
        f.write(f"// {header}\n" if header else "")
        f.write(f"window.{var_name} = ")
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write(";\n")


def write_readme(output: Path, stats: dict):
    output.write_text(f"""# Render 앱 번들 (Fineract 데이터)

Render 앱(sookjinroe/semantic-layer-enrich-demo-v1)에서 Fineract 데이터로 실험하기 위한 번들.

## 파일

- `signal-store-fineract.js` — `window.SIGNAL_STORE` ({stats['columns']}개 컬럼, {stats['tables']}개 테이블, {stats['reftable_groups']}개 reftable 그룹)
- `corpus-index-fineract.js` — `window.CORPUS` ({stats['corpus_files']}개 파일)
- `render-meta-fineract.js` — Fineract용 TABLE_LABEL·TABLE_ORDER 오버라이드 (Render 앱의 mock 6개 테이블 하드코딩을 Fineract 24개 테이블로 교체)

## Render 앱에 배포하는 방법

1. 세 파일을 Render 앱 레포의 `data/` 폴더에 복사

   ```
   sookjinroe/semantic-layer-enrich-demo-v1/data/
     ├── signal-store.js               (mock, 기존)
     ├── corpus-index.js               (mock, 기존)
     ├── signal-store-fineract.js      (신규, 복사)
     ├── corpus-index-fineract.js      (신규, 복사)
     └── render-meta-fineract.js       (신규, 복사)
   ```

2. `index.html`의 script 태그 교체 (mock → fineract):

   ```html
   <!-- 변경 전 (mock 로드) -->
   <script src="data/signal-store.js"></script>
   <script src="data/corpus-index.js"></script>
   <script src="js/render-meta.js"></script>

   <!-- 변경 후 (Fineract 모드) -->
   <script src="data/signal-store-fineract.js"></script>
   <script src="data/corpus-index-fineract.js"></script>
   <script src="js/render-meta.js"></script>
   <script src="data/render-meta-fineract.js"></script>   <!-- 오버라이드, render-meta.js 뒤에 -->
   ```

   `render-meta-fineract.js`는 render-meta.js가 로드된 뒤 실행되어 TABLE_LABEL·TABLE_ORDER를 Fineract용으로 교체.

3. 앱 열어서 개별 컬럼 실행 (기존 UI 그대로).

## ⚠ CORPUS 크기 주의

`corpus-index-fineract.js`는 **13.3MB**로 mock 대비 매우 큼 (mock은 8.6KB). Fineract 4개 모듈의
2,063 파일이 모두 포함됨. 다음 사항 확인 필요:

- 첫 로딩 시간: 브라우저가 13MB JS 파일 파싱하는 데 몇 초 걸릴 수 있음
- GitHub Pages는 gzip 자동 압축 (실제 전송량 3~4MB 예상)
- grep_code 검색은 파일마다 순회하므로 dig 도구가 느려질 수 있음

만약 성능 이슈가 있으면 corpus를 3 도메인 관련 파일만 필터링하는 옵션 추가 가능 (향후).

## 재생성

원본 재료(peek_orm, peek_profile 등)가 갱신되면 이 번들도 재생성 필요:

```bash
python3 scripts/build_render_bundle.py
```

## 스키마

두 번들 모두 Render 앱의 build/build_signals.py, build/build_corpus.py가 생성하는 mock 번들과
동일한 스키마. Render 앱 로직 수정 불필요 (render-meta의 TABLE_ORDER만 오버라이드).

## 컬럼 archetype 매핑

우리 archetype → Render 앱 archetype:

| 우리 | Render 앱 |
|---|---|
| collision-crux | 충돌-크럭스 |
| enum-clean | enum-clean |
| reftable-link | reftable-link |
| lineage | lineage |
| trivial | 자명 |
| technical | 자명 |
| unclassified | floor |

## orm.enum 처리 원칙

Render의 `orm.enum`은 값→라벨 실제 매핑을 담는 슬롯. 우리는 `converter` class 이름만
갖고 있고 실제 매핑은 자바 코드(`LoanStatus.java` 등)에 있음. 원칙적 결정으로 tier-1의
`orm.enum`은 항상 `null`로 두고, `annotations`에 `@Convert(LoanStatusConverter)`만 노출.
Render는 tier-2 dig로 실제 매핑을 발견해 ★연결 검증 실행.

## reftable 처리 원칙

Fineract의 `r_enum_value` 데이터를 `reftable_dump`(전역)에 담음. 컬럼→그룹 연결은
`reftable_dump`에 선언 안 함(present:false) — Render가 값집합 매칭이나 코드 dig로
직접 이어야 함. mock 앱과 동일한 원칙.

## 슬라이스 컬럼 필터링

슬라이스 151 컬럼 중 실제 DB 컬럼이 있는 {stats['columns']}개만 SIGNAL_STORE에 포함.
나머지는 `Set<X>` 같은 컬렉션 필드로 실제 DB 컬럼이 없어 평가 대상 아님.
""", encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo-root", default=".")
    ap.add_argument("--output-dir", default="data/render-bundle")
    ap.add_argument("--slice-file", default="slice/columns.jsonl",
                    help="slice/columns.jsonl (151) 또는 slice/columns_candidates.jsonl (651)")
    ap.add_argument("--profile-file", default="signals/peek_profile.json",
                    help="peek_profile 파일 (651이면 확장본 필요)")
    ap.add_argument("--output-suffix", default="",
                    help='산출 파일명 접미사. --full이면 "-full" 권장')
    args = ap.parse_args()

    root = Path(args.repo_root)
    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    suffix = args.output_suffix

    # 재료 로드
    print("[1/5] 재료 로드...")
    slice_columns = [json.loads(l) for l in (root / args.slice_file).open()]
    peek_orm = json.load((root / "signals/peek_orm.json").open())
    peek_reftable = json.load((root / "signals/peek_reftable.json").open())
    peek_profile = json.load((root / args.profile_file).open())
    print(f"  slice: {len(slice_columns)} 컬럼 ({args.slice_file})")
    print(f"  peek_orm: {peek_orm['entity_count']} entity / {peek_orm['field_count']} 필드")
    print(f"  peek_reftable: {len(peek_reftable.get('groups', {}))} 그룹")
    print(f"  peek_profile: {len(peek_profile.get('profiles', {}))} 프로파일")

    # sqlite schema 로드
    print("\n[2/5] sqlite schema 조회...")
    sqlite_schema = load_sqlite_schema(str(root / "data/fineract_3domain.sqlite"))
    print(f"  sqlite 테이블: {len(sqlite_schema)}")

    # CORPUS 조립 — SIGNAL_STORE보다 먼저 읽는다(⑤-a enum 인덱스가 코퍼스를 필요로 한다)
    print("\n[3/5] CORPUS 조립...")
    corpus = build_corpus(root / "corpus")
    total_size = sum(len(v) for v in corpus.values())
    print(f"  파일: {len(corpus)}")
    print(f"  총 크기: {total_size/1024/1024:.1f} MB (텍스트)")

    # SIGNAL_STORE 조립
    print("\n[4/5] SIGNAL_STORE 조립...")
    signal_store = build_signal_store(
        slice_columns, peek_orm, peek_profile, peek_reftable, sqlite_schema, corpus
    )
    print(f"  columns: {len(signal_store['columns'])}")
    print(f"  reftable_dump: {len(signal_store['reftable_dump'])} 그룹")
    # archetype 분포 확인
    from collections import Counter
    arch_dist = Counter(c["archetype"] for c in signal_store["columns"].values())
    print(f"  archetype 분포: {dict(arch_dist)}")
    ed = [c for c in signal_store["columns"].values() if c.get("enum", {}).get("definition", {}).get("found")]
    ec = [c for c in signal_store["columns"].values() if c.get("enum", {}).get("candidates")]
    print(f"  enum 정의 확정: {len(ed)} · 후보 보유: {len(ec)}")

    # JS 파일 출력
    print("\n[5/5] JS 파일 출력...")
    write_js_bundle(
        signal_store, "SIGNAL_STORE",
        out_dir / f"signal-store-fineract{suffix}.js",
        f"생성됨: scripts/build_render_bundle.py — 직접 수정 금지. Fineract SIGNAL_STORE ({len(signal_store['columns'])} 컬럼)."
    )
    write_js_bundle(
        corpus, "CORPUS",
        out_dir / "corpus-index-fineract.js",
        "생성됨: scripts/build_render_bundle.py — 직접 수정 금지. Fineract CORPUS."
    )
    # render-meta 오버라이드 (TABLE_ORDER 확장)
    tables_in_slice = {col["schema"]["table"] for col in signal_store["columns"].values()}
    (out_dir / f"render-meta-fineract{suffix}.js").write_text(
        build_render_meta_override(tables_in_slice), encoding="utf-8"
    )
    write_readme(out_dir / "README.md", {
        "columns": len(signal_store["columns"]),
        "reftable_groups": len(signal_store["reftable_dump"]),
        "corpus_files": len(corpus),
        "tables": len(tables_in_slice),
    })

    # 크기 확인
    sig_size = (out_dir / f"signal-store-fineract{suffix}.js").stat().st_size
    cor_size = (out_dir / "corpus-index-fineract.js").stat().st_size
    meta_size = (out_dir / "render-meta-fineract.js").stat().st_size
    print(f"\n[ok] 산출:")
    print(f"  {out_dir}/signal-store-fineract.js  ({sig_size/1024:.1f} KB)")
    print(f"  {out_dir}/corpus-index-fineract.js  ({cor_size/1024/1024:.1f} MB)")
    print(f"  {out_dir}/render-meta-fineract.js   ({meta_size/1024:.1f} KB)")
    print(f"  {out_dir}/README.md")


if __name__ == "__main__":
    main()
