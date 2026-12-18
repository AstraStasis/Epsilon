"""Phase 17: Voice-to-Diagram Local SVG Visualizer.

Generates crisp, minimalist dark-mode SVG flowcharts and architecture diagrams directly in Python —
zero external tools, zero VRAM, zero browser dependencies. Supports both structured `(nodes, edges)`
specs and simple Mermaid-style `A[Label] --> B[Label]` definitions.
"""
from datetime import datetime
from html import escape
from pathlib import Path
import re

DEFAULT_DIAGRAMS_DIR = Path.home() / "Documents" / "Epsilon" / "Diagrams"

_EDGE_RE = re.compile(
    r"^\s*([A-Za-z0-9_]+)(?:\s*[\[\(\{]([^\]\)\}]+)[\]\)\}])?\s*--(?:>|\s*([^-\n>]+?)\s*-->)\s*"
    r"([A-Za-z0-9_]+)(?:\s*[\[\(\{]([^\]\)\}]+)[\]\)\}])?\s*$"
)
_NODE_RE = re.compile(r"^\s*([A-Za-z0-9_]+)\s*[\[\(\{]([^\]\)\}]+)[\]\)\}]\s*$")


def parse_mermaid_flowchart(text):
    """Parses simple Mermaid flowchart lines into `(nodes, edges)`.

    Returns `(nodes, edges)` where `nodes = [(id, label)]` and `edges = [(src, dst, label)]`.
    """
    nodes = {}
    edges = []
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip().rstrip(";")
        if not line or line.startswith("%%") or line.lower().startswith(("flowchart ", "graph ")):
            continue
        m_edge = _EDGE_RE.match(line)
        if m_edge:
            src, src_lbl, edge_lbl, dst, dst_lbl = m_edge.groups()
            nodes.setdefault(src, (src_lbl or src).strip())
            if src_lbl:
                nodes[src] = src_lbl.strip()
            nodes.setdefault(dst, (dst_lbl or dst).strip())
            if dst_lbl:
                nodes[dst] = dst_lbl.strip()
            edges.append((src, dst, (edge_lbl or "").strip()))
            continue
        m_node = _NODE_RE.match(line)
        if m_node:
            nid, lbl = m_node.groups()
            nodes[nid] = lbl.strip()
    return list(nodes.items()), edges


def _assign_layers(node_ids, edges):
    """Assigns each node to a topological layer for clean top-down layout."""
    incoming = {n: 0 for n in node_ids}
    outgoing = {n: [] for n in node_ids}
    for src, dst, _ in edges:
        if src in outgoing and dst in incoming and src != dst:
            outgoing[src].append(dst)
            incoming[dst] += 1
    depth = {n: 0 for n in node_ids}
    queue = [n for n in node_ids if incoming[n] == 0] or list(node_ids[:1])
    visited = set()
    while queue:
        cur = queue.pop(0)
        if cur in visited:
            continue
        visited.add(cur)
        for nxt in outgoing.get(cur, ()):
            depth[nxt] = max(depth[nxt], depth[cur] + 1)
            incoming[nxt] -= 1
            if incoming[nxt] <= 0:
                queue.append(nxt)
    layers = {}
    for n in node_ids:
        layers.setdefault(depth[n], []).append(n)
    return [layers[k] for k in sorted(layers)]


def render_flowchart_svg(title, nodes, edges):
    """Renders a clean minimalist dark-mode SVG flowchart."""
    norm_nodes = []
    for item in nodes or ():
        if isinstance(item, (tuple, list)) and len(item) >= 2:
            norm_nodes.append((str(item[0]), str(item[1])))
        elif isinstance(item, dict):
            norm_nodes.append((str(item.get("id", "")), str(item.get("label", item.get("id", "")))))
        else:
            norm_nodes.append((str(item), str(item)))
    if not norm_nodes:
        norm_nodes = [("empty", "No nodes supplied")]

    labels = {nid: lbl for nid, lbl in norm_nodes}
    ids = [nid for nid, _ in norm_nodes]
    norm_edges = []
    for e in edges or ():
        if isinstance(e, (tuple, list)) and len(e) >= 2:
            norm_edges.append((str(e[0]), str(e[1]), str(e[2]) if len(e) > 2 else ""))
        elif isinstance(e, dict):
            norm_edges.append((str(e.get("src", "")), str(e.get("dst", "")), str(e.get("label", ""))))

    layers = _assign_layers(ids, norm_edges)
    box_w, box_h = 196, 52
    gap_x, gap_y = 40, 62
    pad_x, top_y = 44, 72

    max_cols = max((len(layer) for layer in layers), default=1)
    width = max(480, pad_x * 2 + max_cols * box_w + max(0, max_cols - 1) * gap_x)
    height = top_y + len(layers) * box_h + max(0, len(layers) - 1) * gap_y + 44

    pos = {}
    for row_idx, layer in enumerate(layers):
        row_w = len(layer) * box_w + max(0, len(layer) - 1) * gap_x
        start_x = (width - row_w) / 2.0
        y = top_y + row_idx * (box_h + gap_y)
        for col_idx, nid in enumerate(layer):
            x = start_x + col_idx * (box_w + gap_x)
            pos[nid] = (x, y)

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{int(width)}" height="{int(height)}" '
        f'viewBox="0 0 {int(width)} {int(height)}">',
        '<defs>',
        '<marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">',
        '<path d="M 0 1.5 L 10 5 L 0 8.5 z" fill="#38bdf8"/>',
        '</marker>',
        '</defs>',
        '<rect width="100%" height="100%" rx="12" fill="#0b0f17"/>',
        f'<text x="{pad_x}" y="38" fill="#e2e8f0" font-family="Segoe UI, sans-serif" font-size="16" font-weight="600">'
        f'{escape(str(title or "Diagram"))}</text>',
        f'<line x1="{pad_x}" y1="50" x2="{int(width - pad_x)}" y2="50" stroke="#1e293b" stroke-width="1"/>',
    ]

    for src, dst, lbl in norm_edges:
        if src not in pos or dst not in pos:
            continue
        sx, sy = pos[src]
        dx, dy = pos[dst]
        x1, y1 = sx + box_w / 2.0, sy + box_h
        x2, y2 = dx + box_w / 2.0, dy
        if dy <= sy:
            # Back-edge or same-row edge
            y1 = sy + box_h / 2.0
            y2 = dy + box_h / 2.0
            x1 = sx + box_w if dx >= sx else sx
            x2 = dx if dx >= sx else dx + box_w
        mid_x, mid_y = (x1 + x2) / 2.0, (y1 + y2) / 2.0
        parts.append(
            f'<path d="M {x1:.1f} {y1:.1f} C {x1:.1f} {mid_y:.1f}, {x2:.1f} {mid_y:.1f}, {x2:.1f} {y2:.1f}" '
            f'fill="none" stroke="#38bdf8" stroke-width="1.6" stroke-opacity="0.8" marker-end="url(#arrow)"/>'
        )
        if lbl:
            parts.append(
                f'<text x="{mid_x:.1f}" y="{mid_y - 4:.1f}" text-anchor="middle" fill="#94a3b8" '
                f'font-family="Segoe UI, sans-serif" font-size="11">{escape(lbl[:28])}</text>'
            )

    for nid in ids:
        x, y = pos[nid]
        label = labels.get(nid, nid)
        short = label if len(label) <= 24 else label[:23] + "…"
        parts.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{box_w}" height="{box_h}" rx="8" '
            f'fill="#111827" stroke="#263244" stroke-width="1.2"/>'
        )
        parts.append(
            f'<rect x="{x:.1f}" y="{y + 8:.1f}" width="2.5" height="{box_h - 16}" rx="1.2" fill="#38bdf8"/>'
        )
        parts.append(
            f'<text x="{x + box_w / 2.0:.1f}" y="{y + box_h / 2.0 + 5:.1f}" text-anchor="middle" '
            f'fill="#f1f5f9" font-family="Segoe UI, sans-serif" font-size="13">{escape(short)}</text>'
        )

    parts.append("</svg>")
    return "\n".join(parts)


def save_diagram(svg_content, title="diagram", output_dir=DEFAULT_DIAGRAMS_DIR):
    """Saves an SVG diagram to `Documents/Epsilon/Diagrams/` and returns its Path."""
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^A-Za-z0-9_-]+", "_", str(title or "diagram").strip()).strip("_")[:48] or "diagram"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = out_dir / f"{stamp}_{slug}.svg"
    path.write_text(str(svg_content), encoding="utf-8")
    return path
