"""Search ranking and grouping shared by the desktop result views."""
from src.models.search_queries import find_hits


def search(db_path, keyword, *, readonly=False):
    return find_hits(db_path, keyword, readonly=readonly)


def result_page(items, keyword, limit, order=None):
    groups = {}
    token = keyword.strip()
    for hit in items:
        group = "机型 / 批次" if hit.kind in ("机型", "批次") else hit.kind
        groups.setdefault(group, []).append(hit)

    def exact(hit):
        if hit.sn:
            return hit.sn == token
        return str(hit.number) == token.lstrip("#")

    shown = []
    for group in groups.values():
        if order:
            column, descending = order
            group.sort(key=lambda h: (h.kind, h.number, h.label, h.info, h.day)[column],
                       reverse=descending)
        # A saved column sort must never push a precise hit off the first page.
        group.sort(key=lambda h: not exact(h))
        shown.extend(group[:limit])
    return shown, {k: len(v) for k, v in groups.items()}
