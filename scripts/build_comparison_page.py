"""Build a listening page from an eval_audio run.

Objective metrics catch wrong words and drifting timbre, but they cannot tell
you whether a translation reads naturally or whether a delivery suits the
scene. This lays every condition for a line side by side, with the original
English audio and text next to them, so those judgements can be made quickly.

Usage:
  uv run scripts/build_comparison_page.py Output_CN/_voice_bank_exp_long
  uv run scripts/build_comparison_page.py <dir> -o custom_name.html

Reads eval_items.json (and eval_report.json for per-clip scores, if present)
from the given directory and writes compare.html beside them. Audio is
referenced by relative path, so the whole folder stays portable.
"""
from __future__ import annotations

import argparse
import html
import json
import sys
from collections import OrderedDict, defaultdict
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


def _rel(path: str | None, base: Path) -> str | None:
    if not path:
        return None
    try:
        return Path(path).resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return Path(path).resolve().as_posix()


def _fmt(value, spec="{:.3f}") -> str:
    return spec.format(value) if isinstance(value, (int, float)) else "–"


def _load(run_dir: Path) -> tuple[list[dict], dict]:
    items = json.loads((run_dir / "eval_items.json").read_text(encoding="utf-8"))
    report_path = run_dir / "eval_report.json"
    summary: dict = {}
    metrics: dict = {}
    if report_path.exists():
        report = json.loads(report_path.read_text(encoding="utf-8"))
        summary = report.get("summary", {})
        for entry in report.get("items", []):
            metrics[(entry.get("label"), entry.get("id"))] = entry.get("metrics", {})
    return items, {"summary": summary, "metrics": metrics}


CSS = """
:root { color-scheme: light dark; --bg:#fff; --fg:#1a1a1a; --muted:#666;
        --line:#e3e3e3; --card:#fafafa; --accent:#2563eb; --warn:#b45309; }
@media (prefers-color-scheme: dark) {
  :root { --bg:#15161a; --fg:#e8e8ea; --muted:#9a9aa2; --line:#2c2d33;
          --card:#1c1d22; --accent:#7aa2f7; --warn:#e0a34a; }
}
* { box-sizing: border-box; }
body { margin:0; padding:24px; background:var(--bg); color:var(--fg);
       font:15px/1.55 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif; }
h1 { font-size:20px; margin:0 0 4px; }
h2 { font-size:15px; margin:28px 0 10px; color:var(--muted);
     font-weight:600; letter-spacing:.02em; }
.sub { color:var(--muted); font-size:13px; margin-bottom:20px; }
table.summary { border-collapse:collapse; margin:12px 0 8px; font-size:13px; }
table.summary th, table.summary td { padding:5px 12px; text-align:right;
     border-bottom:1px solid var(--line); white-space:nowrap; }
table.summary th:first-child, table.summary td:first-child { text-align:left; }
table.summary th { color:var(--muted); font-weight:600; }
tr.best td { background:color-mix(in srgb, var(--accent) 12%, transparent); }
.legend { color:var(--muted); font-size:12.5px; margin:6px 0 18px;
          max-width:70ch; }
.line { border:1px solid var(--line); border-radius:10px; background:var(--card);
        padding:14px 16px; margin-bottom:14px; }
.line header { display:flex; gap:12px; align-items:baseline; flex-wrap:wrap;
               margin-bottom:10px; }
.stem { font-family:ui-monospace,Consolas,monospace; font-size:12px;
        color:var(--muted); }
.zh { font-size:17px; font-weight:600; }
.en { color:var(--muted); font-size:13.5px; font-style:italic;
      margin:-4px 0 10px; }
.grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(240px,1fr));
        gap:10px; }
.cell { border:1px solid var(--line); border-radius:8px; padding:8px 10px;
        background:var(--bg); }
.cell.ref { border-color:var(--accent); }
.cell .name { font-size:12.5px; font-weight:600; margin-bottom:5px;
              display:flex; justify-content:space-between; gap:8px; }
.cell.ref .name { color:var(--accent); }
.cell .m { color:var(--muted); font-size:11.5px; font-family:ui-monospace,
           Consolas,monospace; margin-top:4px; }
.cell .m .bad { color:var(--warn); font-weight:600; }
.cell .asr { color:var(--muted); font-size:11.5px; margin-top:3px;
             overflow-wrap:anywhere; }
audio { width:100%; height:32px; }
.controls { position:sticky; top:0; background:var(--bg); padding:10px 0;
            border-bottom:1px solid var(--line); margin-bottom:16px; z-index:5;
            display:flex; gap:14px; align-items:center; flex-wrap:wrap;
            font-size:13px; }
.controls label { color:var(--muted); cursor:pointer; user-select:none; }
"""

JS = """
// One player at a time: overlapping clips make A/B comparison impossible.
document.addEventListener('play', e => {
  document.querySelectorAll('audio').forEach(a => { if (a !== e.target) a.pause(); });
}, true);

// Hide conditions to compare just two or three at once.
const boxes = document.querySelectorAll('.filter');
function apply() {
  const on = new Set([...boxes].filter(b => b.checked).map(b => b.value));
  document.querySelectorAll('.cell[data-label]').forEach(c => {
    c.style.display = on.has(c.dataset.label) ? '' : 'none';
  });
}
boxes.forEach(b => b.addEventListener('change', apply));
apply();
"""


def build(run_dir: Path, out_name: str = "compare.html") -> Path:
    run_dir = run_dir.resolve()
    items, extra = _load(run_dir)
    summary, metrics = extra["summary"], extra["metrics"]

    labels = list(OrderedDict.fromkeys(it["label"] for it in items))

    # id -> label -> item, keeping the order lines were generated in.
    by_line: "OrderedDict[str, dict]" = OrderedDict()
    for it in items:
        entry = by_line.setdefault(it["id"], {
            "id": it["id"], "group": it.get("group", ""),
            "text": it.get("text", ""), "english": it.get("english", ""),
            "reference": it.get("reference"), "clips": {},
        })
        entry["clips"][it["label"]] = it
        if not entry["english"] and it.get("english"):
            entry["english"] = it["english"]

    by_group: "defaultdict[str, list]" = defaultdict(list)
    for entry in by_line.values():
        by_group[entry["group"]].append(entry)

    out: list[str] = []
    a = out.append
    a("<!doctype html><html lang='zh'><meta charset='utf-8'>")
    a("<meta name='viewport' content='width=device-width,initial-scale=1'>")
    a(f"<title>参考模式试听对比 — {html.escape(run_dir.name)}</title>")
    a(f"<style>{CSS}</style><body>")
    a("<h1>参考模式试听对比</h1>")
    a(f"<div class='sub'>{html.escape(str(run_dir))} · "
      f"{len(by_line)} 句 × {len(labels)} 种条件</div>")

    # -- summary ----------------------------------------------------------
    if summary:
        a("<h2>客观指标</h2><table class='summary'><tr>"
          "<th>条件</th><th>SER</th><th>SER最大</th><th>音色相似度</th>"
          "<th>声线一致性</th><th>时长比</th></tr>")
        best = max((s.get("timbre_consistency_mean") or 0) for s in summary.values())
        for label in labels:
            s = summary.get(label)
            if not s:
                continue
            consist = s.get("timbre_consistency_mean")
            cls = " class='best'" if consist == best else ""
            a(f"<tr{cls}><td>{html.escape(label)}</td>"
              f"<td>{_fmt(s.get('ser_mean'))}</td>"
              f"<td>{_fmt(s.get('ser_max'))}</td>"
              f"<td>{_fmt(s.get('timbre_similarity_mean'))}</td>"
              f"<td><b>{_fmt(consist)}</b></td>"
              f"<td>{_fmt(s.get('duration_ratio_mean'))}</td></tr>")
        a("</table>")
        a("<div class='legend'>"
          "<b>SER</b> 拼音音节错误率，越低越好（0 = 完全正确）。"
          "<b>音色相似度</b> 与该句原版英文音频的余弦距离——音色库模式下必然偏低，"
          "因为库代表的是这个说话人而非这一句。"
          "<b>声线一致性</b> 同一声音类型内各句之间的相似度，越高越稳，"
          "这是判断音色库是否有效的主指标。"
          "<b>时长比</b> 生成时长 ÷ 原版时长，越接近 1.0 越贴合原口型。"
          "</div>")

    # -- filters ----------------------------------------------------------
    a("<div class='controls'><span>显示：</span>")
    a("<label><input type='checkbox' class='filter' value='__ref__' checked> 原版英文</label>")
    for label in labels:
        a(f"<label><input type='checkbox' class='filter' value='{html.escape(label)}'"
          f" checked> {html.escape(label)}</label>")
    a("</div>")

    # -- lines ------------------------------------------------------------
    for group, entries in by_group.items():
        a(f"<h2>{html.escape(group)}</h2>")
        for entry in entries:
            a("<div class='line'><header>")
            a(f"<span class='zh'>{html.escape(entry['text'])}</span>")
            a(f"<span class='stem'>{html.escape(entry['id'])}</span>")
            a("</header>")
            if entry["english"]:
                a(f"<div class='en'>{html.escape(entry['english'])}</div>")
            a("<div class='grid'>")

            ref = _rel(entry["reference"], run_dir)
            if ref:
                a("<div class='cell ref' data-label='__ref__'>"
                  "<div class='name'><span>原版英文</span></div>"
                  f"<audio controls preload='none' src='{html.escape(ref)}'></audio>"
                  "</div>")

            for label in labels:
                clip = entry["clips"].get(label)
                if not clip:
                    continue
                src = _rel(clip["generated"], run_dir)
                m = metrics.get((label, entry["id"]), {})
                ser = m.get("ser")
                ser_cls = " class='bad'" if isinstance(ser, (int, float)) and ser > 0.15 else ""
                a(f"<div class='cell' data-label='{html.escape(label)}'>")
                a(f"<div class='name'><span>{html.escape(label)}</span>"
                  f"<span class='m'>{_fmt(m.get('duration'), '{:.1f}s')}</span></div>")
                a(f"<audio controls preload='none' src='{html.escape(src or '')}'></audio>")
                a(f"<div class='m'>SER <span{ser_cls}>{_fmt(ser)}</span>"
                  f" · 相似 {_fmt(m.get('timbre_similarity'))}</div>")
                asr = m.get("transcript")
                if asr and asr.strip() != entry["text"].strip():
                    a(f"<div class='asr'>识别：{html.escape(asr)}</div>")
                a("</div>")
            a("</div></div>")

    a(f"<script>{JS}</script></body></html>")

    out_path = run_dir / out_name
    out_path.write_text("\n".join(out), encoding="utf-8")
    return out_path


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("run_dir", type=Path, help="directory holding eval_items.json")
    parser.add_argument("-o", "--out", default="compare.html")
    args = parser.parse_args()

    if not (args.run_dir / "eval_items.json").exists():
        print(f"No eval_items.json in {args.run_dir}")
        return 1

    path = build(args.run_dir, args.out)
    print(f"Wrote {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
