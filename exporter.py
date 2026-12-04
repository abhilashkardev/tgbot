"""Chat transcript exporters (TXT, JSON, HTML) for Telegram Personal Archiver."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable

from utils import format_ts, html_escape


def export_txt(rows: Iterable[dict], title: str) -> str:
    lines = [
        f"Telegram Archive Export: {title}",
        "=" * 60,
        "",
    ]
    for r in rows:
        ts = format_ts(r.get("date"))
        direction = "OUT (Me)" if r.get("out") else f"IN ({r.get('peer') or r.get('peer_id')})"
        flags = []
        if r.get("is_view_once"):
            flags.append("VIEW-ONCE")
        if r.get("is_deleted"):
            flags.append("DELETED")
        if r.get("edit_count"):
            flags.append(f"EDITED x{r['edit_count']}")
        flag_str = f" [{' | '.join(flags)}]" if flags else ""
        lines.append(f"[{ts}] {direction} | msg #{r.get('msg_id')}{flag_str}")
        if r.get("media_type"):
            m_info = f"  <media: {r['media_type']}"
            if r.get("media_path"):
                m_info += f" -> {r['media_path']}"
            m_info += ">"
            lines.append(m_info)
        if r.get("text"):
            for line in r["text"].splitlines():
                lines.append(f"  {line}")
        edits = r.get("edits") or []
        if edits:
            lines.append("  -- Edit History --")
            for ed in edits:
                ets = format_ts(ed.get("edited_at"))
                lines.append(f"    [{ets}] {ed.get('old_text')!r} -> {ed.get('new_text')!r}")
        lines.append("")
    return "\n".join(lines)


def export_json(rows: list[dict], title: str) -> str:
    payload = {
        "title": title,
        "count": len(rows),
        "messages": rows,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def export_html(rows: list[dict], title: str) -> str:
    cards = []
    for r in rows:
        is_out = bool(r.get("out"))
        cls = "msg out" if is_out else "msg in"
        if r.get("is_deleted"):
            cls += " deleted"
        sender = "Me" if is_out else (r.get("peer") or str(r.get("peer_id")))
        badges = []
        if r.get("is_view_once"):
            badges.append('<span class="badge vo">VIEW-ONCE</span>')
        if r.get("is_deleted"):
            badges.append('<span class="badge del">DELETED</span>')
        if r.get("edit_count"):
            badges.append(f'<span class="badge edit">EDITED x{int(r["edit_count"])}</span>')

        media_html = ""
        if r.get("media_type"):
            mtype = html_escape(r["media_type"])
            mpath = html_escape(r.get("media_path") or "not downloaded")
            media_html = f'<div class="media">📎 <b>{mtype}</b>: <code>{mpath}</code></div>'

        text_html = ""
        if r.get("text"):
            text_html = f'<div class="body">{html_escape(r["text"]).replace(chr(10), "<br>")}</div>'

        edits_html = ""
        edits = r.get("edits") or []
        if edits:
            items = []
            for ed in edits:
                items.append(
                    f"<li><span class='ets'>{html_escape(format_ts(ed.get('edited_at')))}</span> "
                    f"<code>{html_escape(ed.get('old_text'))}</code> → "
                    f"<code>{html_escape(ed.get('new_text'))}</code></li>"
                )
            edits_html = f"<details class='edits'><summary>Edit history ({len(edits)})</summary><ul>{''.join(items)}</ul></details>"

        cards.append(
            f'<div class="{cls}">'
            f'<div class="meta"><b>{html_escape(sender)}</b> · '
            f'<span>{html_escape(format_ts(r.get("date")))}</span> · '
            f'<span>#{int(r.get("msg_id") or 0)}</span> {" ".join(badges)}</div>'
            f"{media_html}{text_html}{edits_html}</div>"
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html_escape(title)}</title>
<style>
  :root {{ --bg:#0f1419; --card:#19222c; --out:#1d3549; --text:#e7edf3; --muted:#8b9bb0; --border:#2a3746; }}
  body {{ margin:0; padding:24px; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; background:var(--bg); color:var(--text); }}
  .wrap {{ max-width:860px; margin:0 auto; }}
  h1 {{ font-size:1.3rem; margin:0 0 6px; }}
  .sub {{ color:var(--muted); margin-bottom:20px; font-size:0.9rem; }}
  .msg {{ background:var(--card); border:1px solid var(--border); border-radius:10px; padding:12px 14px; margin-bottom:10px; }}
  .msg.out {{ background:var(--out); }}
  .msg.deleted {{ border-color:#b93838; }}
  .meta {{ font-size:0.8rem; color:var(--muted); margin-bottom:6px; display:flex; gap:6px; flex-wrap:wrap; align-items:center; }}
  .meta b {{ color:var(--text); }}
  .badge {{ font-size:0.7rem; padding:1px 6px; border-radius:4px; font-weight:600; }}
  .badge.del {{ background:#7f1d1d; color:#fecaca; }}
  .badge.vo {{ background:#581c87; color:#e9d5ff; }}
  .badge.edit {{ background:#78350f; color:#fde68a; }}
  .body {{ line-height:1.45; word-break:break-word; }}
  .media {{ font-size:0.85rem; color:#93c5fd; margin-bottom:6px; }}
  code {{ background:rgba(0,0,0,0.3); padding:1px 4px; border-radius:4px; font-size:0.85em; }}
  details.edits {{ margin-top:8px; font-size:0.82rem; color:var(--muted); }}
  details.edits ul {{ margin:6px 0 0 18px; padding:0; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>{html_escape(title)}</h1>
  <div class="sub">{len(rows)} archived messages</div>
  {"".join(cards)}
</div>
</body>
</html>
"""


def write_export(rows: list[dict], title: str, fmt: str, out_path: Path) -> Path:
    fmt = fmt.lower().strip()
    if fmt == "json":
        content = export_json(rows, title)
    elif fmt == "html":
        content = export_html(rows, title)
    else:
        content = export_txt(rows, title)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(content, encoding="utf-8")
    return out_path
