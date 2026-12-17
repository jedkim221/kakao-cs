"""EOL(지원 종료) / 라이브러리 노후화 검사 — 보고 전용.

1. 런타임: CI(.github/workflows/*.yml)와 Dockerfile에서 쓰는 Python 버전을 찾아
   endoflife.date API로 지원 종료일을 확인한다.
   - 종료일이 지났으면 "경고", 6개월(183일) 이내면 "주의"
2. 라이브러리: requirements.txt의 각 패키지를 PyPI 최신 버전과 비교해
   메이저 버전이 뒤처졌으면 표시한다.

결과는 Markdown 표로 출력한다. GITHUB_STEP_SUMMARY 환경변수가 있으면
(GitHub Actions) 그 파일에 덧붙이고, 없으면 표준출력에 쓴다.
문제가 있어도 항상 exit 0 으로 끝난다. 표준 라이브러리만 사용한다.

사용법: python scripts/eol_check.py
"""

import json
import os
import re
import sys
import urllib.request
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EOL_API = "https://endoflife.date/api/python.json"
PYPI_API = "https://pypi.org/pypi/{name}/json"
WARN_WINDOW = timedelta(days=183)  # 약 6개월
USER_AGENT = "eol-check-script/1.0"


def fetch_json(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.load(resp)


# ---------- 1. 런타임(Python) ----------

def find_python_versions() -> dict[str, list[str]]:
    """{"3.11": ["ci.yml", "Dockerfile"], ...} — 버전별로 어디서 쓰는지."""
    found: dict[str, list[str]] = {}

    for wf in sorted((ROOT / ".github" / "workflows").glob("*.y*ml")):
        for m in re.finditer(r"python-version:\s*[\"']?(\d+\.\d+)", wf.read_text(encoding="utf-8")):
            found.setdefault(m.group(1), []).append(wf.name)

    dockerfile = ROOT / "Dockerfile"
    if dockerfile.exists():
        for m in re.finditer(r"^\s*FROM\s+(?:\S+/)?python:(\d+\.\d+)", dockerfile.read_text(encoding="utf-8"), re.M | re.I):
            found.setdefault(m.group(1), []).append("Dockerfile")

    return {v: sorted(set(srcs)) for v, srcs in found.items()}


def runtime_rows(today: date) -> tuple[list[str], int]:
    versions = find_python_versions()
    if not versions:
        return ["CI·Dockerfile에서 Python 버전을 찾지 못했습니다."], 0

    try:
        cycles = {c["cycle"]: c for c in fetch_json(EOL_API)}
    except Exception as e:  # 네트워크 오류 등
        return [f"⚠️ endoflife.date 조회 실패: {e}"], 0

    rows = ["| Python | 사용 위치 | 최신 패치 | 지원 종료일 | 상태 |", "|---|---|---|---|---|"]
    problems = 0
    for ver in sorted(versions, key=lambda v: tuple(map(int, v.split(".")))):
        where = ", ".join(versions[ver])
        c = cycles.get(ver)
        if c is None:
            rows.append(f"| {ver} | {where} | - | - | ❓ endoflife.date에 없음 |")
            continue
        eol = c.get("eol")
        if isinstance(eol, str):
            eol_date = date.fromisoformat(eol)
            days = (eol_date - today).days
            if days < 0:
                status, problems = f"⛔ 경고: 지원 종료 ({-days}일 지남)", problems + 1
            elif eol_date - today <= WARN_WINDOW:
                status, problems = f"⚠️ 주의: {days}일 후 종료", problems + 1
            else:
                status = f"✅ 지원 중 ({days}일 남음)"
            eol_text = eol
        elif eol is True:  # 날짜 없이 종료로만 표시된 경우
            eol_text, status, problems = "종료", "⛔ 경고: 지원 종료", problems + 1
        else:
            eol_text, status = "미정", "✅ 지원 중"
        rows.append(f"| {ver} | {where} | {c.get('latest', '-')} | {eol_text} | {status} |")
    return rows, problems


# ---------- 2. 라이브러리 ----------

def parse_requirements() -> list[tuple[str, str]]:
    """'name[extra]==1.2.3' 형태만 읽는다. 고정되지 않은 줄은 버전을 '-'로."""
    pkgs = []
    for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        m = re.match(r"^([A-Za-z0-9._-]+)(?:\[[^\]]*\])?\s*(?:==\s*([^\s;]+))?", line)
        if m:
            pkgs.append((m.group(1), m.group(2) or "-"))
    return pkgs


def major(version: str):
    m = re.match(r"(\d+)", version)
    return int(m.group(1)) if m else None


def library_rows() -> tuple[list[str], int]:
    rows = ["| 라이브러리 | 현재 버전 | PyPI 최신 | 상태 |", "|---|---|---|---|"]
    behind = 0
    for name, current in parse_requirements():
        try:
            latest = fetch_json(PYPI_API.format(name=name))["info"]["version"]
        except Exception as e:
            rows.append(f"| {name} | {current} | - | ❓ 조회 실패 ({e.__class__.__name__}) |")
            continue
        cur_major, new_major = major(current), major(latest)
        if cur_major is None or new_major is None:
            status = "❓ 버전 비교 불가"
        elif new_major > cur_major:
            status = f"⚠️ 메이저 {new_major - cur_major}단계 뒤처짐"
            behind += 1
        elif current == latest:
            status = "✅ 최신"
        else:
            status = "✅ 같은 메이저"
        rows.append(f"| {name} | {current} | {latest} | {status} |")
    return rows, behind


def main() -> int:
    today = date.today()
    rt_rows, rt_problems = runtime_rows(today)
    lib_rows, lib_behind = library_rows()

    out = [
        "## EOL / 노후화 검사",
        "",
        f"기준일 {today.isoformat()} · 런타임 문제 **{rt_problems}건** · 메이저 버전이 뒤처진 라이브러리 **{lib_behind}개**",
        "",
        "### 런타임 (Python)",
        "",
        *rt_rows,
        "",
        "### 라이브러리 (requirements.txt vs PyPI)",
        "",
        *lib_rows,
        "",
        "> 0.x 버전 라이브러리는 메이저가 0으로 같아 마이너 차이(호환성 변경 포함)는 '같은 메이저'로 표시됩니다.",
        "",
    ]
    text = "\n".join(out)

    summary = os.getenv("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(text)
    print(text)
    return 0  # 보고 전용: 항상 성공


if __name__ == "__main__":
    sys.exit(main())
